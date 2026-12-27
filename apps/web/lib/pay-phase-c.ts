/**
 * KasGate Pay v2 Phase C shared validators and helpers (browser-safe, no server-only imports).
 *
 * - Strict public HTTPS URL validation for fiat on-ramp widget links and off-ramp partner / webhook URLs.
 * - On-ramp eligibility (single-output native KAS sessions awaiting payment only) and response parsing.
 * - Merchant off-ramp hook configuration validation and partner deep-link sanitising.
 */

export const OFFRAMP_TRIGGER_EVENTS = ["payment.confirmed", "settlement.completed"] as const;
export type OfframpTriggerEvent = (typeof OFFRAMP_TRIGGER_EVENTS)[number];

/** Same-origin redirect routes. The external targets live only in private server env vars. */
export const BUY_KAS_WITH_CARD_PATH = "/go/buy-kas";
export const CASH_OUT_KAS_PATH = "/go/sell-kas";

/** Helper note shown beside the "Buy KAS with card" link. */
export const BUY_KAS_WITH_CARD_NOTE = "Paste your Kaspa payment address on the next screen to complete your card purchase.";

/** Helper note shown beside the "Cash out KAS" link in the dashboard payout area. */
export const CASH_OUT_KAS_NOTE = "Enter your payout details on the next screen to cash out KAS with an external fiat partner.";

export const ONRAMP_DISCLOSURE =
  "Funds route directly to the merchant's checkout address via our non custodial fiat on ramp partner. KasGate never holds your money.";

export const FIAT_REDIRECT_AMOUNT_RE = /^\d{1,6}(?:\.\d{1,2})?$/;
export const FIAT_REDIRECT_MIN_USD = 1;
export const FIAT_REDIRECT_MAX_USD = 25000;

/**
 * Validates an optional USD amount query parameter for /go/buy-kas.
 * Strictly allows digits with up to 2 decimal places in the range 1..25000 inclusive.
 */
export function validateFiatRedirectAmount(raw: unknown): string | null {
  if (typeof raw !== "string" && typeof raw !== "number") return null;
  const text = typeof raw === "number" ? (Number.isFinite(raw) ? String(raw) : "") : raw.trim();
  if (!text || !FIAT_REDIRECT_AMOUNT_RE.test(text)) return null;
  const numeric = Number(text);
  if (!Number.isFinite(numeric) || numeric < FIAT_REDIRECT_MIN_USD || numeric > FIAT_REDIRECT_MAX_USD) {
    return null;
  }
  return text;
}

/**
 * Builds the same-origin /go/buy-kas link, appending ?amount=<usd> only when valid.
 */
export function buildBuyKasWithCardHref(amountUsd?: string | number | null): string {
  const valid = validateFiatRedirectAmount(amountUsd);
  return valid ? `${BUY_KAS_WITH_CARD_PATH}?amount=${encodeURIComponent(valid)}` : BUY_KAS_WITH_CARD_PATH;
}

export const QR_WALLET_FORMAT_HINT =
  "Use Amount QR for Kaspa native wallets like Kaspium, or Plain address QR for Tangem, Ledger, and other wallets.";

export const WALLET_HANDOFF_FALLBACK_DELAY_MS = 1000;

export const WALLET_HANDOFF_MAINNET_HINT =
  "Using Tangem, Ledger, or a wallet that does not open kaspa: links? Switch to Plain address QR or copy the address and exact KAS amount below. Kaspa native wallets like Kaspium work with Amount QR.";

export const WALLET_HANDOFF_TESTNET_HINT =
  "Using Tangem, Ledger, or a wallet that does not open kaspatest: links? Switch to Plain address QR or copy the Testnet address and exact KAS amount below. Kaspa native wallets like Kaspium work with Amount QR.";

/** Returns the network aware fallback hint shown if a custom scheme wallet link did not open an app. */
export function getWalletHandoffFallbackHint(uri: string, isTestnet = false): string {
  const lower = uri.trim().toLowerCase();
  const testnet = lower.startsWith("kaspatest:") ? true : lower.startsWith("kaspa:") ? false : isTestnet;
  return testnet ? WALLET_HANDOFF_TESTNET_HINT : WALLET_HANDOFF_MAINNET_HINT;
}

