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

const attention = await loadTs("../src/utils/attention.ts");

test("summary clamps bad values to non-negative integers", () => {
  assert.deepEqual(attention.mapSummary({ failed: 3, delivery: -1, review: "x" }), {
    failed: 3,
    delivery: 0,
    review: 0,
  });
  assert.deepEqual(attention.mapSummary(null), { failed: 0, delivery: 0, review: 0 });
});

test("badge is the sum of the three counts and 0 without a summary", () => {
  assert.equal(attention.badgeTotal({ failed: 1, delivery: 2, review: 4 }), 7);
  assert.equal(attention.badgeTotal(null), 0);
});

test("failed groups keep title, hint and files", () => {
  const groups = attention.mapGroups({
    groups: [
      {
        cause: "password",
        title: "Password-protected PDFs",
        hint: "Enter the password.",
        files: [{ id: 5, filename: "a.pdf", created_at: "2026-12-01T10:00:00Z" }, { id: "bad" }],
      },
      { cause: "other", title: "Other", files: [] },
    ],
  });
  assert.equal(groups.length, 1);
  assert.equal(groups[0].title, "Password-protected PDFs");
  assert.deepEqual(groups[0].files, [{ id: 5, filename: "a.pdf", created_at: "2026-12-01T10:00:00Z" }]);
});

test("delivery groups carry the destination name and stay separate per destination", () => {
  const groups = attention.mapGroups({
    groups: [
      { cause: "sign_in", title: "t", destination: { id: 1, name: "Dropbox" }, files: [{ id: 1, filename: "x" }] },
      { cause: "sign_in", title: "t", destination: { id: 2, name: "Mail" }, files: [{ id: 2, filename: "y" }] },
    ],
  });
  assert.deepEqual(groups.map((g) => g.destination), ["Dropbox", "Mail"]);
  assert.notEqual(groups[0].key, groups[1].key);
});

test("review items become one group named by the caller", () => {
  const groups = attention.mapReviewGroups(
    { items: [{ file_id: 9, file: { document_title: "", original_filename: "scan.pdf" } }] },
    "Check",
    "Hint"
  );
  assert.equal(groups[0].title, "Check");
  assert.equal(groups[0].files[0].filename, "scan.pdf");
  assert.deepEqual(attention.mapReviewGroups({ items: [] }, "a", "b"), []);
});
