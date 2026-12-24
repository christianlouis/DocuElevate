/**
 * The own look of an instance or Tribe (#1928): name, logo and colours, as GET /api/branding answers them.
 *
 * The server decides whose look a person sees and computes all shades, see app/utils/branding.py.
 */

/** Colours of the new screens.  The look follows frontend/static/next/app.css. */
const PALETTE = {
  ink: "#102543",
  muted: "#4a5e78",
  line: "#dce5ef",
  edge: "#8096b3",
  pale: "#edf5ff",
  sky: "#dcf1ff",
  skyText: "#365575",
  blue: "#174ed7",
  yellow: "#ffcc39",
  danger: "#a3271c",
  white: "#ffffff",
};

export interface Colors {
  /** Buttons, links and symbols of the previous screens, and two light grounds that go with it. */
  accent: string;
  accentSoft: string;
  accentTint: string;
  next: typeof PALETTE;
}

export const BUILT_IN_COLORS: Colors = {
  accent: "#1e40af",
  accentSoft: "#eff6ff",
  accentTint: "#dbeafe",
  next: PALETTE,
};

export interface Look {
  /** Null keeps "DocuElevate". */
  name: string | null;
  /** Path of the logo on the server. */
  logo: string | null;
  colors: Colors;
}

export const NO_LOOK: Look = { name: null, logo: null, colors: BUILT_IN_COLORS };

const NAMES = ["accent", "soft", "tint", "ink", "muted", "line", "edge", "sky", "sky_text"] as const;
const LOGO = /^\/branding\/([0-9a-f]{32})$/;

function mapColors(data: unknown): Colors {
  const own = data as Record<(typeof NAMES)[number], string> | null | undefined;
  // All or nothing: half a set of shades would not fit together.
  if (!own || NAMES.some((name) => !/^#[0-9a-f]{6}$/.test(own[name]))) return BUILT_IN_COLORS;
  const { accent, soft, tint, ink, muted, line, edge, sky, sky_text: skyText } = own;
  return {
    accent,
    accentSoft: soft,
    accentTint: tint,
    next: { ...PALETTE, ink, muted, line, edge, pale: soft, sky, skyText, blue: accent },
  };
}

/** Read the answer of the server. Whatever is missing or odd stays as built in. */
export function mapLook(data: unknown): Look {
  const { name, logo_url: logo, colors } = (data ?? {}) as Record<string, unknown>;
  return {
    name: typeof name === "string" && name.trim() ? name.trim() : null,
    logo: typeof logo === "string" && LOGO.test(logo) ? logo : null,
    colors: mapColors(colors),
  };
}

// The same rule as in app/utils/product_name.py: not in paths, addresses and identifiers.
const IN_TEXT = /(?<![\w/.-])DocuElevate(?![\w/])/g;

/** Return a text of the app with the product called `name`. */
export function rename(text: string, name: string | null): string {
  return name ? text.replace(IN_TEXT, () => name) : text;
}

// ---------------------------------------------------------------------------
// What the phone keeps, so that the look is there at once and without a connection
// ---------------------------------------------------------------------------

export const LOOK_KEY = "@docuelevate:look";

interface Storage {
  getItem: (key: string) => Promise<string | null>;
  setItem: (key: string, value: string) => Promise<void>;
  removeItem: (key: string) => Promise<void>;
}

/** The part of expo-file-system that is needed here. */
interface Files {
  documentDirectory: string | null;
  downloadAsync: (url: string, target: string) => Promise<{ status: number }>;
  getInfoAsync: (uri: string) => Promise<{ exists: boolean }>;
  deleteAsync: (uri: string, options: { idempotent: boolean }) => Promise<void>;
}

/** The look on the screen, with the address the logo can be shown from. */
export interface ShownLook extends Look {
  logoUri: string | null;
}

export interface KeptLook extends ShownLook {
  /** The Tribe it belongs to, null for "All Tribes". */
  tribeId: string | null;
}

export class LookStore {
  /** Reading, saving and forgetting take turns, so that nothing is saved again after a sign-out. */
  private turn: Promise<unknown> = Promise.resolve();

  constructor(
    private storage: Storage,
    private files: Files
  ) {}

  private inTurn<T>(work: () => Promise<T>): Promise<T> {
    const result = this.turn.then(work);
    this.turn = result.catch(() => undefined);
    return result;
  }

  /** iOS moves the folder of the app with every update, so only the name of the file is certain. */
  private fileOf(logo: string): string {
    return `${this.files.documentDirectory}look-${LOGO.exec(logo)?.[1]}.png`;
  }

  private async kept(): Promise<{ account: string; tribeId: string | null; look: Look } | null> {
    try {
      return JSON.parse((await this.storage.getItem(LOOK_KEY)) ?? "null");
    } catch {
      return null;
    }
  }

  /** The look saved for `account`, null for another account. */
  read(account: string): Promise<KeptLook | null> {
    return this.inTurn(async () => {
      const kept = await this.kept();
      if (kept?.account !== account) return null;
      const { look, tribeId } = kept;
      const there = look.logo !== null && (await this.files.getInfoAsync(this.fileOf(look.logo))).exists;
      return { ...look, tribeId, logoUri: there && look.logo ? this.fileOf(look.logo) : null };
    });
  }

  /** Save the look and its logo; `isCurrent` tells whether it is still wanted. */
  save(
    account: string,
    server: string,
    tribeId: string | null,
    look: Look,
    isCurrent: () => boolean
  ): Promise<ShownLook | null> {
    return this.inTurn(async () => {
      if (!isCurrent()) return null;
      const before = (await this.kept())?.look.logo ?? null;
      let logoUri: string | null = null;
      if (look.logo) {
        const file = this.fileOf(look.logo);
        // The address changes with every upload, so a file that is there is the right one.
        const there = (await this.files.getInfoAsync(file)).exists;
        const loaded = there || (await this.download(`${server}${look.logo}`, file));
        logoUri = loaded ? file : `${server}${look.logo}`;
      }
      await this.storage.setItem(LOOK_KEY, JSON.stringify({ account, tribeId, look }));
      if (before && before !== look.logo) await this.files.deleteAsync(this.fileOf(before), { idempotent: true });
      return isCurrent() ? { ...look, logoUri } : null;
    });
  }

  private async download(url: string, file: string): Promise<boolean> {
    try {
      if ((await this.files.downloadAsync(url, file)).status === 200) return true;
    } catch {
      // No connection; what arrived so far goes away below.
    }
    // An error page is saved like a picture.
    await this.files.deleteAsync(file, { idempotent: true });
    return false;
  }

  forget(): Promise<void> {
    return this.inTurn(async () => {
      const logo = (await this.kept())?.look.logo;
      await this.storage.removeItem(LOOK_KEY);
      if (logo) await this.files.deleteAsync(this.fileOf(logo), { idempotent: true });
    });
  }
}