export interface WalletHandoffWindowLike {
  setTimeout: (fn: () => void, ms: number) => number;
  clearTimeout: (id: number) => void;
  addEventListener: (type: string, listener: () => void) => void;
  removeEventListener: (type: string, listener: () => void) => void;
}

export interface WalletHandoffDocumentLike {
  visibilityState?: string;
  addEventListener: (type: string, listener: () => void) => void;
  removeEventListener: (type: string, listener: () => void) => void;
}

/**
 * Starts a fallback timer after tapping a custom scheme wallet link.
 * Cancels cleanly if the page becomes hidden, unloads, or loses focus (indicating a wallet app opened).
 */
export function startWalletHandoffFallback(
  onFallback: () => void,
  opts?: {
    delayMs?: number;
    win?: WalletHandoffWindowLike;
    doc?: WalletHandoffDocumentLike;
  },
): () => void {
  const win = opts?.win ?? (typeof window !== "undefined" ? window : undefined);
  const doc = opts?.doc ?? (typeof document !== "undefined" ? document : undefined);
  if (!win || !doc) return () => {};

  const delayMs = opts?.delayMs ?? WALLET_HANDOFF_FALLBACK_DELAY_MS;
  let active = true;
  let timerId: number | null = null;

  const cleanup = () => {
    if (!active) return;
    active = false;
    if (timerId !== null) {
      win.clearTimeout(timerId);
      timerId = null;
    }
    doc.removeEventListener("visibilitychange", onVisibilityChange);
    win.removeEventListener("pagehide", cleanup);
    win.removeEventListener("blur", cleanup);
  };

  const onVisibilityChange = () => {
    if (doc.visibilityState === "hidden") {
      cleanup();
    }
  };

  doc.addEventListener("visibilitychange", onVisibilityChange);
  win.addEventListener("pagehide", cleanup);
  win.addEventListener("blur", cleanup);

  timerId = win.setTimeout(() => {
    if (!active) return;
    cleanup();
    if (doc.visibilityState !== "hidden") {
      onFallback();
    }
  }, delayMs);

  return cleanup;
}

/**
 * Detects mobile in app WebViews (Google app GSA, Android WebView ; wv), Facebook, Instagram, X, Line)
 * where window.open(..., "_blank") can silently fail even when returning a truthy stub.
 */
export const IN_APP_WEBVIEW_UA_RE = /\b(?:GSA\/|FBAN\b|FBAV\b|Instagram\b|Twitter\b|Line\/)|;\s*wv\)/i;

export function isInAppWebView(userAgent?: string | null): boolean {
  return typeof userAgent === "string" && IN_APP_WEBVIEW_UA_RE.test(userAgent);
}

export interface ExternalNavPopupLike {
  opener?: unknown;
}

export interface ExternalNavWindowLike {
  navigator?: { userAgent?: string };
  open: (url: string, target?: string, features?: string) => ExternalNavPopupLike | null | undefined;
  location: { assign: (url: string) => void };
}

/**
 * Opens an external or redirect URL reliably across desktop browsers, mobile browsers, and mobile in app WebViews.
 * Note: Per the HTML spec, window.open(..., "noopener") always returns null even when the tab opens, so we open
 * without "noopener" in features to distinguish a real popup block (null) from success, then immediately sever
 * popup.opener = null.
 */
export function openExternalWithFallback(
  href: string,
  win?: ExternalNavWindowLike,
): "popup" | "same-tab" {
  const target = win ?? (typeof window !== "undefined" ? window : undefined);
  if (!target) return "same-tab";
  if (isInAppWebView(target.navigator?.userAgent)) {
    target.location.assign(href);
    return "same-tab";
  }
  const popup = target.open(href, "_blank");
  if (!popup) {
    target.location.assign(href);
    return "same-tab";
  }
  try {
    popup.opener = null;
  } catch {
    // Ignore cross-origin or read-only opener wrappers.
  }
  return "popup";
}

