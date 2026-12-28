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

const subfolderJs = ts.transpileModule(
  await readFile(new URL("../src/services/subfolders.ts", import.meta.url), "utf8"),
  { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }
).outputText;
const subfolders = {};
new Function("exports", subfolderJs)(subfolders);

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

test("a folder picked before several were possible is kept under its old keys", async () => {
  const list = await folder.loadFolders(async () => null, async () => "Downloads");
  assert.deepEqual(list, [{ id: folder.LEGACY_FOLDER_ID, name: "Downloads" }]);
  assert.equal(folder.folderKey("folderSource:me", list[0].id), "folderSource:me");
  assert.equal(folder.folderKey("folderSource:me", "abc"), "folderSource:me.abc");
});

test("the stored list wins, also when every folder was removed", async () => {
  const legacy = async () => "Downloads";
  const stored = [{ id: "a", name: "Scans" }, { id: "b", name: "Belege" }];
  assert.deepEqual(await folder.loadFolders(async () => JSON.stringify(stored), legacy), stored);
  assert.deepEqual(await folder.loadFolders(async () => "[]", legacy), []);
  assert.deepEqual(await folder.loadFolders(async () => null, async () => null), []);
});

test("folders upload one after another, and a failed one does not block the next", async () => {
  const gate = folder.createGate();
  const log = [];
  const job = (name, fail) => async () => {
    log.push(`${name} start`);
    await new Promise((resolve) => setTimeout(resolve, 5));
    log.push(`${name} end`);
    if (fail) throw new Error(name);
    return name;
  };
  const results = await Promise.allSettled([gate(job("a", true)), gate(job("b"))]);
  assert.deepEqual(log, ["a start", "a end", "b start", "b end"]);
  assert.deepEqual(results.map((r) => r.status), ["rejected", "fulfilled"]);
});

test("a folder without new files does not wait for the others", async () => {
  const fake = fakeDeps({ entries: [], state: { confirmed: true, seen: {} } });
  const out = await folder.syncFolder(fake.deps, undefined, () => assert.fail("must not queue"));
  assert.equal(out.result.uploaded, 0);
});

test("a file that never finishes reading counts as failed and the rest goes up", async () => {
  const fake = fakeDeps({
    entries: [entry("stuck.pdf"), entry("nocopy.pdf"), entry("ok.pdf")],
    state: { confirmed: true, seen: {} },
  });
  const { hash, copy } = fake.deps;
  fake.deps.fileTimeoutMs = 20;
  fake.deps.hash = (path) => (path === "stuck.pdf" ? new Promise(() => {}) : hash(path));
  fake.deps.copy = (path) => (path === "nocopy.pdf" ? new Promise(() => {}) : copy(path));
  const out = await folder.syncFolder(fake.deps);
  assert.deepEqual(out.result, { uploaded: 1, duplicates: 0, failed: 2, skipped: 0 });
  assert.deepEqual(Object.keys(fake.state.seen), ["ok.pdf"]);
});

test("removing the folder stops the run after the current file", async () => {
  const fake = fakeDeps({ entries: [entry("a.pdf"), entry("b.pdf")], state: { confirmed: true, seen: {} } });
  fake.deps.cancelled = () => fake.calls.uploads.length > 0;
  const out = await folder.syncFolder(fake.deps);
  assert.equal(out.result.uploaded, 1);
  assert.equal(fake.calls.uploads.length, 1);
});

test("the iCloud Drive root gets a readable name", () => {
  assert.equal(folder.displayName("com~apple~CloudDocs"), "iCloud Drive");
  assert.equal(folder.displayName("Downloads"), "Downloads");
});

test("a file the server refuses is remembered with its reason and only retried on request", async () => {
  const fake = fakeDeps({ entries: [entry("odd.pdf"), entry("ok.pdf")], state: { confirmed: true, seen: {} } });
  const upload = fake.deps.upload;
  let tries = 0;
  fake.deps.upload = async (batch, item, sha) => {
    if (item.path !== "odd.pdf") return upload(batch, item, sha);
    tries += 1;
    throw Object.assign(new Error("invalid"), { status: 422 });
  };
  assert.deepEqual((await folder.syncFolder(fake.deps)).result, { uploaded: 1, duplicates: 0, failed: 1, skipped: 0 });
  assert.deepEqual(folder.rejectedFiles(fake.state), [{ path: "odd.pdf", reason: "content" }]);
  await folder.syncFolder(fake.deps);
  assert.equal(tries, 1);
  await folder.retryRejected(fake.deps);
  await folder.syncFolder(fake.deps);
  assert.equal(tries, 2);
  assert.equal(folder.rejectReason({ status: 503 }), undefined);
});

test("progress counts new and known files, and moves while one file is sent", async () => {
  const fake = fakeDeps({ entries: [], known: new Set(["sha-known.pdf"]) });
  fake.deps.upload = async (_batch, _item, _sha, _uri, onSent) => void [0.5, 1].forEach(onSent);
  const steps = [];
  await folder.uploadEntries(fake.deps, [entry("known.pdf"), entry("new.pdf")], (p) => steps.push(p));
  const work = steps.map((p) => p.work);
  assert.deepEqual(work, [...work].sort((a, b) => a - b));
  assert.ok(new Set(work).size > 3);
  const last = steps.at(-1);
  assert.deepEqual([last.uploaded, last.duplicates, last.work], [0, 1, 2]);
});

