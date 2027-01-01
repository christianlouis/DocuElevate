import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

function compile(source) {
  return ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
  }).outputText;
}

async function loadTs(path, modules = {}) {
  const js = compile(await readFile(new URL(path, import.meta.url), "utf8"));
  const module = { exports: {} };
  const require = (name) => {
    if (!(name in modules)) throw new Error(`unexpected import ${name}`);
    return modules[name];
  };
  new Function("module", "exports", "require", js)(module, module.exports, require);
  return module.exports;
}

const conversation = await loadTs("../src/utils/conversation.ts");
const review = {
  id: 7,
  kind: "review",
  file_id: 3,
  question: "Stimmen die Angaben?",
  options: [{ key: "ok", label: "Passt" }, { key: "open_web", label: "Korrigieren" }],
  later: [{ key: "later_1d", label: "Morgen" }],
  url: "/files/3",
  thumbnail: true,
};

test("questions keep the server's order, texts and answers", () => {
  const list = conversation.mapQuestions({ total: 9, items: [review, { id: "x" }, { ...review, id: 8 }] });
  assert.equal(list.total, 9);
  assert.deepEqual(list.questions.map((q) => q.id), [7, 8]);
  assert.deepEqual(list.questions[0].answers.map((a) => a.label), ["Passt", "Korrigieren"]);
  assert.deepEqual(list.questions[0].later, [{ key: "later_1d", label: "Morgen" }]);
});

test("a picture appears only when the server allows it", () => {
  const thumbnail = (value) => conversation.mapQuestions({ items: [{ ...review, thumbnail: value }] }).questions[0].thumbnail;
  assert.equal(thumbnail(true), true);
  for (const value of [false, undefined, "yes", 1]) assert.equal(thumbnail(value), false);
});

test("'remind me later' replaces the older snooze answers", () => {
  const options = [{ key: "done", label: "Erledigt" }, { key: "remind_3d", label: "x" }, { key: "later", label: "y" }];
  const [question] = conversation.mapQuestions({ items: [{ ...review, options }] }).questions;
  assert.deepEqual(question.answers.map((a) => a.key), ["done"]);
});

test("a card says what an answer does and recommends one only with a reason", () => {
  const card = { options: [{ key: "ok", label: "Passt", consequence: "Gilt als geprüft." }], background: "Von A", recommended: "ok" };
  const map = (more) => conversation.mapQuestions({ items: [{ ...review, ...card, ...more }] }).questions[0];
  const question = map({ reason: "Darum" });
  assert.equal(question.answers[0].consequence, "Gilt als geprüft.");
  assert.deepEqual([question.background, question.recommended, question.reason], ["Von A", "ok", "Darum"]);
  assert.equal(map({}).recommended, null);
  const unsure = map({ recommended: "gone", reason: "Darum" });
  assert.deepEqual([unsure.recommended, unsure.reason], [null, "Darum"]); // what is wrong shows in any case
  const older = conversation.mapQuestions({ items: [review] }).questions[0];
  assert.deepEqual([older.background, older.recommended, older.reason], ["", null, ""]);
});

test("broken lists are empty lists", () => {
  for (const raw of [null, undefined, {}, { items: "x" }, { items: [null] }]) {
    assert.deepEqual(conversation.mapQuestions(raw), { total: 0, questions: [] });
  }
});

test("fixing something opens the app where it has a screen, else the web page", () => {
  const target = (patch) => conversation.openTarget(conversation.mapQuestions({ items: [{ ...review, ...patch }] }).questions[0]);
  assert.deepEqual(target({}), { screen: "edit", fileId: 3 });
  assert.deepEqual(target({ kind: "delivery" }), { screen: "delivery" });
  assert.deepEqual(target({ kind: "assign_person", url: "/tribe/a/inbox" }), { url: "/tribe/a/inbox" });
  assert.deepEqual(target({ kind: "review", file_id: null, url: "/" }), { url: "/" });
});