const MAX_URL_LENGTH = 2048;
const BLOCKED_HOST_SUFFIXES = [".localhost", ".local", ".internal", ".home.arpa", ".lan"] as const;
const MIN_USD_RE = /^\d{1,7}(?:\.\d{1,2})?$/;
const PARTNER_ID_RE = /^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$/;
const REASON_RE = /^[a-z0-9_]{1,64}$/;
const OFFRAMP_CONFIG_KEYS = ["enabled", "webhook_url", "min_usd", "auto_trigger_events", "partner_id"] as const;

function hasUnsafeChars(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    // C0 controls, space, DEL, C1 controls, and backslash (URL parsers silently rewrite "\" to "/").
    if (code <= 0x20 || (code >= 0x7f && code <= 0x9f) || code === 0x5c) return true;
  }
  return false;
}

function parseIpv4(host: string): [number, number, number, number] | null {
  const parts = host.split(".");
  if (parts.length !== 4) return null;
  const octets: number[] = [];
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part)) return null;
    const n = Number(part);
    if (n > 255) return null;
    octets.push(n);
  }
  return [octets[0]!, octets[1]!, octets[2]!, octets[3]!];
}

function isBlockedIpv4(ip: [number, number, number, number]): boolean {
  const [a, b] = ip;
  if (a === 0 || a === 10 || a === 127) return true; // "this network", RFC1918, loopback
  if (a === 100 && b >= 64 && b <= 127) return true; // CGNAT 100.64.0.0/10
  if (a === 169 && b === 254) return true; // link-local
  if (a === 172 && b >= 16 && b <= 31) return true; // RFC1918
  if (a === 192 && b === 168) return true; // RFC1918
  if (a === 192 && b === 0 && ip[2] === 0) return true; // IETF protocol assignments
  if (a === 198 && (b === 18 || b === 19)) return true; // benchmarking
  if (a >= 224) return true; // multicast, reserved, broadcast
  return false;
}

/** Expands an IPv6 literal (without brackets) into 8 hextets, or null when malformed. */
function parseIpv6(host: string): number[] | null {
  let text = host;
  // Trailing embedded IPv4 (e.g. ::ffff:127.0.0.1) -> two hextets.
  const v4Match = /(\d{1,3}(?:\.\d{1,3}){3})$/.exec(text);
  if (v4Match) {
    const v4 = parseIpv4(v4Match[1]!);
    if (!v4) return null;
    text = text.slice(0, text.length - v4Match[1]!.length) + ((v4[0] << 8) | v4[1]).toString(16) + ":" + ((v4[2] << 8) | v4[3]).toString(16);
  }
  const halves = text.split("::");
  if (halves.length > 2) return null;
  const toGroups = (part: string): number[] | null => {
    if (part === "") return [];
    const groups: number[] = [];
    for (const g of part.split(":")) {
      if (!/^[0-9a-f]{1,4}$/.test(g)) return null;
      groups.push(parseInt(g, 16));
    }
    return groups;
  };
  const head = toGroups(halves[0] ?? "");
  if (!head) return null;
  if (halves.length === 1) return head.length === 8 ? head : null;
  const tail = toGroups(halves[1] ?? "");
  if (!tail) return null;
  const fill = 8 - head.length - tail.length;
  if (fill < 1) return null;
  return [...head, ...new Array<number>(fill).fill(0), ...tail];
}

function isBlockedIpv6(groups: number[]): boolean {
  const [g0, g1, g2, g3, g4, g5, g6, g7] = groups as [number, number, number, number, number, number, number, number];
  const firstFiveZero = g0 === 0 && g1 === 0 && g2 === 0 && g3 === 0 && g4 === 0;
  if (firstFiveZero && g5 === 0 && g6 === 0 && (g7 === 0 || g7 === 1)) return true; // :: and ::1
  if (firstFiveZero && g5 === 0xffff) return isBlockedIpv4([g6 >> 8, g6 & 0xff, g7 >> 8, g7 & 0xff]); // IPv4-mapped
  if (firstFiveZero && g5 === 0) return true; // deprecated IPv4-compatible
  if (g0 === 0x64 && g1 === 0xff9b && g2 === 0 && g3 === 0 && g4 === 0 && g5 === 0) {
    return isBlockedIpv4([g6 >> 8, g6 & 0xff, g7 >> 8, g7 & 0xff]); // NAT64 well-known prefix
  }
  if ((g0 & 0xfe00) === 0xfc00) return true; // unique local fc00::/7
  if ((g0 & 0xffc0) === 0xfe80) return true; // link-local fe80::/10
  if ((g0 & 0xff00) === 0xff00) return true; // multicast
  return false;
}

