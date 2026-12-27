export const WOOCOMMERCE_PAIRING_PLUGIN_URL = "https://kasgate.app/downloads/woocommerce-kasgate-pay.zip";
export const GUIDED_SETUP_SUPPORT_EMAIL = "support@kasgate.app";

export const GUIDED_ONBOARDING_ACTIONS = [
  "recon",
  "verify-ownership",
  "apply",
  "verify-testnet",
  "promote",
  "rollback",
  "handoff",
] as const;

export type GuidedOnboardingAction = (typeof GUIDED_ONBOARDING_ACTIONS)[number];
export type GuidedOnboardingPlatform = "woocommerce" | "shopify";
export type GuidedOnboardingShopifyMode = "pay_link" | "partner_bridge";
export type GuidedOnboardingStepNumber = 1 | 2 | 3 | 4 | 5;

export interface GuidedOnboardingConfig {
  enabled: boolean;
  platforms?: string[];
}

export interface GuidedOnboardingActionLogEntry {
  seq: number;
  ts: string;
  actor: string;
  action_type: string;
  target: string;
  status: string;
  error_code: string | null;
  summary: string;
}

export interface GuidedOnboardingPendingApproval {
  approval_required?: boolean;
  approval_token: string;
  step_key: string;
  target_action: "apply" | "promote";
  payload_sha256: string;
  expires_at: string;
  diff_before: unknown;
  diff_after: unknown;
  action_preview?: string | Record<string, unknown> | null;
  request_body: Record<string, unknown>;
}

export interface GuidedOnboardingManualCleanupStep {
  target: string;
  instruction: string;
}

export type GuidedOnboardingRollbackItem =
  | string
  | {
      target?: string;
      summary?: string;
      error?: string;
      error_code?: string;
    };

export interface GuidedOnboardingRollbackResult {
  status?: string;
  reverted?: GuidedOnboardingRollbackItem[];
  failed?: GuidedOnboardingRollbackItem[];
  manual_cleanup_steps?: GuidedOnboardingManualCleanupStep[];
}

export interface GuidedOnboardingSession {
  id: string;
  platform: GuidedOnboardingPlatform | string | null;
  shopify_mode: GuidedOnboardingShopifyMode | string | null;
  environment: string;
  store_url: string | null;
  state: string;
  current_step: number | string;
  consecutive_failures: number;
  ownership_verified: boolean;
  testnet_tx_id: string | null;
  pending_approval: GuidedOnboardingPendingApproval | null;
  rollback_available: boolean;
  handoff_reference_id: string | null;
  action_log: GuidedOnboardingActionLogEntry[];
  pairing_code?: string | null;
  pairing_code_expires_at?: string | null;
  rollback_result?: GuidedOnboardingRollbackResult | null;
  reverted?: GuidedOnboardingRollbackItem[];
  failed?: GuidedOnboardingRollbackItem[];
  manual_cleanup_steps?: GuidedOnboardingManualCleanupStep[];
}

export interface NormalizedRollbackSummary {
  visible: boolean;
  isPartial: boolean;
  status: string;
  reverted: Array<{ target: string; detail: string }>;
  failed: Array<{ target: string; detail: string }>;
  manualCleanupSteps: GuidedOnboardingManualCleanupStep[];
}

export const GUIDED_ONBOARDING_STEPS: readonly { number: GuidedOnboardingStepNumber; title: string; shortTitle: string }[] = [
  { number: 1, title: "Store URL & Recon", shortTitle: "Recon" },
  { number: 2, title: "Verify Ownership", shortTitle: "Ownership" },
  { number: 3, title: "Stage Testnet Config", shortTitle: "Testnet Config" },
  { number: 4, title: "Testnet Payment Check", shortTitle: "Payment Check" },
  { number: 5, title: "Go Live (Mainnet)", shortTitle: "Go Live" },
] as const;

const SESSION_ID_RE = /^[A-Za-z0-9_-]{1,128}$/;

