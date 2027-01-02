/** Answers of the server for the new screens (app/api/mobile_next.py). */

export interface Person {
  id: string | null;
  name: string;
  color: string;
  is_self?: boolean;
}

export interface StartCard {
  key: string;
  path: string;
  file_id: number | null;
  title: string;
  more: number;
  count: number;
  /** What a tap does, in the language of the account. Older servers do not send it. */
  action?: string;
}

/** What to do first. `key` names the card it opens, or `questions` for all open questions. */
export interface StartLead {
  key: string;
  heading: string;
  action: string;
  path: string;
}

export interface StartData {
  greeting_name: string;
  letters: number;
  /** Letters dated this week. */
  new_letters: number;
  /** What else came in this week. Missing on older servers, also in a compartment. */
  added?: number;
  open_total: number;
  lead?: StartLead | null;
  compartments: {
    person: Person;
    new: number;
    added?: number;
    total: number;
    letters: { file_id: number; is_new: boolean }[];
  }[];
  cards: StartCard[];
  /** Whether the server has dates and contracts to show. Missing on older servers. */
  upcoming?: boolean;
}

/** A task of "What is coming up". `own` is the number of a date without a letter, `id` that of one from a letter. */
export interface Due {
  id: number | null;
  own: number | null;
  label: string;
  day: string | null;
  amount: string;
  payment: boolean;
  note: string;
  file_id: number | null;
  path: string | null;
}

export type DueGroup = "overdue" | "this_week" | "this_month" | "later" | "undated" | "info";

export interface UpcomingData {
  contracts: { count: number; monthly: string };
  /** Whether the web page has further tasks that are not in here. */
  more: boolean;
  groups: { key: DueGroup; items: Due[] }[];
}

/** One contract of GET /api/contracts, which the web page uses too; only what the app shows. */
export interface ContractRow {
  id: number;
  provider: string;
  name: string | null;
  status: string;
  price_cents: number | null;
  currency: string | null;
  period: string | null;
  cancel_by: string | null;
  cancelled_on: string | null;
  income?: boolean;
}

export interface ContractsData {
  contracts: ContractRow[];
  monthly_total_cents: number | null;
}

export interface WhoQuestion {
  kind: "who";
  file_id: number;
  tribe_id: string;
  title: string;
  likely: Person[];
  reasons: { signal: string; value: string; name: string }[];
  members: Person[];
}

export interface PageQuestion {
  kind: "page";
  file_id: number;
  title: string;
  missing: number;
  missing_page: number | null;
  total: number | null;
  pages: number;
}

export type Question = WhoQuestion | PageQuestion;

export interface QuestionsData {
  questions: Question[];
  total: number;
  rescan_replaces: boolean;
}

export interface TribeData {
  id: string | null;
  name: string;
  is_admin: boolean;
  tribes: { id: string; name: string }[];
  compartments: { person: Person; is_admin: boolean; shows_storage: boolean; storages: string[] }[];
}

/** What the letters of a compartment can be limited to. */
export type Show = "new" | "added" | "open" | "shared" | "all";

export interface LettersData {
  person: Person;
  total: number;
  page: number;
  pages: number;
  /** Missing on servers that cannot limit the list yet; so are the last three values of a letter. */
  counts?: Partial<Record<Show, number>>;
  letters: {
    file_id: number;
    title: string;
    sender: string;
    arrived: string | null;
    is_new?: boolean;
    /** Everyone it lies with, the person of the compartment included. */
    people?: Person[];
    /** What the user is asked about it. A missing page has no `item_id`. */
    question?: { kind: string; item_id: number | null } | null;
  }[];
}

/** Where the marked words are on the first page, in percent. */
export interface Mark {
  left: number;
  top: number;
  width: number;
  height: number;
}
