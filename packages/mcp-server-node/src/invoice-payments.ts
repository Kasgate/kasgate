/** Pay external invoices with locally signed Kaspa transactions through /v1/invoice-swaps. */
import { randomBytes } from "node:crypto";
import { lookup as dnsLookup } from "node:dns/promises";
import https from "node:https";
import net from "node:net";
import path from "node:path";
import { scriptPublicKeyForAddress, type KaspaAgentKey } from "./crypto.js";
import { parseRestUtxos, planKaspaPaymentTx, signPlannedKaspaTx } from "./kaspa-tx.js";
import { isSlugAllowed, PolicyError, type ParsedPolicy } from "./policy.js";
import { kasToSompi, sompiToKas } from "./sompi.js";
import { atomicWriteSecureFile, readSecureFileIfExists, type SpendLedger } from "./storage.js";
import { NETWORK_CONFIG, type NetworkName, type PaymentRail } from "./types.js";

type Rec = Record<string, unknown>;
type FetchFn = (input: string, init?: RequestInit) => Promise<Response>;

const PREFIX = "/v1/invoice-swaps";
const LIMIT = 64 * 1024;
const BASE_USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913";
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const TERMINAL = new Set(["delivered", "refunded", "cancelled", "expired"]);

export const INVOICE_TOOL_INPUT_SCHEMA: Record<string, unknown> = {
  type: "object",
  additionalProperties: false,
  required: ["action"],
  properties: {
    action: { type: "string", enum: ["quote", "execute", "status"] },
    invoice: {
      type: "object",
      additionalProperties: false,
      required: ["chain", "asset", "recipient_address", "amount", "invoice_expires_at"],
      properties: {
        chain: { type: "string", enum: ["base", "bnb", "solana", "ethereum"] },
        asset: { type: "string", enum: ["USDC", "USDT", "ETH"] },
        recipient_address: { type: "string" },
        amount: { type: "string", description: "Positive decimal amount of the destination asset." },
        invoice_expires_at: { type: "string", format: "date-time" },
        invoice_reference: { type: "string" },
        store_domain: { type: "string" },
      },
    },
    x402: {
      type: "object",
      additionalProperties: false,
      required: ["url"],
      properties: {
        url: { type: "string", format: "uri" },
        method: { type: "string", enum: ["GET", "POST"] },
        body: { type: "string" },
      },
    },
    quote_id: { type: "string" },
    max_total_kas: {
      type: "string",
      description: "Maximum total KAS to spend, including the Kaspa network fee.",
    },
    idempotency_key: { type: "string", minLength: 1, maxLength: 128 },
    payment_id: { type: "string" },
    test_scenario: {
      type: "string",
      description: "Optional simulated scenario for Testnet quotes only.",
    },
  },
};

export interface InvoiceContext {
  key: KaspaAgentKey;
  policy: ParsedPolicy;
  ledger: SpendLedger;
  network: NetworkName;
  gatewayUrl: string;
  kaspaApiUrl: string;
  env: NodeJS.ProcessEnv;
  scope: string;
  budgetKeyMode: boolean;
  agentKeyId: string | null;
  agentLabel: string | null;
  fetch: FetchFn;
  externalFetch?: FetchFn;
  assertActive: () => void;
  checkBudget: (amount: bigint) => void;
  feeRate: () => Promise<bigint>;
  redactionTokens: () => string[];
}

interface X402Saved {
  url: string;
  method: "GET" | "POST";
  body?: string;
  contentType?: string;
  accepted: Rec;
  deadline: string;
  attempted?: boolean;
  response?: Rec;
}

interface Saved {
  quoteId: string;
  scope: string;
  quote: Rec;
  storeDomain?: string;
  x402?: X402Saved;
  idempotencyKey?: string;
  maxTotalKas?: string;
  secret?: string;
  createBody?: Rec;
  reference?: string;
  paymentId?: string;
  phase?: "creating" | "created" | "broadcasting" | "broadcast" | "uncertain" | "rejected";
  txid?: string;
  submitted?: boolean;
  spentSompi?: string;
  minerFeeSompi?: string;
  reservationId?: string;
  closedUnpaid?: boolean;
}

class InvoiceError extends Error {
  constructor(
    readonly code: string,
    message: string,
    readonly details: Rec = {},
  ) {
    super(message);
  }
}

const ERROR_MESSAGES: Record<string, string> = {
  unsupported_asset: "This chain, asset, or invoice transfer type is not supported for invoice payments.",
  invoice_expiring: "The invoice expires too soon. At least 240 seconds must remain before the invoice expires.",
  quote_expired: "The quote has expired or was already used. Request a new quote only after checking any existing payment.",
  duplicate_invoice: "An active or completed payment already exists for this invoice. Check that payment instead of paying again.",
  amount_out_of_range: "The invoice amount is outside the allowed payment limits.",
  price_guard: "The price or payment terms could not be guaranteed. No new price was accepted.",
  payment_unavailable: "Invoice payments are currently unavailable. Try again later.",
  rate_limited: "Too many invoice payment requests. Wait before trying again.",
  invalid_request: "The invoice payment request is invalid.",
  conflict: "The invoice payment conflicts with an existing payment or request.",
  not_found: "The invoice payment was not found.",
};

function fail(code: string, message?: string, details: Rec = {}): never {
  throw new InvoiceError(code, message ?? ERROR_MESSAGES[code] ?? "Invoice payment failed.", details);
}

function isRec(v: unknown): v is Rec {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function malformed(): never {
  return fail("invalid_gateway_response", "The gateway returned an invalid invoice payment response.");
}

function str(v: unknown, name: string, max = 256): string {
  if (typeof v !== "string" || v.trim() === "" || v.length > max) {
    return fail("invalid_request", name + " must be a nonempty string of at most " + String(max) + " characters.");
  }
  return v;
}

function only(obj: Rec, allowed: readonly string[]): void {
  for (const k of Object.keys(obj)) {
    if (!allowed.includes(k)) fail("invalid_request", "Unsupported invoice tool input field: " + k.slice(0, 64) + ".");
  }
}

function uuid(v: unknown, name: string): string {
  if (typeof v !== "string" || !UUID_RE.test(v)) return fail("invalid_request", name + " must be a valid identifier.");
  return v.toLowerCase();
}

function time(v: unknown): number {
  if (typeof v !== "string" || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})$/i.test(v)) {
    return NaN;
  }
  return Date.parse(v);
}

function sameAddress(chain: unknown, a: unknown, b: unknown): boolean {
  if (typeof a !== "string" || typeof b !== "string") return false;
  return chain === "solana" ? a === b : a.toLowerCase() === b.toLowerCase();
}

