/** The answers of the question screen on their way to the server; the start screen waits for them. */

import api from "../services/api";
import { ApiError } from "../services/apiError";
import { PendingAnswer } from "../utils/pendingAnswer";
import type { Person, Question } from "./types";

export interface Answer {
  question: Question;
  /** Who gets the letter; null keeps an incomplete letter as it is. */
  people: Person[] | null;
  everyone: boolean;
}

type Failure = (answer: Answer, alreadyAnswered: boolean) => void;
let onFailure: Failure | null = null;

/** The open question screen hears about answers that did not arrive. */
export function listenForFailures(listener: Failure | null): void {
  onFailure = listener;
}

export const answers = new PendingAnswer<Answer>(
  async ({ question, people, everyone }) => {
    if (question.kind === "who" && people) {
      const ids = people.flatMap((person) => (person.id ? [person.id] : []));
      await api.assignLetter(question.tribe_id, question.file_id, ids, everyone);
    } else {
      await api.keepIncompleteLetter(question.file_id);
    }
  },
  {
    // Without a listener nothing is lost: the question is still open on the server and comes back.
    failed: (answer, error) =>
      onFailure?.(answer, error instanceof ApiError && (error.status === 404 || error.status === 409)),
  }
);
