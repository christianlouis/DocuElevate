/**
 * DocuElevate API client for the mobile app.
 *
 * All requests authenticate via a Bearer token stored in the device's secure
 * keychain (via expo-secure-store).  The token is obtained once through the
 * SSO flow and cached until the user explicitly logs out.
 */

import type { AiProfile, Processor } from "../utils/aiConsent";
import * as SecureStore from "expo-secure-store";
import {
  mapGroups,
  mapReviewGroups,
  mapSummary,
  type AttentionGroup,
  type AttentionList,
  type AttentionSummary,
} from "../utils/attention";
import type { ContractsData, Due, LettersData, Mark, QuestionsData, Show, StartData, TribeData, UpcomingData } from "../next/types";
import { mapQuestions, type QuestionList } from "../utils/conversation";
import { mapLook, NO_LOOK, type Look } from "../utils/brand";
import { mapTribeChoice, NO_CHOICE, type TribeChoice } from "../utils/tribes";
import type { MetadataPatch } from "../utils/metadata";
import { ApiError } from "./apiError";
import { uploadMultipart } from "./fileUpload";
import { checkMobileSupport } from "./mobileAuth";
export { MobileServerPreflightError, MobileServerUnsupportedError } from "./mobileAuth";

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

export const SECURE_STORE_API_TOKEN_KEY = "de_api_token";
export const SECURE_STORE_BASE_URL_KEY = "de_base_url";
export const SECURE_STORE_OWNER_ID_KEY = "de_owner_id";

/**
 * Folder uploads go on while the phone is locked, so the session must be readable then.
 * iOS still keeps it encrypted until the first unlock after a restart.
 */
export const SECURE_STORE_OPTIONS: SecureStore.SecureStoreOptions = {
  keychainAccessible: SecureStore.AFTER_FIRST_UNLOCK,
};

/** Names the Tribe this app shows; the server limits uploads, lists and search to it (app/utils/active_tribe.py). */
const TRIBE_HEADER = "X-DocuElevate-Tribe";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface WhoAmIResponse {
  owner_id: string;
  display_name: string | null;
  email: string | null;
  avatar_url: string | null;
  is_admin: boolean;
  preferred_language: string | null;
  /** Screens to show, "classic" or "next"; older servers omit both fields. */
  interface?: string;
  interface_switchable?: boolean;
}
export interface AuthCapabilities {
  local_signup: boolean;
  smtp_configured: boolean;
  /** New accounts need a code of the operator; older servers omit it. */
  invite_code_required?: boolean;
  terms_version: string;
  privacy_version: string;
  terms_url: string;
  privacy_url: string;
  csrf_token?: string;
}
export interface LegalConsent {
  accept_terms: boolean;
  accept_privacy: boolean;
  terms_version: string;
  privacy_version: string;
}
export interface SignupResponse { email_verification_required: boolean; message: string }
export interface OnboardingStatus { completed: boolean; step: number; invited_to?: string | null; profile?: { display_name?: string | null; contact_email?: string | null; subscription_tier?: string | null; preferred_destination?: string | null } | null }

export interface GenerateTokenResponse {
  token: string;
  token_id: number;
  name: string;
  created_at: string;
}

export interface QRClaimResponse {
  token: string;
  token_id: number;
  name: string;
  owner_id: string;
  created_at: string;
}

export interface DeviceRegistration {
  push_token: string;
  device_name?: string;
  platform: "ios" | "android" | "web";
}

export interface ProcessingStatus {
  status: string;
  last_step: string | null;
  has_errors: boolean;
  total_steps: number;
}

export interface FileRecord {
  id: number;
  original_filename: string;
  file_size: number | null;
  mime_type: string | null;
  created_at: string;
  /** Missing for full-text search results (the search index has no status). */
  processing_status?: ProcessingStatus;
  /** AI title, type and sender; filled for full-text search results. */
  document_title?: string | null;
  document_type?: string | null;
  sender?: string | null;
}