function atomic(amount: unknown, decimals: number): bigint | null {
  if (typeof amount !== "string" || amount.length > 64) return null;
  const m = /^([0-9]+)(?:\.([0-9]+))?$/.exec(amount);
  if (!m) return null;
  const frac = m[2] ?? "";
  if (frac.length > decimals && /[1-9]/.test(frac.slice(decimals))) return null;
  if (/[^0-9.]/.test(amount)) return null;
  const value = BigInt(m[1]!) * 10n ** BigInt(decimals) + BigInt((frac.slice(0, decimals) + "0".repeat(decimals)).slice(0, decimals) || "0");
  return value > 0n ? value : null;
}

function fromAtomic(value: bigint, decimals: number): string {
  const s = value.toString().padStart(decimals + 1, "0");
  const whole = s.slice(0, -decimals);
  const frac = s.slice(-decimals).replace(/0+$/, "");
  return frac ? whole + "." + frac : whole;
}

function sompi(v: unknown): bigint {
  if (typeof v !== "number" || !Number.isSafeInteger(v) || v < 0) return malformed();
  return BigInt(v);
}

async function readBounded(resp: Response, limit: number, truncate = false): Promise<{ text: string; truncated: boolean }> {
  if (!resp.body) return { text: "", truncated: false };
  const reader = resp.body.getReader();
  const chunks: Buffer[] = [];
  let size = 0;
  let truncated = false;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      const buf = Buffer.from(value);
      if (size + buf.length > limit) {
        await reader.cancel().catch(() => undefined);
        if (!truncate) fail("response_too_large", "The response exceeded the allowed size.");
        chunks.push(buf.subarray(0, limit - size));
        size = limit;
        truncated = true;
        break;
      }
      chunks.push(buf);
      size += buf.length;
    }
  } finally {
    reader.releaseLock();
  }
  return { text: Buffer.concat(chunks).toString("utf8"), truncated };
}

const blocked4 = new net.BlockList();
for (const [addr, bits] of [
  ["0.0.0.0", 8], ["10.0.0.0", 8], ["100.64.0.0", 10], ["127.0.0.0", 8],
  ["169.254.0.0", 16], ["172.16.0.0", 12], ["192.0.0.0", 24], ["192.0.2.0", 24],
  ["192.88.99.0", 24], ["192.168.0.0", 16], ["198.18.0.0", 15], ["198.51.100.0", 24],
  ["203.0.113.0", 24], ["224.0.0.0", 3],
] as const) blocked4.addSubnet(addr, bits, "ipv4");

const global6 = new net.BlockList();
global6.addSubnet("2000::", 3, "ipv6");
const blocked6 = new net.BlockList();
for (const [addr, bits] of [
  ["2001::", 32], ["2001:2::", 48], ["2001:10::", 28], ["2001:db8::", 32], ["2002::", 16], ["3fff::", 20],
] as const) blocked6.addSubnet(addr, bits, "ipv6");

export function isPublicInvoiceAddress(address: string): boolean {
  const family = net.isIP(address);
  if (family === 4) return !blocked4.check(address, "ipv4");
  if (family === 6) return global6.check(address, "ipv6") && !blocked6.check(address, "ipv6");
  return false;
}

function publicUrl(raw: unknown): URL {
  const text = str(raw, "x402.url", 2048);
  let url: URL;
  try {
    url = new URL(text);
  } catch {
    return fail("unsafe_url", "The x402 URL must be a public HTTPS address.");
  }
  const host = url.hostname.toLowerCase().replace(/^\[|\]$/g, "");
  const bare = host.replace(/\.$/, "");
  if (
    url.protocol !== "https:" ||
    url.username ||
    url.password ||
    (!net.isIP(host) && (!bare.includes(".") || /(^|\.)(localhost|local|internal|intranet|home|lan)$/.test(bare))) ||
    (net.isIP(host) !== 0 && !isPublicInvoiceAddress(host))
  ) {
    return fail("unsafe_url", "The x402 URL must be a public HTTPS address without embedded credentials.");
  }
  url.hash = "";
  return url;
}

/** Resolve once and pin the connection to that public address to prevent DNS rebinding. */
async function pinnedFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const url = publicUrl(input);
  const host = url.hostname.replace(/^\[|\]$/g, "");
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15000);
  try {
    const addresses = net.isIP(host)
      ? [{ address: host, family: net.isIP(host) }]
      : await Promise.race([
          dnsLookup(host, { all: true, verbatim: true }),
          new Promise<never>((_, reject) => {
            controller.signal.addEventListener("abort", () => reject(new Error("DNS timeout")), { once: true });
          }),
        ]);
    if (addresses.length === 0 || addresses.some((a) => !isPublicInvoiceAddress(a.address))) {
      fail("unsafe_url", "The x402 endpoint resolves to a private or otherwise disallowed address.");
    }
    const pinned = addresses[0]!;
    return await new Promise<Response>((resolve, reject) => {
      const headers: Record<string, string> = {};
      new Headers(init.headers).forEach((v, k) => {
        headers[k] = v;
      });
      if (typeof init.body === "string") headers["content-length"] = String(Buffer.byteLength(init.body));
      const req = https.request(
        url,
        {
          method: init.method ?? "GET",
          headers,
          agent: false,
          signal: controller.signal,
          lookup: (_hostname, options, callback) => {
            if (typeof options === "object" && options !== null && options.all) {
              (callback as unknown as (err: null, addresses: { address: string; family: number }[]) => void)(null, [pinned]);
            } else {
              callback(null, pinned.address, pinned.family);
            }
          },
        },
        (res) => {
          const chunks: Buffer[] = [];
          let size = 0;
          let truncated = false;
          let finished = false;
          const finish = () => {
            if (finished) return;
            finished = true;
            const out = new Headers();
            for (const [k, v] of Object.entries(res.headers)) {
              if (typeof v === "string") out.set(k, v);
              else if (Array.isArray(v)) out.set(k, v.join(", "));
            }
            const status = res.statusCode ?? 502;
            if (truncated) out.set("x-kasgate-truncated", "1");
            resolve(
              new Response(status === 204 || status === 205 || status === 304 ? null : Buffer.concat(chunks), {
                status,
                headers: out,
              }),
            );
          };
          res.on("data", (chunk: Buffer) => {
            if (finished) return;
            chunks.push(chunk);
            size += chunk.length;
            if (size > LIMIT) {
              truncated = true;
              finish();
              res.destroy();
            }
          });
          res.on("end", finish);
          res.on("error", (err) => {
            if (!finished) {
              finished = true;
              reject(err);
            }
          });
        },
      );
      req.on("error", reject);
      if (typeof init.body === "string") req.write(init.body);
      req.end();
    });
  } finally {
    clearTimeout(timer);
  }
}

