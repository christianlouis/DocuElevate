/**
 * Pure helpers for the conversation in the "Needs you" tab: open questions,
 * what a push opens and which answers a notification offers (#1588).
 *
 * No UI imports, so plain Node tests can load this module
 * (see scripts/conversation.test.mjs).
 */

/** One fixed answer to a question; the label comes translated from the server. */
export interface Answer {
  key: string;
  label: string;
  /** One sentence about what the answer does; missing on older servers. */
  consequence?: string;
  /** A way out of a failed delivery: the request that takes it, instead of an answer to the question. */
  send?: { path: string; body: Record<string, unknown> };
  /** A way out that is a page of the server, such as the connections. */
  href?: string;
}

/** One of two documents with the same content. */
export interface Version {
  key: "new" | "old";
  fileId: number;
  title: string;
  /** When it was added, as the server writes it; empty when unknown. */
  arrived: string;
  /** Quality, 0 to 100; null when it was not measured. */
  score: number | null;
  /** What the quality is made of, such as the resolution. */
  about: string;
  better: boolean;
  /** Number of pages; null when unknown. */
  pages: number | null;
}

/** One open question of GET /api/attention/items. */
export interface Question {
  id: number;
  kind: string;
  fileId: number | null;
  text: string;
  answers: Answer[];
  /** What is known, on one line, such as sender and date; empty on older servers. */
  background: string;
  /** Key of the recommended answer, only together with a reason. */
  recommended: string | null;
  /** Why an answer is recommended, or what is wrong when none is. */
  reason: string;
  /** More facts for the decision, one per line, such as the letters of a stack. */
  lines: string[];
  /** The new document and the one in the archive, when the question is whether they are the same. */
  versions: [Version, Version] | null;
  /** "Remind me later": these answers hide the question for a while. */
  later: Answer[];
  /** Page on the server where the matter can be fixed. */
  url: string;
  /** False for private and sensitive documents: the server decides. */
  thumbnail: boolean;
  /** Decisions about a tax entry are made on the web page, which shows what they do. */
  webOnly: boolean;
  agentName: string | null;
  /** Set once an unanswered question came back. */
  stillOpenSince: string | null;
}

export interface QuestionList {
  total: number;
  questions: Question[];
}

/** The answer that opens the document instead of changing anything. */
export const OPEN_WEB = "open_web";
/** Answers that questions of an assistant take besides their own. */
export const OWN_WORDS = "own_words";
export const DISMISS = "dismiss";
/** The server replaces these older answers by the `later` list. */
const REPLACED_BY_LATER = new Set(["later", "remind_3d"]);

function mapAnswers(raw: unknown): Answer[] {
  if (!Array.isArray(raw)) return [];
  const answers: Answer[] = [];
  for (const entry of raw as { key?: unknown; label?: unknown; consequence?: unknown }[]) {
    if (typeof entry?.key !== "string" || !entry.key) continue;
    const consequence = textOrNull(entry.consequence);
    answers.push({ key: entry.key, label: textOrNull(entry.label) ?? entry.key, ...(consequence && { consequence }) });
  }
  return answers;
}

/** The only requests a way out may lead to; everything else the server names is ignored. */
const WAY_PATH = /^\/api\/files\/(\d+\/redeliver|skip-delivery)$/;

/** The ways out of a failed delivery with the buttons of the web card, or null when there are none to offer. */
function mapWays(raw: unknown): { text: string | null; answers: Answer[]; recommended: unknown; tried: string } | null {
  const ways = raw as { question?: unknown; options?: unknown; recommended?: unknown; tried?: unknown } | null | undefined;
  if (!Array.isArray(ways?.options)) return null;
  const answers: Answer[] = [];
  for (const option of ways.options as Record<string, unknown>[]) {
    const [answer] = mapAnswers([option]);
    if (!answer) continue;
    const send = option.send as { path?: unknown; body?: unknown } | undefined;
    const href = textOrNull(option.href);
    if (send) {
      if (typeof send.path !== "string" || !WAY_PATH.test(send.path) || !send.body || typeof send.body !== "object") continue;
      answer.send = { path: send.path, body: send.body as Record<string, unknown> };
    } else if (href) {
      answer.href = href;
    }
    answers.push(answer);
  }
  return answers.length
    ? { text: textOrNull(ways.question), answers, recommended: ways.recommended, tried: textOrNull(ways.tried) ?? "" }
    : null;
}

function positiveId(value: unknown): number | null {
  const id = typeof value === "string" && value.trim() ? Number(value) : value;
  return typeof id === "number" && Number.isInteger(id) && id > 0 ? id : null;
}

function textOrNull(value: unknown): string | null {
  return typeof value === "string" && value ? value : null;
}