/** One hit from GET /api/search (Meilisearch full-text index). */
interface SearchHit {
  file_id: number;
  original_filename?: string;
  document_title?: string;
  document_type?: string;
  sender?: string;
  mime_type?: string;
  file_size?: number;
  created_at_ts?: number;
}

export interface UploadResponse {
  task_id?: string;
  status: string;
  original_filename: string;
  stored_filename: string;
  duplicate_of?: {
    duplicate_type: string;
    original_file_id: number;
    original_filename: string;
    message: string;
  };
}

export interface ProcessingLog {
  id: number;
  task_id: string;
  step_name: string;
  status: string;
  message: string;
  timestamp: string;
}

/** Human-readable summary of what a document is (from AI metadata). */
export interface DocumentSummary {
  title: string | null;
  document_type: string | null;
  date: string | null;
  sender: string | null;
  recipient: string | null;
  amount: string | null;
  language: string | null;
  filename: string | null;
  tags: string[];
}

/** One storage destination the document was (or is being) delivered to. */
export interface FileDestination {
  destination: string;
  step_name: string;
  status: string;
  error: string | null;
  updated_at: string | null;
  label?: string;
  kind?: string | null;
  /** Whose logo stands for the destination, e.g. `hetzner` for an SFTP storage box. */
  brand?: string | null;
  /** Link to the document at this destination, when known. */
  url?: string | null;
}

export interface FileDetail {
  file: {
    id: number;
    filehash: string;
    original_filename: string;
    local_filename: string;
    file_size: number;
    mime_type: string;
    created_at: string;
  };
  processing_status: ProcessingStatus;
  logs: ProcessingLog[];
  files_on_disk: {
    original: boolean;
    processed?: boolean;
  };
  // Added in Dec 2026; older servers omit these fields.
  document?: DocumentSummary;
  destinations?: FileDestination[];
  text_excerpt?: string | null;
  text_length?: number;
}

// ---------------------------------------------------------------------------
// Base API client
// ---------------------------------------------------------------------------

class DocuElevateAPI {
  private baseUrl: string = "";
  private csrfByOrigin: Record<string, string> = {};
  private shownTribe: string | null = null;

  async init(baseUrl: string): Promise<void> {
    this.baseUrl = baseUrl.replace(/\/$/, "");
    await SecureStore.setItemAsync(SECURE_STORE_BASE_URL_KEY, this.baseUrl, SECURE_STORE_OPTIONS);
  }

  async loadFromStorage(): Promise<boolean> {
    try {
      const url = await SecureStore.getItemAsync(SECURE_STORE_BASE_URL_KEY);
      if (url) {
        this.baseUrl = url;
        return true;
      }
    } catch {
      // ignore
    }
    return false;
  }

  getBaseUrl(): string {
    return this.baseUrl;
  }

  async checkMobileSupport(baseUrl: string): Promise<void> {
    await checkMobileSupport(baseUrl);
  }

  private async getToken(): Promise<string | null> {
    try {
      return await SecureStore.getItemAsync(SECURE_STORE_API_TOKEN_KEY);
    } catch {
      return null;
    }
  }

  private async request<T>(
    method: string,
    path: string,
    options?: {
      body?: unknown;
      formData?: FormData;
      public?: boolean;
      headers?: Record<string, string>;
      /** Do not limit this request to the chosen Tribe. */
      allTribes?: boolean;
    }
  ): Promise<T> {
    const token = options?.public ? null : await this.getToken();
    const headers: Record<string, string> = { ...options?.headers };

    if (token) {
      headers["Authorization"] = `Bearer ${token}`;
      if (this.shownTribe && !options?.allTribes) headers[TRIBE_HEADER] = this.shownTribe;
    }

    if (options?.public && method !== "GET" && this.csrfByOrigin[this.baseUrl]) {
      headers["X-CSRF-Token"] = this.csrfByOrigin[this.baseUrl];
    }

    let body: string | FormData | undefined;
    if (options?.formData) {
      body = options.formData;
      // Let fetch set multipart content-type with boundary automatically
    } else if (options?.body !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(options.body);
    }

    const response = await fetch(`${this.baseUrl}${path}`, {
      method,
      headers,
      body,
      credentials: "include",
    });

    if (!response.ok) {
      let detail = `HTTP ${response.status}`;
      try {
        const err = await response.json();
        // FastAPI returns a string for most errors and a list of objects for
        // validation errors; only a string is worth showing to a user.
        if (typeof err?.detail === "string" && err.detail) detail = err.detail;
      } catch {
        // ignore
      }
      throw new ApiError(detail, response.status);
    }

    if (response.status === 204) {
      return undefined as unknown as T;
    }

    return response.json();
  }

