/** The Tribes an account can work in, as GET and PUT /api/tribes/active answer them. */

export interface WorkingTribe {
  id: string;
  name: string;
  /** The own space that nobody else sees. */
  personal: boolean;
}

export interface TribeChoice {
  /** Empty for somebody who has nothing to choose; then the app shows nothing about Tribes. */
  tribes: WorkingTribe[];
  /** The chosen one, or null for "All Tribes". */
  chosen: WorkingTribe | null;
}

export const NO_CHOICE: TribeChoice = { tribes: [], chosen: null };

export function mapTribeChoice(data: unknown): TribeChoice {
  const rows = (data as { tribes?: unknown } | null)?.tribes;
  if (!Array.isArray(rows)) return NO_CHOICE;
  const known = rows.filter((row) => typeof row?.tribe_id === "string" && typeof row?.name === "string");
  const tribes = known.map((row) => ({ id: row.tribe_id, name: row.name, personal: row.personal === true }));
  const active = known.findIndex((row) => row.active === true);
  return { tribes, chosen: active < 0 ? null : tribes[active] };
}
