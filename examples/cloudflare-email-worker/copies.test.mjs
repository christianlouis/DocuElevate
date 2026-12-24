// Run with: node --test examples/cloudflare-email-worker/*.test.mjs
import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";

import worker, { routeKey, senderConfirmed } from "./worker.mjs";

const SHOPS = "docs+alex@inbox.example.com";
const MAILBOX = "alex@example.net";
const PASS = "mx.cloudflare.net; dkim=pass header.d=shop.example; spf=pass; dmarc=pass";
const FAIL = "mx.cloudflare.net; dkim=none; spf=pass; dmarc=fail";
const real = { fetch: globalThis.fetch, error: console.error, warn: console.warn };
let posts;
let logs;

beforeEach(() => {
  posts = [];
  logs = [];
  console.error = console.warn = (line) => logs.push(line);
});
afterEach(() => {
  globalThis.fetch = real.fetch;
  Object.assign(console, { error: real.error, warn: real.warn });
  assert.doesNotMatch(logs.join("\n"), /alex|shop|Rechnung/, "no personal data in the logs");
});

/** DocuElevate answers with these statuses, one after the other; 0 stands for "not reachable". */
function answers(...statuses) {
  globalThis.fetch = async (url, options) => {
    const status = statuses.length > 1 ? statuses.shift() : statuses[0];
    posts.push({ recipient: new URL(url).searchParams.get("recipient"), ...options });
    if (!status) throw new TypeError("network");
    return new Response(null, { status });
  };
}

function kv(entries = {}) {
  const rows = new Map(Object.entries(entries));
  return {
    rows,
    get: async (key, type) => (rows.has(key) ? (type === "json" ? JSON.parse(rows.get(key)) : rows.get(key)) : null),
    put: async (key, value) => void rows.set(key, value),
    delete: async (key) => void rows.delete(key),
  };
}

function bucket() {
  const rows = new Map();
  return {
    rows,
    put: async (key, body, { customMetadata }) => void rows.set(key, { body, customMetadata, uploaded: new Date() }),
    get: async (key) => {
      const row = rows.get(key);
      return row ? { customMetadata: row.customMetadata, arrayBuffer: async () => row.body } : null;
    },
    delete: async (key) => void rows.delete(key),
    list: async ({ prefix, limit = 1000 }) => ({
      objects: [...rows].filter(([key]) => key.startsWith(prefix)).slice(0, limit)
        .map(([key, { uploaded }]) => ({ key, uploaded })),
    }),
  };
}

async function setup(route = {}) {
  const entry = { id: "0123456789abcdef", kind: "shops", copy_to: MAILBOX, copy_state: "verified", ...route };
  return {
    DOCUELEVATE_URL: "https://docs.example.com",
    INBOUND_MAIL_SECRET: "correct-horse-battery",
    ROUTES: kv({ [await routeKey(SHOPS)]: JSON.stringify(entry) }),
    BUFFER: bucket(),
  };
}

function mail({ to = SHOPS, results = PASS, headers = {}, forwardFails = false } = {}) {
  const raw = `Authentication-Results: ${results}\r\nFrom: shop@shop.example\r\nSubject: Rechnung\r\n\r\nHallo\r\n`;
  const message = {
    to, headers: new Headers(headers), raw: new Blob([raw]).stream(), text: raw, copies: [], rejected: [],
    setReject: (reason) => message.rejected.push(reason),
    forward: async (address, extra) => {
      if (forwardFails) throw new Error(`could not deliver to ${address}`);
      message.copies.push({ address, extra });
    },
  };
  return message;
}

test("computes the same key as DocuElevate", async () => {
  // printf 'docs+alex@inbox.example.com' | sha256sum
  assert.equal(await routeKey(" Docs+Alex@inbox.example.com"), "route:7266a64068f0914c51f347b097f6b75dcf50e70b884467cbefe208559ce79499");
});

test("copies a confirmed mail once and hands it over once", async () => {
  answers(200);
  const env = await setup();
  const message = mail();
  await worker.email(message, env);
  assert.deepEqual(message.copies.map((copy) => copy.address), [MAILBOX]);
  assert.deepEqual([...message.copies[0].extra], [["x-docuelevate-forwarded", "0123456789abcdef"]]);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].headers["X-DocuElevate-Copy"], "copied");
  assert.equal(posts[0].recipient, SHOPS);
  assert.equal(new TextDecoder().decode(posts[0].body), message.text);
  assert.equal(env.BUFFER.rows.size, 0);
});

for (const [name, route] of [
  ["a scanner address", { kind: "scanner" }],
  ["a mailbox that is not confirmed", { copy_to: null, copy_state: "pending" }],
  ["paused copies", { copy_to: null, copy_state: "paused" }],
  ["an address without a copy", { copy_to: null, copy_state: null }],
]) {
  test(`sends no copy for ${name}`, async () => {
    answers(200);
    const message = mail();
    await worker.email(message, await setup(route));
    assert.equal(message.copies.length, 0);
    assert.equal(posts.length, 1);
    assert.equal(posts[0].headers["X-DocuElevate-Copy"], undefined);
  });
}

test("rejects an unknown address without a request", async () => {
  answers(200);
  const message = mail({ to: "docs+nobody@inbox.example.com" });
  await worker.email(message, await setup());
  assert.equal(message.rejected.length, 1);
  assert.equal(message.copies.length + posts.length, 0);
});

