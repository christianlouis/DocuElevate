import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const source = await readFile(new URL("../src/utils/pendingAnswer.ts", import.meta.url), "utf8");
const js = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
const loaded = { exports: {} };
new Function("module", "exports", js)(loaded, loaded.exports);
const { PendingAnswer } = loaded.exports;

function setup(wait, send = async () => {}) {
  const sent = [];
  const failed = [];
  const pending = new PendingAnswer(
    async (answer) => {
      sent.push(answer);
      await send(answer);
    },
    { failed: (answer) => failed.push(answer) },
    wait
  );
  return { pending, sent, failed };
}

test("an answer that is taken back is never sent", async () => {
  const { pending, sent } = setup(5);
  pending.hold("a");
  assert.equal(pending.undo(), "a");
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.deepEqual(sent, []);
  assert.equal(pending.undo(), null);
});

test("an answer is sent once, after the time to undo it", async () => {
  const { pending, sent } = setup(5);
  pending.hold("a");
  assert.deepEqual(sent, []);
  await new Promise((resolve) => setTimeout(resolve, 20));
  await pending.flush();
  assert.deepEqual(sent, ["a"]);
  assert.equal(pending.undo(), null);
});

test("the next answer sends the one before, and leaving sends the rest", async () => {
  const { pending, sent } = setup(60_000);
  pending.hold("a");
  pending.hold("b");
  assert.deepEqual(sent, ["a"]);
  await pending.flush();
  assert.deepEqual(sent, ["a", "b"]);
});

test("flush waits for answers that are still on their way", async () => {
  let arrive;
  const { pending } = setup(60_000, () => new Promise((resolve) => (arrive = resolve)));
  pending.hold("a");
  void pending.flush();
  let done = false;
  const waiting = pending.flush().then(() => (done = true));
  await Promise.resolve();
  assert.equal(done, false);
  arrive();
  await waiting;
});

test("a failed answer is reported and does not stop the others", async () => {
  const { pending, sent, failed } = setup(60_000, async (answer) => {
    if (answer === "a") throw new Error("offline");
  });
  pending.hold("a");
  pending.hold("b");
  await pending.flush();
  assert.deepEqual(sent, ["a", "b"]);
  assert.deepEqual(failed, ["a"]);
});
