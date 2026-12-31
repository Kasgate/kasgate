import { PRIVATE_CACHE, SESSION_DEPENDENT_PAGES } from "./edge-cache";

export const CLIENT_ROUTER_HEADERS = [
  "rsc",
  "next-router-prefetch",
  "next-router-state-tree",
  "next-router-segment-prefetch",
  "next-url",
] as const;

export type RequestHeaders = Record<string, string | string[] | undefined>;
export type OutgoingValue = number | string | readonly string[] | undefined;

export interface CacheRequest {
  url?: string;
  headers: RequestHeaders;
  method?: string;
  [ORIGINAL_REQUEST]?: OriginalRequest;
}

interface OriginalRequest {
  url: string;
  headers: RequestHeaders;
}

export const ORIGINAL_REQUEST = Symbol.for("kasgate.originalCacheRequest");

export function pathnameOf(url: string | undefined): string {
  let path = (url ?? "/").split("?")[0] || "/";
  try {
    path = decodeURIComponent(path);
  } catch {
    // Use the raw path when it contains invalid encoding.
  }
  path = path.replace(/\/+$/, "") || "/";
  return path.toLowerCase();
}

export function isApiPath(path: string): boolean {
  return path === "/api" || path.startsWith("/api/");
}

export function captureRequest(req: CacheRequest): void {
  req[ORIGINAL_REQUEST] = { url: req.url ?? "/", headers: { ...req.headers } };
  const path = pathnameOf(req.url);
  if (isApiPath(path)) return;
  // Next renders a prefetch as server HTML when RSC is absent, and its client router then references location.
  if (req.headers["next-router-prefetch"] !== undefined && req.headers["rsc"] !== "1") {
    delete req.headers["next-router-prefetch"];
  }
}

export function forcedPrivateCache(
  req: CacheRequest | undefined,
  status: number,
  responseHeader: (name: string) => OutgoingValue,
): boolean {
  if (!req) return status < 200 || status >= 300;
  const original = req[ORIGINAL_REQUEST];
  const path = pathnameOf(original?.url ?? req.url);
  if (isApiPath(path)) return false;

  if (status < 200 || status >= 300) return true;
  if (responseHeader("set-cookie")) return true;
  if (req.method && req.method !== "GET" && req.method !== "HEAD") return true;

  const headers = original?.headers ?? req.headers;
  if (headers.authorization !== undefined) return true;

  const currentPath = pathnameOf(req.url);
  const sessionPage =
    SESSION_DEPENDENT_PAGES.includes(path) ||
    SESSION_DEPENDENT_PAGES.includes(currentPath);
  if (sessionPage) {
    const cookies = [headers.cookie, req.headers.cookie].flat().filter(Boolean).join("; ");
    if (/kg_session/i.test(cookies)) return true;
  }

  const contentType = String(responseHeader("content-type") ?? "");
  if (contentType.toLowerCase().includes("text/x-component")) return true;
  if (
    (SESSION_DEPENDENT_PAGES.includes(path) || isHtml(contentType)) &&
    CLIENT_ROUTER_HEADERS.some((name) => headers[name] !== undefined || req.headers[name] !== undefined)
  ) {
    return true;
  }
  return false;
}

/** API responses are not stored unless the route deliberately publishes a shared cache policy. */
export function apiCacheValue(current: OutgoingValue): string {
  if (current === undefined) return "no-store";
  const value = Array.isArray(current) ? current.join(", ") : String(current);
  const directives = value.split(",").map((part) => part.trim().toLowerCase());
  if (directives.includes("no-store")) return value;
  if (
    !directives.includes("private") &&
    directives.some((part) => part === "public" || part.startsWith("s-maxage="))
  ) {
    return value;
  }
  // Streaming responses use no-transform to prevent intermediaries from buffering the stream.
  if (directives.includes("no-transform")) return "no-store, no-transform";
  return "no-store";
}

function isHtml(contentType: string): boolean {
  return contentType.toLowerCase().includes("text/html");
}

export function enforcePrivateValue(current: OutgoingValue): string {
  const value = Array.isArray(current) ? current.join(", ") : String(current ?? "");
  // Preserve an existing private policy, but never retain any shared caching directive.
  if (/no-store/i.test(value) && !/public|s-maxage|stale-while-revalidate/i.test(value)) return value;
  return PRIVATE_CACHE;
}