  // -------------------------------------------------------------------------
  // Auth
  // -------------------------------------------------------------------------

  /** Exchange the current session (cookie) for a long-lived API token. */
  async generateMobileToken(deviceName: string): Promise<GenerateTokenResponse> {
    return this.request<GenerateTokenResponse>("POST", "/api/mobile/generate-token", {
      body: { device_name: deviceName },
    });
  }

  async authCapabilities(origin = this.baseUrl): Promise<AuthCapabilities> {
    const response = await fetch(`${origin}/api/auth/capabilities`, { credentials: "include" });
    if (!response.ok) throw new ApiError(`HTTP ${response.status}`, response.status);
    const capabilities: AuthCapabilities = await response.json();
    if (capabilities.csrf_token) this.csrfByOrigin[origin] = capabilities.csrf_token;
    return capabilities;
  }

  async signup(data: LegalConsent & { email: string; username: string; display_name?: string; password: string; password_confirm: string; invite_code?: string }): Promise<SignupResponse> {
    return this.request("POST", "/api/auth/signup", { body: data, public: true });
  }

  async resendVerification(email: string): Promise<void> {
    await this.request("POST", "/api/auth/resend-verification", { body: { email }, public: true });
  }

  async onboardingStatus(): Promise<OnboardingStatus> { return this.request("GET", "/api/onboarding/status"); }
  async saveOnboardingProfile(data: { display_name?: string; contact_email?: string; space_mode: "personal" | "shared"; tribe_name?: string }): Promise<void> {
    await this.request("POST", "/api/onboarding/profile", { body: data });
  }
  async saveOnboardingPlan(): Promise<void> {
    await this.request("POST", "/api/onboarding/plan", { body: { subscription_tier: "free", billing_cycle: "monthly" } });
  }
  async saveOnboardingStorage(): Promise<void> {
    await this.request("POST", "/api/onboarding/storage", { body: { preferred_destination: null } });
  }
  async completeOnboarding(consent: LegalConsent): Promise<void> {
    await this.request("POST", "/api/onboarding/complete", { body: consent });
  }

  /** Claim a QR login challenge and receive an API token. */
  async claimQRChallenge(challengeToken: string, deviceName: string): Promise<QRClaimResponse> {
    return this.request<QRClaimResponse>("POST", "/api/qr-auth/claim", {
      body: { challenge_token: challengeToken, device_name: deviceName },
    });
  }

  /** Return profile information for the authenticated user. */
  async whoAmI(): Promise<WhoAmIResponse> {
    return this.request<WhoAmIResponse>("GET", "/api/mobile/whoami");
  }

  /** Permanently delete the authenticated account and owned DocuElevate data. */
  async deleteAccount(confirmation: string): Promise<{ status: string; files_deleted?: number }> {
    return this.request("DELETE", "/api/account", { body: { confirmation } });
  }

  /** Sync the user's preferred UI language to the server. */
  async setServerLanguage(lang: string): Promise<void> {
    await this.request("POST", "/api/i18n/language", { body: { language: lang } });
  }

  // -------------------------------------------------------------------------
  // Push notifications
  // -------------------------------------------------------------------------

  /** Register a push notification device token. */
  async registerDevice(data: DeviceRegistration): Promise<void> {
    await this.request("POST", "/api/mobile/register-device", { body: data });
  }

  /** Deactivate a device registration. */
  async deactivateDevice(deviceId: number): Promise<void> {
    await this.request("DELETE", `/api/mobile/devices/${deviceId}`);
  }

