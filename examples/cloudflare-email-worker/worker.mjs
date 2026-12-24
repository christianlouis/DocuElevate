/**
 * Cloudflare Email Worker for DocuElevate: hands every incoming mail over as it is.
 *
 * Set-up: docs/howto/InboundMail.md. DOCUELEVATE_URL is a variable, INBOUND_MAIL_SECRET a Worker secret.
 * A mail DocuElevate cannot use is rejected, so its sender hears about it. For every other problem the handler
 * throws: Cloudflare then answers with a temporary error and the sending server tries again later.
 *
 * With the KV namespace ROUTES and the R2 bucket BUFFER, the Worker also sends copies to the mailbox a user chose.
 * DocuElevate decides and writes the routes; the Worker only reads them. Once a copy is out, the mail must not be
 * refused any more, or its sender would send it again and the user would get it twice. It waits in BUFFER instead.
 */

const REASONS = {
  400: "This message could not be read",
  413: "This message is too large",
};
const TRY_AGAIN = new Set([408, 429]);
const TIMEOUT_MS = 60_000;
const COPIES_PER_DAY = 200;
const FORWARDED = "X-DocuElevate-Forwarded";
const WAITING = "waiting/";
const FAILED = "failed/";
const PER_RUN = 20;
const KEEP_DAYS = 30;

/** The address of the endpoint for one recipient. Refuses plain HTTP, because the secret travels with the mail. */
export function endpoint(base, recipient) {
  const url = new URL("/api/inbound/mail/cloudflare", base);
  if (url.protocol !== "https:") throw new Error("DOCUELEVATE_URL must start with https://");
  url.searchParams.set("recipient", recipient);
  return url.href;
}

/** The KV key of a mail address. DocuElevate computes the same, so no address stands in the namespace as a key. */
export async function routeKey(address) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(address.trim().toLowerCase()));
  return `route:${[...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("")}`;
}

/** The first Authentication-Results field of the mail. Fields further down may come from the sender. */
function authenticationResults(raw) {
  const lines = new TextDecoder("latin1").decode(raw.slice(0, 256 * 1024)).split(/\r?\n/);
  const start = lines.findIndex((line) => line === "" || /^authentication-results\s*:/i.test(line));
  if (start < 0 || lines[start] === "") return "";
  let value = lines[start].slice(lines[start].indexOf(":") + 1);
  for (let next = start + 1; /^[ \t]+\S/.test(lines[next] ?? ""); next += 1) value += lines[next];
  return value;
}

/** Whether Cloudflare confirmed the sender. The same rule as in DocuElevate (app/services/inbound_mail.py). */
export function senderConfirmed(raw) {
  // Comments and quoted parts can hold text of the sender.
  const value = authenticationResults(raw).replace(/"(?:\\.|[^"\\])*"|\([^()]*\)/g, "").toLowerCase();
  const [server, ...parts] = value.split(";");
  if (server.trim().split(/\s+/)[0] !== "mx.cloudflare.net") return false;
  const results = { spf: [], dkim: [], dmarc: [] };
  for (const part of parts) {
    const found = part.match(/^\s*(spf|dkim|dmarc)\s*=\s*([a-z]+)/);
    if (found) results[found[1]].push(found[2]);
  }
  const dmarc = results.dmarc.filter((result) => result !== "none");
  if (dmarc.length) return dmarc.every((result) => result === "pass");
  return results.spf.includes("pass") || results.dkim.includes("pass");
}

/** Counters only guard against floods and dead mailboxes; a problem with one never stops a mail. */
async function count(env, key, expirationTtl) {
  try {
    const value = Number(await env.ROUTES.get(key)) + 1;
    await env.ROUTES.put(key, String(value), { expirationTtl });
    return value;
  } catch {
    console.error("Counter not written");
    return 1;
  }
}

async function forget(env, key) {
  try {
    if ((await env.ROUTES.get(key)) !== null) await env.ROUTES.delete(key);
  } catch {
    console.error("Counter not deleted");
  }
}