test("a failed delivery offers the ways out that can help, and only known requests", () => {
  const send = { path: "/api/files/3/redeliver", body: { destination: "upload_to_notion", mode: "split" } };
  const ways = {
    question: "Nicht bei Notion",
    options: [
      { key: "split", label: "Aufteilen", consequence: "Kommt in Teilen an.", send },
      { key: "connect", label: "Neu anmelden", href: "/integrations" },
      { key: "evil", label: "x", send: { path: "/api/files/3", body: {} } },
      { key: "retry", label: "Nochmal versuchen" },
    ],
    recommended: "split",
    tried: "Verkleinern hat nicht gereicht.",
  };
  const map = (more) =>
    conversation.mapQuestions({ items: [{ ...review, kind: "delivery", reason: "Zu groß.", background: "Notion", ...more }] }).questions[0];
  const question = map({ ways });
  assert.deepEqual(question.answers.map((a) => a.key), ["split", "connect", "retry"]);
  assert.deepEqual(question.answers[0].send, send);
  assert.equal(question.answers[1].href, "/integrations");
  assert.deepEqual(
    [question.text, question.background, question.recommended, question.reason],
    ["Nicht bei Notion", "", "split", "Zu groß. Verkleinern hat nicht gereicht."]
  );
  assert.deepEqual(map({ ways: null }).answers.map((a) => a.key), ["ok", "open_web"]);
});

test("more facts are lines of text", () => {
  const lines = (value) => conversation.mapQuestions({ items: [{ ...review, lines: value }] }).questions[0].lines;
  assert.deepEqual(lines(["Brief 1", 3, ""]), ["Brief 1"]);
  assert.deepEqual(lines(undefined), []);
});

test("a push opens its question, then its list, then its document", () => {
  const target = conversation.notificationTarget;
  assert.deepEqual(target({ item_id: 7, list: "review", file_id: 3 }), { screen: "attention", item: 7 });
  assert.deepEqual(target({ list: "delivery", file_id: 3 }), { screen: "attention", list: "delivery" });
  assert.deepEqual(target({ event_type: "attention.open" }), { screen: "attention" });
  assert.deepEqual(target({ event_type: "document.processed", file_id: "3" }), { screen: "file", id: 3 });
  for (const data of [null, "x", {}, { file_id: 0 }, { item_id: -1 }]) assert.equal(target(data), null);
});

test("only known answer buttons on a push about a question answer it", () => {
  const given = conversation.notificationAnswer;
  assert.deepEqual(given("ok", { item_id: 7 }), { item: 7, answer: "ok" });
  assert.equal(given("expo.modules.notifications.actions.DEFAULT", { item_id: 7 }), null);
  assert.equal(given("delete_everything", { item_id: 7 }), null);
  assert.equal(given("ok", { file_id: 3 }), null);
});

test("every notification button has a label in every language", async () => {
  for (const lang of ["en", "de", "es", "fr", "it"]) {
    const texts = JSON.parse(await readFile(new URL(`../src/i18n/${lang}.json`, import.meta.url), "utf8")).attention;
    for (const { answers } of conversation.NOTIFICATION_CATEGORIES) {
      for (const answer of answers) assert.ok(texts[`push_${answer}`], `${lang}: push_${answer}`);
    }
  }
});

test("notification buttons match the server's categories", async () => {
  const server = await readFile(new URL("../../app/utils/attention_feed.py", import.meta.url), "utf8");
  const kinds = server.match(/CATEGORY_KINDS = frozenset\(\{([^}]*)\}\)/)[1].match(/KIND_\w+/g);
  const expected = kinds.map((kind) => `attention_${kind.replace("KIND_", "").toLowerCase()}`).sort();
  assert.deepEqual(conversation.NOTIFICATION_CATEGORIES.map((c) => c.id).sort(), expected);
});

// ---------------------------------------------------------------------------
// Answering from the notification
// ---------------------------------------------------------------------------

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

/** Load notificationAnswers.ts with fakes and return what it did. */
async function answers({ last = null, fail = null, active = false, baseUrl = "" } = {}) {
  const log = { sent: [], opened: [], notified: [], cleared: 0, loaded: 0, categories: [] };
  let listener = null;
  const module = await loadTs("../src/services/notificationAnswers.ts", {
    "expo-notifications": {
      addNotificationResponseReceivedListener: (fn) => void (listener = fn),
      getLastNotificationResponse: () => last,
      clearLastNotificationResponse: () => void (log.cleared += 1),
      scheduleNotificationAsync: async (request) => void log.notified.push(request),
      setNotificationCategoryAsync: async (id, actions) => void log.categories.push({ id, actions }),
    },
    "expo-router": { router: { push: (to) => log.opened.push(to) } },
    "react-native": { AppState: { currentState: active ? "active" : "background" } },
    "../i18n": { t: (key) => key, getLanguage: () => "de" },
    "../utils/conversation": conversation,
    "./api": {
      __esModule: true,
      default: {
        getBaseUrl: () => baseUrl,
        loadFromStorage: async () => void (log.loaded += 1),
        answerQuestion: async (...args) => {
          log.sent.push(args);
          if (fail) throw fail;
          return "ok";
        },
      },
    },
    "./apiError": { ApiError },
    "./folderRuntime": { withShortBackgroundTime: (work) => work() },
  });
  return { log, module, respond: (response) => listener(response) };
}

