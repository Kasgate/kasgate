// @ts-check
// Thin KasGate HTTP 402 helper: Node 18+ (built-in fetch), zero dependencies, ESM, typed via JSDoc for TypeScript.
//
// 1. GET <gateway><endpoint>                     -> 402 + PAYMENT-REQUIRED (Base64 JSON) / JSON challenge body
// 2. retry + X-KasGate-Prepaid: <token>          -> 200 + X-KasGate-Prepaid-Receipt (Base64 JSON with debitId)
// 3. GET /v1/receipts/{txid}  (prepaid:<debitId>) -> signed kasgate-receipt-v1
//
// The token is the whole X-KasGate-Prepaid header value, Base64(JSON{nonce, signature}); the signature covers a
// single-use per-call debit challenge, so mint a fresh one for each paid call (full Python SDK: packages/buyer-sdk
// KasGateClient.prepaid_request; packages/js-client does not port prepaid debits yet and covers on-chain 402 payment,
// trials and verifyReceipt). This helper only sends the token; it never signs, stores or prints it. Testnet-10 only.

export const DEFAULT_GATEWAY_URL = "https://gw-kasgate.dagvault.io";
export const DEFAULT_ENDPOINT_PATH = "/p/kas-price";
export const HEADER_PAYMENT_REQUIRED = "PAYMENT-REQUIRED";
export const HEADER_PREPAID = "X-KasGate-Prepaid";
export const HEADER_PREPAID_RECEIPT = "X-KasGate-Prepaid-Receipt";
export const HEADER_RESPONSE_HASH = "X-KasGate-Response-Hash";
export const HEADER_ENCRYPTED = "X-KasGate-Encrypted"; // Private 402: exactly "1"
export const HEADER_REQUEST_TARGET = "X-KasGate-Request-Target"; // Private 402: optional routing hint
export const RECEIPT_SCHEME = "kasgate-receipt-v1";

// 64-hex on-chain txid, or prepaid:<uuid>: the only ids spliced into /v1/receipts/{txid}.
const TXID_RE = /^(?:[0-9a-f]{64}|prepaid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;

/** Failure with a process exit code: 1 = request/protocol failure, 2 = configuration error. */
export class KasGateError extends Error {
  /** @param {string} message @param {number} [exitCode] */
  constructor(message, exitCode = 1) {
    super(message);
    this.name = "KasGateError";
    this.exitCode = exitCode;
  }
}

/**
 * @typedef {Object} Config
 * @property {string} gatewayUrl
 * @property {string} endpointPath
 * @property {string | undefined} prepaidToken  never log this
 * @property {boolean} encrypted
 * @property {string | undefined} requestTarget
 * @property {number} timeoutMs
 * @property {string} endpointUrl
 *
 * @typedef {Object} Reply
 * @property {number} status
 * @property {(name: string) => string | null} header
 * @property {string} text
 */

/** @param {Record<string, string | undefined>} [env] */
export function configFromEnv(env = /** @type {any} */ (globalThis).process?.env ?? {}) {
  const base = (env.KASGATE_GATEWAY_URL || DEFAULT_GATEWAY_URL).trim().replace(/\/+$/, "");
  let path = (env.KASGATE_ENDPOINT_PATH || DEFAULT_ENDPOINT_PATH).trim();
  if (!path.startsWith("/")) path = "/" + path;
  // The token rides in a header: never send it over cleartext HTTP to a remote host.
  if (!/^(https:\/\/|http:\/\/(127\.0\.0\.1|localhost|\[::1\])([:/]|$))/.test(base)) {
    throw new KasGateError("KASGATE_GATEWAY_URL must be https:// (http:// is only allowed for localhost)", 2);
  }
  const requestTarget = env.KASGATE_REQUEST_TARGET || undefined;
  if (requestTarget && /[\u0000-\u001f\u007f]/.test(requestTarget)) {
    throw new KasGateError("KASGATE_REQUEST_TARGET contains control characters", 2);
  }
  const timeoutSeconds = Number(env.KASGATE_TIMEOUT_SECONDS || 20);
  if (!Number.isFinite(timeoutSeconds) || timeoutSeconds <= 0) {
    throw new KasGateError("KASGATE_TIMEOUT_SECONDS must be a positive number", 2);
  }
  return /** @type {Config} */ ({
    gatewayUrl: base,
    endpointPath: path,
    prepaidToken: (env.KASGATE_PREPAID_TOKEN || "").trim() || undefined,
    encrypted: ["1", "true", "yes"].includes((env.KASGATE_ENCRYPTED || "").trim().toLowerCase()),
    requestTarget,
    timeoutMs: timeoutSeconds * 1000,
    endpointUrl: base + path,
  });
}

/**
 * GET without following redirects (a 3xx must not carry the token elsewhere) and with a hard timeout.
 * @param {string} url @param {Record<string, string>} headers @param {number} timeoutMs @returns {Promise<Reply>}
 */
export async function httpGet(url, headers, timeoutMs) {
  try {
    const res = await fetch(url, { method: "GET", headers, redirect: "manual", signal: AbortSignal.timeout(timeoutMs) });
    const text = await res.text();
    return { status: res.status, header: (n) => res.headers.get(n), text };
  } catch (err) {
    throw new KasGateError(`GET ${url} failed: ${err instanceof Error ? err.name : "error"}`);
  }
}

/** Optional Private 402 headers; sent on the 402 probe and on the paid retry. @param {Config} cfg */
export function private402Headers(cfg) {
  /** @type {Record<string, string>} */
  const headers = {};
  if (cfg.encrypted) headers[HEADER_ENCRYPTED] = "1";
  if (cfg.requestTarget) headers[HEADER_REQUEST_TARGET] = cfg.requestTarget;
  return headers;
}

/** Step 1: unpaid call; a payment-gated endpoint answers 402. @param {Config} cfg */
export function requestChallenge(cfg) {
  return httpGet(cfg.endpointUrl, private402Headers(cfg), cfg.timeoutMs);
}

/** @param {string} b64 */
function decodeBase64Json(b64) {
  if (!/^[A-Za-z0-9+/]+={0,2}$/.test(b64)) throw new Error("not Base64");
  return JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(b64), (c) => c.charCodeAt(0))));
}

