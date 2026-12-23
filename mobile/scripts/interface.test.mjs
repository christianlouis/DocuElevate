import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

async function loadTs(path) {
  const source = await readFile(new URL(path, import.meta.url), "utf8");
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const module = { exports: {} };
  new Function("module", "exports", js)(module, module.exports);
  return module.exports;
}

const { chooseInterface, GUARD_KEY, InterfaceGuard } = await loadTs("../src/utils/interfaceGuard.ts");

/** What survives a crash: the phone's storage. */
function phone() {
  const data = new Map();
  return {
    data,
    getItem: async (key) => data.get(key) ?? null,
    setItem: async (key, value) => void data.set(key, value),
    removeItem: async (key) => void data.delete(key),
  };
}

test("only a clear answer of the server opens the new screens", () => {
  assert.equal(chooseInterface("next", false), "next");
  assert.equal(chooseInterface("next", true), "classic");
  for (const other of ["classic", undefined, null, "", "NEXT", 1]) assert.equal(chooseInterface(other, false), "classic");
});

test("a crash while a new screen opens leads to the previous screens on every next start", async () => {
  const storage = phone();
  const first = new InterfaceGuard(storage, "1.0+7");
  assert.equal(await first.crashedBefore(), false);
  await first.opening("start"); // the app dies here
  for (let start = 0; start < 3; start += 1) {
    assert.equal(await new InterfaceGuard(storage, "1.0+7").crashedBefore(), true);
  }
});

test("trying again or installing a new version opens the new screens again", async () => {
  const storage = phone();
  await new InterfaceGuard(storage, "1.0+7").opening("start");
  const next = new InterfaceGuard(storage, "1.0+7");
  assert.equal(await next.crashedBefore(), true);
  await next.retry();
  assert.equal(await new InterfaceGuard(storage, "1.0+7").crashedBefore(), false);

  await next.failed();
  assert.equal(await new InterfaceGuard(storage, "1.0+8").crashedBefore(), false);
  assert.equal(storage.data.size, 0);
});

test("a screen that runs, or an app that goes to the background, leaves no mark", async () => {
  const storage = phone();
  const guard = new InterfaceGuard(storage, "1");
  void guard.opening("start");
  await guard.settled("start");
  assert.equal(storage.data.has(GUARD_KEY), false);

  await guard.opening("ask");
  await guard.allSettled();
  assert.equal(storage.data.has(GUARD_KEY), false);
});

test("the mark stays while another screen is still opening", async () => {
  const storage = phone();
  const guard = new InterfaceGuard(storage, "1");
  await guard.opening("start");
  await guard.opening("ask");
  await guard.settled("start");
  assert.equal(storage.data.has(GUARD_KEY), true);
  await guard.settled("ask");
  assert.equal(storage.data.has(GUARD_KEY), false);
});

test("leaving a crashed screen does not remove the mark of the crash", async () => {
  const storage = phone();
  const guard = new InterfaceGuard(storage, "1");
  await guard.opening("start");
  await guard.failed();
  await guard.settled("start");
  await guard.allSettled();
  assert.equal(await new InterfaceGuard(storage, "1").crashedBefore(), true);
});

test("a broken storage never blocks the app", async () => {
  const fail = async () => {
    throw new Error("disk");
  };
  const guard = new InterfaceGuard({ getItem: fail, setItem: fail, removeItem: fail }, "1");
  assert.equal(await guard.crashedBefore(), false);
  await guard.opening("start");
  await guard.settled("start");
});

test("a mark that cannot be read is removed", async () => {
  const storage = phone();
  storage.data.set(GUARD_KEY, "{");
  assert.equal(await new InterfaceGuard(storage, "1").crashedBefore(), false);
  assert.equal(storage.data.size, 0);
});