/** Validates a guided onboarding session identifier and rejects path traversal or unsafe characters. */
export function isValidOnboardingSessionId(value: string): boolean {
  if (typeof value !== "string") return false;
  if (!SESSION_ID_RE.test(value)) return false;
  if (value.includes("..")) return false;
  return true;
}

export function isValidOnboardingAction(value: string): value is GuidedOnboardingAction {
  return (GUIDED_ONBOARDING_ACTIONS as readonly string[]).includes(value);
}

/** Fails closed to { enabled: false } whenever the config response is missing or malformed. */
export function normalizeOnboardingConfig(raw: unknown): GuidedOnboardingConfig {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return { enabled: false };
  }
  const record = raw as Record<string, unknown>;
  const enabled = record.enabled === true;
  const platforms = Array.isArray(record.platforms)
    ? record.platforms.filter((item): item is string => typeof item === "string" && item.trim().length > 0)
    : undefined;
  return platforms ? { enabled, platforms } : { enabled };
}

export function isHaltedForHumanHandoff(session: Pick<GuidedOnboardingSession, "state"> | null | undefined): boolean {
  return session?.state === "halted_human_handoff";
}

export function isSessionCompleted(session: Pick<GuidedOnboardingSession, "state"> | null | undefined): boolean {
  return session?.state === "completed";
}

export function canMutateWizard(session: Pick<GuidedOnboardingSession, "state"> | null | undefined): boolean {
  return Boolean(session) && !isHaltedForHumanHandoff(session);
}

export function canPromoteToMainnet(
  session: Pick<GuidedOnboardingSession, "state" | "testnet_tx_id"> | null | undefined,
): boolean {
  return canMutateWizard(session) && Boolean(session?.testnet_tx_id && session.testnet_tx_id.trim().length > 0);
}

export function resolveCurrentStep(
  session: Pick<GuidedOnboardingSession, "current_step" | "state">,
): GuidedOnboardingStepNumber {
  const rawStep = session.current_step;
  if (typeof rawStep === "number" && Number.isInteger(rawStep) && rawStep >= 1 && rawStep <= 5) {
    return rawStep as GuidedOnboardingStepNumber;
  }
  if (typeof rawStep === "string") {
    const trimmed = rawStep.trim().toLowerCase();
    const numeric = Number(trimmed);
    if (Number.isInteger(numeric) && numeric >= 1 && numeric <= 5) {
      return numeric as GuidedOnboardingStepNumber;
    }
    if (trimmed === "recon" || trimmed === "store_url" || trimmed === "step_1") return 1;
    if (trimmed === "verify_ownership" || trimmed === "verify-ownership" || trimmed === "ownership" || trimmed === "step_2") return 2;
    if (trimmed === "stage_testnet" || trimmed === "stage-testnet" || trimmed === "apply" || trimmed === "testnet_config" || trimmed === "step_3") return 3;
    if (trimmed === "verify_testnet" || trimmed === "verify-testnet" || trimmed === "payment_check" || trimmed === "step_4") return 4;
    if (trimmed === "promote" || trimmed === "go_live" || trimmed === "go-live" || trimmed === "mainnet" || trimmed === "completed" || trimmed === "step_5") return 5;
  }

  switch (session.state) {
    case "recon_complete":
    case "awaiting_plugin_install":
      return 2;
    case "ownership_verified":
      return 3;
    case "staged_testnet":
      return 4;
    case "testnet_verified":
    case "completed":
      return 5;
    default:
      return 1;
  }
}

