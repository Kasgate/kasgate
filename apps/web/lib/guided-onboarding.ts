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
  step_key: string;
  approval_token: string;
  payload_hash: string;
  expires_at: string;
  diff_before: unknown;
  diff_after: unknown;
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
  platform: "shopify" | "woocommerce" | string | null;
  shopify_mode: "mode_b" | "mode_a" | string | null;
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
    if (trimmed === "promote" || trimmed === "go_live" || trimmed === "go-live" || trimmed === "mainnet" || trimmed === "step_5") return 5;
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
    case "promoted_mainnet":
      return 5;
    default:
      return 1;
  }
}

export function buildApprovalPayload(
  pending: GuidedOnboardingPendingApproval | null | undefined,
): { step_key: string; approval_token: string } | null {
  if (!pending) return null;
  const stepKey = typeof pending.step_key === "string" ? pending.step_key.trim() : "";
  const approvalToken = typeof pending.approval_token === "string" ? pending.approval_token.trim() : "";
  if (!stepKey || !approvalToken) return null;
  return { step_key: stepKey, approval_token: approvalToken };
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

export function mergeSessionUpdate(
  current: GuidedOnboardingSession | null,
  incoming: Partial<GuidedOnboardingSession> | null | undefined,
): GuidedOnboardingSession | null {
  if (!incoming || typeof incoming !== "object") return current;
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
      pending_approval: incoming.pending_approval ?? null,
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
    action_log: Array.isArray(incoming.action_log) ? incoming.action_log : current.action_log,
  };
}
