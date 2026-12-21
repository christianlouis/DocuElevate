import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const source = await readFile(new URL("../src/services/folderSource.ts", import.meta.url), "utf8");
const js = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
const module = { exports: {} };
new Function("module", "exports", "require", js)(module, module.exports, () => ({}));
const folder = module.exports;

const entry = (path, size = 10, modified = 1) => ({ path, name: path.split("/").pop(), size, modified });

/** In-memory deps; `known` holds checksums the server already has. */
function fakeDeps({ entries, known = new Set(), failUpload = new Set(), state } = {}) {
  let saved = state ?? folder.emptyState();
  const calls = { uploads: [], preflight: [], discarded: [], batches: [] };
  return {
    calls,
    get state() {
      return saved;
    },
    deps: {
      scan: async () => entries,
      hash: async (path) => `sha-${path}`,
      copy: async (path) => `file:///cache/folder-source-x/${path}`,
      discard: async (uri) => void calls.discarded.push(uri),
      createBatch: async (id, files, bytes) => {
        calls.batches.push([files, bytes]);
        return "batch-1";
      },
      preflight: async (_batch, files) => {
        calls.preflight.push(files.length);
        return files.map((f) => ({ client_id: f.client_id, state: known.has(f.sha256) ? "duplicate" : "new" }));
      },
      upload: async (_batch, item, sha) => {
        if (failUpload.has(item.path)) throw new Error("offline");
        calls.uploads.push([item.path, sha]);
      },
      load: async () => JSON.parse(JSON.stringify(saved)),
      save: async (next) => {
        saved = JSON.parse(JSON.stringify(next));
      },
      now: () => 42,
    },
  };
}

test("first scan only lists and uploads nothing", async () => {
  const fake = fakeDeps({ entries: [entry("a.pdf"), entry("b.pdf")] });
  const out = await folder.syncFolder(fake.deps);
  assert.equal(out.result, null);
  assert.deepEqual(out.pending.map((e) => e.path), ["a.pdf", "b.pdf"]);
  assert.equal(fake.calls.uploads.length, 0);
});

test("confirming uploads the chosen files and never the deselected ones", async () => {
  const entries = [entry("a.pdf"), entry("keep/private.pdf")];
  const fake = fakeDeps({ entries });
  await folder.confirmFirstScan(fake.deps, [entries[1]]);
  const result = await folder.uploadEntries(fake.deps, [entries[0]]);
  assert.equal(result.uploaded, 1);
  assert.deepEqual(fake.calls.uploads, [["a.pdf", "sha-a.pdf"]]);
  assert.equal(fake.state.seen["keep/private.pdf"].state, "skipped");
  // Later automatic scan: nothing new, nothing uploaded again.
  const later = await folder.syncFolder(fake.deps);
  assert.deepEqual(later.result, { uploaded: 0, duplicates: 0, failed: 0, skipped: 0 });
  assert.equal(fake.calls.uploads.length, 1);
  assert.equal(fake.state.lastScan, 42);
});

test("after confirmation new and changed files go up automatically, known checksums are skipped", async () => {
  const state = {
    confirmed: true,
    seen: { "old.pdf": { size: 10, modified: 1, sha256: "x", state: "uploaded" } },
  };
  const entries = [entry("old.pdf"), entry("changed.pdf", 5, 9), entry("new.pdf")];
  const fake = fakeDeps({ entries, known: new Set(["sha-new.pdf"]), state });
  fake.state.seen["changed.pdf"] = { size: 5, modified: 1, sha256: "y", state: "uploaded" };
  const out = await folder.syncFolder(fake.deps);
  assert.deepEqual(out.result, { uploaded: 1, duplicates: 1, failed: 0, skipped: 0 });
  assert.deepEqual(fake.calls.uploads, [["changed.pdf", "sha-changed.pdf"]]);
  assert.equal(fake.state.seen["new.pdf"].state, "duplicate");
  assert.equal(fake.calls.discarded.length, 1);
});

test("a failed upload is not remembered, so the next scan tries again", async () => {
  const fake = fakeDeps({ entries: [entry("a.pdf")], failUpload: new Set(["a.pdf"]), state: { confirmed: true, seen: {} } });
  const out = await folder.syncFolder(fake.deps);
  assert.equal(out.result.failed, 1);
  assert.equal(fake.state.seen["a.pdf"], undefined);
  assert.equal(fake.calls.discarded.length, 1, "the temporary copy is removed even on failure");
});

test("files are checked and uploaded in small chunks within one batch", async () => {
  const many = Array.from({ length: folder.UPLOAD_CHUNK + 5 }, (_, i) => entry(`f${i}.pdf`));
  const fake = fakeDeps({ entries: many, state: { confirmed: true, seen: {} } });
  const out = await folder.syncFolder(fake.deps);
  assert.deepEqual(fake.calls.preflight, [folder.UPLOAD_CHUNK, 5]);
  assert.equal(out.result.uploaded, many.length);
  assert.deepEqual(fake.calls.batches, [[many.length, many.length * 10]]);
});

test("the first files go up before the whole folder is hashed", async () => {
  const many = Array.from({ length: folder.UPLOAD_CHUNK * 3 }, (_, i) => entry(`f${i}.pdf`));
  const fake = fakeDeps({ entries: many, state: { confirmed: true, seen: {} } });
  let hashed = 0;
  let hashedAtFirstUpload = null;
  const { hash, upload } = fake.deps;
  fake.deps.hash = (path) => ((hashed += 1), hash(path));
  fake.deps.upload = (...args) => ((hashedAtFirstUpload ??= hashed), upload(...args));
  await folder.syncFolder(fake.deps);
  assert.equal(hashedAtFirstUpload, folder.UPLOAD_CHUNK);
});

test("progress names the current file and counts finished ones", async () => {
  const entries = [entry("a.pdf"), entry("known.pdf"), entry("bad.pdf")];
  const fake = fakeDeps({ entries, known: new Set(["sha-known.pdf"]), state: { confirmed: true, seen: {} } });
  const { hash } = fake.deps;
  fake.deps.hash = async (path) => {
    if (path === "bad.pdf") throw new Error("unreadable");
    return hash(path);
  };
  const steps = [];
  const out = await folder.syncFolder(fake.deps, (p) => steps.push([p.phase, p.name, p.done, p.total]));
  assert.deepEqual(steps, [
    ["checking", "a.pdf", 0, 3],
    ["checking", "known.pdf", 0, 3],
    ["checking", "bad.pdf", 0, 3],
    ["uploading", "a.pdf", 1, 3],
  ]);
  assert.deepEqual(out.result, { uploaded: 1, duplicates: 1, failed: 1, skipped: 0 });
});

test("files that are only in iCloud come last", async () => {
  const entries = [{ ...entry("cloud.pdf"), cloud: true }, entry("local.pdf")];
  const fake = fakeDeps({ entries, state: { confirmed: true, seen: {} } });
  await folder.syncFolder(fake.deps);
  assert.deepEqual(fake.calls.uploads.map(([path]) => path), ["local.pdf", "cloud.pdf"]);
});
