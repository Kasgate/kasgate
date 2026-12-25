/**
 * Pure state and visibility helpers for the guided two minute onboarding checklist on /dashboard.
 */

export type OnboardingPath = "store" | "api";

export interface GuidedOnboardingInput {
  chosenPath: OnboardingPath | null;
  payoutConfigured: boolean;
  /** Merchant Kaspa receive address, when saved. */
  kaspaAddress?: string | null;
  /** Stablecoin (or other) settlement address saved in Payout Setup, when saved. */
  settlementAddress?: string | null;
  payLinksCount: number;
  endpointsCount: number;
  dismissed: boolean;
}

export interface GuidedOnboardingStep {
  id: "choose-path" | "save-payout" | "create-first";
  stepNumber: 1 | 2 | 3;
  title: string;
  description: string;
  done: boolean;
  actionLabel: string;
  targetHash: string;
}

export interface GuidedOnboardingState {
  visible: boolean;
  allDone: boolean;
  completedCount: number;
  totalCount: 3;
  chosenPath: OnboardingPath | null;
  steps: [GuidedOnboardingStep, GuidedOnboardingStep, GuidedOnboardingStep];
}

export function guidedOnboardingStorageKey(merchantId?: string | null): string {
  const clean = typeof merchantId === "string" ? merchantId.trim().replace(/[^A-Za-z0-9_-]/g, "") : "";
  return clean ? `kasgate_guided_onboarding_v1_${clean}` : "kasgate_guided_onboarding_v1";
}

export interface StoredOnboardingPrefs {
  dismissed: boolean;
  chosenPath: OnboardingPath | null;
}

export function parseStoredOnboardingPrefs(raw: string | null | undefined): StoredOnboardingPrefs {
  if (!raw) return { dismissed: false, chosenPath: null };
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return { dismissed: false, chosenPath: null };
    const obj = parsed as Record<string, unknown>;
    const chosenPath: OnboardingPath | null =
      obj.chosenPath === "store" || obj.chosenPath === "api" ? obj.chosenPath : null;
    return {
      dismissed: obj.dismissed === true,
      chosenPath,
    };
  } catch {
    return { dismissed: false, chosenPath: null };
  }
}

export function serializeStoredOnboardingPrefs(prefs: StoredOnboardingPrefs): string {
  return JSON.stringify({
    dismissed: prefs.dismissed === true,
    chosenPath: prefs.chosenPath === "store" || prefs.chosenPath === "api" ? prefs.chosenPath : null,
  });
}

/**
 * Reads merchant-specific onboarding prefs and falls back to the generic onboarding key
 * (set during /onboarding before the merchant ID is known) for chosenPath.
 */
export function resolveStoredOnboardingPrefs(
  merchantRaw: string | null | undefined,
  genericRaw: string | null | undefined,
): StoredOnboardingPrefs {
  const merchantPrefs = parseStoredOnboardingPrefs(merchantRaw);
  const genericPrefs = parseStoredOnboardingPrefs(genericRaw);
  return {
    dismissed: merchantPrefs.dismissed,
    chosenPath: merchantPrefs.chosenPath ?? genericPrefs.chosenPath,
  };
}

/**
 * Persists a chosen onboarding path ("store" or "api") to localStorage without clobbering dismissed state.
 */
export function persistOnboardingPathChoice(
  storage: Pick<Storage, "getItem" | "setItem"> | null | undefined,
  path: OnboardingPath,
  merchantId?: string | null,
): void {
  if (!storage) return;
  const keys = [guidedOnboardingStorageKey(null)];
  const merchantKey = guidedOnboardingStorageKey(merchantId);
  if (merchantKey !== keys[0]) keys.push(merchantKey);
  for (const key of keys) {
    try {
      const existing = parseStoredOnboardingPrefs(storage.getItem(key));
      storage.setItem(key, serializeStoredOnboardingPrefs({ dismissed: existing.dismissed, chosenPath: path }));
    } catch {
      /* ignore storage errors */
    }
  }
}

/**
 * Computes step completion and visibility for the guided onboarding checklist.
 *
 * Shown when the merchant has 0 pay links, 0 endpoints, OR no Kaspa receive address saved yet,
 * and hides automatically once all 3 steps are complete or the merchant dismisses it.
 */
