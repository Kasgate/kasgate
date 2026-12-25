/** Strict input validation, SSRF/path-traversal guards, and secret redaction. */

import type { HttpMethod, NetworkName } from "./types.js";

const SLUG_RE = /^[a-z0-9][a-z0-9-]{0,63}$/;
const CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;
const ENCODED_TRAVERSAL_RE = /%(?:2e|2f|5c|00|0a|0d)/i;
const ALLOWED_METHODS: ReadonlySet<string> = new Set(["GET", "POST", "PUT", "DELETE"]);
const LOCALHOST_HOSTNAMES: ReadonlySet<string> = new Set(["localhost", "127.0.0.1", "[::1]", "::1"]);

const FORBIDDEN_REQUEST_HEADERS: ReadonlySet<string> = new Set([
  "authorization",
  "payment-signature",
  "x-k402-payment",
  "x-kasgate-prepaid",
  "x-kasgate-credit",
  "x-kasgate-agent-sig",
  "x-kasgate-agent-attestation",
  "x-kasgate-agent-key",
  "host",
  "content-length",
  "transfer-encoding",
  "connection",
  "cookie",
  "x-forwarded-for",
  "x-forwarded-host",
  "x-real-ip",
]);

export class ValidationError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ValidationError";
  }
}

export function validateSlug(slug: unknown): string {
  if (typeof slug !== "string") {
    throw new ValidationError("slug must be a string");
  }
  const trimmed = slug.trim();
  if (!SLUG_RE.test(trimmed)) {
    throw new ValidationError(
      "Invalid endpoint slug: must match ^[a-z0-9][a-z0-9-]{0,63}$ with no slashes, traversal, or query characters",
    );
  }
  return trimmed;
}

export function validateSubpath(subpath: unknown): string | null {
  if (subpath === undefined || subpath === null || subpath === "") {
    return null;
  }
  if (typeof subpath !== "string") {
    throw new ValidationError("subpath must be a string");
  }
  if (subpath.length > 512) {
    throw new ValidationError("subpath exceeds maximum length of 512 characters");
  }
  if (CONTROL_CHAR_RE.test(subpath)) {
    throw new ValidationError("subpath contains invalid control characters");
  }
  if (subpath.startsWith("//")) {
    throw new ValidationError("subpath must not start with //");
  }
  if (subpath.includes("\\") || subpath.includes("?") || subpath.includes("#")) {
    throw new ValidationError("subpath must not contain backslashes, query strings, or fragments");
  }
  if (subpath.includes("://") || /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(subpath)) {
    throw new ValidationError("subpath must not contain a URI scheme");
  }
  if (ENCODED_TRAVERSAL_RE.test(subpath)) {
    throw new ValidationError("subpath must not contain percent-encoded traversal or control bytes");
  }

  const normalized = subpath.startsWith("/") ? subpath.slice(1) : subpath;
  if (normalized.length === 0) {
    return null;
  }
  if (normalized.includes("//")) {
    throw new ValidationError("subpath must not contain empty path segments");
  }

  const segments = normalized.split("/");
  for (const seg of segments) {
    if (seg.length === 0 || seg === "." || seg === ".." || seg.includes("..")) {
      throw new ValidationError("subpath must not contain dot traversal segments");
    }
    if (!/^[a-zA-Z0-9._:@~+-]+$/.test(seg)) {
      throw new ValidationError(`subpath contains disallowed characters in segment ${JSON.stringify(seg)}`);
    }
  }
  return segments.join("/");
}

export function validateHttpMethod(method: unknown): HttpMethod {
  if (method === undefined || method === null) {
    return "GET";
  }
  if (typeof method !== "string") {
    throw new ValidationError("method must be a string");
  }
  const upper = method.trim().toUpperCase();
  if (!ALLOWED_METHODS.has(upper)) {
    throw new ValidationError(`Unsupported HTTP method ${JSON.stringify(method)}; allowed: GET, POST, PUT, DELETE`);
  }
  return upper as HttpMethod;
}

