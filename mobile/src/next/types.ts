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
}

export interface StartData {
  greeting_name: string;
  letters: number;
  new_letters: number;
  open_total: number;
  compartments: { person: Person; new: number; total: number; letters: { file_id: number; is_new: boolean }[] }[];
  cards: StartCard[];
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

export interface LettersData {
  person: Person;
  total: number;
  page: number;
  pages: number;
  letters: { file_id: number; title: string; sender: string; arrived: string | null }[];
}

/** Where the marked words are on the first page, in percent. */
export interface Mark {
  left: number;
  top: number;
  width: number;
  height: number;
}
