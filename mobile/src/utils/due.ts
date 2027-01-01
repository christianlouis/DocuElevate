/**
 * The dates and prices of "What is coming up" and of the contracts (#2146).
 *
 * No UI imports, so plain Node tests can load this module (see scripts/due.test.mjs).
 */

/** Groups that need something done now; the later ones stay folded. */
const NOW = ["overdue", "this_week"];

export function splitGroups<Group extends { key: string }>(groups: Group[]): { now: Group[]; later: Group[] } {
  return {
    now: groups.filter(({ key }) => NOW.includes(key)),
    later: groups.filter(({ key }) => !NOW.includes(key)),
  };
}

/** A day without a time, such as "2027-03-01", as the same day everywhere. */
export function shownDay(day: string | null, lang: string): string {
  const [year, month, date] = (day ?? "").slice(0, 10).split("-").map(Number);
  if (!year || !month || !date) return "";
  return new Date(year, month - 1, date).toLocaleDateString(lang, { day: "numeric", month: "long", year: "numeric" });
}

export function shownPrice(cents: number, currency: string | null, lang: string): string {
  try {
    return new Intl.NumberFormat(lang, { style: "currency", currency: currency || "EUR" }).format(cents / 100);
  } catch {
    return `${(cents / 100).toFixed(2)} ${currency ?? ""}`.trim(); // a currency that does not exist
  }
}

/** The contracts to cancel next come first, then the others by name. Past days count as none. */
export function sortContracts<Row extends { provider: string; cancel_by: string | null }>(rows: Row[], today: string): Row[] {
  const day = ({ cancel_by: by }: Row) => (by && by >= today ? by : "9999");
  return [...rows].sort((a, b) => day(a).localeCompare(day(b)) || a.provider.localeCompare(b.provider));
}