function hasSavedAddress(value: string | null | undefined): boolean {
  return typeof value === "string" && value.trim().length > 0;
}

/**
 * Step 2 is complete when the merchant payout is configured, or when either a Kaspa receive
 * address or a Payout Setup settlement address is saved (non empty after trimming).
 */
export function isGuidedOnboardingPayoutSaved(
  input: Pick<GuidedOnboardingInput, "payoutConfigured" | "kaspaAddress" | "settlementAddress">,
): boolean {
  return (
    Boolean(input.payoutConfigured) ||
    hasSavedAddress(input.kaspaAddress) ||
    hasSavedAddress(input.settlementAddress)
  );
}

export function computeGuidedOnboarding(input: GuidedOnboardingInput): GuidedOnboardingState {
  const payLinksCount = Math.max(0, Math.floor(input.payLinksCount || 0));
  const endpointsCount = Math.max(0, Math.floor(input.endpointsCount || 0));
  const payoutConfigured = isGuidedOnboardingPayoutSaved(input);
  const chosenPath: OnboardingPath | null =
    input.chosenPath === "store" || input.chosenPath === "api" ? input.chosenPath : null;

  const hasAnyFirstAsset = payLinksCount > 0 || endpointsCount > 0;
  const step1Done = chosenPath !== null || hasAnyFirstAsset;
  const step2Done = payoutConfigured;
  const step3Done =
    chosenPath === "store"
      ? payLinksCount > 0
      : chosenPath === "api"
        ? endpointsCount > 0
        : hasAnyFirstAsset;

  const needsOnboarding = payLinksCount === 0 || endpointsCount === 0 || !payoutConfigured;

  const isApiPath = chosenPath === "api";
  const step3: GuidedOnboardingStep = isApiPath
    ? {
        id: "create-first",
        stepNumber: 3,
        title: "Create and test your first endpoint",
        description: step3Done
          ? "Your first pay per call endpoint is live on the gateway."
          : "Add an upstream URL, set a KAS price, and run your first paid or trial call.",
        done: step3Done,
        actionLabel: step3Done ? "View endpoints" : "Open 402 Endpoints",
        targetHash: "#dash-endpoints",
      }
    : {
        id: "create-first",
        stepNumber: 3,
        title: "Create and test your first pay link",
        description: step3Done
          ? "Your first checkout link is ready to share with customers."
          : "Create a hosted checkout link or POS code and open it to test the flow.",
        done: step3Done,
        actionLabel: step3Done ? "View pay links" : "Open Pay Links",
        targetHash: "#dash-pay",
      };

  const steps: [GuidedOnboardingStep, GuidedOnboardingStep, GuidedOnboardingStep] = [
    {
      id: "choose-path",
      stepNumber: 1,
      title: "Choose your path",
      description:
        chosenPath === "store"
          ? "Path selected: Store and Checkout."
          : chosenPath === "api"
            ? "Path selected: API and Agent."
            : "Pick Store / Checkout or API / Agent to tailor your setup steps.",
      done: step1Done,
      actionLabel: "Choose path",
      targetHash: "#dash-onboarding",
    },
    {
      id: "save-payout",
      stepNumber: 2,
      title: chosenPath === "store" ? "Save your payout address" : "Save your Kaspa receive address",
      description: step2Done
        ? "Your payout address is saved. Payments settle directly to your wallet."
        : chosenPath === "store"
          ? "Choose Kaspa (KAS), USDC on Base, or USDT on Base, BNB, or Solana in Payout Setup."
          : "Add your Kaspa address so every payment settles straight to your wallet.",
      done: step2Done,
      actionLabel: step2Done ? "Review payout" : "Set receive address",
      targetHash: "#dash-payout",
    },
    step3,
  ];

  const completedCount = steps.filter((s) => s.done).length;
  const allDone = completedCount === 3;
  const visible = !input.dismissed && !allDone && needsOnboarding;

  return {
    visible,
    allDone,
    completedCount,
    totalCount: 3,
    chosenPath,
    steps,
  };
}