test("drops its own copy when it comes back", async () => {
  answers(200);
  const env = await setup();
  const back = mail({ headers: { "X-DocuElevate-Forwarded": "0123456789abcdef" } });
  await worker.email(back, env);
  assert.equal(back.copies.length + back.rejected.length + posts.length, 0);
  // The copy of another address is an ordinary mail.
  const other = mail({ headers: { "X-DocuElevate-Forwarded": "fedcba9876543210" } });
  await worker.email(other, env);
  assert.equal(other.copies.length, 1);
});

test("a sender that is not confirmed gets no copy, and DocuElevate hears why", async () => {
  answers(200);
  const message = mail({ results: FAIL });
  await worker.email(message, await setup());
  assert.equal(message.copies.length, 0);
  assert.equal(posts[0].headers["X-DocuElevate-Copy"], "auth");
});

test("a failed copy does not stop the document, and failures in a row are counted", async () => {
  answers(200);
  const env = await setup();
  for (const expected of ["1", "2", "3"]) {
    await worker.email(mail({ forwardFails: true }), env);
    assert.equal(posts.at(-1).headers["X-DocuElevate-Copy"], "failed");
    assert.equal(posts.at(-1).headers["X-DocuElevate-Copy-Failures"], expected);
  }
  await worker.email(mail(), env);
  await worker.email(mail({ forwardFails: true }), env);
  assert.equal(posts.at(-1).headers["X-DocuElevate-Copy-Failures"], "1");
});

test("stops copying at the daily limit", async () => {
  answers(200);
  const env = { ...(await setup()), COPIES_PER_DAY: "2" };
  const messages = [mail(), mail(), mail()];
  for (const message of messages) await worker.email(message, env);
  assert.deepEqual(messages.map((message) => message.copies.length), [1, 1, 0]);
  assert.deepEqual(posts.map((post) => post.headers["X-DocuElevate-Copy"]), ["copied", "copied", "cap"]);
});

test("a counter that cannot be written stops nothing", async () => {
  answers(200);
  const env = await setup();
  env.ROUTES.put = async () => { throw new Error("429"); };
  const message = mail();
  await worker.email(message, env);
  assert.equal(message.copies.length, 1);
  assert.equal(posts.length, 1);
});

test("keeps a copied mail while DocuElevate is down and hands it over later", async () => {
  answers(0, 503, 200);
  const env = await setup();
  const message = mail();
  await worker.email(message, env); // does not throw: the sender must not send it again
  assert.equal(message.copies.length, 1);
  assert.deepEqual(message.rejected, []);
  assert.match([...env.BUFFER.rows.keys()][0], /^waiting\//);

  await worker.scheduled({}, env);
  assert.equal(env.BUFFER.rows.size, 1);
  await worker.scheduled({}, env);
  assert.equal(env.BUFFER.rows.size, 0);
  assert.equal(posts.length, 3);
  assert.equal(posts[2].recipient, SHOPS);
  assert.equal(posts[2].headers["X-DocuElevate-Copy"], "copied");
  assert.equal(new TextDecoder().decode(posts[2].body), message.text);
});

test("a refused mail is kept apart and forgotten after 30 days", async () => {
  answers(413);
  const env = await setup();
  const message = mail();
  await worker.email(message, env);
  assert.deepEqual(message.rejected, []); // the copy is out already
  const [key] = env.BUFFER.rows.keys();
  assert.match(key, /^failed\//);
  await worker.scheduled({}, env);
  assert.equal(posts.length, 1);
  assert.equal(env.BUFFER.rows.size, 1);
  env.BUFFER.rows.get(key).uploaded = new Date(Date.now() - 31 * 86_400_000);
  await worker.scheduled({}, env);
  assert.equal(env.BUFFER.rows.size, 0);
});

test("without a copy the sender tries again, and nothing is kept", async () => {
  answers(503);
  const env = await setup({ copy_to: null, copy_state: null });
  await assert.rejects(worker.email(mail(), env), /503/);
  assert.equal(env.BUFFER.rows.size, 0);
});

test("refuses to copy without a place for mails that wait", async () => {
  answers(200);
  const message = mail();
  await assert.rejects(worker.email(message, { ...(await setup()), BUFFER: undefined }), /BUFFER/);
  assert.equal(message.copies.length + posts.length, 0);
});

for (const [results, confirmed] of [
  [PASS, true],
  [FAIL, false],
  ["mx.cloudflare.net; dkim=pass; spf=softfail; dmarc=none", true],
  ["mx.cloudflare.net; dkim=fail; spf=softfail", false],
  ["mx.evil.example; dkim=pass; spf=pass; dmarc=pass", false],
  ['mx.cloudflare.net; spf=fail smtp.mailfrom="a; dmarc=pass"; dmarc=fail (p=none; dmarc=pass)', false],
  ["mx.cloudflare.net;\r\n\tdkim=pass;\r\n dmarc=pass", true],
  ["mx.cloudflare.net; dmarc=fail\r\nAuthentication-Results: mx.cloudflare.net; dmarc=pass", false],
]) {
  test(`sender ${confirmed ? "confirmed" : "in doubt"}: ${JSON.stringify(results)}`, () => {
    const raw = new TextEncoder().encode(`Received: x\r\nAuthentication-Results: ${results}\r\n\r\nHi`).buffer;
    assert.equal(senderConfirmed(raw), confirmed);
  });
}

test("a result in the body does not count", () => {
  const raw = new TextEncoder().encode(`From: a@b.example\r\n\r\nAuthentication-Results: ${PASS}\r\n`).buffer;
  assert.equal(senderConfirmed(raw), false);
});
