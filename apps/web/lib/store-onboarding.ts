/**
 * Destination for merchant signup CTAs on public pages.
 * Signed out visitors land on onboarding with the store path preselected instead of a sign in wall.
 * Signed in merchants keep their dashboard deep links.
 */
export const STORE_ONBOARDING_PATH = "/onboarding?path=store";

export function merchantCtaHref(signedIn: boolean, dashboardHref: string): string {
  return signedIn ? dashboardHref : STORE_ONBOARDING_PATH;
}

/** Reads the optional ?path= query on /onboarding. Anything other than "api" selects the store path. */
export function onboardingPathFromQuery(raw: string | string[] | undefined): "store" | "api" {
  const value = Array.isArray(raw) ? raw[0] : raw;
  return typeof value === "string" && value.trim().toLowerCase() === "api" ? "api" : "store";
}