test("the run total never jumps back when a folder is finished", () => {
  const run = folder.createRunProgress();
  run.update("a", { work: 1.5, done: 1, total: 3 });
  run.update("b", { work: 0, done: 0, total: 5 });
  assert.deepEqual(run.sum(), { work: 1.5, done: 1, total: 8 });
  run.finish("a");
  run.update("a", { work: 0, done: 0, total: 2 });
  assert.deepEqual(run.sum(), { work: 3, done: 3, total: 10 });
});

const runtimeJs = ts.transpileModule(
  await readFile(new URL("../src/services/folderRuntime.ts", import.meta.url), "utf8"),
  { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true } }
).outputText;

/** folderRuntime with a fake phone: `files` and `rules` per folder id, `confirmed` folder ids. */
function fakePhone({ appState, files, confirmed, rules = {}, onUpload = () => {}, scanFolder }) {
  const calls = { uploads: [], runs: [], scans: [], cancelled: [] };
  const list = Object.keys(files).map((id) => ({ id, name: id, rules: rules[id] }));
  const storage = new Map([["folderSources:me", JSON.stringify(list)]]);
  for (const id of confirmed) {
    storage.set(folder.folderKey("folderSource:me", id), JSON.stringify({ confirmed: true, seen: {} }));
  }
  const app = { currentState: appState };
  const paths = Object.fromEntries(Object.entries(files).map(([id, list]) => [folder.folderKey("me", id), list]));
  const modules = {
    "@react-native-async-storage/async-storage": {
      getItem: async (key) => storage.get(key) ?? null,
      setItem: async (key, value) => void storage.set(key, value),
    },
    "@docuelevate/folder-source": {
      folderBridge: () => ({
        getFolder: async () => null,
        scanFolder: async (key, scanId, _others, ...choice) => {
          calls.scans.push(choice);
          await scanFolder?.(scanId);
          return paths[key].map((path) => entry(path));
        },
        cancelScan: async (scanId) => void calls.cancelled.push(scanId),
        hashFile: async (_key, path) => `sha-${path}`,
        copyFile: async (_key, path) => path,
        discardCopy: async () => {},
        beginBackgroundRun: async (_title, _subtitle, visible) => void calls.runs.push(["begin", visible]),
        updateBackgroundRun: async (work, total) => void calls.runs.push(["update", work, total]),
        endBackgroundRun: async () => void calls.runs.push(["end"]),
      }),
    },
    "expo-secure-store": { getItemAsync: async (key) => (key === "owner" ? "me" : "token") },
    "react-native": { AppState: app },
    "../i18n": { t: (key) => key },
    "../utils/mimeTypes": { mimeTypeFromFilename: () => "application/pdf" },
    "./api": {
      __esModule: true,
      SECURE_STORE_API_TOKEN_KEY: "token",
      SECURE_STORE_OWNER_ID_KEY: "owner",
      default: {
        loadFromStorage: async () => true,
        createUploadBatch: async () => "batch",
        preflightUploads: async (_batch, list) => list.map((f) => ({ client_id: f.client_id, state: "new" })),
        uploadToBatch: async (_batch, _id, _sha, uri) => {
          calls.uploads.push(uri);
          onUpload(uri);
        },
      },
    },
    "./folderSource": folder,
    "./subfolders": subfolders,
  };
  const runtime = {};
  new Function("exports", "require", runtimeJs)(runtime, (name) => modules[name]);
  return { runtime, calls, app, storage };
}

test("a background run uploads confirmed folders only", async () => {
  const { runtime, calls } = fakePhone({
    appState: "background",
    files: { one: ["a.pdf"], two: ["private.pdf"], three: ["b.pdf"] },
    confirmed: ["one", "three"],
  });
  await runtime.runBackgroundSync();
  assert.deepEqual(calls.uploads, ["a.pdf", "b.pdf"]);
});

test("a background run stops after the current file when the app is opened", async () => {
  let opened;
  const phone = fakePhone({
    appState: "background",
    files: { one: ["a.pdf", "b.pdf"], two: ["c.pdf"] },
    confirmed: ["one", "two"],
    onUpload: () => (opened ??= phone.runtime.stopBackgroundSync()),
  });
  await phone.runtime.runBackgroundSync();
  await opened;
  assert.deepEqual(phone.calls.uploads, ["a.pdf"]);
});

test("the open app does its own work, a background run does not interfere", async () => {
  const { runtime, calls } = fakePhone({ appState: "active", files: { one: ["a.pdf"] }, confirmed: ["one"] });
  await runtime.runBackgroundSync();
  assert.deepEqual(calls.uploads, []);
});