  // -------------------------------------------------------------------------
  // The Tribe to work in (#1843)
  // -------------------------------------------------------------------------

  /** The Tribe the screens show from now on; null for all. Uploads, lists and search follow it. */
  showTribe(id: string | null): void {
    this.shownTribe = id;
  }

  /** The Tribes to choose from. Nothing to choose on older servers and for members without their own sign-in. */
  async getTribeChoice(lang: string): Promise<TribeChoice> {
    try {
      return mapTribeChoice(await this.request("GET", "/api/tribes/active", { headers: { "Accept-Language": lang } }));
    } catch (err) {
      if (err instanceof ApiError && (err.status === 404 || err.status === 403)) return NO_CHOICE;
      throw err;
    }
  }

  /** Save the Tribe to work in for the account, here and on the web; null for all. */
  async chooseTribe(id: string | null, lang: string): Promise<TribeChoice> {
    return mapTribeChoice(
      await this.request("PUT", "/api/tribes/active", { body: { tribe_id: id }, headers: { "Accept-Language": lang } })
    );
  }

  /** The look for this Tribe, null for all. The built-in one on older servers. */
  async getLook(tribeId: string | null): Promise<Look> {
    try {
      const headers = tribeId ? { [TRIBE_HEADER]: tribeId } : undefined;
      return mapLook(await this.request("GET", "/api/branding", { headers, allTribes: true }));
    } catch (err) {
      if (err instanceof ApiError && (err.status === 404 || err.status === 403)) return NO_LOOK;
      throw err;
    }
  }

  // -------------------------------------------------------------------------
  // Files
  // -------------------------------------------------------------------------

  /** Upload a file for processing. It goes to the Tribe the screens show when this is called. */
  async uploadFile(uri: string, filename: string, mimeType?: string, lang?: string): Promise<UploadResponse> {
    const tribe = this.shownTribe;
    // Not through fetch: expo/fetch (the global fetch since SDK 58) cannot send
    // a file from a URI in FormData.  See fileUpload.ts.
    const token = await this.getToken();
    return uploadMultipart<UploadResponse>({
      url: `${this.baseUrl}/api/ui-upload`,
      fileUri: uri,
      filename,
      mimeType,
      headers: {
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(tribe ? { [TRIBE_HEADER]: tribe } : {}),
        ...(lang ? { "Accept-Language": lang } : {}),
      },
    });
  }

  /** Start a bulk upload batch (used by the folder source). Returns the batch id. */
  async createUploadBatch(clientBatchId: string, totalFiles: number, totalBytes: number): Promise<string> {
    const batch = await this.request<{ batch_id?: string; id?: string }>("POST", "/api/uploads/batches", {
      body: { client_batch_id: clientBatchId, total_files: totalFiles, total_bytes: totalBytes },
    });
    const id = batch.batch_id ?? batch.id;
    if (!id) throw new ApiError("Upload batch has no id", 500);
    return id;
  }

  /** Ask the server which checksums it already has. */
  async preflightUploads(
    batchId: string,
    files: { client_id: string; sha256: string }[]
  ): Promise<{ client_id: string; state: string }[]> {
    const answer = await this.request<{ files: { client_id: string; state: string }[] }>(
      "POST",
      "/api/uploads/preflight",
      { body: { batch_id: batchId, files } }
    );
    return answer.files ?? [];
  }

  /**
   * Upload one file into a bulk upload batch. Without the chosen Tribe on purpose: phone folders send by themselves,
   * also in the background, so like mailboxes and watched folders they stay in the personal space.
   */
  async uploadToBatch(
    batchId: string,
    clientId: string,
    sha256: string,
    uri: string,
    filename: string,
    mimeType?: string,
    onSent?: (share: number) => void
  ): Promise<void> {
    const token = await this.getToken();
    await uploadMultipart<unknown>({
      url: `${this.baseUrl}/api/uploads/files`,
      fileUri: uri,
      filename,
      mimeType,
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      parameters: { batch_id: batchId, client_id: clientId, sha256 },
      onSent,
    });
  }