/**
 * Parses a URL that is safe to hand to a browser as an external https link.
 * Returns the parsed URL, or null when it is not https, carries credentials, contains whitespace/control
 * characters, or points at a local, private, link-local, CGNAT, reserved, or dotless host.
 */
export function parseSafeHttpsUrl(value: unknown): URL | null {
  if (typeof value !== "string") return null;
  if (value.length === 0 || value.length > MAX_URL_LENGTH) return null;
  if (hasUnsafeChars(value)) return null;
  // Require an explicit "https://" authority form (rejects "https:example.com", relative URLs, other schemes).
  if (!/^https:\/\//i.test(value)) return null;
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    return null;
  }
  if (url.protocol !== "https:") return null;
  if (url.username !== "" || url.password !== "") return null;
  let host = url.hostname.toLowerCase();
  if (host === "") return null;
  if (host.startsWith("[") && host.endsWith("]")) {
    const literal = host.slice(1, -1);
    if (literal.includes("%")) return null; // zone identifiers
    const groups = parseIpv6(literal);
    if (!groups || isBlockedIpv6(groups)) return null;
    return url;
  }
  while (host.endsWith(".")) host = host.slice(0, -1);
  if (host === "" || host === "localhost") return null;
  for (const suffix of BLOCKED_HOST_SUFFIXES) {
    if (host.endsWith(suffix)) return null;
  }
  const ipv4 = parseIpv4(host);
  if (ipv4) return isBlockedIpv4(ipv4) ? null : url;
  // Every remaining host must be a dotted public DNS name: rejects dotless hosts and bare numeric/hex/octal IPs.
  if (!host.includes(".")) return null;
  const labels = host.split(".");
  if (labels.some((label) => label === "")) return null;
  // A numeric TLD means an IP-like host that failed strict IPv4 parsing (e.g. odd octal forms): reject.
  if (/^(?:0x[0-9a-f]*|\d+)$/.test(labels[labels.length - 1]!)) return null;
  if (!/^[a-z0-9.-]+$/.test(host)) return null;
  return url;
}

export function isSafeHttpsUrl(value: unknown): value is string {
  return parseSafeHttpsUrl(value) !== null;
}

// ---------------------------------------------------------------------------
// On-ramp
// ---------------------------------------------------------------------------

export interface OnrampEligibilityInput {
  display_state?: unknown;
  status?: unknown;
  settlement_asset?: unknown;
  stablecoin_settlement?: unknown;
  outputs?: unknown;
  [key: string]: unknown;
}

function outputCount(value: unknown): number {
  return Array.isArray(value) ? value.length : 0;
}

/**
 * True only for single-output native KAS sessions that are waiting for payment
 * (display state "ready_to_pay", or raw status "awaiting_payment"). Never true for stablecoin sessions,
 * sessions with a stablecoin settlement block, multi-output sessions, or any other state.
 */
export function isOnrampEligible(session: OnrampEligibilityInput | null | undefined, displayState?: unknown): boolean {
  if (!session || typeof session !== "object") return false;
  const state = typeof displayState === "string" ? displayState : session.display_state;
  const status = typeof session.status === "string" ? session.status.toLowerCase() : "";
  const waiting =
    state === "ready_to_pay" || state === "awaiting_payment" || ((state === undefined || state === null) && status === "awaiting_payment");
  if (!waiting) return false;
  // A raw status that says the payment moved on overrides a stale display state.
  if (["detected", "payment_detected", "confirming", "seen", "confirmed", "settled", "completed", "reconciled", "underpaid", "expired", "quote_expired", "failed", "refunded"].includes(status)) {
    return false;
  }
  const asset = session.settlement_asset;
  if (asset !== undefined && asset !== null && String(asset).toUpperCase() !== "KAS") return false;
  const stable = session.stablecoin_settlement;
  if (stable !== undefined && stable !== null) return false;
  if (outputCount(session.outputs) > 1) return false;
  return true;
}

