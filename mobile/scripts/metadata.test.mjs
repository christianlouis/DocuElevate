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

const m = await loadTs("../src/utils/metadata.ts");

test("Unknown values from the AI become empty fields", () => {
  const fields = m.fieldsFromDocument({
    title: "Rechnung",
    sender: "Unknown",
    date: "unbekannt",
    document_type: "Invoice",
    tags: ["a", "Unknown", " b "],
  });
  assert.deepEqual(fields, { title: "Rechnung", sender: "", date: "", documentType: "Invoice", tags: "a, b" });
  assert.equal(m.fieldsFromDocument(null).title, "");
});

test("the patch has only changed, non-empty fields", () => {
  const initial = m.fieldsFromDocument({ title: "A", sender: "Unknown", date: "2026-01-02", tags: ["x"] });
  assert.equal(m.buildPatch(initial, initial), null);
  const edited = { ...initial, sender: " Stadtwerke ", date: "2026-02-03", tags: "x, y" };
  assert.deepEqual(m.buildPatch(initial, edited), { absender: "Stadtwerke", date: "2026-02-03", tags: ["x", "y"] });
});

test("an emptied field is left out instead of sent as null or Unknown", () => {
  const initial = m.fieldsFromDocument({ title: "A", sender: "Bank" });
  const patch = m.buildPatch(initial, { ...initial, sender: "", title: "B" });
  assert.deepEqual(patch, { title: "B" });
  assert.equal(Object.values(patch).includes(null), false);
});

test("tags are split, trimmed and de-duplicated", () => {
  assert.deepEqual(m.parseTags("a, b ,,a,  c"), ["a", "b", "c"]);
  assert.deepEqual(m.parseTags(""), []);
});

test("dates must be real calendar days", () => {
  assert.equal(m.isIsoDate("2026-02-28"), true);
  assert.equal(m.isIsoDate("2026-02-30"), false);
  assert.equal(m.isIsoDate("28.02.2026"), false);
  assert.equal(m.toIsoDate(new Date(2026, 0, 5)), "2026-01-05");
});

test("an emptied field is noticed, because the server cannot store it", () => {
  const start = m.fieldsFromDocument({ title: "Bill", sender: "ACME", tags: ["a"] });
  assert.equal(m.hasClearedField(start, start), false);
  assert.equal(m.hasClearedField(start, { ...start, sender: " " }), true);
  assert.equal(m.hasClearedField(start, { ...start, tags: "," }), true);
  assert.equal(m.hasClearedField(start, { ...start, date: "" }), false);
});