/**
 * The PAYMENT-REQUIRED header is Base64 JSON (raw JSON is tolerated); prepaid-only endpoints send no header, so fall
 * back to the JSON body.
 * @param {Reply} reply @returns {{ challenge: Record<string, any>, source: "header" | "body" }}
 */
export function parseChallenge(reply) {
  const header = (reply.header(HEADER_PAYMENT_REQUIRED) || "").trim();
  try {
    const challenge = header ? (header.startsWith("{") ? JSON.parse(header) : decodeBase64Json(header)) : JSON.parse(reply.text);
    if (challenge === null || typeof challenge !== "object" || Array.isArray(challenge)) throw new Error("not an object");
    return { challenge, source: header ? "header" : "body" };
  } catch {
    throw new KasGateError("402 response carries no readable PAYMENT-REQUIRED header or JSON challenge");
  }
}

/** @param {Record<string, any>} challenge @returns {string[]} */
export function challengeSchemes(challenge) {
  const entries = Array.isArray(challenge.accepts) ? challenge.accepts : [challenge];
  return entries.filter((e) => e && typeof e.scheme === "string").map((e) => e.scheme);
}

/** Step 2: retry the same request with the prepaid debit header. @param {Config} cfg */
export function payWithPrepaid(cfg) {
  if (!cfg.prepaidToken) throw new KasGateError("KASGATE_PREPAID_TOKEN is not set", 2);
  return httpGet(cfg.endpointUrl, { ...private402Headers(cfg), [HEADER_PREPAID]: cfg.prepaidToken }, cfg.timeoutMs);
}

/** Reject anything but a 64-hex txid or prepaid:<uuid>: the id is spliced into a URL path. @param {unknown} txid */
export function validateTxid(txid) {
  if (typeof txid !== "string" || !TXID_RE.test(txid)) {
    throw new KasGateError("receipt id from the gateway has an unexpected format; refusing to use it in a URL");
  }
  return txid;
}

/** prepaid:<debitId> from X-KasGate-Prepaid-Receipt. @param {Reply} paid */
export function receiptTxid(paid) {
  const header = paid.header(HEADER_PREPAID_RECEIPT);
  if (!header) throw new KasGateError(`paid response has no ${HEADER_PREPAID_RECEIPT} header`);
  let receipt;
  try {
    receipt = decodeBase64Json(header.trim());
  } catch {
    throw new KasGateError(`${HEADER_PREPAID_RECEIPT} header is malformed`);
  }
  if (receipt?.status !== "debited") {
    throw new KasGateError(`prepaid debit status is ${JSON.stringify(receipt?.status)}, expected "debited"`);
  }
  return validateTxid(`prepaid:${receipt.debitId}`);
}

/** @param {Config} cfg @param {string} txid */
export function receiptUrl(cfg, txid) {
  return `${cfg.gatewayUrl}/v1/receipts/${encodeURIComponent(validateTxid(txid))}`;
}

/**
 * Step 3: GET /v1/receipts/{txid} and run the checks that need no key material: scheme, txid and, when the paid
 * response carried X-KasGate-Response-Hash, the response hash. gateway_signature is NOT verified here; use verifyReceipt
 * from packages/js-client (or verify_receipt in packages/buyer-sdk).
 * @param {Config} cfg @param {string} txid @param {Reply} [paid]
 */
export async function fetchReceipt(cfg, txid, paid) {
  const url = receiptUrl(cfg, txid);
  const reply = await httpGet(url, {}, cfg.timeoutMs);
  if (reply.status !== 200) throw new KasGateError(`GET ${url} -> ${reply.status} (receipt not available)`);
  let receipt;
  try {
    receipt = JSON.parse(reply.text);
  } catch {
    throw new KasGateError("receipt response is not JSON");
  }
  if (receipt?.scheme !== RECEIPT_SCHEME) throw new KasGateError(`receipt scheme is not ${RECEIPT_SCHEME}`);
  if (receipt.txid !== txid) throw new KasGateError("receipt txid does not match the requested txid");
  const expected = paid?.header(HEADER_RESPONSE_HASH);
  if (expected && receipt.response_sha256 !== expected.toLowerCase()) {
    throw new KasGateError("receipt response_sha256 does not match X-KasGate-Response-Hash");
  }
  return { receipt, url };
}