export type OnrampResult = { enabled: true; widget_url: string } | { enabled: false; reason: string };

/** Normalises a gateway on-ramp response; enabled only when widget_url is a safe public https URL. */
export function parseOnrampResponse(data: unknown): OnrampResult {
  if (!data || typeof data !== "object" || Array.isArray(data)) return { enabled: false, reason: "onramp_unavailable" };
  const record = data as Record<string, unknown>;
  if (record.enabled !== true) {
    const reason = typeof record.reason === "string" && REASON_RE.test(record.reason) ? record.reason : "onramp_disabled";
    return { enabled: false, reason };
  }
  const widget = record.widget_url;
  if (typeof widget !== "string" || !isSafeHttpsUrl(widget)) return { enabled: false, reason: "invalid_widget_url" };
  return { enabled: true, widget_url: widget };
}

/** Validates the optional buyer body for POST /api/pay/sessions/{id}/onramp: empty or an empty JSON object. */
export function checkOnrampRequestBody(body: unknown): { ok: true } | { ok: false; error: string } {
  if (!body || typeof body !== "object" || Array.isArray(body)) return { ok: false, error: "Request body must be a JSON object." };
  if (Object.keys(body as Record<string, unknown>).length > 0) return { ok: false, error: "Request body must be an empty JSON object." };
  return { ok: true };
}

// ---------------------------------------------------------------------------
// Off-ramp
// ---------------------------------------------------------------------------

export interface OfframpConfigInput {
  enabled?: boolean;
  webhook_url?: string | null;
  min_usd?: string | null;
  auto_trigger_events?: OfframpTriggerEvent[];
  partner_id?: string | null;
}

export type OfframpCheck = { ok: true; value: OfframpConfigInput } | { ok: false; error: string };

export function isValidMinUsd(value: unknown): value is string {
  if (typeof value !== "string" || !MIN_USD_RE.test(value)) return false;
  const n = Number(value);
  return Number.isFinite(n) && n >= 0 && n <= 1_000_000;
}

export function isOfframpTriggerEvent(value: unknown): value is OfframpTriggerEvent {
  return typeof value === "string" && (OFFRAMP_TRIGGER_EVENTS as readonly string[]).includes(value);
}

/** Strict allowlist validation for PUT /api/pay/offramp. Rejects unknown keys and unsafe URLs. */
export function checkOfframpConfigBody(body: unknown): OfframpCheck {
  if (!body || typeof body !== "object" || Array.isArray(body)) return { ok: false, error: "Request body must be a JSON object." };
  const b = body as Record<string, unknown>;
  for (const key of Object.keys(b)) {
    if (!(OFFRAMP_CONFIG_KEYS as readonly string[]).includes(key)) return { ok: false, error: "Unknown field: " + key.slice(0, 40) + "." };
  }
  const out: OfframpConfigInput = {};

  if ("enabled" in b) {
    if (typeof b.enabled !== "boolean") return { ok: false, error: "enabled must be true or false." };
    out.enabled = b.enabled;
  }

  if ("webhook_url" in b) {
    const raw = b.webhook_url;
    if (raw === null || (typeof raw === "string" && raw.trim() === "")) {
      out.webhook_url = null;
    } else if (typeof raw === "string" && isSafeHttpsUrl(raw)) {
      out.webhook_url = raw;
    } else {
      return { ok: false, error: "webhook_url must be a public https:// URL." };
    }
  }

  if (out.enabled === true && (out.webhook_url === undefined || out.webhook_url === null)) {
    return { ok: false, error: "webhook_url is required when off-ramp hooks are enabled." };
  }

  if ("min_usd" in b) {
    if (b.min_usd === null) {
      out.min_usd = null;
    } else if (isValidMinUsd(b.min_usd)) {
      out.min_usd = b.min_usd;
    } else {
      return { ok: false, error: "min_usd must be a decimal amount between 0 and 1000000 with at most 2 decimals." };
    }
  }

  if ("auto_trigger_events" in b) {
    const events = b.auto_trigger_events;
    if (!Array.isArray(events)) return { ok: false, error: "auto_trigger_events must be an array." };
    const seen = new Set<OfframpTriggerEvent>();
    for (const event of events) {
      if (!isOfframpTriggerEvent(event)) return { ok: false, error: "auto_trigger_events may only contain payment.confirmed or settlement.completed." };
      if (seen.has(event)) return { ok: false, error: "auto_trigger_events must not contain duplicates." };
      seen.add(event);
    }
    out.auto_trigger_events = [...seen];
  }

  if ("partner_id" in b) {
    if (b.partner_id === null) {
      out.partner_id = null;
    } else if (typeof b.partner_id === "string" && PARTNER_ID_RE.test(b.partner_id)) {
      out.partner_id = b.partner_id;
    } else {
      return { ok: false, error: "partner_id must be a short lowercase slug." };
    }
  }

  return { ok: true, value: out };
}