/** Send the copy if the route asks for one. Returns the headers that tell DocuElevate what happened. */
async function copy(message, raw, route, env) {
  if (route.kind !== "shops") return {};
  const failures = `failures:${route.id}`;
  if (route.copy_state !== "verified" || !route.copy_to) {
    await forget(env, failures);
    return {};
  }
  if (!senderConfirmed(raw)) return { "X-DocuElevate-Copy": "auth" };
  const today = `count:${route.id}:${new Date().toISOString().slice(0, 10)}`;
  const limit = Number(env.COPIES_PER_DAY) || COPIES_PER_DAY;
  if (Number(await env.ROUTES.get(today).catch(() => 0)) >= limit) return { "X-DocuElevate-Copy": "cap" };
  try {
    await message.forward(route.copy_to, new Headers({ [FORWARDED]: route.id }));
  } catch {
    console.error("Copy not accepted");
    const row = await count(env, failures, KEEP_DAYS * 86_400);
    return { "X-DocuElevate-Copy": "failed", "X-DocuElevate-Copy-Failures": String(row) };
  }
  await count(env, today, 2 * 86_400);
  await forget(env, failures);
  return { "X-DocuElevate-Copy": "copied" };
}

/** Hand one mail over. Returns the status of the answer; throws when there is none. */
async function deliver(env, recipient, body, headers) {
  const response = await fetch(endpoint(env.DOCUELEVATE_URL, recipient), {
    method: "POST",
    headers: { ...headers, "Content-Type": "message/rfc822", "X-Inbound-Secret": env.INBOUND_MAIL_SECRET },
    body,
    redirect: "manual", // never carry the secret to another host
    signal: AbortSignal.timeout(TIMEOUT_MS),
  });
  // Status only: no sender, recipient or subject in the logs.
  if (!response.ok) console.error(`DocuElevate answered ${response.status}`);
  return response.status;
}

const accepted = (status) => status >= 200 && status < 300;
const refused = (status) => status >= 400 && status < 500 && !TRY_AGAIN.has(status);

function checkSettings(env) {
  if (!env.DOCUELEVATE_URL || !env.INBOUND_MAIL_SECRET) {
    throw new Error("DOCUELEVATE_URL or INBOUND_MAIL_SECRET is missing");
  }
  endpoint(env.DOCUELEVATE_URL, "");
  if (env.ROUTES && !env.BUFFER) throw new Error("ROUTES needs the R2 bucket BUFFER");
}

export default {
  async email(message, env) {
    checkSettings(env);
    let route = null;
    if (env.ROUTES) {
      route = await env.ROUTES.get(await routeKey(message.to), "json");
      if (!route) {
        message.setReject("This address does not exist");
        return;
      }
      if ((message.headers.get(FORWARDED) ?? "").split(",").some((id) => id.trim() === route.id)) {
        console.warn("Own copy came back and was dropped");
        return;
      }
    }
    const raw = await new Response(message.raw).arrayBuffer();
    const report = route ? await copy(message, raw, route, env) : {};
    if (report["X-DocuElevate-Copy"] === "copied") {
      const status = await deliver(env, message.to, raw, report).catch(() => 0);
      if (!accepted(status)) {
        const name = `${refused(status) ? FAILED : WAITING}${crypto.randomUUID()}`;
        await env.BUFFER.put(name, raw, { customMetadata: { recipient: message.to } });
      }
      return;
    }
    const status = await deliver(env, message.to, raw, report);
    if (accepted(status)) return;
    if (!refused(status)) throw new Error(`DocuElevate answered ${status}`);
    message.setReject(REASONS[status] ?? "This mailbox does not accept messages at the moment");
  },

  /** Hand over what waits in BUFFER, and forget refused mails after a while. Runs by the cron trigger. */
  async scheduled(_event, env) {
    checkSettings(env);
    if (!env.BUFFER) return;
    const waiting = await env.BUFFER.list({ prefix: WAITING, limit: PER_RUN });
    for (const { key } of waiting.objects) {
      const stored = await env.BUFFER.get(key);
      if (!stored) continue;
      const { recipient } = stored.customMetadata;
      const raw = await stored.arrayBuffer();
      const status = await deliver(env, recipient, raw, { "X-DocuElevate-Copy": "copied" }).catch(() => 0);
      if (!accepted(status) && !refused(status)) return; // still down: try all of them again next time
      if (refused(status)) {
        await env.BUFFER.put(FAILED + key.slice(WAITING.length), raw, { customMetadata: { recipient } });
      }
      await env.BUFFER.delete(key);
    }
    const old = Date.now() - KEEP_DAYS * 86_400_000;
    const failed = await env.BUFFER.list({ prefix: FAILED });
    for (const { key, uploaded } of failed.objects) {
      if (uploaded.getTime() < old) await env.BUFFER.delete(key);
    }
  },
};
