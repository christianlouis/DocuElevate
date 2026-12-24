// Run with: node --test examples/cloudflare-email-worker/worker.test.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, test } from "node:test";

import worker, { endpoint } from "./worker.mjs";

const env = { DOCUELEVATE_URL: "https://docs.example.com", INBOUND_MAIL_SECRET: "correct-horse-battery" };
const RAW = "From: alex@example.com\r\nSubject: Rechnung\r\n\r\nHallo \u00e4\r\n";
const realFetch = globalThis.fetch;
const realError = console.error;

afterEach(() => {
  globalThis.fetch = realFetch;
  console.error = realError;
});

function mail(to = "docs+alex.k7m2@inbox.example.com") {
  const rejected = [];
  return { to, raw: new Blob([RAW]).stream(), setReject: (reason) => rejected.push(reason), rejected };
}

function answer(status) {
  const calls = [];
  console.error = () => {};
  globalThis.fetch = async (url, options) => {
    calls.push({ url, ...options });
    return new Response(null, { status });
  };
  return calls;
}

test("hands over the unchanged mail with secret and recipient", async () => {
  const calls = answer(200);
  const message = mail();
  await worker.email(message, env);
  assert.equal(calls.length, 1);
  const url = new URL(calls[0].url);
  assert.equal(url.origin + url.pathname, "https://docs.example.com/api/inbound/mail/cloudflare");
  assert.equal(url.searchParams.get("recipient"), message.to);
  assert.equal(calls[0].method, "POST");
  assert.equal(calls[0].headers["X-Inbound-Secret"], env.INBOUND_MAIL_SECRET);
  assert.equal(calls[0].redirect, "manual");
  assert.equal(new TextDecoder().decode(calls[0].body), RAW);
  assert.deepEqual(message.rejected, []);
});

for (const [status, reason] of [[400, /could not be read/], [413, /too large/]]) {
  test(`rejects the mail with a reason after ${status}`, async () => {
    answer(status);
    const message = mail();
    await worker.email(message, env);
    assert.equal(message.rejected.length, 1);
    assert.match(message.rejected[0], reason);
  });
}

for (const status of [302, 401, 403, 404, 408, 418, 429, 500, 503]) {
  test(`lets the sender try again after ${status}`, async () => {
    answer(status);
    const message = mail();
    await assert.rejects(worker.email(message, env), new RegExp(String(status)));
    assert.deepEqual(message.rejected, []);
  });
}

test("lets the sender try again when DocuElevate cannot be reached", async () => {
  globalThis.fetch = async () => {
    throw new TypeError("network");
  };
  const message = mail();
  await assert.rejects(worker.email(message, env));
  assert.deepEqual(message.rejected, []);
});

test("sends nothing without secret or over plain HTTP", async () => {
  const calls = answer(200);
  await assert.rejects(worker.email(mail(), { ...env, INBOUND_MAIL_SECRET: "" }), /missing/);
  assert.throws(() => endpoint("http://docs.example.com", "a@b.example"), /https/);
  assert.equal(calls.length, 0);
});

test("the Worker reaches a DocuElevate in its own zone over HTTPS", () => {
  const config = readFileSync(new URL("./wrangler.toml", import.meta.url), "utf8");
  assert.match(config, /^compatibility_flags = \["global_fetch_strictly_public"\]$/m);
});