/** Normalizes a Gateway HTTP 428 approval response or session.pending_approval payload. */
export function parsePendingApproval(raw: unknown): GuidedOnboardingPendingApproval | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const record = raw as Record<string, unknown>;
  const approvalToken = typeof record.approval_token === "string" ? record.approval_token.trim() : "";
  const stepKey = typeof record.step_key === "string" ? record.step_key.trim() : "";
  const targetAction = record.target_action === "promote" ? "promote" : record.target_action === "apply" ? "apply" : null;
  if (!approvalToken || !stepKey || !targetAction) return null;

  const payloadSha256 = typeof record.payload_sha256 === "string" ? record.payload_sha256.trim() : "";
  const expiresAt = typeof record.expires_at === "string" ? record.expires_at : "";
  const requestBody =
    record.request_body && typeof record.request_body === "object" && !Array.isArray(record.request_body)
      ? (record.request_body as Record<string, unknown>)
      : {};
  const actionPreview =
    typeof record.action_preview === "string" ||
    (record.action_preview && typeof record.action_preview === "object" && !Array.isArray(record.action_preview))
      ? (record.action_preview as string | Record<string, unknown>)
      : null;

  return {
    approval_required: record.approval_required === true,
    approval_token: approvalToken,
    step_key: stepKey,
    target_action: targetAction,
    payload_sha256: payloadSha256,
    expires_at: expiresAt,
    diff_before: record.diff_before ?? null,
    diff_after: record.diff_after ?? null,
    action_preview: actionPreview,
    request_body: requestBody,
  };
}

/** Builds the target action and request body preserving request_body so server payload_sha256 matches. */
export function buildApprovalSubmission(
  pending: GuidedOnboardingPendingApproval | null | undefined,
): { targetAction: "apply" | "promote"; body: Record<string, unknown> } | null {
  if (!pending) return null;
  const approvalToken = typeof pending.approval_token === "string" ? pending.approval_token.trim() : "";
  const targetAction = pending.target_action === "promote" ? "promote" : pending.target_action === "apply" ? "apply" : null;
  if (!approvalToken || !targetAction) return null;
  const baseBody =
    pending.request_body && typeof pending.request_body === "object" && !Array.isArray(pending.request_body)
      ? pending.request_body
      : {};
  return {
    targetAction,
    body: {
      ...baseBody,
      approval_token: approvalToken,
    },
  };
}

function normalizeRollbackItems(
  items: GuidedOnboardingRollbackItem[] | undefined,
  mode: "reverted" | "failed",
): Array<{ target: string; detail: string }> {
  if (!Array.isArray(items)) return [];
  const out: Array<{ target: string; detail: string }> = [];
  for (const item of items) {
    if (typeof item === "string" && item.trim()) {
      out.push({ target: item.trim(), detail: "" });
      continue;
    }
    if (item && typeof item === "object") {
      const target = typeof item.target === "string" && item.target.trim() ? item.target.trim() : "Configuration item";
      const detail =
        mode === "reverted"
          ? typeof item.summary === "string"
            ? item.summary.trim()
            : ""
          : [item.error, item.error_code].filter((v): v is string => typeof v === "string" && v.trim().length > 0).join(" ");
      out.push({ target, detail });
    }
  }
  return out;
}

function normalizeCleanupSteps(steps: GuidedOnboardingManualCleanupStep[] | undefined): GuidedOnboardingManualCleanupStep[] {
  if (!Array.isArray(steps)) return [];
  return steps
    .filter((step): step is GuidedOnboardingManualCleanupStep => Boolean(step && typeof step === "object"))
    .map((step) => ({
      target: typeof step.target === "string" && step.target.trim() ? step.target.trim() : "Store setting",
      instruction: typeof step.instruction === "string" ? step.instruction.trim() : "",
    }))
    .filter((step) => step.instruction.length > 0);
}

