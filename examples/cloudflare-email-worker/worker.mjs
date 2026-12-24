/**
 * Cloudflare Email Worker for DocuElevate: hands every incoming mail over as it is.
 *
 * Set-up: docs/howto/InboundMail.md. DOCUELEVATE_URL is a variable, INBOUND_MAIL_SECRET a Worker secret.
 * A mail DocuElevate cannot use is rejected, so its sender hears about it. For every other problem the handler
 * throws: Cloudflare then answers with a temporary error and the sending server tries again later.
 */

const REASONS = {
  400: "This message could not be read",
  413: "This message is too large",
};
const TRY_AGAIN = new Set([408, 429]);
const TIMEOUT_MS = 60_000;

/** The address of the endpoint for one recipient. Refuses plain HTTP, because the secret travels with the mail. */
export function endpoint(base, recipient) {
  const url = new URL("/api/inbound/mail/cloudflare", base);
  if (url.protocol !== "https:") throw new Error("DOCUELEVATE_URL must start with https://");
  url.searchParams.set("recipient", recipient);
  return url.href;
}

export default {
  async email(message, env) {
    if (!env.DOCUELEVATE_URL || !env.INBOUND_MAIL_SECRET) {
      throw new Error("DOCUELEVATE_URL or INBOUND_MAIL_SECRET is missing");
    }
    const response = await fetch(endpoint(env.DOCUELEVATE_URL, message.to), {
      method: "POST",
      headers: { "Content-Type": "message/rfc822", "X-Inbound-Secret": env.INBOUND_MAIL_SECRET },
      body: await new Response(message.raw).arrayBuffer(),
      redirect: "manual", // never carry the secret to another host
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    if (response.ok) return;
    // Status only: no sender, recipient or subject in the logs.
    console.error(`DocuElevate answered ${response.status}`);
    if (response.status >= 400 && response.status < 500 && !TRY_AGAIN.has(response.status)) {
      message.setReject(REASONS[response.status] ?? "This mailbox does not accept messages at the moment");
      return;
    }
    throw new Error(`DocuElevate answered ${response.status}`);
  },
};
