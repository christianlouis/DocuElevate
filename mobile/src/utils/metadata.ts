/**
 * Pure helpers for editing a document's metadata (title, sender, date, type, tags).
 *
 * No UI imports, so plain Node tests can load this module
 * (see scripts/metadata.test.mjs).
 */

/** The fields the form edits.  Everything is text so the inputs stay simple. */
export interface MetadataFields {
  title: string;
  sender: string;
  date: string;
  documentType: string;
  /** Comma separated. */
  tags: string;
}

/** Body of PATCH /api/files/{id}/metadata and of the review resolve call. */
export interface MetadataPatch {
  title?: string;
  absender?: string;
  date?: string;
  document_type?: string;
  tags?: string[];
}

/** Values the AI writes when it found nothing; shown as an empty field. */
export function cleanValue(value: unknown): string {
  if (typeof value !== "string") return "";
  const text = value.trim();
  return /^(unknown|unbekannt|n\/a|null|none)$/i.test(text) ? "" : text;
}

/** Split "a, b ,,c" into clean, unique tags. */
export function parseTags(text: string): string[] {
  const seen = new Set<string>();
  for (const part of text.split(",")) {
    const tag = part.trim();
    if (tag && !seen.has(tag)) seen.add(tag);
  }
  return [...seen];
}

/** True for a real calendar date written as YYYY-MM-DD. */
export function isIsoDate(text: string): boolean {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(text);
  if (!match) return false;
  const [year, month, day] = [Number(match[1]), Number(match[2]), Number(match[3])];
  const date = new Date(Date.UTC(year, month - 1, day));
  return date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 && date.getUTCDate() === day;
}

/** Format a local date as YYYY-MM-DD without a time zone shift. */
export function toIsoDate(date: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

interface RawDocument {
  title?: unknown;
  sender?: unknown;
  date?: unknown;
  document_type?: unknown;
  tags?: unknown;
}

/** Start values of the form from the document summary of GET /api/files/{id}. */
export function fieldsFromDocument(doc: RawDocument | null | undefined): MetadataFields {
  const tags = Array.isArray(doc?.tags) ? doc.tags.filter((tag): tag is string => typeof tag === "string") : [];
  return {
    title: cleanValue(doc?.title),
    sender: cleanValue(doc?.sender),
    date: cleanValue(doc?.date),
    documentType: cleanValue(doc?.document_type),
    tags: tags.map(cleanValue).filter(Boolean).join(", "),
  };
}

/** True when the user emptied a field that had a value; the server cannot store that. */
export function hasClearedField(initial: MetadataFields, edited: MetadataFields): boolean {
  return (Object.keys(initial) as (keyof MetadataFields)[]).some((key) =>
    key === "tags"
      ? parseTags(initial.tags).length > 0 && parseTags(edited.tags).length === 0
      : initial[key].trim() !== "" && edited[key].trim() === ""
  );
}

/**
 * Build the request body from what the user changed.
 *
 * The server rejects null and empty values and keeps fields that are left out,
 * so only changed, non-empty fields are sent.  Returns null when nothing changed.
 */
export function buildPatch(initial: MetadataFields, edited: MetadataFields): MetadataPatch | null {
  const patch: MetadataPatch = {};
  const changed = (a: string, b: string) => a.trim() !== b.trim();
  if (changed(initial.title, edited.title) && edited.title.trim()) patch.title = edited.title.trim();
  if (changed(initial.sender, edited.sender) && edited.sender.trim()) patch.absender = edited.sender.trim();
  if (changed(initial.date, edited.date) && edited.date.trim()) patch.date = edited.date.trim();
  if (changed(initial.documentType, edited.documentType) && edited.documentType.trim()) {
    patch.document_type = edited.documentType.trim();
  }
  const before = parseTags(initial.tags).join("\n");
  const after = parseTags(edited.tags);
  if (before !== after.join("\n") && after.length > 0) patch.tags = after;
  return Object.keys(patch).length > 0 ? patch : null;
}