/** Normalizes both nested rollback_result and top-level rollback fields into one view model. */
export function extractRollbackSummary(
  session: Pick<GuidedOnboardingSession, "state" | "rollback_result" | "reverted" | "failed" | "manual_cleanup_steps"> | null | undefined,
  lastRollback?: GuidedOnboardingRollbackResult | null,
): NormalizedRollbackSummary {
  const source = lastRollback ?? session?.rollback_result ?? null;
  const reverted = normalizeRollbackItems(source?.reverted ?? session?.reverted, "reverted");
  const failed = normalizeRollbackItems(source?.failed ?? session?.failed, "failed");
  const manualCleanupSteps = normalizeCleanupSteps(source?.manual_cleanup_steps ?? session?.manual_cleanup_steps);
  const rawStatus = source?.status ?? (session?.state === "partial_rollback" || session?.state === "rolled_back" ? session.state : "");
  const isPartial =
    rawStatus === "partial_rollback" ||
    session?.state === "partial_rollback" ||
    failed.length > 0 ||
    manualCleanupSteps.length > 0;
  const visible =
    Boolean(source) ||
    session?.state === "partial_rollback" ||
    session?.state === "rolled_back" ||
    reverted.length > 0 ||
    failed.length > 0 ||
    manualCleanupSteps.length > 0;

  return {
    visible,
    isPartial,
    status: rawStatus || (isPartial ? "partial_rollback" : "rolled_back"),
    reverted,
    failed,
    manualCleanupSteps,
  };
}