export function validateGatewayUrl(url: string): string {
  let parsed: URL;
  try {
    parsed = new URL(url.trim());
  } catch {
    throw new ValidationError(`Invalid gateway URL: ${JSON.stringify(url)}`);
  }
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
    throw new ValidationError("Gateway URL must use https: or http:");
  }
  if (parsed.protocol === "http:" && !LOCALHOST_HOSTNAMES.has(parsed.hostname.toLowerCase())) {
    throw new ValidationError(
      `Plaintext http:// URLs are only permitted for localhost, 127.0.0.1, or [::1] (got ${parsed.hostname})`,
    );
  }
  if (parsed.username || parsed.password) {
    throw new ValidationError("Gateway URL must not contain embedded credentials");
  }
  return parsed.origin + parsed.pathname.replace(/\/+$/, "");
}

export function validateNetworkName(network: unknown): NetworkName {
  if (network === "mainnet" || network === "testnet-10") {
    return network;
  }
  throw new ValidationError(`Unsupported network ${JSON.stringify(network)}; expected "mainnet" or "testnet-10"`);
}

export const MAX_QUERY_PARAMS = 64;
export const MAX_QUERY_KEY_LENGTH = 128;
export const MAX_QUERY_VALUE_LENGTH = 4096;

const FORBIDDEN_QUERY_KEYS: ReadonlySet<string> = new Set(["__proto__", "constructor", "prototype"]);

/**
 * Validate optional call query parameters and return a URL-encoded query string (no leading "?"),
 * or null when there is nothing to append. Fails closed before any quote, signature, or broadcast.
 */
export function encodeQueryParams(query: unknown): string | null {
  if (query === undefined) {
    return null;
  }
  if (typeof query !== "object" || query === null || Array.isArray(query)) {
    throw new ValidationError("query must be a plain object of string, finite number, or boolean values");
  }
  const proto = Object.getPrototypeOf(query);
  if (proto !== Object.prototype && proto !== null) {
    throw new ValidationError("query must be a plain object of string, finite number, or boolean values");
  }

  const entries = Object.entries(query as Record<string, unknown>);
  if (entries.length > MAX_QUERY_PARAMS) {
    throw new ValidationError(`query exceeds maximum of ${MAX_QUERY_PARAMS} parameters`);
  }

  const params = new URLSearchParams();
  for (const [key, value] of entries) {
    if (key.length === 0) {
      throw new ValidationError("query parameter names must be non-empty");
    }
    if (key.length > MAX_QUERY_KEY_LENGTH) {
      throw new ValidationError(`query parameter name exceeds maximum length of ${MAX_QUERY_KEY_LENGTH} characters`);
    }
    if (CONTROL_CHAR_RE.test(key)) {
      throw new ValidationError("query parameter name contains invalid control characters");
    }
    if (FORBIDDEN_QUERY_KEYS.has(key)) {
      throw new ValidationError(`query parameter name ${JSON.stringify(key)} is not allowed`);
    }

    if (typeof value === "string") {
      if (value.length > MAX_QUERY_VALUE_LENGTH) {
        throw new ValidationError(
          `query parameter ${JSON.stringify(key)} exceeds maximum length of ${MAX_QUERY_VALUE_LENGTH} characters`,
        );
      }
      if (CONTROL_CHAR_RE.test(value)) {
        throw new ValidationError(`query parameter ${JSON.stringify(key)} contains invalid control characters`);
      }
      params.append(key, value);
      continue;
    }
    if (typeof value === "number") {
      if (!Number.isFinite(value)) {
        throw new ValidationError(`query parameter ${JSON.stringify(key)} must be a finite number`);
      }
      params.append(key, String(value));
      continue;
    }
    if (typeof value === "boolean") {
      params.append(key, value ? "true" : "false");
      continue;
    }
    throw new ValidationError(
      `query parameter ${JSON.stringify(key)} must be a string, finite number, or boolean`,
    );
  }

  const encoded = params.toString();
  return encoded.length === 0 ? null : encoded;
}

export function buildEndpointUrl(
  gatewayUrl: string,
  slug: string,
  subpath?: string | null,
  query?: unknown,
): string {
  const safeBase = validateGatewayUrl(gatewayUrl);
  const safeSlug = validateSlug(slug);
  const safeSubpath = validateSubpath(subpath);
  const encodedQuery = encodeQueryParams(query);
  const fullPath = safeSubpath ? `/p/${safeSlug}/${safeSubpath}` : `/p/${safeSlug}`;
  const resolved = new URL(fullPath, `${safeBase}/`);
  if (resolved.origin !== new URL(safeBase).origin) {
    throw new ValidationError("Resolved endpoint URL escaped gateway origin");
  }
  if (encodedQuery !== null) {
    resolved.search = encodedQuery;
  }
  return resolved.toString();
}

