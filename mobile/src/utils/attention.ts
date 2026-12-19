/**
 * Pure helpers for the "Needs you" tab: response types and mapping.
 *
 * No UI imports, so plain Node tests can load this module
 * (see scripts/attention.test.mjs).
 */

/** Counts returned by GET /api/attention/summary. */
export interface AttentionSummary {
  failed: number;
  delivery: number;
  review: number;
}

export type AttentionKind = "failed" | "delivery" | "review";

export interface AttentionFile {
  id: number;
  filename: string;
  created_at: string | null;
}

/** One group of documents with a common cause, ready to render. */
export interface AttentionGroup {
  key: string;
  title: string;
  hint: string;
  destination: string | null;
  files: AttentionFile[];
}

interface RawFile {
  id?: unknown;
  filename?: unknown;
  created_at?: unknown;
}

interface RawGroup {
  cause?: unknown;
  title?: unknown;
  hint?: unknown;
  destination?: { name?: unknown } | null;
  files?: RawFile[];
}

function toCount(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

/** Clamp the server's counts to non-negative integers. */
export function mapSummary(raw: Partial<Record<AttentionKind, unknown>> | null | undefined): AttentionSummary {
  return { failed: toCount(raw?.failed), delivery: toCount(raw?.delivery), review: toCount(raw?.review) };
}

/** Sum shown as the tab badge. */
export function badgeTotal(summary: AttentionSummary | null): number {
  return summary ? summary.failed + summary.delivery + summary.review : 0;
}

function mapFile(raw: RawFile): AttentionFile | null {
  if (!Number.isInteger(raw.id)) return null;
  const id = raw.id as number;
  return {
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
    groups.push({
      key: `${destination ?? ""}:${cause}`,
      title: typeof group.title === "string" ? group.title : cause,
      hint: typeof group.hint === "string" ? group.hint : "",
      destination,
      files,
    });
  }
  return groups;
}

interface RawReviewItem {
  file_id?: unknown;
  created_at?: unknown;
  file?: { document_title?: unknown; original_filename?: unknown } | null;
}

/** Map GET /api/review-queue/ into one group; the caller supplies the translated title and hint. */
export function mapReviewGroups(
  raw: { items?: RawReviewItem[] } | null | undefined,
  title: string,
  hint: string
): AttentionGroup[] {
  const files: AttentionFile[] = [];
  for (const item of raw?.items ?? []) {
    const name = item.file?.document_title || item.file?.original_filename;
    const file = mapFile({ id: item.file_id, filename: name, created_at: item.created_at });
    if (file) files.push(file);
  }
  return files.length ? [{ key: "review", title, hint, destination: null, files }] : [];
}