  /** Find an own upload by its name, also after another Tribe was chosen. */
  async findUpload(filename: string): Promise<FileRecord | undefined> {
    const url = `/api/files?page=1&per_page=5&search=${encodeURIComponent(filename)}`;
    const data = await this.request<{ files: FileRecord[] }>("GET", url, { allTribes: true });
    return data.files.find((file) => file.original_filename === filename);
  }

  /** List recently processed files, optionally filtered by filename search. */
  async listFiles(page = 1, pageSize = 20, search?: string): Promise<FileRecord[]> {
    let url = `/api/files?page=${page}&per_page=${pageSize}`;
    if (search) url += `&search=${encodeURIComponent(search)}`;
    const data = await this.request<{ files: FileRecord[]; pagination: unknown }>("GET", url);
    return data.files;
  }

  /**
   * Full-text search over OCR text, AI title, sender and tags.
   *
   * Returns an empty list when the server has no search index configured;
   * callers fall back to the filename search of `listFiles`.
   */
  async searchDocuments(query: string, page = 1, pageSize = 20): Promise<FileRecord[]> {
    const url = `/api/search?q=${encodeURIComponent(query)}&page=${page}&per_page=${pageSize}`;
    const data = await this.request<{ results?: SearchHit[] }>("GET", url);
    return (data.results ?? [])
      .filter((hit) => Number.isInteger(hit.file_id))
      .map((hit) => ({
        id: hit.file_id,
        original_filename: hit.original_filename || hit.document_title || String(hit.file_id),
        file_size: hit.file_size ?? null,
        mime_type: hit.mime_type ?? null,
        created_at: hit.created_at_ts ? new Date(hit.created_at_ts * 1000).toISOString() : "",
        document_title: hit.document_title || null,
        document_type: hit.document_type || null,
        sender: hit.sender || null,
      }));
  }