const PUBLIC_FIELDS = [
  "quote_id", "payment_id", "network", "source", "rail", "chain", "asset", "recipient_address",
  "output_amount", "output_amount_atomic", "output_decimals", "refund_address", "deposit_address",
  "deposit_amount_sompi", "deposit_amount_kas", "platform_fee_sompi", "platform_fee_kas",
  "total_buyer_sompi", "total_buyer_kas", "spread_bps", "quote_expires_at", "send_expires_at",
  "invoice_expires_at", "unpaid_expires_at", "status", "late_delivery", "excess_payout", "delayed",
  "buyer_kas_txid", "payout_tx_hash", "payout_output_index", "actual_output_atomic", "refund_txid",
  "refund_amount_sompi", "refund_amount_kas", "settled_at", "simulated", "duplicate_warning",
];

function publicData(data: Rec): Rec {
  const out: Rec = {};
  for (const k of PUBLIC_FIELDS) {
    if (Object.hasOwn(data, k)) {
      const v = data[k];
      if (v === null || typeof v === "string" || typeof v === "number" || typeof v === "boolean") out[k] = v;
    }
  }
  if (data.simulated === true) out.simulation_notice = "This is a test payment. No real money will be sent to the store.";
  out.disclosure = "Our swap partner will send the exact amount directly to the store. KasGate never holds your funds.";
  return out;
}

export class InvoicePayments {
  private readonly file: string;

  constructor(private readonly c: InvoiceContext) {
    this.file = path.join(path.dirname(c.ledger.filePath), "invoice-payments.json");
  }

