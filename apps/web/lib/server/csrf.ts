/**
 * Same-origin CSRF checks for browser mutations.
 * Pure helper (no server-only import) so unit tests can exercise it directly.
 */

const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

function firstHeaderHost(value: string | null): string | null {
  if (!value) return null;
  const first = value.split(",")[0]?.trim().toLowerCase() ?? "";
  return first || null;
}

function hostFromUrl(raw: string | null | undefined): string | null {
  if (!raw) return null;
  try {
    return new URL(raw).host.toLowerCase();
  } catch {
    return null;
  }
}

/** True for route paths that MUST enforce strict Origin or Referer presence on browser mutations. */
export function isStrictCsrfPath(pathname: string): boolean {
  return (
    pathname.startsWith("/api/auth/") ||
    pathname === "/api/auth" ||
    pathname.startsWith("/api/merchants") ||
    pathname.startsWith("/api/merchant") ||
    pathname.startsWith("/api/payout") ||
    pathname === "/api/session"
  );
}

export interface CsrfCheckOptions {
  /** When true, require at least one valid same-origin Origin or Referer header on mutating methods. */
  strict?: boolean;
  /** Optional configured public SITE_URL whose host is also considered same-origin. */
  siteUrl?: string;
}

/**
 * Returns true if the request passes same-origin CSRF checks, false if it should be rejected with 403.
 *
 * - Safe methods (GET, HEAD, OPTIONS) always pass.
 * - If Origin is present, it MUST be a valid URL whose host matches an allowed host.
 * - Otherwise, if Referer is present, it MUST be a valid URL whose host matches an allowed host.
 * - When strict mode applies (explicitly or via path prefix /api/auth/*, /api/merchants*, /api/merchant*, /api/payout*),
 *   missing BOTH Origin and Referer is rejected.
 */
export function isSameOriginMutation(request: Request, options: CsrfCheckOptions = {}): boolean {
  if (!MUTATING_METHODS.has(request.method.toUpperCase())) return true;

  const allowedHosts = new Set<string>();
  // X-Forwarded-Host is client-controllable unless a trusted proxy strips it, so it is never trusted here.
  const directHost = firstHeaderHost(request.headers.get("host"));
  const requestHost = hostFromUrl(request.url);
  const siteHost = hostFromUrl(options.siteUrl);

  if (directHost) allowedHosts.add(directHost);
  if (requestHost) allowedHosts.add(requestHost);
  if (siteHost) allowedHosts.add(siteHost);

  let pathname = "";
  try {
    pathname = new URL(request.url).pathname;
  } catch {
    pathname = "";
  }
  const strict = options.strict === true || isStrictCsrfPath(pathname);

  const origin = request.headers.get("origin");
  if (origin !== null && origin.trim() !== "") {
    const originHost = hostFromUrl(origin.trim());
    return originHost !== null && allowedHosts.has(originHost);
  }

  const referer = request.headers.get("referer");
  if (referer !== null && referer.trim() !== "") {
    const refererHost = hostFromUrl(referer.trim());
    return refererHost !== null && allowedHosts.has(refererHost);
  }

  return !strict;
}