  /**
   * Counts of failed, undelivered and to-review documents.
   *
   * Returns null when the server is too old to have the endpoint (404),
   * so the "Needs you" tab can hide itself.
   */
  async getAttentionSummary(): Promise<AttentionSummary | null> {
    try {
      return mapSummary(await this.request<AttentionSummary>("GET", "/api/attention/summary"));
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) return null;
      throw err;
    }
  }

  /** Failed documents grouped by cause. */
  async getAttentionFailed(page = 1): Promise<AttentionGroup[]> {
    return mapGroups(
      await this.request<Parameters<typeof mapGroups>[0]>("GET", `/api/attention/failed?page=${page}&page_size=50`)
    );
  }

  /** Documents of this round that were not delivered everywhere, grouped by destination and cause. */
  async getAttentionDelivery(page = 1): Promise<AttentionList> {
    const data = await this.request<Parameters<typeof mapGroups>[0] & { more?: unknown }>(
      "GET",
      `/api/attention/delivery?page=${page}&page_size=50&asked=true`
    );
    return { groups: mapGroups(data), more: data?.more === true };
  }

  /** Documents of this round to check, each with what is doubtful; `title` and `hint` are shown above them. */
  async getAttentionReview(title: string, hint: string, lang: string): Promise<AttentionList> {
    try {
      const data = await this.request<Parameters<typeof mapReviewGroups>[0] & { more?: unknown }>(
        "GET",
        "/api/attention/review",
        { headers: { "Accept-Language": lang } }
      );
      return { groups: mapReviewGroups(data, title, hint), more: data?.more === true };
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 404)) throw err;
      // An older server only has the whole queue.
      const queue = await this.request<Parameters<typeof mapReviewGroups>[0]>(
        "GET",
        "/api/review-queue/?status=pending&limit=50"
      );
      return { groups: mapReviewGroups(queue, title, hint), more: false };
    }
  }

  /** Take a way out of a failed delivery; conversation.ts lets only the known requests through. */
  async takeWay(send: { path: string; body: Record<string, unknown> }): Promise<void> {
    await this.request("POST", send.path, { body: send.body });
  }

  /**
   * Open questions, the oldest first and `first` (a tapped push) before all.
   *
   * Returns null when the server is too old to have the endpoint (404).
   */
  async getQuestions(lang: string, first?: number): Promise<QuestionList | null> {
    const query = `order=oldest&limit=20${first === undefined ? "" : `&first=${first}`}`;
    try {
      return mapQuestions(
        await this.request<Parameters<typeof mapQuestions>[0]>("GET", `/api/attention/items?${query}`, {
          headers: { "Accept-Language": lang },
        })
      );
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) return null;
      throw err;
    }
  }

  /** Answer a question; returns one sentence about what happened, in the given language. */
  async answerQuestion(id: number, answer: string, lang: string, text?: string): Promise<string | null> {
    const data = await this.request<{ confirmation?: unknown }>("POST", `/api/attention/items/${id}/answer`, {
      body: text ? { answer_key: answer, text } : { answer_key: answer },
      headers: { "Accept-Language": lang, "X-DocuElevate-Client": "app" },
    });
    return typeof data?.confirmation === "string" ? data.confirmation : null;
  }

  /** URL and auth headers for a small picture of a document's first page. */
  async getThumbnailRequest(fileId: number): Promise<{ uri: string; headers: Record<string, string> }> {
    const token = await this.getToken();
    return {
      uri: `${this.baseUrl}/api/files/${fileId}/pages/1/thumbnail?width=240`,
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    };
  }

  /** Queue a failed document for processing again. */
  async reprocessFile(fileId: number): Promise<void> {
    await this.request("POST", `/api/files/${fileId}/reprocess`, { body: {} });
  }

  /** Unlock a password-protected PDF and queue it again.  The password is never stored. */
  async unlockFile(fileId: number, password: string): Promise<void> {
    await this.request("POST", `/api/files/${fileId}/unlock`, { body: { password } });
  }

  /** Send a document again to one destination, unchanged. */
  async redeliverFile(fileId: number, destination: string): Promise<void> {
    await this.request("POST", `/api/files/${fileId}/redeliver`, { body: { destination, mode: "as_is" } });
  }

  /** Stop sending a document to one destination. */
  async skipDelivery(fileId: number, destination: string): Promise<void> {
    await this.request("POST", "/api/files/skip-delivery", { body: { file_ids: [fileId], destination } });
  }

  /** Send several documents to one destination again. Returns the ids that are on their way. */
  async redeliverFiles(fileIds: number[], destination: string): Promise<number[]> {
    const data = await this.request<{ queued?: { file_id: number }[] }>("POST", "/api/files/bulk-redeliver", {
      body: { file_ids: fileIds, destination },
    });
    return (data.queued ?? []).map((row) => row.file_id);
  }

  /** Stop sending several documents to one destination. Returns the ids that were changed. */
  async skipDeliveries(fileIds: number[], destination: string): Promise<number[]> {
    const data = await this.request<{ skipped_ids?: number[] }>("POST", "/api/files/skip-delivery", {
      body: { file_ids: fileIds, destination },
    });
    return data.skipped_ids ?? [];
  }

  /** Save corrections to a document's metadata (also closes its pending review). */
  async patchFileMetadata(fileId: number, patch: MetadataPatch): Promise<void> {
    await this.request("PATCH", `/api/files/${fileId}/metadata`, { body: patch });
  }

  /** Confirm a review item, with corrections or as it is. */
  async resolveReviewItem(itemId: number, patch: MetadataPatch | null): Promise<void> {
    await this.request("POST", `/api/review-queue/${itemId}/resolve`, {
      body: patch ? { status: "resolved", metadata: patch } : { status: "resolved" },
    });
  }

  /** Get the processing status for a single file by its ID. */
  async getFileStatus(fileId: number): Promise<ProcessingStatus> {
    const data = await this.request<{ processing_status: ProcessingStatus }>(
      "GET",
      `/api/files/${fileId}`
    );
    return data.processing_status;
  }

  /** Get full file details including processing logs. */
  async getFileDetail(fileId: number): Promise<FileDetail> {
    return this.request<FileDetail>("GET", `/api/files/${fileId}`);
  }

  // -------------------------------------------------------------------------
  // New screens (#1759); all of these answer 404 while the interface is off
  // -------------------------------------------------------------------------

  /** Save which interface the account uses, here and on the web. */
  async setInterface(name: "classic" | "next"): Promise<void> {
    await this.request("PATCH", "/api/profile", { body: { preferred_interface: name } });
  }

  /** Whether AI may read this account's documents, and whether the account decided that itself. */
  async getAiProfile(): Promise<AiProfile> {
    return this.request("GET", "/api/profile");
  }

  async getDataProcessors(lang: string): Promise<Processor[]> {
    const data = await this.request<{ processors?: Processor[] }>("GET", "/api/data-processors", {
      headers: { "Accept-Language": lang },
    });
    return data.processors ?? [];
  }

  async setAiProcessing(allowed: boolean): Promise<void> {
    await this.request("PATCH", "/api/profile", { body: { ai_processing_enabled: allowed } });
  }

  async getStart(): Promise<StartData> {
    return this.request("GET", "/api/mobile/start");
  }

  async getUpcoming(): Promise<UpcomingData> {
    return this.request("GET", "/api/mobile/upcoming");
  }

  /** Mark a task as done or not needed, or open it again. */
  async setDue({ id, own }: Pick<Due, "id" | "own">, status: "done" | "dismissed" | "open"): Promise<void> {
    await this.request("PATCH", own ? `/api/own-dates/${own}` : `/api/facts/${id}`, { body: { status } });
  }

  async getContracts(): Promise<ContractsData> {
    return this.request("GET", "/api/contracts?status=active");
  }

  async getLetterQuestions(kind?: string): Promise<QuestionsData> {
    return this.request("GET", `/api/mobile/questions${kind === "page" ? "?kind=page" : ""}`);
  }

  async getTribe(id?: string): Promise<TribeData> {
    return this.request("GET", `/api/mobile/tribe${id ? `?tribe=${encodeURIComponent(id)}` : ""}`);
  }

  async getLetters(person: string, show: Show, page = 1): Promise<LettersData> {
    const limit = show === "all" ? "" : `&show=${show}`;
    return this.request("GET", `/api/mobile/letters?person=${encodeURIComponent(person)}&page=${page}${limit}`);
  }

  /** Where on the first page it says who the letter is for. */
  async getMark(fileId: number): Promise<Mark> {
    return this.request("GET", `/api/attention/letters/${fileId}/mark`);
  }

  /** Give a letter of the shared intake to people; it belongs to the first one. */
  async assignLetter(tribeId: string, fileId: number, userIds: string[], everyone: boolean): Promise<void> {
    await this.request("POST", `/api/tribes/${encodeURIComponent(tribeId)}/inbox/${fileId}/assign`, {
      body: { user_ids: userIds, everyone },
    });
  }

  /** The letter is fine without its missing page. */
  async keepIncompleteLetter(fileId: number): Promise<void> {
    await this.request("POST", `/api/attention/missing-page/${fileId}/keep`);
  }

  /** Address and headers of the picture of one page. */
  async getPagePicture(
    fileId: number,
    page: number,
    width: number
  ): Promise<{ uri: string; headers: Record<string, string> }> {
    const token = await this.getToken();
    return {
      uri: `${this.baseUrl}/api/files/${fileId}/pages/${page}/thumbnail?width=${width}`,
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    };
  }

  /**
   * URL and auth headers for downloading a document's content for viewing.
   *
   * ``version`` is "processed" (the searchable PDF) or "original" (the upload).
   */
  async getDocumentRequest(
    fileId: number,
    version: "processed" | "original"
  ): Promise<{ url: string; headers: Record<string, string> }> {
    const token = await this.getToken();
    const headers: Record<string, string> = {};
    if (token) {
      headers["Authorization"] = `Bearer ${token}`;
    }
    return { url: `${this.baseUrl}/api/files/${fileId}/preview?version=${version}`, headers };
  }
}

export const api = new DocuElevateAPI();
export default api;