  private load(): Saved[] {
    const text = readSecureFileIfExists(this.file);
    if (text === null) return [];
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      return fail("storage_error", "Local invoice payment records are unreadable; refusing to continue.");
    }
    if (
      !isRec(parsed) ||
      parsed.version !== 1 ||
      !Array.isArray(parsed.records) ||
      parsed.records.some((r) => !isRec(r) || typeof r.quoteId !== "string" || typeof r.scope !== "string" || !isRec(r.quote))
    ) {
      return fail("storage_error", "Local invoice payment records are invalid; refusing to continue.");
    }
    return parsed.records as Saved[];
  }

  private save(records: Saved[]): void {
    const now = Date.now();
    const kept = records.filter((r) => r.phase !== undefined || time(r.quote.quote_expires_at) > now - 86400000);
    atomicWriteSecureFile(this.file, JSON.stringify({ version: 1, records: kept }, null, 2) + "\n");
  }

  private async api(method: "GET" | "POST", route: string, body?: Rec, headers: Record<string, string> = {}): Promise<Rec> {
    let resp: Response;
    try {
      resp = await this.c.fetch(this.c.gatewayUrl + PREFIX + route, {
        method,
        headers: {
          Accept: "application/json",
          ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
          ...headers,
        },
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
        signal: AbortSignal.timeout(15000),
      });
    } catch {
      return fail("payment_unavailable", ERROR_MESSAGES.payment_unavailable);
    }
    let data: unknown;
    try {
      const read = await readBounded(resp, LIMIT);
      data = JSON.parse(read.text);
    } catch {
      data = undefined;
    }
    if (!resp.ok) {
      const rawCode = isRec(data) && typeof data.error === "string" ? data.error : "";
      const code = Object.hasOwn(ERROR_MESSAGES, rawCode)
        ? rawCode
        : resp.status === 429
          ? "rate_limited"
          : resp.status === 404
            ? "not_found"
            : resp.status === 409
              ? "conflict"
              : resp.status === 400 || resp.status === 422
                ? "invalid_request"
                : "payment_unavailable";
      const details: Rec = { http_status: resp.status };
      const retry = resp.headers.get("retry-after");
      if (retry && /^[0-9]{1,8}$/.test(retry)) details.retry_after_seconds = Number(retry);
      if (code === "rate_limited") details.retryable = true;
      return fail(code, ERROR_MESSAGES[code], details);
    }
    if (!isRec(data)) return malformed();
    return data;
  }

  async run(args: Rec): Promise<Rec> {
    let outcome: Rec;
    let active: Saved | undefined;
    try {
      // Always ask the gateway first, including when the tool is not enabled locally.
      const config = await this.api("GET", "/config");
      const caip = NETWORK_CONFIG[this.c.network].caip;
      if (typeof config.enabled !== "boolean" || typeof config.kill_switch_active !== "boolean" || typeof config.network !== "string") {
        malformed();
      }
      const available = config.enabled === true && config.kill_switch_active === false && config.network === caip;
      if (!available && !(args.action === "status" && config.network === caip)) {
        outcome = {
          ok: false,
          available: false,
          status: "not_available",
          error: "not_available_on_network",
          network: caip,
          message: "Pay any invoice with KAS is not available on this network.",
          spent_sompi: "0",
          spent_kas: "0",
        };
      } else {
        if (!isRec(args)) fail("invalid_request", "Invoice tool input must be an object.");
        only(args, Object.keys(INVOICE_TOOL_INPUT_SCHEMA.properties as Rec));
        if (args.action !== "quote" && args.action !== "execute" && args.action !== "status") {
          fail("invalid_request", "action must be quote, execute, or status.");
        }
        if (typeof config.simulated !== "boolean" || !Array.isArray(config.rails) || !isRec(config.limits)) malformed();
        const limits = config.limits as Rec;
        for (const k of ["min_invoice_ttl_seconds", "max_quote_ttl_seconds", "send_close_buffer_seconds"]) {
          if (typeof limits[k] !== "number" || !Number.isSafeInteger(limits[k]) || (limits[k] as number) < 0) malformed();
        }
        if (this.c.network === "mainnet" && config.simulated === true && args.action !== "status") {
          fail("payment_unavailable", "Simulated invoice payments are not allowed on Mainnet.");
        }
        outcome = await this.c.ledger.withLock(async () => {
          this.c.assertActive();
          const records = this.load();
          {
            if (args.action === "status") {
              const id = uuid(args.payment_id, "payment_id");
              active = records.find((r) => r.scope === this.c.scope && r.paymentId === id);
              if (!active) return fail("not_found", "No invoice payment with this identifier belongs to the active wallet.");
              return await this.status(active, records);
            }
            const enabled = this.c.env.KASGATE_INVOICE_PAYMENTS_ENABLED?.trim().toLowerCase();
            if (enabled !== "true") {
              if (enabled !== undefined && enabled !== "" && enabled !== "false") {
                return fail("locally_disabled", "Invalid KASGATE_INVOICE_PAYMENTS_ENABLED value; use true or false.");
              }
              return fail(
                "locally_disabled",
                "Invoice payments are disabled locally. The wallet owner can enable them by setting KASGATE_INVOICE_PAYMENTS_ENABLED=true.",
              );
            }
            if (this.c.budgetKeyMode) {
              return fail(
                "budget_key_restricted",
                "The active agent budget key pays only KasGate paid endpoints. Invoice payments require the local wallet or an agent subkey.",
              );
            }
            this.c.checkBudget(0n);
            if (args.action === "quote") return await this.quote(args, config, records);
            const id = uuid(args.quote_id, "quote_id");
            active = records.find((r) => r.scope === this.c.scope && r.quoteId === id);
            if (!active) return fail("quote_not_found", "No matching quote belongs to the active wallet. Request a quote first.");
            return await this.execute(args, active, config, records);
          }
        });
      }
    } catch (err) {
      let code = "invoice_payment_error";
      let message = "The invoice payment could not be completed.";
      let details: Rec = {};
      if (err instanceof InvoiceError) {
        code = err.code;
        message = err.message;
        details = err.details;
      } else if (err instanceof PolicyError) {
        code = "budget_or_policy_blocked";
        message = err.message.replaceAll(/[\u2013\u2014]/g, ",");
      } else if (err instanceof Error && err.name.startsWith("AgentKey")) {
        code = "agent_key_inactive";
        message = "The active agent key is revoked, expired, or invalid.";
      }
      const sent = active !== undefined && isSent(active);
      outcome = {
        ok: false,
        available: true,
        status: code === "x402_unsupported" ? "refused" : "error",
        error: code,
        message,
        ...details,
        ...(active?.paymentId ? { payment_id: active.paymentId } : {}),
        ...(sent && active?.txid ? { buyer_kas_txid: active.txid } : {}),
        spent_sompi: sent ? null : "0",
        spent_kas: sent ? null : "0",
        ...(sent ? { warning: "A Kaspa transaction may already have been sent. Check the existing payment and do not pay again." } : {}),
      };
    }
    return this.redact(outcome);
  }

  private redact(data: Rec): Rec {
    let text = JSON.stringify(data);
    const secrets = [...this.c.redactionTokens()];
    try {
      for (const r of this.load()) {
        if (r.secret) secrets.push(r.secret);
        if (r.x402?.accepted && isRec(r.x402.accepted)) {
          const extra = r.x402.accepted.extra;
          if (isRec(extra)) {
            for (const [k, v] of Object.entries(extra)) {
              if (/credential|secret|token|nonce|signature/i.test(k) && typeof v === "string") secrets.push(v);
            }
          }
        }
      }
    } catch {
      // The operation itself fails closed when local records cannot be read.
    }
    for (const s of secrets) {
      if (s && s.length >= 16) {
        const escaped = JSON.stringify(s).slice(1, -1);
        text = text.split(escaped).join("[REDACTED]");
      }
    }
    return JSON.parse(text) as Rec;
  }

  private deadlines(data: Rec, config: Rec): void {
    const limits = config.limits as Rec;
    const now = Date.now();
    const invoice = time(data.invoice_expires_at);
    const quote = time(data.quote_expires_at);
    const send = time(data.send_expires_at);
    if (![invoice, quote, send].every(Number.isFinite)) malformed();
    const minTtl = Math.max(240, limits.min_invoice_ttl_seconds as number);
    const buffer = Math.max(60, limits.send_close_buffer_seconds as number);
    if (invoice - now < minTtl * 1000) fail("invoice_expiring", minTtl === 240 ? undefined : "The invoice expires too soon to pay safely.");
    if (now >= send || now >= quote - buffer * 1000) fail("quote_expired");
  }

  private recipientPolicy(chain: string, recipient: string): void {
    if (!isSlugAllowed("pay-any-invoice", this.c.policy)) {
      throw new PolicyError("Invoice payments are blocked by the wallet seller allowlist. The owner must allow pay-any-invoice.");
    }
    const raw = this.c.env.KASGATE_INVOICE_ALLOWED_RECIPIENTS;
    if (raw === undefined) return;
    const entries = raw.split(",").map((s) => s.trim());
    const valid = entries.every((e) => /^(base|bnb|solana):[A-Za-z0-9]+$/.test(e));
    if (!valid) {
      throw new PolicyError("Invalid KASGATE_INVOICE_ALLOWED_RECIPIENTS: use comma separated chain and recipient entries.");
    }
    const allowed = entries.some((e) => {
      const i = e.indexOf(":");
      return e.slice(0, i) === chain && sameAddress(chain, e.slice(i + 1), recipient);
    });
    if (!allowed) throw new PolicyError("The invoice recipient is not in the local invoice recipient allowlist.");
  }

  private validateTerms(q: Rec, config: Rec): bigint {
    const deposit = sompi(q.deposit_amount_sompi);
    const total = sompi(q.total_buyer_sompi);
    const fee = sompi(q.platform_fee_sompi ?? 0);
    if (deposit <= 0n || total !== deposit || fee !== 0n) malformed();
    try {
      if (kasToSompi(String(q.total_buyer_kas)) !== total || kasToSompi(String(q.deposit_amount_kas)) !== deposit) malformed();
    } catch {
      malformed();
    }
    if (
      q.network !== NETWORK_CONFIG[this.c.network].caip ||
      typeof q.refund_address !== "string" ||
      q.refund_address.toLowerCase() !== this.c.key.address.toLowerCase() ||
      q.simulated !== config.simulated
    ) {
      return fail("terms_mismatch", "The gateway payment terms do not match the active wallet, network, or simulation mode.");
    }
    return total;
  }

  private async external(x: Pick<X402Saved, "url" | "method" | "body" | "contentType">, proof?: string): Promise<Response> {
    publicUrl(x.url);
    const headers: Record<string, string> = { Accept: "application/json, */*" };
    if (x.contentType) headers["Content-Type"] = x.contentType;
    if (proof) headers["PAYMENT-SIGNATURE"] = proof;
    const init: RequestInit = {
      method: x.method,
      headers,
      redirect: "error",
      ...(x.body !== undefined ? { body: x.body } : {}),
    };
    let resp: Response;
    try {
      resp = await (this.c.externalFetch ?? pinnedFetch)(x.url, init);
    } catch (err) {
      if (err instanceof InvoiceError) throw err;
      return fail("x402_unavailable", "The external x402 endpoint could not be reached safely. Redirects are not followed.");
    }
    if (resp.status >= 300 && resp.status < 400) {
      await resp.body?.cancel().catch(() => undefined);
      fail("unsafe_url", "The x402 endpoint returned a redirect. Redirects are not followed.");
    }
    return resp;
  }

  private async challenge(input: unknown): Promise<{ invoice: Rec; x402: X402Saved }> {
    if (!isRec(input)) return fail("invalid_request", "x402 must be an object.");
    only(input, ["url", "method", "body"]);
    const url = publicUrl(input.url);
    const method = input.method ?? "GET";
    if (method !== "GET" && method !== "POST") return fail("invalid_request", "x402.method must be GET or POST.");
    if (input.body !== undefined && (typeof input.body !== "string" || method !== "POST" || Buffer.byteLength(input.body) > LIMIT)) {
      return fail("invalid_request", "x402.body must be a string of at most 64 KB and is allowed only with POST.");
    }
    const req: Pick<X402Saved, "url" | "method" | "body" | "contentType"> = { url: url.toString(), method };
    if (typeof input.body === "string") {
      req.body = input.body;
      let json = false;
      try {
        JSON.parse(input.body);
        json = true;
      } catch {
        json = false;
      }
      req.contentType = json ? "application/json" : "text/plain";
    }
    const resp = await this.external(req);
    if (resp.status >= 200 && resp.status < 300) {
      await resp.body?.cancel().catch(() => undefined);
      return fail("x402_not_required", "The endpoint did not request a payment. No payment was made.");
    }
    if (resp.status !== 402) {
      await resp.body?.cancel().catch(() => undefined);
      return fail("x402_unavailable", "The endpoint did not return an x402 payment challenge.");
    }
    const header = resp.headers.get("payment-required");
    if (resp.headers.get("x-kasgate-truncated") === "1") fail("response_too_large", "The x402 challenge exceeded 64 KB.");
    const body = await readBounded(resp, LIMIT);
    if (header !== null && Buffer.byteLength(header) > LIMIT) fail("response_too_large", "The x402 challenge exceeded 64 KB.");

    const unsupported = (): never =>
      fail(
        "x402_unsupported",
        "This x402 endpoint is not supported. Standard x402 payments require a signed payment authorization, which paying an invoice with KAS cannot provide. Only x402 version 2 transaction proof payments in USDC on Base to a single use recipient are supported. Use the endpoint's own supported wallet or a native Kaspa payment option instead. No payment was made.",
      );

    let parsed: unknown;
    try {
      parsed = header !== null ? JSON.parse(Buffer.from(header, "base64").toString("utf8")) : JSON.parse(body.text);
    } catch {
      return unsupported();
    }
    if (!isRec(parsed) || parsed.x402Version !== 2 || !Array.isArray(parsed.accepts)) return unsupported();
    const supported = parsed.accepts.filter((a): a is Rec => {
      if (!isRec(a) || !isRec(a.extra)) return false;
      const e = a.extra;
      const binding = e.bindingMode ?? e.binding;
      return (
        a.scheme === "exact" &&
        (a.network === "eip155:8453" || a.network === "base") &&
        typeof a.asset === "string" &&
        a.asset.toLowerCase() === BASE_USDC.toLowerCase() &&
        e.assetTransferMethod === "transaction-proof" &&
        binding === "instrument" &&
        (e.binding === undefined || e.binding === "instrument") &&
        (e.bindingMode === undefined || e.bindingMode === "instrument")
      );
    });
    const accepted = supported[0];
    if (!accepted) return unsupported();
    const extra = accepted.extra as Rec;
    for (const k of ["depositMemo", "memo", "destinationTag", "destination_tag", "callData", "call_data"]) {
      if ((extra[k] !== undefined && extra[k] !== null && extra[k] !== "") || (accepted[k] !== undefined && accepted[k] !== null && accepted[k] !== "")) {
        fail("unsupported_asset", "This x402 payment requires a memo, destination tag, or contract call, which is not supported. No payment was made.");
      }
    }
    if (extra.requestHash !== undefined || extra.requestBindingProfile !== undefined || extra.requestBindingParams !== undefined) {
      fail("x402_unsupported", "This x402 endpoint requires request binding verification that this tool does not support. No payment was made.");
    }
    if (typeof accepted.payTo !== "string" || !/^0x[0-9a-fA-F]{40}$/.test(accepted.payTo)) {
      return fail("x402_unsupported", "This x402 endpoint did not allocate a valid single use recipient. No payment was made.");
    }
    if (typeof accepted.amount !== "string" || !/^[1-9][0-9]{0,30}$/.test(accepted.amount)) {
      return fail("x402_unsupported", "This x402 endpoint returned an invalid payment amount. No payment was made.");
    }
    const deadlines: number[] = [];
    if (extra.expiresAt !== undefined) {
      const t = time(extra.expiresAt);
      if (!Number.isFinite(t)) return fail("x402_unsupported", "This x402 endpoint returned an invalid expiry. No payment was made.");
      deadlines.push(t);
    }
    if (accepted.maxTimeoutSeconds !== undefined) {
      const s = accepted.maxTimeoutSeconds;
      if (typeof s !== "number" || !Number.isFinite(s) || s <= 0 || s > 31536000) {
        return fail("x402_unsupported", "This x402 endpoint returned an invalid expiry. No payment was made.");
      }
      deadlines.push(Date.now() + Math.floor(s * 1000));
    }
    if (deadlines.length === 0) return fail("x402_unsupported", "This x402 endpoint did not provide an expiry. No payment was made.");
    const deadline = new Date(Math.min(...deadlines)).toISOString();
    return {
      invoice: {
        chain: "base",
        asset: "USDC",
        recipient_address: accepted.payTo,
        amount: fromAtomic(BigInt(accepted.amount), 6),
        invoice_expires_at: deadline,
      },
      x402: { ...req, accepted, deadline },
    };
  }

  private async quote(args: Rec, config: Rec, records: Saved[]): Promise<Rec> {
    const hasInvoice = args.invoice !== undefined;
    const hasX402 = args.x402 !== undefined;
    if (hasInvoice === hasX402) fail("invalid_request", "quote requires exactly one of invoice or x402.");
    let invoice: Rec;
    let x402: X402Saved | undefined;
    let storeDomain: string | undefined;
    if (hasX402) {
      const result = await this.challenge(args.x402);
      invoice = result.invoice;
      x402 = result.x402;
    } else {
      if (!isRec(args.invoice)) return fail("invalid_request", "invoice must be an object.");
      invoice = args.invoice;
      only(invoice, ["chain", "asset", "recipient_address", "amount", "invoice_expires_at", "invoice_reference", "store_domain"]);
      if (invoice.store_domain !== undefined) storeDomain = str(invoice.store_domain, "invoice.store_domain", 253);
    }
    const chain = str(invoice.chain, "invoice.chain", 32);
    const asset = str(invoice.asset, "invoice.asset", 32);
    const recipient = str(invoice.recipient_address, "invoice.recipient_address", 128).trim();
    const rails = config.rails as unknown[];
    const rail = rails.find((r): r is Rec => isRec(r) && r.chain === chain && r.asset === asset);
    if (!rail || (x402 && rail.x402_supported !== true)) fail("unsupported_asset");
    const decimals = rail!.decimals;
    if (typeof decimals !== "number" || !Number.isInteger(decimals) || decimals < 1 || decimals > 18) return malformed();
    const amount = atomic(invoice.amount, decimals);
    if (amount === null) return fail("amount_out_of_range", "The invoice amount must be a positive decimal string with precision supported by the asset.");
    const expiry = time(invoice.invoice_expires_at);
    if (!Number.isFinite(expiry)) fail("invalid_request", "invoice_expires_at must be a date and time with a timezone offset.");
    const minTtl = Math.max(240, (config.limits as Rec).min_invoice_ttl_seconds as number);
    if (expiry - Date.now() < minTtl * 1000) fail("invoice_expiring");
    this.recipientPolicy(chain, recipient);

    const source = x402 ? "x402" : "mcp";
    const body: Rec = {
      chain,
      asset,
      recipient_address: recipient,
      amount: invoice.amount,
      invoice_expires_at: invoice.invoice_expires_at,
      refund_address: this.c.key.address,
      source,
    };
    let reference: string | undefined;
    if (invoice.invoice_reference !== undefined) {
      reference = str(invoice.invoice_reference, "invoice.invoice_reference", 256).trim();
      body.invoice_reference = reference;
    }
    if (args.test_scenario !== undefined) {
      if (!config.simulated || this.c.network === "mainnet") fail("invalid_request", "test_scenario is allowed only for simulated Testnet payments.");
      body.test_scenario = str(args.test_scenario, "test_scenario", 32);
    }
    this.duplicateCheck(records, { quote: { ...body, source }, ...(reference ? { reference } : {}), quoteId: "", scope: this.c.scope });

    const q = await this.api("POST", "/quotes", body);
    const id = uuidFromGateway(q.quote_id);
    const total = this.validateTerms(q, config);
    if (
      q.source !== source ||
      q.chain !== chain ||
      q.asset !== asset ||
      q.rail !== rail!.rail ||
      !sameAddress(chain, q.recipient_address, recipient) ||
      q.output_amount_atomic !== amount.toString() ||
      q.output_decimals !== decimals ||
      atomic(q.output_amount, decimals) !== amount ||
      time(q.invoice_expires_at) !== expiry
    ) {
      fail("terms_mismatch", "The gateway quote does not match the requested invoice. No payment was made.");
    }
    this.deadlines(q, config);
    if (records.some((r) => r.quoteId === id)) malformed();

    const saved: Saved = {
      quoteId: id,
      scope: this.c.scope,
      quote: publicData(q),
      ...(storeDomain ? { storeDomain } : {}),
      ...(x402 ? { x402 } : {}),
      ...(reference ? { reference } : {}),
    };
    records.push(saved);
    this.save(records);

    let withinBudget = true;
    let budgetMessage: string | undefined;
    try {
      this.c.checkBudget(total);
    } catch (err) {
      withinBudget = false;
      budgetMessage = err instanceof Error ? err.message : "Payment blocked by wallet policy.";
    }
    return {
      ok: true,
      available: true,
      ...publicData(q),
      status: "quoted",
      spent_sompi: "0",
      spent_kas: "0",
      within_budget: withinBudget,
      ...(budgetMessage ? { budget_message: budgetMessage } : {}),
      next_step: "Review the recipient and cost. To pay, call execute with this quote id, a maximum total in KAS including the Kaspa network fee, and a unique idempotency key.",
    };
  }

  private duplicateCheck(records: Saved[], current: Pick<Saved, "quote" | "reference" | "quoteId" | "scope">): void {
    const q = current.quote;
    for (const r of records) {
      if (r.quoteId === current.quoteId || r.phase === undefined || r.phase === "rejected" || r.closedUnpaid) continue;
      if (r.quote.network !== q.network || r.quote.chain !== q.chain) continue;
      if (!sameAddress(q.chain, r.quote.recipient_address, q.recipient_address)) continue;
      if (
        (current.reference !== undefined && r.reference === current.reference && r.quote.asset === q.asset) ||
        (q.source === "x402" && r.quote.source === "x402")
      ) {
        fail("duplicate_invoice");
      }
    }
  }

  private verifyPayment(saved: Saved, p: Rec, config?: Rec): void {
    const q = saved.quote;
    const id = uuidFromGateway(p.payment_id);
    if (p.quote_id !== saved.quoteId || (saved.paymentId !== undefined && saved.paymentId !== id)) {
      fail("terms_mismatch", "The gateway payment does not match the accepted quote.");
    }
    for (const k of [
      "network", "source", "rail", "chain", "asset", "output_amount_atomic", "output_decimals",
      "deposit_amount_sompi", "total_buyer_sompi", "simulated",
    ]) {
      if (p[k] !== q[k]) fail("terms_mismatch", "The gateway payment changed the accepted quote terms. Do not send another payment.");
    }
    if (
      !sameAddress(q.chain, p.recipient_address, q.recipient_address) ||
      typeof p.refund_address !== "string" ||
      p.refund_address.toLowerCase() !== this.c.key.address.toLowerCase() ||
      (p.platform_fee_sompi ?? 0) !== 0
    ) {
      fail("terms_mismatch", "The gateway payment changed the recipient or refund address. Do not send another payment.");
    }
    if (config) {
      this.validateTerms(p, config);
      const deposit = p.deposit_address;
      if (typeof deposit !== "string") fail("payment_unavailable", "The gateway did not provide deposit instructions.");
      let prefix = "";
      try {
        prefix = scriptPublicKeyForAddress(deposit as string).prefix;
      } catch {
        fail("terms_mismatch", "The gateway returned an invalid Kaspa deposit address.");
      }
      if (prefix + ":" !== NETWORK_CONFIG[this.c.network].addressPrefix || (deposit as string).toLowerCase() === this.c.key.address.toLowerCase()) {
        fail("terms_mismatch", "The gateway deposit address is not valid for this payment.");
      }
      for (const k of ["quote_expires_at", "send_expires_at", "invoice_expires_at"]) {
        const a = time(p[k]);
        const b = time(q[k]);
        if (!Number.isFinite(a) || !Number.isFinite(b) || a > b) {
          fail("terms_mismatch", "The gateway payment returned inconsistent deadlines.");
        }
      }
    }
  }

  private secretHeaders(saved: Saved): Record<string, string> {
    if (!saved.secret) return fail("storage_error", "The local access record for this invoice payment is missing.");
    return { "X-Payment-Secret": saved.secret };
  }

  private async execute(args: Rec, saved: Saved, config: Rec, records: Saved[]): Promise<Rec> {
    if (args.invoice !== undefined || args.x402 !== undefined || args.test_scenario !== undefined) {
      fail("invalid_request", "execute uses the saved quote; it cannot change invoice details.");
    }
    const maxText = str(args.max_total_kas, "max_total_kas", 32);
    const key = str(args.idempotency_key, "idempotency_key", 128).trim();
    if (/[^\x21-\x7e]/.test(key)) fail("invalid_request", "idempotency_key must contain printable ASCII characters without spaces.");
    let max: bigint;
    try {
      if (!/^[0-9]+(\.[0-9]{1,8})?$/.test(maxText)) throw new Error("invalid");
      max = kasToSompi(maxText);
    } catch {
      return fail("invalid_request", "max_total_kas must be a positive KAS decimal string.");
    }

    const other = records.find((r) => r !== saved && r.idempotencyKey === key);
    if (other) fail("conflict", "This idempotency key is already used by another invoice payment.");
    if (saved.idempotencyKey !== undefined) {
      if (saved.idempotencyKey !== key || saved.maxTotalKas !== sompiToKas(max)) {
        fail("conflict", "This quote already has an execution with a different idempotency key or maximum amount.");
      }
      if (isSent(saved) || saved.phase === "rejected") return await this.status(saved, records);
    }

    const q = saved.quote;
    const total = this.validateTerms(q, config);
    this.deadlines(q, config);
    this.recipientPolicy(String(q.chain), String(q.recipient_address));
    this.duplicateCheck(records, saved);
    if (total > max) fail("price_guard", "The quoted cost exceeds max_total_kas. No payment was made.");
    this.c.assertActive();
    this.c.checkBudget(total);

    let payment: Rec;
    if (saved.paymentId) {
      payment = await this.api("GET", "/payments/" + saved.paymentId, undefined, this.secretHeaders(saved));
    } else {
      const firstAttempt = !saved.secret;
      if (!saved.secret) {
        saved.secret = randomBytes(32).toString("hex");
        saved.idempotencyKey = key;
        saved.maxTotalKas = sompiToKas(max);
        const outreach = this.c.env.KASGATE_INVOICE_OUTREACH_OPT_IN?.trim().toLowerCase() === "true" && saved.storeDomain !== undefined;
        saved.createBody = {
          quote_id: saved.quoteId,
          max_total_kas: sompiToKas(max),
          confirmed: true,
          outreach_opt_in: outreach,
          ...(outreach ? { store_domain: saved.storeDomain } : {}),
        };
        saved.phase = "creating";
        this.save(records);
      }
      try {
        payment = await this.api("POST", "/payments", saved.createBody, {
          ...this.secretHeaders(saved),
          "Idempotency-Key": key,
        });
      } catch (err) {
        const status = err instanceof InvoiceError ? err.details.http_status : undefined;
        if (firstAttempt && typeof status === "number" && status >= 400 && status < 500) {
          delete saved.phase;
          delete saved.secret;
          delete saved.idempotencyKey;
          delete saved.maxTotalKas;
          delete saved.createBody;
          this.save(records);
        }
        throw err;
      }
      saved.paymentId = uuidFromGateway(payment.payment_id);
      saved.phase = "created";
      this.save(records);
    }

    let reservation: string | null = null;
    let broadcastAttempted = false;
    try {
      this.verifyPayment(saved, payment, config);
      if (payment.status !== "awaiting_payment" || (payment.buyer_kas_txid !== null && payment.buyer_kas_txid !== undefined)) {
        fail("conflict", "This invoice payment is not awaiting a deposit. Check its status and do not send another payment.");
      }
      this.deadlines(payment, config);
      const depositAddress = String(payment.deposit_address);
      const utxoResp = await this.c.fetch(this.c.kaspaApiUrl + "/addresses/" + encodeURIComponent(this.c.key.address) + "/utxos", {
        method: "GET",
        headers: { Accept: "application/json" },
        signal: AbortSignal.timeout(15000),
      });
      if (!utxoResp.ok) fail("payment_unavailable", "Could not read the wallet's Kaspa funds.");
      const utxos = parseRestUtxos((await utxoResp.json()) as unknown, scriptPublicKeyForAddress(this.c.key.address).scriptHex);
      const feeRate = await this.c.feeRate();
      const plan = planKaspaPaymentTx({
        payerAddress: this.c.key.address,
        utxos,
        outputs: [{ address: depositAddress, amountSompi: total }],
        payloadUtf8: "kasgate:v1:" + saved.paymentId,
        feerateSompiPerGram: feeRate,
      });
      const enforce = (amount: bigint): void => {
        this.c.assertActive();
        this.deadlines(q, config);
        this.deadlines(payment, config);
        this.recipientPolicy(String(q.chain), String(q.recipient_address));
        if (amount > max) fail("price_guard", "The payment plus the Kaspa network fee exceeds max_total_kas. No payment was made.");
        this.c.checkBudget(amount);
      };
      enforce(plan.totalSpentSompi);

      // Recheck availability so a newly activated kill switch stops the deposit.
      const latest = await this.api("GET", "/config");
      if (
        latest.enabled !== true ||
        latest.kill_switch_active !== false ||
        latest.network !== NETWORK_CONFIG[this.c.network].caip ||
        latest.simulated !== config.simulated
      ) {
        fail("not_available_on_network", "Pay any invoice with KAS is not available on this network.", { available: false });
      }
      enforce(plan.totalSpentSompi);
      const signed = signPlannedKaspaTx(plan, this.c.key);
      const rail: PaymentRail = saved.x402 ? "x402" : "mpp-charge";
      reservation = this.c.ledger.recordSpend({
        slug: "pay-any-invoice",
        amountSompi: signed.totalSpentSompi,
        rail,
        reference: signed.txId,
        agentKeyId: this.c.agentKeyId,
        agentLabel: this.c.agentLabel,
        state: "reserved",
      }).id;
      saved.phase = "broadcasting";
      saved.txid = signed.txId;
      saved.reservationId = reservation;
      saved.spentSompi = signed.totalSpentSompi.toString();
      saved.minerFeeSompi = signed.minerFeeSompi.toString();
      this.save(records);

      // Final synchronous check immediately before broadcast.
      this.deadlines(payment, config);
      this.c.assertActive();
      broadcastAttempted = true;
      let broadcast: Response;
      try {
        broadcast = await this.c.fetch(this.c.kaspaApiUrl + "/transactions", {
          method: "POST",
          headers: { Accept: "application/json", "Content-Type": "application/json" },
          body: JSON.stringify(signed.submitBody),
          signal: AbortSignal.timeout(15000),
        });
      } catch {
        saved.phase = "uncertain";
        this.save(records);
        return this.pending(saved, "The Kaspa broadcast result is unknown. Check the existing payment status and do not send another payment.");
      }
      if (!broadcast.ok) {
        this.c.ledger.releaseSpend(reservation);
        reservation = null;
        saved.phase = "rejected";
        delete saved.txid;
        this.save(records);
        return fail("broadcast_rejected", "The Kaspa node rejected the transaction. No funds were sent by this attempt.");
      }
      saved.phase = "broadcast";
      this.c.ledger.commitSpend(reservation, { amountSompi: signed.totalSpentSompi, reference: signed.txId });
      this.save(records);
    } catch (err) {
      if (!broadcastAttempted) {
        if (reservation !== null) this.c.ledger.releaseSpend(reservation);
        if (saved.phase === "broadcasting") {
          saved.phase = "created";
          delete saved.txid;
          delete saved.reservationId;
          delete saved.spentSompi;
          delete saved.minerFeeSompi;
          this.save(records);
        }
      }
      throw err;
    }

    try {
      const submitted = await this.api("POST", "/payments/" + saved.paymentId + "/payment", { txid: saved.txid! }, this.secretHeaders(saved));
      this.verifyPayment(saved, submitted);
      saved.submitted = true;
      this.save(records);
      return await this.result(saved, submitted, records);
    } catch {
      return this.pending(saved, "The Kaspa transaction was sent, but the gateway has not confirmed it yet. Check the existing payment status and do not send another payment.");
    }
  }

  private spendInfo(saved: Saved): Rec {
    if (isSent(saved) && saved.spentSompi !== undefined) {
      return {
        spent_sompi: saved.spentSompi,
        spent_kas: sompiToKas(BigInt(saved.spentSompi)),
        ...(saved.minerFeeSompi !== undefined
          ? { network_fee_sompi: saved.minerFeeSompi, network_fee_kas: sompiToKas(BigInt(saved.minerFeeSompi)) }
          : {}),
        ...(saved.txid ? { buyer_kas_txid: saved.txid } : {}),
      };
    }
    return { spent_sompi: "0", spent_kas: "0" };
  }

  private pending(saved: Saved, message: string): Rec {
    return {
      ok: true,
      available: true,
      ...publicData(saved.quote),
      payment_id: saved.paymentId,
      status: saved.phase === "uncertain" ? "broadcast_unknown" : "submission_pending",
      ...this.spendInfo(saved),
      message,
    };
  }

  private async status(saved: Saved, records: Saved[]): Promise<Rec> {
    if (!saved.paymentId) {
      // Recover an order whose creation response was lost, using the same secret and idempotency key.
      return fail("payment_unknown", "The invoice order was not confirmed. Check the gateway or retry the same execution with the same idempotency key.");
    }
    const route = "/payments/" + saved.paymentId;
    const headers = this.secretHeaders(saved);
    let p = await this.api("GET", route, undefined, headers);
    this.verifyPayment(saved, p, undefined);
    const warnings: Rec[] = [];

    if (isSent(saved) && saved.txid && !p.buyer_kas_txid && p.status === "awaiting_payment") {
      try {
        const submitted = await this.api("POST", route + "/payment", { txid: saved.txid }, headers);
        this.verifyPayment(saved, submitted);
        p = submitted;
        saved.submitted = true;
        this.save(records);
      } catch (err) {
        warnings.push(errorInfo(err));
      }
    } else if (p.buyer_kas_txid && !saved.submitted) {
      saved.submitted = true;
      this.save(records);
    }

    if (!TERMINAL.has(String(p.status))) {
      try {
        const synced = await this.api("POST", route + "/sync", undefined, headers);
        this.verifyPayment(saved, synced);
        p = synced;
      } catch (err) {
        warnings.push(errorInfo(err));
      }
    }
    if (!isSent(saved) && (p.status === "expired" || p.status === "cancelled") && !p.buyer_kas_txid && !saved.closedUnpaid) {
      saved.closedUnpaid = true;
      this.save(records);
    }
    const out = await this.result(saved, p, records);
    if (warnings.length > 0) out.warnings = warnings;
    return out;
  }

  private async result(saved: Saved, p: Rec, records: Saved[]): Promise<Rec> {
    const verifiedDelivery =
      p.status === "delivered" &&
      typeof p.payout_tx_hash === "string" &&
      p.payout_tx_hash.length > 0 &&
      p.actual_output_atomic === saved.quote.output_amount_atomic;

    if (saved.x402 && verifiedDelivery && !saved.x402.attempted) {
      const x = saved.x402;
      x.attempted = true;
      x.response = {
        delivered: false,
        message: "The paid request was attempted. If the content is missing, use the payment proof; do not pay again.",
      };
      this.save(records);
      try {
        const payout = String(p.payout_tx_hash);
        const proof = Buffer.from(
          JSON.stringify({
            x402Version: 2,
            accepted: x.accepted,
            payload: { txHash: payout, transactionId: payout },
          }),
          "utf8",
        ).toString("base64");
        const resp = await this.external(x, proof);
        const body = await readBounded(resp, 16 * 1024, true);
        const delivered = resp.status >= 200 && resp.status < 300;
        x.response = {
          delivered,
          http_status: resp.status,
          body: body.text,
          truncated: body.truncated || resp.headers.get("x-kasgate-truncated") === "1",
          untrusted: true,
          ...(!delivered
            ? { message: "The endpoint did not deliver the content. Use the payment proof; do not pay again." }
            : {}),
        };
      } catch {
        x.response = {
          delivered: false,
          message: "The endpoint did not deliver the content. Use the payment proof; do not pay again.",
        };
      }
      this.save(records);
    }

    return {
      ok: true,
      available: true,
      ...publicData(p),
      ...this.spendInfo(saved),
      exact_delivery_verified: verifiedDelivery,
      refund: {
        address: saved.quote.refund_address,
        refund_txid: p.refund_txid ?? null,
        refund_amount_sompi: p.refund_amount_sompi ?? null,
        refund_amount_kas: p.refund_amount_kas ?? null,
      },
      ...(saved.phase && !isSent(saved) && saved.phase !== "rejected"
        ? { local_notice: "No Kaspa transaction has been broadcast by this wallet for this payment." }
        : {}),
      ...(saved.phase === "rejected" ? { local_notice: "The Kaspa node rejected the transaction for this payment." } : {}),
      ...(saved.x402
        ? {
            x402_response: saved.x402.response ?? null,
            payment_proof: verifiedDelivery ? { payout_tx_hash: p.payout_tx_hash } : null,
          }
        : {}),
    };
  }
}

function isSent(saved: Saved): boolean {
  return saved.phase === "broadcasting" || saved.phase === "broadcast" || saved.phase === "uncertain";
}

function uuidFromGateway(v: unknown): string {
  if (typeof v !== "string" || !UUID_RE.test(v)) return malformed();
  return v.toLowerCase();
}

function errorInfo(err: unknown): Rec {
  if (err instanceof InvoiceError) return { error: err.code, message: err.message, ...err.details };
  return { error: "payment_unavailable", message: ERROR_MESSAGES.payment_unavailable };
}
