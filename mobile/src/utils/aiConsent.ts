/**
 * Decides whether the app has to ask before documents go to outside AI services.
 *
 * Apple's guideline 5.1.2(i) wants an explicit permission before personal data is shared with third-party AI.  On the
 * web, AI stays on until somebody objects, so the app asks each account once and saves the answer on the server.
 */

export interface AiProfile {
  ai_processing_enabled?: boolean;
  /** The account's own answer; null while it only follows the default of the server. */
  ai_processing_choice?: boolean | null;
  /** The server says whether the question is open; older servers leave it out. */
  ai_consent_open?: boolean;
}

export interface Processor {
  key?: string;
  name: string;
  ai?: boolean;
}

/** True while AI is on for the account only because of a default. */
export function consentOpen(profile: AiProfile): boolean {
  if (typeof profile.ai_consent_open === "boolean") return profile.ai_consent_open;
  return profile.ai_processing_enabled === true && profile.ai_processing_choice === null;
}

/** Names of the AI services that read documents; the operator's own gateway only when nothing else is known. */
export function aiServices(processors: Processor[]): string[] {
  const ai = processors.filter((row) => row.ai && row.name);
  const outside = ai.filter((row) => row.key !== "ai_gateway");
  return [...new Set((outside.length ? outside : ai).map((row) => row.name))];
}
