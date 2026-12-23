/**
 * The way back from the new screens (#1759).
 *
 * A released app cannot be recalled quickly, so every new screen leaves a mark on the phone while it opens and removes
 * it once it runs.  A mark that is still there on the next start means that the app crashed meanwhile: then the app
 * shows the previous screens until the person tries again or a new version is installed.
 *
 * No UI imports, so plain Node tests can load this module (see scripts/interface.test.mjs).
 */

export interface GuardStorage {
  getItem(key: string): Promise<string | null>;
  setItem(key: string, value: string): Promise<void>;
  removeItem(key: string): Promise<void>;
}

export const GUARD_KEY = "@docuelevate:newInterface";

export type InterfaceName = "classic" | "next";

/** The screens to show: whatever is unknown gives the previous ones. */
export function chooseInterface(fromServer: unknown, crashed: boolean): InterfaceName {
  return fromServer === "next" && !crashed ? "next" : "classic";
}

export class InterfaceGuard {
  private readonly openScreens = new Set<string>();
  /** Writes run one after the other, so that a mark can never outlive its removal. */
  private queue: Promise<void> = Promise.resolve();

  constructor(
    private readonly storage: GuardStorage,
    /** Version of the installed app; a new one gets a new chance. */
    private readonly build: string
  ) {}

  private write(state: "opening" | "failed" | null): Promise<void> {
    this.queue = this.queue
      .then(() =>
        state
          ? this.storage.setItem(GUARD_KEY, JSON.stringify({ state, build: this.build }))
          : this.storage.removeItem(GUARD_KEY)
      )
      .catch(() => undefined);
    return this.queue;
  }

  /** Call once per start: did a new screen of this version crash? */
  async crashedBefore(): Promise<boolean> {
    try {
      const stored = await this.storage.getItem(GUARD_KEY);
      if (!stored) return false;
      if ((JSON.parse(stored) as { build?: unknown } | null)?.build === this.build) {
        await this.write("failed");
        return true;
      }
    } catch {
      // An unreadable mark says nothing about this version.
    }
    await this.write(null);
    return false;
  }

  /** Leave the mark.  Wait for it before the screen is drawn. */
  opening(screen: string): Promise<void> {
    this.openScreens.add(screen);
    return this.write("opening");
  }

  /** The screen runs, or was left. */
  settled(screen: string): Promise<void> {
    if (!this.openScreens.delete(screen) || this.openScreens.size > 0) return this.queue;
    return this.write(null);
  }

  /** The app goes to the background, where iOS may end it at any time: that is no crash. */
  allSettled(): Promise<void> {
    if (this.openScreens.size === 0) return this.queue;
    this.openScreens.clear();
    return this.write(null);
  }

  /** A screen could not be drawn. */
  failed(): Promise<void> {
    this.openScreens.clear();
    return this.write("failed");
  }

  /** The person wants to try the new screens again. */
  retry(): Promise<void> {
    this.openScreens.clear();
    return this.write(null);
  }
}
