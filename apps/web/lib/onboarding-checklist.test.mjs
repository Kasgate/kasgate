import assert from "node:assert/strict";
import test from "node:test";
import {
  computeGuidedOnboarding,
  guidedOnboardingStorageKey,
  parseStoredOnboardingPrefs,
  serializeStoredOnboardingPrefs,
} from "./onboarding-checklist.ts";

test("shows checklist for a brand new merchant with 0 pay links, 0 endpoints, and no payout address", () => {
  const state = computeGuidedOnboarding({
    chosenPath: null,
    payoutConfigured: false,
    payLinksCount: 0,
    endpointsCount: 0,
    dismissed: false,
  });
  assert.equal(state.visible, true);
  assert.equal(state.allDone, false);
  assert.equal(state.completedCount, 0);
  assert.equal(state.totalCount, 3);
  assert.deepEqual(
    state.steps.map((s) => s.done),
    [false, false, false],
  );
  assert.equal(state.steps[1].targetHash, "#dash-payout");
  assert.equal(state.steps[2].targetHash, "#dash-pay");
});

test("choosing Store or API path marks step 1 complete and tailors step 3 target tab", () => {
  const storeState = computeGuidedOnboarding({
    chosenPath: "store",
    payoutConfigured: false,
    payLinksCount: 0,
    endpointsCount: 0,
    dismissed: false,
  });
  assert.equal(storeState.steps[0].done, true);
  assert.equal(storeState.completedCount, 1);
  assert.equal(storeState.steps[2].targetHash, "#dash-pay");

  const apiState = computeGuidedOnboarding({
    chosenPath: "api",
    payoutConfigured: true,
    payLinksCount: 0,
    endpointsCount: 0,
    dismissed: false,
  });
  assert.equal(apiState.steps[0].done, true);
  assert.equal(apiState.steps[1].done, true);
  assert.equal(apiState.steps[2].done, false);
  assert.equal(apiState.completedCount, 2);
  assert.equal(apiState.steps[2].targetHash, "#dash-endpoints");
});

test("hides checklist automatically once all 3 steps are done or when dismissed", () => {
  const doneStore = computeGuidedOnboarding({
    chosenPath: "store",
    payoutConfigured: true,
    payLinksCount: 1,
    endpointsCount: 0,
    dismissed: false,
  });
  assert.equal(doneStore.allDone, true);
  assert.equal(doneStore.visible, false);

  const doneApi = computeGuidedOnboarding({
    chosenPath: "api",
    payoutConfigured: true,
    payLinksCount: 0,
    endpointsCount: 2,
    dismissed: false,
  });
  assert.equal(doneApi.allDone, true);
  assert.equal(doneApi.visible, false);

  const dismissed = computeGuidedOnboarding({
    chosenPath: null,
    payoutConfigured: false,
    payLinksCount: 0,
    endpointsCount: 0,
    dismissed: true,
  });
  assert.equal(dismissed.visible, false);
});

test("storage key and preference serialization handle bad input safely", () => {
  assert.equal(guidedOnboardingStorageKey("m_123"), "kasgate_guided_onboarding_v1_m_123");
  assert.equal(guidedOnboardingStorageKey(null), "kasgate_guided_onboarding_v1");

  const raw = serializeStoredOnboardingPrefs({ dismissed: false, chosenPath: "api" });
  assert.deepEqual(parseStoredOnboardingPrefs(raw), { dismissed: false, chosenPath: "api" });
  assert.deepEqual(parseStoredOnboardingPrefs("not-json"), { dismissed: false, chosenPath: null });
  assert.deepEqual(parseStoredOnboardingPrefs(null), { dismissed: false, chosenPath: null });
});
