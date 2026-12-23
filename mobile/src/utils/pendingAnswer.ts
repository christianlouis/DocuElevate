/**
 * Holds the last answer back until the time to undo it is over (#1759).
 *
 * Giving a letter to somebody also puts a copy into their storage, and no undo could fetch that back.  So an answer is
 * sent with the next answer, after a while, when the screen is left or when the app goes to the background.
 *
 * No UI imports, so plain Node tests can load this module (see scripts/pending-answer.test.mjs).
 */

export const UNDO_MS = 10_000;

export class PendingAnswer<Answer> {
  private waiting: Answer | null = null;
  private timer: ReturnType<typeof setTimeout> | undefined;
  private readonly running = new Set<Promise<void>>();

  constructor(
    private readonly send: (answer: Answer) => Promise<void>,
    private readonly events: { sending?: (answer: Answer) => void; failed: (answer: Answer, error: unknown) => void },
    private readonly wait = UNDO_MS
  ) {}

  /** Keep *answer* for a while.  The one before is sent now. */
  hold(answer: Answer): void {
    void this.flush();
    this.waiting = answer;
    this.timer = setTimeout(() => void this.flush(), this.wait);
  }

  /** Take the last answer back; null when it is already on its way. */
  undo(): Answer | null {
    clearTimeout(this.timer);
    const answer = this.waiting;
    this.waiting = null;
    return answer;
  }

  /** Send what is waiting, and resolve when everything has arrived or failed. */
  async flush(): Promise<void> {
    const answer = this.undo();
    if (answer !== null) {
      this.events.sending?.(answer);
      const run: Promise<void> = this.send(answer)
        .catch((error: unknown) => this.events.failed(answer, error))
        .finally(() => this.running.delete(run));
      this.running.add(run);
    }
    await Promise.all([...this.running]);
  }
}