export interface OfframpPartnerLink {
  id: string;
  name: string;
  url: string;
  description: string | null;
}

function cleanText(value: unknown, max: number): string | null {
  if (typeof value !== "string") return null;
  const text = value.replace(/[\u0000-\u001f\u007f]/g, "").trim();
  return text ? text.slice(0, max) : null;
}

/** Keeps only partner deep links whose URL passes isSafeHttpsUrl; everything else is dropped. */
export function sanitizeOfframpPartnerLinks(input: unknown): OfframpPartnerLink[] {
  const list = Array.isArray(input)
    ? input
    : input && typeof input === "object" && Array.isArray((input as { partners?: unknown }).partners)
      ? ((input as { partners: unknown[] }).partners)
      : [];
  const out: OfframpPartnerLink[] = [];
  list.forEach((item, index) => {
    if (!item || typeof item !== "object" || Array.isArray(item)) return;
    const rec = item as Record<string, unknown>;
    const url = [rec.url, rec.deep_link, rec.href, rec.partner_url].find((candidate) => isSafeHttpsUrl(candidate));
    if (typeof url !== "string") return;
    const id = cleanText(rec.id, 64) ?? cleanText(rec.partner_id, 64) ?? "partner-" + (index + 1);
    const name = cleanText(rec.name, 80) ?? cleanText(rec.label, 80) ?? cleanText(rec.partner_name, 80) ?? new URL(url).hostname;
    out.push({ id, name, url, description: cleanText(rec.description, 240) });
  });
  return out;
}

export interface OfframpConfigView {
  available: boolean;
  reason: string | null;
  enabled: boolean;
  webhook_url: string;
  min_usd: string;
  auto_trigger_events: OfframpTriggerEvent[];
  partner_id: string | null;
  partners: OfframpPartnerLink[];
}

export const OFFRAMP_UNAVAILABLE: OfframpConfigView = {
  available: false,
  reason: "offramp_not_configured",
  enabled: false,
  webhook_url: "",
  min_usd: "0.00",
  auto_trigger_events: [],
  partner_id: null,
  partners: [],
};

/** Normalises a gateway off-ramp config for the dashboard; partner links are sanitised. */
export function normalizeOfframpConfig(data: unknown): OfframpConfigView {
  if (!data || typeof data !== "object" || Array.isArray(data)) return { ...OFFRAMP_UNAVAILABLE, partners: [] };
  const rec = data as Record<string, unknown>;
  if (rec.available === false) return { ...OFFRAMP_UNAVAILABLE, partners: [] };
  const events = Array.isArray(rec.auto_trigger_events) ? rec.auto_trigger_events.filter(isOfframpTriggerEvent) : [];
  const minUsd =
    typeof rec.min_usd === "string" && isValidMinUsd(rec.min_usd)
      ? rec.min_usd
      : typeof rec.min_usd === "number" && isValidMinUsd(String(rec.min_usd))
        ? String(rec.min_usd)
        : "0.00";
  return {
    available: true,
    reason: null,
    enabled: rec.enabled === true,
    webhook_url: typeof rec.webhook_url === "string" && isSafeHttpsUrl(rec.webhook_url) ? rec.webhook_url : "",
    min_usd: minUsd,
    auto_trigger_events: [...new Set(events)],
    partner_id: typeof rec.partner_id === "string" && PARTNER_ID_RE.test(rec.partner_id) ? rec.partner_id : null,
    partners: sanitizeOfframpPartnerLinks(rec.partners ?? rec.partner_links ?? []),
  };
}
