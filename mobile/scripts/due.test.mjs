import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const source = await readFile(new URL("../src/utils/due.ts", import.meta.url), "utf8");
const js = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
const module = { exports: {} };
new Function("module", "exports", js)(module, module.exports);
const { splitGroups, shownDay, shownPrice, sortContracts } = module.exports;

test("only what is due now is open", () => {
  const groups = ["overdue", "this_week", "this_month", "later", "undated", "info"].map((key) => ({ key }));
  const { now, later } = splitGroups(groups);
  assert.deepEqual(now.map(({ key }) => key), ["overdue", "this_week"]);
  assert.equal(later.length, 4);
});

test("a day is the same day in every time zone", () => {
  assert.equal(shownDay("2027-03-01", "de"), "1. März 2027");
  assert.equal(shownDay(null, "de"), "");
  assert.equal(shownDay("soon", "de"), "");
});

test("prices keep their currency", () => {
  assert.match(shownPrice(4500, null, "de"), /^45,00\s€$/);
  assert.match(shownPrice(4500, "USD", "en"), /^\$45\.00$/);
  assert.equal(shownPrice(4500, "??", "en"), "45.00 ??");
});

test("the next contract to cancel comes first, a passed day counts as none", () => {
  const rows = [
    { provider: "B", cancel_by: null },
    { provider: "C", cancel_by: "2027-05-01" },
    { provider: "A", cancel_by: "2026-01-01" },
    { provider: "D", cancel_by: "2027-02-01" },
  ];
  assert.deepEqual(sortContracts(rows, "2027-01-01").map(({ provider }) => provider), ["D", "C", "A", "B"]);
});