export function formatDiffValue(value: unknown): string {
  if (value === null || value === undefined) return "None";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

export function formatPairingCountdown(expiresAt: string | null | undefined, nowMs = Date.now()): string | null {
  if (!expiresAt) return null;
  const targetMs = Date.parse(expiresAt);
  if (!Number.isFinite(targetMs)) return null;
  const remainingSec = Math.max(0, Math.floor((targetMs - nowMs) / 1000));
  if (remainingSec === 0) return "Expired";
  const mins = Math.floor(remainingSec / 60);
  const secs = remainingSec % 60;
  return `${mins}m ${String(secs).padStart(2, "0")}s remaining`;
}

export function appendActionLogEntry(
  entries: GuidedOnboardingActionLogEntry[],
  entry: GuidedOnboardingActionLogEntry,
): GuidedOnboardingActionLogEntry[] {
  if (entries.some((item) => item.seq === entry.seq)) return entries;
  return [...entries, entry].sort((a, b) => a.seq - b.seq);
}

export function mergeSessionUpdate(
  current: GuidedOnboardingSession | null,
  incoming: Partial<GuidedOnboardingSession> | null | undefined,
): GuidedOnboardingSession | null {
  if (!incoming || typeof incoming !== "object") return current;
  const normalizedPending =
    incoming.pending_approval !== undefined
      ? parsePendingApproval(incoming.pending_approval)
      : current?.pending_approval ?? null;

  if (!current) {
    if (typeof incoming.id !== "string") return null;
    return {
      id: incoming.id,
      platform: incoming.platform ?? null,
      shopify_mode: incoming.shopify_mode ?? null,
      environment: incoming.environment ?? "testnet",
      store_url: incoming.store_url ?? null,
      state: incoming.state ?? "created",
      current_step: incoming.current_step ?? 1,
      consecutive_failures: typeof incoming.consecutive_failures === "number" ? incoming.consecutive_failures : 0,
      ownership_verified: Boolean(incoming.ownership_verified),
      testnet_tx_id: incoming.testnet_tx_id ?? null,
      pending_approval: normalizedPending,
      rollback_available: Boolean(incoming.rollback_available),
      handoff_reference_id: incoming.handoff_reference_id ?? null,
      action_log: Array.isArray(incoming.action_log) ? incoming.action_log : [],
      pairing_code: incoming.pairing_code ?? null,
      pairing_code_expires_at: incoming.pairing_code_expires_at ?? null,
      rollback_result: incoming.rollback_result ?? null,
      reverted: incoming.reverted,
      failed: incoming.failed,
      manual_cleanup_steps: incoming.manual_cleanup_steps,
    };
  }
  return {
    ...current,
    ...incoming,
    pending_approval: normalizedPending,
    action_log: Array.isArray(incoming.action_log) ? incoming.action_log : current.action_log,
  };
}

export interface GuidedOnboardingShopifyOAuthParams {
  code: string;
  state: string;
  shop?: string;
  hmac?: string;
  timestamp?: string;
  host?: string;
}

export interface GuidedOnboardingShopifyOAuthVerifyPayload {
  method: "oauth";
  code: string;
  state: string;
  shop?: string;
  hmac?: string;
  timestamp?: string;
  host?: string;
}

/** Builds the Shopify Partner Bridge OAuth verify-ownership payload preserving full HMAC callback params. */
export function buildShopifyOAuthVerifyPayload(
  params: GuidedOnboardingShopifyOAuthParams,
): GuidedOnboardingShopifyOAuthVerifyPayload {
  const payload: GuidedOnboardingShopifyOAuthVerifyPayload = {
    method: "oauth",
    code: params.code.trim(),
    state: params.state.trim(),
  };
  const shop = params.shop?.trim();
  const hmac = params.hmac?.trim();
  const timestamp = params.timestamp?.trim();
  const host = params.host?.trim();
  if (shop) payload.shop = shop;
  if (hmac) payload.hmac = hmac;
  if (timestamp) payload.timestamp = timestamp;
  if (host) payload.host = host;
  return payload;
}

const TERMINAL_SESSION_STATES = new Set([
  "completed",
  "rolled_back",
  "partial_rollback",
  "halted_human_handoff",
]);

/**
 * Returns true when an SSE "end" event should trigger a clean reconnect
 * (explicit reconnect: true OR session state is still non-terminal).
 */
export function shouldReconnectAfterStreamEnd(
  payload: { state?: unknown; reconnect?: unknown } | null | undefined,
  currentState?: string | null,
): boolean {
  if (payload?.reconnect === true) return true;
  const effectiveState =
    typeof payload?.state === "string" && payload.state.trim()
      ? payload.state.trim()
      : (currentState ?? "").trim();
  return !TERMINAL_SESSION_STATES.has(effectiveState);
}


// ---- Guided Store Setup sign in return paths -------------------------------------------------------------

export const GUIDED_SETUP_DRAFT_STORAGE_KEY = "kasgate.guided_store_setup.draft";
export const GUIDED_SETUP_START_PATH = "/onboarding/assistant";

export interface GuidedSetupDraft {
  platform: GuidedOnboardingPlatform;
  shopify_mode: GuidedOnboardingShopifyMode;
  store_url: string;
}

export function normalizeGuidedPlatform(value: unknown): GuidedOnboardingPlatform {
  return typeof value === "string" && value.trim().toLowerCase() === "shopify" ? "shopify" : "woocommerce";
}

export function normalizeGuidedShopifyMode(value: unknown): GuidedOnboardingShopifyMode {
  return typeof value === "string" && value.trim().toLowerCase() === "partner_bridge" ? "partner_bridge" : "pay_link";
}

/** Keeps a typed store URL only when it is short and free of control characters or markup. */
export function sanitizeGuidedStoreUrl(value: unknown): string {
  if (typeof value !== "string") return "";
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > 2048) return "";
  if (/[\u0000-\u001f\u007f<>"'`\\]/.test(trimmed)) return "";
  return trimmed;
}

export function normalizeGuidedSetupDraft(input: { platform?: unknown; shopify_mode?: unknown; store_url?: unknown } | null | undefined): GuidedSetupDraft {
  return {
    platform: normalizeGuidedPlatform(input?.platform),
    shopify_mode: normalizeGuidedShopifyMode(input?.shopify_mode),
    store_url: sanitizeGuidedStoreUrl(input?.store_url),
  };
}

function draftQuery(draft: GuidedSetupDraft): URLSearchParams {
  const params = new URLSearchParams();
  params.set("platform", draft.platform);
  if (draft.platform === "shopify") params.set("shopify_mode", draft.shopify_mode);
  if (draft.store_url) params.set("store_url", draft.store_url);
  return params;
}

/** /onboarding/assistant with the chosen platform, Shopify mode, and typed store URL prefilled. */
export function buildGuidedAssistantPath(input: Partial<GuidedSetupDraft> | null | undefined): string {
  return GUIDED_SETUP_START_PATH + "?" + draftQuery(normalizeGuidedSetupDraft(input)).toString();
}

/** Existing merchant sign in that returns straight to Guided Store Setup. */
export function buildGuidedSignInPath(input: Partial<GuidedSetupDraft> | null | undefined): string {
  return "/login?next=" + encodeURIComponent(buildGuidedAssistantPath(input));
}

/** Free merchant account creation that returns straight to Guided Store Setup. */
export function buildGuidedCreateAccountPath(input: Partial<GuidedSetupDraft> | null | undefined): string {
  return "/onboarding?path=store&next=guided&" + draftQuery(normalizeGuidedSetupDraft(input)).toString();
}

type SearchLike = string | URLSearchParams | Record<string, string | string[] | undefined> | null | undefined;

function toSearchParams(search: SearchLike): URLSearchParams {
  if (!search) return new URLSearchParams();
  if (typeof search === "string") return new URLSearchParams(search.startsWith("?") ? search.slice(1) : search);
  if (search instanceof URLSearchParams) return search;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(search)) {
    if (typeof value === "string") params.set(key, value);
  }
  return params;
}

export function readGuidedSetupDraftFromSearch(search: SearchLike): GuidedSetupDraft {
  const params = toSearchParams(search);
  return normalizeGuidedSetupDraft({
    platform: params.get("platform"),
    shopify_mode: params.get("shopify_mode"),
    store_url: params.get("store_url"),
  });
}

export function hasGuidedSetupDraftInSearch(search: SearchLike): boolean {
  const params = toSearchParams(search);
  return params.has("platform") || params.has("shopify_mode") || params.has("store_url");
}

/**
 * Resolves the Guided Store Setup return path from /onboarding?next=guided... or
 * /login?next=guided... (with platform, shopify_mode, store_url alongside), or null when next is not guided.
 */
export function guidedReturnPathFromNextGuided(search: SearchLike): string | null {
  const params = toSearchParams(search);
  if (params.get("next") !== "guided") return null;
  return buildGuidedAssistantPath(readGuidedSetupDraftFromSearch(params));
}

/**
 * Accepts only a same origin relative path on /onboarding/assistant (optionally with a plain query string).
 * Rejects absolute URLs, protocol relative URLs, backslashes, dot segments, fragments, and any other path.
 */
export function safeGuidedReturnPath(value: string | null | undefined): string | null {
  if (typeof value !== "string" || !value) return null;
  if (value.includes("..") || value.includes("\\") || value.startsWith("//")) return null;
  const qIndex = value.indexOf("?");
  const path = qIndex === -1 ? value : value.slice(0, qIndex);
  const query = qIndex === -1 ? null : value.slice(qIndex + 1);
  if (path !== GUIDED_SETUP_START_PATH) return null;
  if (query !== null && !/^[A-Za-z0-9\-._~=&%]*$/.test(query)) return null;
  if (query === null) return GUIDED_SETUP_START_PATH;
  return buildGuidedAssistantPath(readGuidedSetupDraftFromSearch(query));
}

/**
 * Post sign in destination for /login: honors next=guided and a safe next=/onboarding/assistant... path,
 * otherwise falls back to the provided default.
 */
export function resolveGuidedLoginReturn(search: SearchLike, fallback: string): string {
  const params = toSearchParams(search);
  const fromGuided = guidedReturnPathFromNextGuided(params);
  if (fromGuided) return fromGuided;
  const next = params.get("next") ?? params.get("returnTo");
  return safeGuidedReturnPath(next) ?? fallback;
}

export function serializeGuidedSetupDraft(draft: Partial<GuidedSetupDraft> | null | undefined): string {
  return JSON.stringify(normalizeGuidedSetupDraft(draft));
}

export function parseGuidedSetupDraft(raw: string | null | undefined): GuidedSetupDraft | null {
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object") return null;
    return normalizeGuidedSetupDraft(parsed as Record<string, unknown>);
  } catch {
    return null;
  }
}
