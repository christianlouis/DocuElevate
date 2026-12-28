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
  assert.deepEqual(attention.mapSummary({ failed: 3, failed_new: 2, delivery: -1, review: "x", questions: 2, other: 5, mails: 1 }), {
    failed: 3,
    failedNew: 2,
    delivery: 0,
    review: 0,
    questions: 2,
    other: 5,
    mails: 1,
  });
  assert.deepEqual(attention.mapSummary(null), { failed: 0, failedNew: 0, delivery: 0, review: 0, questions: 0, other: 0, mails: 0 });
});

test("older servers do not tell what failed lately", () => {
  assert.equal(attention.mapSummary({ failed: 3 }).failedNew, 3);
});

test("the badge counts what is asked now and what failed lately, not the backlog", () => {
  assert.equal(attention.badgeTotal({ failed: 900, failedNew: 1, delivery: 2, review: 4, questions: 8, other: 16, mails: 32 }), 63);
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

test("a delivery group knows all its documents and offers buttons for all of them", () => {
  const raw = (extra) => ({
    groups: [
      {
        cause: "other",
        title: "t",
        actions: ["resend", "skip"],
        destination: { name: "Paperless", type: "user_integration_3" },
        files: [{ id: 1, filename: "a", error: "HTTP 500" }, { id: 2, filename: "b", error: "" }],
        ...extra,
      },
    ],
  });
  const [group] = attention.mapGroups(raw({ file_ids: [1, 2, 3] }));
  assert.deepEqual(group.fileIds, [1, 2, 3]);
  assert.deepEqual(group.files.map((file) => file.error), ["HTTP 500", undefined]);
  assert.deepEqual(attention.groupActions(group), ["resend", "skip"]);
  assert.deepEqual(attention.removeFile([group], 1, group.key)[0].fileIds, [2, 3]);
  // An older server names no ids: then the button covers the documents on screen.
  assert.deepEqual(attention.mapGroups(raw({}))[0].fileIds, [1, 2]);
  const [gone] = attention.mapGroups(raw({ cause: "gone", actions: ["skip"], file_ids: [1, 2, 3] }));
  assert.deepEqual(attention.groupActions(gone), ["skip"]);
  const [single] = attention.mapGroups(raw({ files: [{ id: 1 }] }));
  assert.deepEqual(attention.groupActions(single), []);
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

test("the list of this round names the question and what is doubtful", () => {
  const items = [{ question_id: 4, file_id: 9, filename: "Letter", created_at: "2026-12-01", why: "No date." }];
  const [{ files }] = attention.mapReviewGroups({ items }, "Check", "Hint");
  assert.deepEqual(files, [{ id: 9, filename: "Letter", created_at: "2026-12-01", error: "No date.", questionId: 4 }]);
});

test("action keys map to app buttons, retry and reprocess collapse, unknown keys are ignored", () => {
  assert.deepEqual(attention.mapActions(["retry", "reprocess"]), ["retry"]);
  assert.deepEqual(attention.mapActions(["unlock"]), ["unlock"]);
  assert.deepEqual(attention.mapActions(["resend", "skip", "bulk_magic"]), ["resend", "skip"]);
  assert.deepEqual(attention.mapActions(undefined), []);
});

test("delivery buttons need a destination, failed groups carry theirs through", () => {
  const groups = attention.mapGroups({
    groups: [
      {
        cause: "sign_in",
        title: "t",
        actions: ["resend", "skip"],
        destination: { name: "Dropbox", type: "dropbox" },
        files: [{ id: 1, filename: "a" }],
      },
      { cause: "sign_in", title: "t", actions: ["resend", "skip"], destination: null, files: [{ id: 2, filename: "b" }] },
      { cause: "password", title: "p", actions: ["unlock"], files: [{ id: 3, filename: "c" }] },
    ],
  });
  assert.equal(groups[0].destinationStep, "upload_to_dropbox");
  assert.deepEqual(groups[0].actions, ["resend", "skip"]);
  assert.deepEqual(groups[1].actions, []);
  assert.deepEqual(groups[2].actions, ["unlock"]);
});

test("a finished document leaves its group and empty groups disappear", () => {
  const groups = attention.mapGroups({
    groups: [
      { cause: "a", title: "a", files: [{ id: 1, filename: "x" }, { id: 2, filename: "y" }] },
      { cause: "b", title: "b", files: [{ id: 1, filename: "x" }] },
    ],
  });
  const next = attention.removeFile(groups, 1, groups[1].key);
  assert.equal(next.length, 1);
  assert.equal(next[0].files.length, 2);
  assert.equal(attention.removeFile(next, 1, next[0].key)[0].files.length, 1);
});

test("review items keep the queue item id next to the document id", () => {
  const groups = attention.mapReviewGroups(
    { items: [{ id: 9, file_id: 4, file: { document_title: "Brief" } }] },
    "t",
    "h"
  );
  assert.equal(groups[0].files[0].id, 4);
  assert.equal(groups[0].files[0].itemId, 9);
});

test("a push names the list to open; anything else keeps the old behaviour", () => {
  assert.equal(attention.listFromNotificationData({ list: "review", file_id: 3 }), "review");
  assert.equal(attention.listFromNotificationData({ list: "delivery" }), "delivery");
  assert.equal(attention.listFromNotificationData({ list: "failed" }), "failed");
  assert.equal(attention.listFromNotificationData({ list: "other", file_id: 3 }), null);
  assert.equal(attention.listFromNotificationData({ file_id: 3 }), null);
  assert.equal(attention.listFromNotificationData(null), null);
});