test("uploads of all folders share one system activity that ends with the last folder", async () => {
  const { runtime, calls } = fakePhone({ appState: "active", files: {}, confirmed: [] });
  const progress = (work, total) => ({ work, done: Math.floor(work), total });
  await Promise.all([
    runtime.runJob("a", async () => runtime.trackUpload("a", progress(1, 6))),
    runtime.runJob("b", async () => {
      runtime.trackUpload("b", progress(0, 4));
      await new Promise((resolve) => setTimeout(resolve, 5));
      runtime.trackUpload("b", progress(3, 4));
    }),
  ]);
  assert.deepEqual(calls.runs.filter(([kind]) => kind !== "update"), [["begin", true], ["end"]]);
  assert.deepEqual(calls.runs.at(-2), ["update", 9, 10]);
});

test("a plan that takes in nothing stops the run and tells why, and the files are tried again later", async () => {
  const fake = fakeDeps({ entries: [] });
  let tries = 0;
  fake.deps.upload = async () => {
    tries += 1;
    throw Object.assign(new Error("No plan"), { status: 402 });
  };
  await assert.rejects(folder.uploadEntries(fake.deps, [entry("a.pdf"), entry("b.pdf")]), /No plan/);
  assert.equal(tries, 1);
  assert.equal(fake.calls.discarded.length, 1);
  assert.deepEqual(fake.state.seen, {});
});

test("the app names the type of every office format a phone folder picks up", async () => {
  const swift = await readFile(
    new URL("../modules/docuelevate-folder/ios/DocuElevateFolderModule.swift", import.meta.url),
    "utf8"
  );
  const list = swift.match(/allowedExtensions: Set<String> = \[([^\]]+)\]/)[1];
  const source = await readFile(new URL("../src/utils/mimeTypes.ts", import.meta.url), "utf8");
  for (const [, ext] of list.matchAll(/"(\w+)"/g)) assert.match(source, new RegExp(`^  ${ext}: "`, "m"), ext);
});

const none = { subfolders: false, overrides: {} };
const all = { subfolders: true, overrides: {} };

test("without a choice every subfolder counts, as before", () => {
  assert.equal(subfolders.isIncluded(undefined, "a/b"), true);
  assert.deepEqual(subfolders.nativeRules(undefined), { subfolders: true, included: [], excluded: [] });
});

test("only this folder: documents directly in it, no subfolder", () => {
  assert.equal(subfolders.isIncluded(none, subfolders.parentPath("letter.pdf")), true);
  assert.equal(subfolders.isIncluded(none, subfolders.parentPath("Photos/a.pdf")), false);
  assert.equal(subfolders.isIncluded(none, "constructor"), false);
});

test("a ticked or unticked folder takes everything below it along, until a deeper one differs", () => {
  let rules = subfolders.setIncluded(all, "Work", false);
  assert.equal(subfolders.isIncluded(rules, "Work/2026"), false);
  assert.equal(subfolders.isIncluded(rules, "Workshop"), true);
  rules = subfolders.setIncluded(rules, "Work/2026/Bills", true);
  assert.equal(subfolders.isIncluded(rules, "Work/2026/Bills/May"), true);
  assert.equal(subfolders.isIncluded(rules, "Work/2026"), false);
  assert.equal(subfolders.isMixed(rules, "Work"), true);
  assert.equal(subfolders.isMixed(rules, "Work/2026/Bills"), false);
  assert.deepEqual(subfolders.nativeRules(rules), {
    subfolders: true,
    included: ["Work/2026/Bills"],
    excluded: ["Work"],
  });
  assert.deepEqual(subfolders.exceptions(rules), ["Work"]);
  // Ticking the outer folder again leaves no exceptions behind.
  assert.ok(subfolders.sameRules(subfolders.setIncluded(rules, "Work", true), all));
});

test("a background run reads only the chosen subfolders", async () => {
  const { runtime, calls } = fakePhone({
    appState: "background",
    files: { one: ["a.pdf"], two: ["b.pdf"] },
    confirmed: ["one", "two"],
    rules: { one: { subfolders: false, overrides: { Bills: true, "Bills/Old": false } } },
  });
  await runtime.runBackgroundSync();
  assert.deepEqual(calls.scans, [
    [false, ["Bills"], ["Bills/Old"]],
    [true, [], []],
  ]);
});

test("choosing anew stops the scan, and the upload after its current file, which stays remembered", async () => {
  let chosenAnew = false;
  const phone = fakePhone({
    appState: "active",
    files: { one: ["a.pdf", "Photos/b.pdf"] },
    confirmed: ["one"],
    scanFolder: () => phone.runtime.cancelScan("me", "one"),
    onUpload: () => (chosenAnew = true),
  });
  const deps = phone.runtime.makeDeps("me", { id: "one" }, () => [], () => false, () => chosenAnew);
  await folder.syncFolder(deps);
  assert.deepEqual(phone.calls.cancelled, ["me.one#1"]);
  assert.deepEqual(phone.calls.uploads, ["a.pdf"]);
  const { seen } = JSON.parse(phone.storage.get("folderSource:me.one"));
  assert.deepEqual(Object.keys(seen), ["a.pdf"]);
  // Nothing is running any more, so there is nothing to stop.
  await phone.runtime.cancelScan("me", "one");
  assert.equal(phone.calls.cancelled.length, 1);
});