function mapVersions(raw: unknown): [Version, Version] | null {
  const sides = (raw as { sides?: unknown } | null | undefined)?.sides;
  if (!Array.isArray(sides)) return null;
  const found = (["new", "old"] as const).map((key) => {
    const side = (sides as Record<string, unknown>[]).find((one) => one?.key === key);
    const fileId = positiveId(side?.id);
    if (!side || fileId === null) return null;
    const marks = (side.marks ?? {}) as Record<string, unknown>;
    return {
      key,
      fileId,
      title: textOrNull(side.title) ?? "",
      arrived: textOrNull(side.arrived) ?? "",
      score: typeof marks.score === "number" ? marks.score : null,
      about: textOrNull(marks.text) ?? "",
      better: marks.better === true,
      pages: positiveId(marks.pages),
    };
  });
  return found[0] && found[1] ? [found[0], found[1]] : null;
}

/** The last page that one of both has; a page that the other lacks is part of the comparison. */
export function lastPage(versions: [Version, Version]): number {
  return Math.max(...versions.map((version) => version.pages ?? 1));
}

/** Map the server's list; entries without an id or a question are left out. */
export function mapQuestions(raw: { total?: unknown; items?: unknown } | null | undefined): QuestionList {
  const questions: Question[] = [];
  for (const item of Array.isArray(raw?.items) ? (raw.items as Record<string, unknown>[]) : []) {
    const id = positiveId(item?.id);
    const text = textOrNull(item?.question);
    if (id === null || text === null) continue;
    const ways = mapWays(item.ways);
    const answers = ways?.answers ?? mapAnswers(item.options).filter((answer) => !REPLACED_BY_LATER.has(answer.key));
    const reason = [textOrNull(item.reason), ways?.tried].filter(Boolean).join(" ");
    const best = ways ? ways.recommended : item.recommended;
    const recommended = reason && answers.some((answer) => answer.key === best) ? best : null;
    questions.push({
      id,
      kind: textOrNull(item.kind) ?? "",
      fileId: positiveId(item.file_id),
      text: ways?.text ?? text,
      answers,
      // The question about one storage names it already.
      background: ways ? "" : textOrNull(item.background) ?? "",
      recommended: recommended as string | null,
      reason,
      lines: Array.isArray(item.lines) ? item.lines.filter((line): line is string => typeof line === "string" && !!line) : [],
      versions: mapVersions(item.versions),
      later: mapAnswers(item.later),
      url: textOrNull(item.url) ?? "/",
      thumbnail: item.thumbnail === true,
      webOnly: item.web_only === true,
      agentName: textOrNull(item.agent_name),
      stillOpenSince: textOrNull(item.still_open_since),
    });
  }
  const total = typeof raw?.total === "number" && raw.total >= questions.length ? Math.floor(raw.total) : questions.length;
  return { total, questions };
}

/** Where "fix it" leads: a screen of the app where there is one, else the web page. */
export function openTarget(
  question: Question
): { screen: "edit" | "file"; fileId: number } | { screen: "delivery" } | { url: string } {
  if (question.fileId !== null && question.kind === "review") return { screen: "edit", fileId: question.fileId };
  // The list has buttons for every storage; the document itself has none.
  if (question.kind === "delivery") return { screen: "delivery" };
  if (question.fileId !== null && question.kind === "fact_due") {
    return { screen: "file", fileId: question.fileId };
  }
  return { url: question.url };
}

// ---------------------------------------------------------------------------
// Notifications
// ---------------------------------------------------------------------------

export type NotificationTarget =
  | { screen: "attention"; item?: number; list?: "failed" | "delivery" | "review" }
  | { screen: "file"; id: number };

/** What a tapped notification opens: its question, else a list of "Needs you", else the document. */
export function notificationTarget(data: unknown): NotificationTarget | null {
  if (!data || typeof data !== "object") return null;
  const raw = data as Record<string, unknown>;
  const item = positiveId(raw.item_id);
  if (item !== null) return { screen: "attention", item };
  const list = raw.list;
  if (list === "failed" || list === "delivery" || list === "review") return { screen: "attention", list };
  if (raw.event_type === "attention.open" || raw.event_type === "fact.due") return { screen: "attention" };
  const id = positiveId(raw.file_id);
  return id === null ? null : { screen: "file", id };
}

/**
 * Buttons per kind of question.  The names match `push_category` in
 * app/utils/attention_feed.py, the keys the answers of the question.
 */
export const NOTIFICATION_CATEGORIES: { id: string; answers: string[] }[] = [
  { id: "attention_review", answers: ["ok", "later_1d"] },
  { id: "attention_split", answers: ["correct", "wrong"] },
  { id: "attention_delivery", answers: ["retry", "later_1d"] },
  { id: "attention_fact_due", answers: ["done", "later_3d"] },
];

const NOTIFICATION_ANSWERS = new Set(NOTIFICATION_CATEGORIES.flatMap((category) => category.answers));

/** The answer given on the notification itself, or null for a plain tap. */
export function notificationAnswer(actionIdentifier: unknown, data: unknown): { item: number; answer: string } | null {
  if (typeof actionIdentifier !== "string" || !NOTIFICATION_ANSWERS.has(actionIdentifier)) return null;
  const target = notificationTarget(data);
  if (target?.screen !== "attention" || target.item === undefined) return null;
  return { item: target.item, answer: actionIdentifier };
}
