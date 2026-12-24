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
  reason: string;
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

function positiveId(value: unknown): number | null {
  const id = typeof value === "string" && value.trim() ? Number(value) : value;
  return typeof id === "number" && Number.isInteger(id) && id > 0 ? id : null;
}

function textOrNull(value: unknown): string | null {
  return typeof value === "string" && value ? value : null;
}

/** Map the server's list; entries without an id or a question are left out. */
export function mapQuestions(raw: { total?: unknown; items?: unknown } | null | undefined): QuestionList {
  const questions: Question[] = [];
  for (const item of Array.isArray(raw?.items) ? (raw.items as Record<string, unknown>[]) : []) {
    const id = positiveId(item?.id);
    const text = textOrNull(item?.question);
    if (id === null || text === null) continue;
    const answers = mapAnswers(item.options).filter((answer) => !REPLACED_BY_LATER.has(answer.key));
    const reason = textOrNull(item.reason) ?? "";
    const recommended = reason && answers.some((answer) => answer.key === item.recommended) ? item.recommended : null;
    questions.push({
      id,
      kind: textOrNull(item.kind) ?? "",
      fileId: positiveId(item.file_id),
      text,
      answers,
      background: textOrNull(item.background) ?? "",
      recommended: recommended as string | null,
      reason: recommended ? reason : "",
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
export function openTarget(question: Question): { screen: "edit" | "file"; fileId: number } | { url: string } {
  if (question.fileId !== null && question.kind === "review") return { screen: "edit", fileId: question.fileId };
  if (question.fileId !== null && (question.kind === "delivery" || question.kind === "fact_due")) {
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