export function sanitizeRequestHeaders(headers: unknown): Record<string, string> {
  if (headers === undefined || headers === null) {
    return {};
  }
  if (typeof headers !== "object" || Array.isArray(headers)) {
    throw new ValidationError("headers must be a plain object of string key-value pairs");
  }
  const clean: Record<string, string> = {};
  for (const [key, val] of Object.entries(headers as Record<string, unknown>)) {
    if (typeof val !== "string") {
      throw new ValidationError(`Header ${JSON.stringify(key)} value must be a string`);
    }
    if (CONTROL_CHAR_RE.test(key) || CONTROL_CHAR_RE.test(val)) {
      throw new ValidationError(`Header ${JSON.stringify(key)} contains invalid control characters`);
    }
    const lower = key.trim().toLowerCase();
    if (!/^[a-z0-9-]+$/.test(lower)) {
      throw new ValidationError(`Invalid header name: ${JSON.stringify(key)}`);
    }
    if (FORBIDDEN_REQUEST_HEADERS.has(lower)) {
      throw new ValidationError(`Header ${JSON.stringify(key)} is managed by the wallet and cannot be overridden`);
    }
    clean[key.trim()] = val;
  }
  return clean;
}

/**
 * Scrub any known private key secrets from text before emitting to stdout, stderr, or tool output.
 */
export function redactSecrets(text: string, secrets: readonly string[]): string {
  let out = text;
  for (const secret of secrets) {
    if (!secret || secret.length < 16) continue;
    const escaped = secret.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    out = out.replace(new RegExp(escaped, "gi"), "[REDACTED]");
  }
  return out;
}

const AGENT_KEY_ID_RE = /^[a-z0-9][a-z0-9_-]{1,62}$/;
const TAG_RE = /^[a-z0-9][a-z0-9._:-]{0,63}$/;

export function validateAgentKeyId(id: unknown): string {
  if (typeof id !== "string") {
    throw new ValidationError("agentKeyId must be a string");
  }
  const trimmed = id.trim();
  if (!AGENT_KEY_ID_RE.test(trimmed)) {
    throw new ValidationError(
      "Invalid agent key id: must match ^[a-z0-9][a-z0-9_-]{1,62}$ with no slashes or path traversal",
    );
  }
  return trimmed;
}

export function validateTagList(tags: unknown): string[] {
  if (tags === undefined || tags === null) {
    return [];
  }
  const rawList =
    typeof tags === "string"
      ? tags
          .split(",")
          .map((t) => t.trim().toLowerCase())
          .filter(Boolean)
      : Array.isArray(tags)
        ? tags.map((t) => {
            if (typeof t !== "string") throw new ValidationError("tags must be strings");
            return t.trim().toLowerCase();
          }).filter(Boolean)
        : null;
  if (rawList === null) {
    throw new ValidationError("tags must be a comma-separated string or array of strings");
  }
  const unique = new Set<string>();
  for (const tag of rawList) {
    if (!TAG_RE.test(tag)) {
      throw new ValidationError(`Invalid tag ${JSON.stringify(tag)}: must match ^[a-z0-9][a-z0-9._:-]{0,63}$`);
    }
    unique.add(tag);
  }
  return [...unique].sort();
}

export const HEADER_AGENT_BUDGET_KEY = "X-KasGate-Agent-Key";
const AGENT_BUDGET_KEY_RE = /^kgb_[A-Za-z0-9_.-]{1,256}$/;

/**
 * Validate a scoped KasGate agent budget key (kgb_...).
 * Fails closed on empty, non-string, missing prefix, whitespace, or control/CRLF characters.
 * Never echoes the secret value in error messages.
 */
export function validateAgentBudgetKey(value: unknown): string {
  if (typeof value !== "string") {
    throw new ValidationError("Invalid KASGATE_AGENT_BUDGET_KEY: expected a non-empty kgb_... string");
  }
  if (!AGENT_BUDGET_KEY_RE.test(value)) {
    throw new ValidationError(
      "Invalid KASGATE_AGENT_BUDGET_KEY: must start with kgb_ and contain only ASCII token characters with no whitespace or control characters",
    );
  }
  return value;
}
