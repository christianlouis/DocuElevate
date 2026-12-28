/**
 * Pure helpers for the "Needs you" tab: response types and mapping.
 *
 * No UI imports, so plain Node tests can load this module
 * (see scripts/attention.test.mjs).
 */

/** Counts returned by GET /api/attention/summary. */
export interface AttentionSummary {
  failed: number;
  /** Failed documents that arrived lately; the same as `failed` on older servers. */
  failedNew: number;
  delivery: number;
  review: number;
  /** Questions of AI assistants, answered on the web page (#1563). */
  questions: number;
  /** Other questions of the conversation: splits, people, due dates (#1588). */
  other: number;
  /** Mail from unknown senders that waits for a decision (#1557). */
  mails: number;
}

export type AttentionKind = "failed" | "delivery" | "review";

export interface AttentionFile {
  id: number;
  filename: string;
  created_at: string | null;
  /** Review queue item, set only for documents of the review list. */
  itemId?: number;
  /** The open question about a document of the review list, on servers that name it. */
  questionId?: number;
  /** What the destination answered, or what is doubtful about a document to check. */
  error?: string;
}

/** Buttons the app can show for a document in a work list. */
export type AttentionAction = "retry" | "unlock" | "resend" | "skip";

/** One group of documents with a common cause, ready to render. */
export interface AttentionGroup {
  key: string;
  title: string;
  hint: string;
  destination: string | null;
  /** Upload step name such as "upload_to_dropbox", needed to resend or skip. */
  destinationStep: string | null;
  /** Buttons for each document of the group, in display order. */
  actions: AttentionAction[];
  /** Every document of the group, also those the server did not send with this page. */
  fileIds: number[];
  files: AttentionFile[];
}

interface RawFile {
  id?: unknown;
  filename?: unknown;
  created_at?: unknown;
  error?: unknown;
}

interface RawGroup {
  cause?: unknown;
  title?: unknown;
  hint?: unknown;
  actions?: unknown;
  destination?: { name?: unknown; type?: unknown } | null;
  file_ids?: unknown;
  files?: RawFile[];
}

/**
 * Map the server's action keys to app buttons.  `retry` and `reprocess` both
 * mean "try again"; keys this app does not know are ignored.
 */
export function mapActions(raw: unknown): AttentionAction[] {
  if (!Array.isArray(raw)) return [];
  const result: AttentionAction[] = [];
  const add = (action: AttentionAction) => {
    if (!result.includes(action)) result.push(action);
  };
  for (const key of raw) {
    if (key === "retry" || key === "reprocess") add("retry");
    else if (key === "unlock") add("unlock");
    else if (key === "resend") add("resend");
    else if (key === "skip") add("skip");
  }
  return result;
}

