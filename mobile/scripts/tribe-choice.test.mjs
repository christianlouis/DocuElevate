import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

async function load(path, modules = {}) {
  const source = await readFile(new URL(path, import.meta.url), "utf8");
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const module = { exports: {} };
  new Function("module", "exports", "require", js)(module, module.exports, (name) => modules[name] ?? {});
  return module.exports;
}

const tribes = await load("../src/utils/tribes.ts");
const apiError = await load("../src/services/apiError.ts");

const ROWS = [
  { tribe_id: "fam", name: "Fam", active: true, personal: false },
  { tribe_id: "own", name: "Own", active: false, personal: true },
];

/** The API client with a stored token; every request is recorded and answered with `reply`. */
async function client(reply = { status: 200, body: {} }) {
  const requests = [];
  const uploads = [];
  const { default: api } = await load("../src/services/api.ts", {
    "expo-secure-store": { getItemAsync: async () => "de_token", setItemAsync: async () => {} },
    "../utils/tribes": tribes,
    "./apiError": apiError,
    "./fileUpload": { uploadMultipart: async (options) => void uploads.push(options) },
  });
  globalThis.fetch = async (url, options) => {
    requests.push({ url, ...options });
    return { ok: reply.status < 400, status: reply.status, json: async () => reply.body };
  };
  return { api, requests, uploads };
}

const HEADER = "X-DocuElevate-Tribe";

test("reads the choice of the account; nothing marked means all Tribes", () => {
  const { tribes: rows, chosen } = tribes.mapTribeChoice({ tribes: ROWS });
  assert.deepEqual(rows.map((row) => row.id), ["fam", "own"]);
  assert.equal(chosen, rows[0]);
  assert.equal(tribes.mapTribeChoice({ tribes: [ROWS[1]] }).chosen, null);
  for (const odd of [null, {}, { tribes: "x" }, { tribes: [null, { name: "x" }] }]) {
    assert.deepEqual(tribes.mapTribeChoice(odd), { tribes: [], chosen: null });
  }
});

test("lists, search and uploads name the shown Tribe, and stop with All Tribes", async () => {
  const { api, requests, uploads } = await client({ status: 200, body: { files: [], results: [] } });
  api.showTribe("fam");
  await api.listFiles();
  await api.searchDocuments("rent");
  await api.uploadFile("file:///a.pdf", "a.pdf", "application/pdf", "de");
  assert.deepEqual(requests.map((request) => request.headers[HEADER]), ["fam", "fam"]);
  assert.equal(uploads[0].headers[HEADER], "fam");
  assert.equal(uploads[0].headers["Accept-Language"], "de");

  api.showTribe(null);
  await api.listFiles();
  await api.uploadFile("file:///a.pdf", "a.pdf");
  assert.equal(HEADER in requests[2].headers, false);
  assert.deepEqual(uploads[1].headers, { Authorization: "Bearer de_token" });
});

test("an upload keeps the Tribe that was shown when it started", async () => {
  const { api, uploads } = await client();
  api.showTribe("fam");
  const upload = api.uploadFile("file:///a.pdf", "a.pdf");
  api.showTribe("club");
  await upload;
  assert.equal(uploads[0].headers[HEADER], "fam");
});

test("phone folders stay personal, and an own upload is found after switching", async () => {
  const { api, requests, uploads } = await client({ status: 200, body: { files: [{ id: 7, original_filename: "a.pdf" }] } });
  api.showTribe("fam");
  await api.uploadToBatch("batch", "1", "sha", "file:///a.pdf", "a.pdf");
  assert.equal(HEADER in uploads[0].headers, false);
  assert.equal((await api.findUpload("a.pdf")).id, 7);
  assert.equal(HEADER in requests[0].headers, false);
});

test("choosing saves it for the account", async () => {
  const { api, requests } = await client({ status: 200, body: { tribes: ROWS } });
  const { chosen } = await api.chooseTribe("fam", "de");
  assert.equal(chosen.name, "Fam");
  assert.equal(requests[0].method, "PUT");
  assert.equal(requests[0].body, '{"tribe_id":"fam"}');
  await api.chooseTribe(null, "de");
  assert.equal(requests[1].body, '{"tribe_id":null}');
});

test("older servers and members without their own sign-in have nothing to choose", async () => {
  for (const status of [404, 403]) {
    const { api } = await client({ status, body: {} });
    assert.deepEqual(await api.getTribeChoice("de"), tribes.NO_CHOICE);
  }
  const { api } = await client({ status: 500, body: {} });
  await assert.rejects(api.getTribeChoice("de"));
});
