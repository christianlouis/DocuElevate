/**
 * Questions come in blocks of ten that a person can finish.
 *
 * Only the number that is done is kept, for today, so that a block goes on
 * after a pause. No UI imports, so plain Node tests can load this module
 * (see scripts/conversation.test.mjs).
 */

export const BLOCK_SIZE = 10;

export interface BlockState {
  done: number;
  size: number;
  /** How many are missing to finish the block. */
  left: number;
  /** How many the next block has. */
  following: number;
}

/** How the block stands when `done` of it are settled and `open` questions are left altogether. */
export function blockState(done: number, open: number): BlockState {
  const size = Math.min(BLOCK_SIZE, done + open);
  const settled = Math.min(done, size);
  return { done: settled, size, left: size - settled, following: Math.min(open, BLOCK_SIZE) };
}

export function storeBlock(done: number, now: Date): string {
  return JSON.stringify({ day: now.toDateString(), done });
}

/** The number to go on with; a finished block and one of another day start anew. */
export function restoreBlock(stored: string | null, now: Date): number {
  try {
    const kept = JSON.parse(stored ?? "null") as { day?: unknown; done?: unknown } | null;
    const done = kept?.day === now.toDateString() ? kept.done : 0;
    return typeof done === "number" && Number.isInteger(done) && done > 0 && done < BLOCK_SIZE ? done : 0;
  } catch {
    return 0;
  }
}