function toCount(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

type RawSummary = Partial<Record<Exclude<keyof AttentionSummary, "failedNew"> | "failed_new", unknown>>;

/** Clamp the server's counts to non-negative integers. */
export function mapSummary(raw: RawSummary | null | undefined): AttentionSummary {
  return {
    failed: toCount(raw?.failed),
    failedNew: toCount(raw?.failed_new ?? raw?.failed),
    delivery: toCount(raw?.delivery),
    review: toCount(raw?.review),
    questions: toCount(raw?.questions),
    other: toCount(raw?.other),
    mails: toCount(raw?.mails),
  };
}

/** Sum shown as the tab badge: the questions of this round and what failed lately, never the backlog. */
export function badgeTotal(summary: AttentionSummary | null): number {
  if (!summary) return 0;
  return summary.failedNew + summary.delivery + summary.review + summary.questions + summary.other + summary.mails;
}

function mapFile(raw: RawFile): AttentionFile | null {
  if (!Number.isInteger(raw.id)) return null;
  const id = raw.id as number;
  return {
    ...(typeof raw.error === "string" && raw.error ? { error: raw.error } : {}),
    id,
    filename: typeof raw.filename === "string" && raw.filename ? raw.filename : `#${id}`,
    created_at: typeof raw.created_at === "string" ? raw.created_at : null,
  };
}

/** Map the groups of /api/attention/failed or /api/attention/delivery. */
export function mapGroups(raw: { groups?: RawGroup[] } | null | undefined): AttentionGroup[] {
  const groups: AttentionGroup[] = [];
  for (const group of raw?.groups ?? []) {
    const files = (group.files ?? []).map(mapFile).filter((file): file is AttentionFile => file !== null);
    if (files.length === 0) continue;
    const destination = typeof group.destination?.name === "string" ? group.destination.name : null;
    const cause = typeof group.cause === "string" ? group.cause : "other";
    const type = group.destination?.type;
    const destinationStep = typeof type === "string" && /^[a-zA-Z0-9_]+$/.test(type) ? `upload_to_${type}` : null;
    // Resending and skipping need the destination; without it show no button.
    const actions = mapActions(group.actions).filter(
      (action) => destinationStep !== null || (action !== "resend" && action !== "skip")
    );
    const ids = Array.isArray(group.file_ids) ? group.file_ids.filter((id): id is number => Number.isInteger(id)) : [];
    groups.push({
      key: `${destination ?? ""}:${cause}`,
      title: typeof group.title === "string" ? group.title : cause,
      hint: typeof group.hint === "string" ? group.hint : "",
      destination,
      destinationStep,
      actions,
      fileIds: ids.length ? ids : files.map((file) => file.id),
      files,
    });
  }
  return groups;
}

interface RawReviewItem {
  id?: unknown;
  file_id?: unknown;
  created_at?: unknown;
  /** Only of /api/attention/review, which lists the current round with what is doubtful. */
  question_id?: unknown;
  filename?: unknown;
  why?: unknown;
  file?: { document_title?: unknown; original_filename?: unknown } | null;
}

/** One work list of the server; `more` says that others can wait. */
export interface AttentionList {
  groups: AttentionGroup[];
  more: boolean;
}

/** Map GET /api/attention/review, or /api/review-queue/ of older servers, into one group; the caller supplies the translated title and hint. */
export function mapReviewGroups(
  raw: { items?: RawReviewItem[] } | null | undefined,
  title: string,
  hint: string
): AttentionGroup[] {
  const files: AttentionFile[] = [];
  for (const item of raw?.items ?? []) {
    const name = item.filename || item.file?.document_title || item.file?.original_filename;
    const file = mapFile({ id: item.file_id, filename: name, created_at: item.created_at, error: item.why });
    if (file) {
      if (Number.isInteger(item.question_id)) file.questionId = item.question_id as number;
      if (Number.isInteger(item.id)) file.itemId = item.id as number;
      files.push(file);
    }
  }
  return files.length
    ? [{ key: "review", title, hint, destination: null, destinationStep: null, actions: [], fileIds: files.map((file) => file.id), files }]
    : [];
}

/** Buttons for the whole group: only for deliveries, and only when there is more than one document. */
export function groupActions(group: AttentionGroup): ("resend" | "skip")[] {
  if (group.fileIds.length < 2) return [];
  return group.actions.filter((action) => action === "resend" || action === "skip");
}

/** Remove one document from every group and drop groups that become empty. */
export function removeFile(groups: AttentionGroup[], fileId: number, key?: string): AttentionGroup[] {
  return groups
    .map((group) =>
      key === undefined || group.key === key
        ? {
            ...group,
            fileIds: group.fileIds.filter((id) => id !== fileId),
            files: group.files.filter((file) => file.id !== fileId),
          }
        : group
    )
    .filter((group) => group.files.length > 0);
}

/** The list a push notification asks to open ("failed", "delivery" or "review"), or null. */
export function listFromNotificationData(data: unknown): AttentionKind | null {
  if (!data || typeof data !== "object") return null;
  const raw = (data as Record<string, unknown>).list;
  return raw === "failed" || raw === "delivery" || raw === "review" ? raw : null;
}
