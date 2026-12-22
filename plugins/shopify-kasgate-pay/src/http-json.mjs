/**
 * Minimal HTTPS JSON client with SSRF guards, timeouts, no redirects and a response size cap.
 */

import { normalizeHttpsBaseUrl, resolvesToPublicAddresses } from "./net-guard.mjs";

export const MAX_RESPONSE_BYTES = 262144;

export class UpstreamError extends Error {
  constructor(code, status = 0) {
    super(code);
    this.name = "UpstreamError";
    this.code = code;
    this.status = status;
  }
}

async function readCapped(response, max) {
  if (!response.body) return Buffer.alloc(0);
  const reader = response.body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > max) {
      await reader.cancel().catch(() => {});
      throw new UpstreamError("response_too_large", response.status);
    }
    chunks.push(Buffer.from(value));
  }
  return Buffer.concat(chunks);
}

/**
 * POST/GET JSON to `baseUrl + path`. Resolves to { status, data } for any HTTP status; throws UpstreamError
 * with a sanitised code (never the URL, headers or credentials) on transport failures.
 */
export async function requestJson({ baseUrl, path, method = "POST", headers = {}, body, timeoutMs = 15000, fetchImpl = fetch, resolver, allowLoopback = false }) {
  let base = normalizeHttpsBaseUrl(baseUrl);
  if (!base && allowLoopback) {
    try {
      const u = new URL(baseUrl);
      if (u.protocol === "http:" && ["127.0.0.1", "localhost", "[::1]"].includes(u.hostname) && !u.username && !u.password) {
        base = u.origin;
      }
    } catch {
      base = null;
    }
  }
  if (!base) throw new UpstreamError("unsafe_upstream_url");
  const url = new URL(base + path);
  if (!allowLoopback || url.protocol !== "http:") {
    const ok = await resolvesToPublicAddresses(url.hostname, resolver);
    if (!ok) throw new UpstreamError("unsafe_upstream_address");
  }
  let response;
  try {
    response = await fetchImpl(url, {
      method,
      headers: { Accept: "application/json", ...(body !== undefined ? { "Content-Type": "application/json" } : {}), ...headers },
      body: body !== undefined ? JSON.stringify(body) : undefined,
      redirect: "error",
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (err) {
    const timedOut = err && (err.name === "TimeoutError" || err.name === "AbortError");
    throw new UpstreamError(timedOut ? "upstream_timeout" : "upstream_unreachable");
  }
  let buf;
  try {
    buf = await readCapped(response, MAX_RESPONSE_BYTES);
  } catch (err) {
    if (err instanceof UpstreamError) throw err;
    throw new UpstreamError("upstream_read_failed", response.status);
  }
  let data = null;
  if (buf.length) {
    try {
      data = JSON.parse(buf.toString("utf8"));
    } catch {
      data = null;
    }
  }
  return { status: response.status, data };
}
