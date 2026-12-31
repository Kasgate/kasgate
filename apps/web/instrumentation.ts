/**
 * Next.js writes its own Vary header on rendered app pages (the RSC router headers), which replaces any Vary set by
 * next.config headers or middleware. Docs pages negotiate on Accept (HTML or Markdown), so shared caches must see
 * Accept in Vary on the HTML response too. This hook wraps the Node response header writers and adds Accept to Vary
 * for /docs and /docs/* responses whenever a later write would otherwise drop it.
 */

import { ORIGINAL_REQUEST, captureRequest, apiCacheValue, enforcePrivateValue, forcedPrivateCache, isApiPath, pathnameOf, type CacheRequest } from "./lib/final-response-cache";

type HeaderValue = number | string | readonly string[];

interface MinimalResponse {
  req?: { url?: string };
  getHeader(name: string): HeaderValue | undefined;
}

interface HeaderWriter {
  (this: MinimalResponse, name: string, value: HeaderValue): unknown;
}

const PATCHED = Symbol.for("kasgate.docsVaryAcceptPatched");

function isDocsPath(url: string | undefined): boolean {
  if (!url) return false;
  const path = url.split("?")[0] ?? "";
  return path === "/docs" || path === "/docs/" || path.startsWith("/docs/");
}

function varyTokens(value: HeaderValue | undefined): string[] {
  if (value === undefined) return [];
  const parts = Array.isArray(value) ? value.map(String) : [String(value)];
  return parts
    .flatMap((part) => part.split(","))
    .map((token) => token.trim())
    .filter((token) => token.length > 0);
}

function withAccept(value: HeaderValue): string {
  const tokens = varyTokens(value);
  if (!tokens.some((token) => token.toLowerCase() === "accept")) tokens.push("Accept");
  return tokens.join(", ");
}

function captureOriginalUrl(req: CacheRequest): string {
  return req[ORIGINAL_REQUEST]?.url ?? req.url ?? "/";
}

export async function register(): Promise<void> {
  if (process.env.NEXT_RUNTIME !== "nodejs") return;
  const http = (await import(/* webpackIgnore: true */ "node:http")) as typeof import("node:http");
  const proto = http.ServerResponse.prototype as unknown as Record<string | symbol, unknown>;
  if (proto[PATCHED]) return;
  proto[PATCHED] = true;

  type EventServer = { emit: (...args: unknown[]) => unknown };
  const serverProto = http.Server.prototype as unknown as EventServer;
  const originalEmit = serverProto.emit;
  serverProto.emit = function (this: unknown, ...args: unknown[]) {
    if (args[0] === "request" && args[1]) {
      captureRequest(args[1] as CacheRequest);
    }
    return originalEmit.apply(this, args);
  };

  interface FinalResponse {
    req?: CacheRequest;
    headersSent?: boolean;
    getHeader(name: string): HeaderValue | undefined;
    setHeader(name: string, value: unknown): unknown;
  }
  type WriteHead = (this: FinalResponse, statusCode: number, arg1?: unknown, arg2?: unknown) => unknown;
  const originalWriteHead = proto.writeHead as WriteHead;
  proto.writeHead = function (this: FinalResponse, statusCode: number, arg1?: unknown, arg2?: unknown) {
    const req = this.req;
    if (this.headersSent) {
      return originalWriteHead.call(this, statusCode, arg1, arg2);
    }
    const api = req !== undefined && isApiPath(pathnameOf(captureOriginalUrl(req)));

    const hasReason = typeof arg1 === "string";
    const extra = hasReason ? arg2 : arg1;
    const explicit = new Map<string, HeaderValue>();
    const collect = (name: unknown, value: unknown) => {
      if (name && value !== undefined) explicit.set(String(name).toLowerCase(), value as HeaderValue);
    };
    if (Array.isArray(extra)) {
      if (extra.length > 0 && Array.isArray(extra[0])) {
        for (const pair of extra as unknown[][]) collect(pair[0], pair[1]);
      } else {
        for (let i = 0; i < extra.length; i += 2) collect(extra[i], extra[i + 1]);
      }
    } else if (extra && typeof extra === "object") {
      for (const [name, value] of Object.entries(extra)) collect(name, value);
    }
    const getHeader = (name: string): HeaderValue | undefined =>
      explicit.has(name) ? explicit.get(name) : this.getHeader(name);

    const currentCache = getHeader("cache-control");
    const apiValue = api ? apiCacheValue(currentCache) : undefined;
    if (api ? apiValue === currentCache : !forcedPrivateCache(req, statusCode, getHeader)) {
      return originalWriteHead.call(this, statusCode, arg1, arg2);
    }

    const value = api && apiValue !== undefined ? apiValue : enforcePrivateValue(getHeader("cache-control"));
    if (extra && typeof extra === "object") {
      if (Array.isArray(extra)) {
        const pairs: unknown[] = [];
        if (extra.length > 0 && Array.isArray(extra[0])) {
          for (const pair of extra as unknown[][]) pairs.push(pair[0], pair[1]);
        } else {
          pairs.push(...extra);
        }
        const filtered: unknown[] = [];
        for (let i = 0; i < pairs.length; i += 2) {
          if (String(pairs[i]).toLowerCase() !== "cache-control") filtered.push(pairs[i], pairs[i + 1]);
        }
        filtered.push("Cache-Control", value);
        return originalWriteHead.call(this, statusCode, hasReason ? arg1 : filtered, hasReason ? filtered : undefined);
      }
      const filtered: Record<string, unknown> = {};
      for (const [name, entry] of Object.entries(extra)) {
        if (name.toLowerCase() !== "cache-control") filtered[name] = entry;
      }
      filtered["Cache-Control"] = value;
      return originalWriteHead.call(this, statusCode, hasReason ? arg1 : filtered, hasReason ? filtered : undefined);
    }
    this.setHeader("Cache-Control", value);
    return originalWriteHead.call(this, statusCode, arg1, arg2);
  };
  for (const method of ["setHeader", "appendHeader"] as const) {
    const original = proto[method] as HeaderWriter | undefined;
    if (typeof original !== "function") continue;
    proto[method] = function (this: MinimalResponse, name: string, value: HeaderValue) {
      if (typeof name === "string" && name.toLowerCase() === "vary" && isDocsPath(this.req?.url)) {
        return original.call(this, name, withAccept(value));
      }
      return original.call(this, name, value);
    } satisfies HeaderWriter;
  }
}