const response = (actionIdentifier, data = { item_id: 7 }) => ({
  actionIdentifier,
  notification: { date: 1, request: { identifier: "n1", content: { data } } },
});
const settled = () => new Promise((resolve) => setTimeout(resolve, 5));

test("an answer button sends the answer once and opens nothing", async () => {
  const { log, respond } = await answers();
  respond(response("ok"));
  respond(response("ok"));
  await settled();
  assert.deepEqual(log.sent, [[7, "ok", "de"]]);
  assert.equal(log.loaded, 1);
  assert.deepEqual([log.opened, log.notified], [[], []]);
});

test("an answer that started the app is sent as well, and only once", async () => {
  const { log, respond } = await answers({ last: response("retry") });
  respond(response("retry"));
  await settled();
  assert.deepEqual(log.sent, [[7, "retry", "de"]]);
  assert.equal(log.cleared, 1);
});

test("a plain tap is left to the screen", async () => {
  const { log, respond } = await answers();
  respond(response("expo.modules.notifications.actions.DEFAULT"));
  await settled();
  assert.deepEqual([log.sent, log.cleared], [[], 0]);
});

test("when the answer fails, the question opens or a notification leads there", async () => {
  const open = await answers({ fail: new Error("offline"), active: true });
  open.respond(response("ok"));
  await settled();
  assert.equal(open.log.opened[0].params.item, "7");

  const closed = await answers({ fail: new ApiError("HTTP 500", 500) });
  closed.respond(response("ok"));
  await settled();
  assert.deepEqual(closed.log.opened, []);
  assert.deepEqual(closed.log.notified[0].content.data, { item_id: 7 });
});

test("a question that was answered elsewhere needs nothing more", async () => {
  const { log, respond } = await answers({ fail: new ApiError("answered", 409) });
  respond(response("ok"));
  await settled();
  assert.deepEqual([log.opened, log.notified], [[], []]);
});

test("answering needs an unlocked phone but not the open app", async () => {
  const { log, module } = await answers();
  await module.registerAnswerButtons();
  assert.equal(log.categories.length, 4);
  for (const { actions } of log.categories) {
    for (const { options } of actions) {
      assert.deepEqual(options, { opensAppToForeground: false, isAuthenticationRequired: true });
    }
  }
});

const block = await loadTs("../src/utils/block.ts");

test("a block of ten counts what is done and what is missing", () => {
  assert.deepEqual(block.blockState(7, 40), { done: 7, size: 10, left: 3, following: 10 });
  assert.deepEqual(block.blockState(10, 4), { done: 10, size: 10, left: 0, following: 4 });
  // Fewer questions than ten make a smaller block, and nothing at all makes none.
  assert.deepEqual(block.blockState(1, 2), { done: 1, size: 3, left: 2, following: 2 });
  assert.equal(block.blockState(0, 0).size, 0);
});

test("a block goes on after a pause, but not on another day and not once it is done", () => {
  const today = new Date(2026, 11, 30, 9);
  assert.equal(block.restoreBlock(block.storeBlock(7, today), new Date(2026, 11, 30, 22)), 7);
  assert.equal(block.restoreBlock(block.storeBlock(7, today), new Date(2026, 11, 31, 1)), 0);
  assert.equal(block.restoreBlock(block.storeBlock(10, today), today), 0);
  for (const broken of [null, "", "x", "null", '{"done":3}']) assert.equal(block.restoreBlock(broken, today), 0);
});

test("two versions of a document come with their quality, or not at all", () => {
  const side = (key, id, more) => ({ key, id, title: `Brief ${id}`, arrived: "1. Mai", marks: { score: 80, text: "300 dpi", better: false, pages: 2 }, ...more });
  const map = (sides) => conversation.mapQuestions({ items: [{ ...review, versions: sides && { sides } }] }).questions[0].versions;
  const best = { score: 90, text: "200 dpi", better: true, pages: 3 };
  const pair = map([side("old", 5, { marks: best }), side("new", 9, { marks: null })]);
  assert.deepEqual(pair.map((one) => [one.key, one.fileId, one.score, one.better, one.pages]), [["new", 9, null, false, null], ["old", 5, 90, true, 3]]);
  assert.equal(conversation.lastPage(pair), 3);
  for (const wrong of [undefined, null, "x", [], [side("new", 9)], [side("new", 9), side("old", "x")]]) assert.equal(map(wrong), null);
});
