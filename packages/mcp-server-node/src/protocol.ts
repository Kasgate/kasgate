/** HTTP 402 challenge parsing and credential encoding for MPP (method="kaspa") and x402. */

import { parseSompiString } from "./sompi.js";
import type {
  MppChargeDetails,
  MppSessionDetails,
  Parsed402Challenges,
  ParsedChannelOffer,
  ParsedMppChallenge,
  ParsedPrepaidOffer,
  ParsedX402Challenge,
  PaymentRail,
} from "./types.js";

export class ProtocolError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ProtocolError";
  }
}

export function base64UrlEncode(input: string | Uint8Array): string {
  const buf = typeof input === "string" ? Buffer.from(input, "utf8") : Buffer.from(input);
  return buf.toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

export function base64UrlDecode(input: string): string {
  const normalized = input.replace(/-/g, "+").replace(/_/g, "/");
  const pad = normalized.length % 4 === 0 ? "" : "=".repeat(4 - (normalized.length % 4));
  return Buffer.from(normalized + pad, "base64").toString("utf8");
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * Split a combined WWW-Authenticate header value into individual "Payment ..." challenge strings.
 * Handles both multiple headers and Fetch API comma-folded WWW-Authenticate headers.
 */
export function splitWwwAuthenticateHeaders(rawValues: readonly string[]): string[] {
  const out: string[] = [];
  for (const raw of rawValues) {
    let current = "";
    let inQuotes = false;
    let escaped = false;
    for (let i = 0; i < raw.length; i += 1) {
      const ch = raw[i]!;
      if (escaped) {
        current += ch;
        escaped = false;
        continue;
      }
      if (ch === "\\" && inQuotes) {
        current += ch;
        escaped = true;
        continue;
      }
      if (ch === '"') {
        inQuotes = !inQuotes;
        current += ch;
        continue;
      }
      if (!inQuotes && ch === ",") {
        const rest = raw.slice(i + 1);
        if (/^\s*Payment\s+/i.test(rest)) {
          if (current.trim().length > 0) out.push(current.trim());
          current = "";
          continue;
        }
      }
      current += ch;
    }
    if (current.trim().length > 0) out.push(current.trim());
  }
  return out;
}

/** Parse key="value" parameters from a single "Payment ..." WWW-Authenticate challenge. */
export function parseMppAuthParams(challengeHeader: string): Record<string, string> | null {
  const trimmed = challengeHeader.trim();
  if (!/^Payment\s+/i.test(trimmed)) {
    return null;
  }
  const rest = trimmed.replace(/^Payment\s+/i, "");
  const params: Record<string, string> = {};
  const paramRe = /([a-zA-Z0-9_-]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^,\s]+))/g;
  let match: RegExpExecArray | null;
  while ((match = paramRe.exec(rest)) !== null) {
    const key = match[1]?.toLowerCase();
    const rawVal = match[2] !== undefined ? match[2].replace(/\\(.)/g, "$1") : (match[3] ?? "");
    if (key) {
      params[key] = rawVal;
    }
  }
  return params;
}

export function parseMppChallengeHeader(challengeHeader: string): ParsedMppChallenge | null {
  const params = parseMppAuthParams(challengeHeader);
  if (params === null) return null;
  if (params.method !== "kaspa") return null;
  if (params.intent !== "charge" && params.intent !== "session") return null;
  const id = params.id;
  const realm = params.realm;
  const expires = params.expires;
  const requestB64 = params.request;
  if (!id || !realm || !expires || !requestB64) {
    throw new ProtocolError("MPP Payment challenge is missing required parameters (id, realm, expires, request)");
  }

  let reqObj: unknown;
  try {
    reqObj = JSON.parse(base64UrlDecode(requestB64));
  } catch {
    throw new ProtocolError("MPP Payment challenge request parameter is not valid base64url JSON");
  }
  if (!isRecord(reqObj) || !isRecord(reqObj.methodDetails)) {
    throw new ProtocolError("MPP Payment challenge request JSON is missing methodDetails");
  }

  const amountSompi = parseSompiString(reqObj.amount, "MPP amount");
  if (amountSompi <= 0n) {
    throw new ProtocolError("MPP Payment challenge amount must be positive");
  }
  const currency = typeof reqObj.currency === "string" ? reqObj.currency : "KAS";
  const recipient = typeof reqObj.recipient === "string" ? reqObj.recipient : "";
  const details = reqObj.methodDetails;
  const network = typeof details.network === "string" ? details.network : "";
  if (!network || !recipient) {
    throw new ProtocolError("MPP Payment challenge is missing network or recipient");
  }

  let chargeDetails: MppChargeDetails | null = null;
  let sessionDetails: MppSessionDetails | null = null;

  if (params.intent === "charge") {
    const merchantAddress =
      typeof details.merchantAddress === "string" ? details.merchantAddress : recipient;
    const merchantAmountStr =
      typeof details.merchantAmountSompi === "string"
        ? details.merchantAmountSompi
        : amountSompi.toString();
    const feeAmountStr =
      typeof details.feeAmountSompi === "string" ? details.feeAmountSompi : "0";
    const merchantAmountBig = parseSompiString(merchantAmountStr, "MPP merchantAmountSompi");
    const feeAmountBig = parseSompiString(feeAmountStr, "MPP feeAmountSompi");
    if (merchantAmountBig <= 0n) {
      throw new ProtocolError("MPP charge merchantAmountSompi must be positive");
    }
    if (amountSompi < merchantAmountBig + feeAmountBig) {
      throw new ProtocolError(
        `MPP charge amount (${amountSompi}) is less than merchantAmountSompi + feeAmountSompi (${merchantAmountBig + feeAmountBig})`,
      );
    }
    const feeAddress = typeof details.feeAddress === "string" ? details.feeAddress : null;
    if (feeAmountBig > 0n && !feeAddress) {
      throw new ProtocolError("MPP charge advertises positive feeAmountSompi without feeAddress");
    }
    const memo = typeof details.memo === "string" ? details.memo : "";
    chargeDetails = {
      network,
      paymentId: typeof details.paymentId === "string" ? details.paymentId : null,
      merchantAddress,
      merchantAmountSompi: merchantAmountBig.toString(),
      feeAddress,
      feeAmountSompi: feeAmountBig.toString(),
      memo,
    };
  } else {
    const nonce = typeof details.nonce === "string" ? details.nonce : "";
    if (!nonce) {
      throw new ProtocolError("MPP session challenge is missing methodDetails.nonce");
    }
    sessionDetails = {
      network,
      sessionType: typeof details.sessionType === "string" ? details.sessionType : "prepaid",
      nonce,
      depositUrl: typeof details.depositUrl === "string" ? details.depositUrl : null,
    };
  }

  return {
    id,
    realm,
    method: "kaspa",
    intent: params.intent,
    expires,
    requestB64,
    digest: params.digest ?? null,
    amountSompi,
    currency,
    recipient,
    network,
    chargeDetails,
    sessionDetails,
  };
}

export function parseX402Challenge(headerValue: string | null, body?: unknown): ParsedX402Challenge | null {
  let raw: unknown;
  if (headerValue && headerValue.trim() !== "") {
    try {
      raw = JSON.parse(Buffer.from(headerValue.trim(), "base64").toString("utf8"));
    } catch {
      try {
        raw = JSON.parse(base64UrlDecode(headerValue.trim()));
      } catch {
        throw new ProtocolError("PAYMENT-REQUIRED header is not valid base64 JSON");
      }
    }
  } else if (isRecord(body)) {
    raw = body;
  } else {
    return null;
  }

  if (!isRecord(raw)) return null;
  const accepts = Array.isArray(raw.accepts) ? raw.accepts : [raw];
  const kaspaAccept = accepts.find(
    (entry) => isRecord(entry) && typeof entry.network === "string" && entry.network.startsWith("kaspa:"),
  );
  if (!isRecord(kaspaAccept)) return null;

  const amountStr =
    typeof kaspaAccept.amount === "string"
      ? kaspaAccept.amount
      : typeof kaspaAccept.maxAmountRequired === "string"
        ? kaspaAccept.maxAmountRequired
        : null;
  if (amountStr === null) {
    throw new ProtocolError("x402 challenge is missing amount");
  }
  const amountSompi = parseSompiString(amountStr, "x402 amount");
  if (amountSompi <= 0n) {
    throw new ProtocolError("x402 challenge amount must be positive");
  }

  const payTo = typeof kaspaAccept.payTo === "string" ? kaspaAccept.payTo : "";
  if (!payTo) {
    throw new ProtocolError("x402 challenge is missing payTo");
  }

  const extra = isRecord(kaspaAccept.extra) ? kaspaAccept.extra : {};
  const nonce =
    typeof kaspaAccept.nonce === "string"
      ? kaspaAccept.nonce
      : typeof extra.nonce === "string"
        ? extra.nonce
        : "";
  const expiresAt =
    typeof kaspaAccept.expiresAt === "string"
      ? kaspaAccept.expiresAt
      : typeof extra.expiresAt === "string"
        ? extra.expiresAt
        : null;

  const platformFee = isRecord(kaspaAccept.platformFee)
    ? kaspaAccept.platformFee
    : isRecord(extra.platformFee)
      ? extra.platformFee
      : null;
  const feeTo = platformFee && typeof platformFee.feeTo === "string" ? platformFee.feeTo : null;
  const feeAmountSompi =
    platformFee && typeof platformFee.amount === "string"
      ? parseSompiString(platformFee.amount, "x402 platformFee.amount")
      : 0n;
  if (feeAmountSompi >= amountSompi) {
    throw new ProtocolError("x402 platformFee.amount must be less than total amount");
  }
  const merchantAmountSompi = amountSompi - feeAmountSompi;

  return {
    x402Version: typeof raw.x402Version === "number" ? raw.x402Version : 2,
    network: String(kaspaAccept.network),
    scheme: typeof kaspaAccept.scheme === "string" ? kaspaAccept.scheme : "exact",
    amountSompi,
    payTo,
    nonce,
    expiresAt,
    feeTo,
    feeAmountSompi,
    merchantAmountSompi,
    rawAccept: kaspaAccept,
  };
}

export function parsePrepaidOffer(body?: unknown): ParsedPrepaidOffer | null {
  if (!isRecord(body) || !Array.isArray(body.accepts)) return null;
  const entry = body.accepts.find(
    (item) => isRecord(item) && item.scheme === "kasgate-prepaid-v1" && typeof item.network === "string",
  );
  if (!isRecord(entry)) return null;
  if (
    typeof entry.payTo !== "string" ||
    typeof entry.merchantId !== "string" ||
    typeof entry.depositQuoteUrl !== "string" ||
    typeof entry.depositUrl !== "string" ||
    typeof entry.challengeUrl !== "string" ||
    typeof entry.balanceUrl !== "string"
  ) {
    return null;
  }
  const amountSompi = parseSompiString(entry.amount, "prepaid offer amount");
  const minDepositSompi = parseSompiString(entry.minDepositSompi, "prepaid offer minDepositSompi");
  return {
    scheme: "kasgate-prepaid-v1",
    network: String(entry.network),
    amountSompi,
    payTo: entry.payTo,
    merchantId: entry.merchantId,
    prepaidOnly: Boolean(entry.prepaidOnly),
    minDepositSompi,
    depositQuoteUrl: entry.depositQuoteUrl,
    depositUrl: entry.depositUrl,
    challengeUrl: entry.challengeUrl,
    balanceUrl: entry.balanceUrl,
    fundAndPayUrl: typeof entry.fundAndPayUrl === "string" && entry.fundAndPayUrl.trim() !== "" ? entry.fundAndPayUrl : null,
  };
}

export function parseChannelOffer(body?: unknown): ParsedChannelOffer | null {
  if (!isRecord(body) || !Array.isArray(body.accepts)) return null;
  const entry = body.accepts.find(
    (item) => isRecord(item) && item.scheme === "kasgate-channel-v1" && typeof item.network === "string",
  );
  if (!isRecord(entry)) return null;
  if (typeof entry.params_url !== "string" || typeof entry.open_url !== "string") return null;
  const priceSompi = parseSompiString(
    typeof entry.price_sompi === "number" ? String(entry.price_sompi) : entry.price_sompi,
    "channel offer price_sompi",
  );
  return {
    scheme: "kasgate-channel-v1",
    network: String(entry.network),
    priceSompi,
    paramsUrl: entry.params_url,
    openUrl: entry.open_url,
    oneStepSupported: Boolean(entry.one_step_supported),
  };
}

export function buildPrepaidDebitMessage(input: {
  domain: string;
  address: string;
  merchantId: string;
  method: string;
  path: string;
  bodyHash: string;
  amountSompi: bigint;
  nonce: string;
  expiresAtIso: string;
}): string {
  return [
    "KasGate",
    `Domain: ${input.domain}`,
    "Purpose: prepaid-debit",
    `Address: ${input.address}`,
    `Merchant: ${input.merchantId}`,
    `Method: ${input.method}`,
    `Path: ${input.path}`,
    `Body-Hash: ${input.bodyHash}`,
    `Amount: ${input.amountSompi.toString()}`,
    `Nonce: ${input.nonce}`,
    `Expires: ${input.expiresAtIso}`,
  ].join("\n");
}

/** Parse all supported 402 challenges (MPP charge, MPP session, x402) from an HTTP 402 Response. */
export function parse402Challenges(headers: Headers, body?: unknown): Parsed402Challenges {
  const wwwAuthHeader = headers.get("www-authenticate");
  const rawWwwValues = wwwAuthHeader ? splitWwwAuthenticateHeaders([wwwAuthHeader]) : [];

  let mppCharge: ParsedMppChallenge | null = null;
  let mppSession: ParsedMppChallenge | null = null;

  for (const raw of rawWwwValues) {
    const parsed = parseMppChallengeHeader(raw);
    if (!parsed) continue;
    if (parsed.intent === "charge" && mppCharge === null) {
      mppCharge = parsed;
    } else if (parsed.intent === "session" && mppSession === null) {
      mppSession = parsed;
    }
  }

  const x402 = parseX402Challenge(headers.get("payment-required"), body);
  const prepaidOffer = parsePrepaidOffer(body);
  const channelOffer = parseChannelOffer(body);

  const availableRails: PaymentRail[] = [];
  if (mppCharge) availableRails.push("mpp-charge");
  if (mppSession) availableRails.push("mpp-session");
  if (x402) availableRails.push("x402");

  const primary = mppCharge ?? mppSession;
  if (primary) {
    return {
      mppCharge,
      mppSession,
      x402,
      prepaidOffer,
      channelOffer,
      availableRails,
      quotedAmountSompi: primary.amountSompi,
      network: primary.network,
      recipient: primary.recipient,
    };
  }
  if (x402) {
    return {
      mppCharge: null,
      mppSession: null,
      x402,
      prepaidOffer,
      channelOffer,
      availableRails,
      quotedAmountSompi: x402.amountSompi,
      network: x402.network,
      recipient: x402.payTo,
    };
  }

  throw new ProtocolError("HTTP 402 response did not include a supported MPP or x402 Kaspa payment challenge");
}

export function buildMppAuthorizationHeader(
  challenge: ParsedMppChallenge,
  payload:
    | { type: "txid"; txid: string }
    | { type: "rawTx"; rawTx: string; payerAddress: string; payerSignature: string; txId?: string }
    | { type: "prepaid"; nonce: string; signature: string; payerAddress: string },
): string {
  const challengeEcho: Record<string, string> = {
    id: challenge.id,
    realm: challenge.realm,
    method: challenge.method,
    intent: challenge.intent,
    request: challenge.requestB64,
    expires: challenge.expires,
  };
  if (challenge.digest !== null) {
    challengeEcho.digest = challenge.digest;
  }
  const credential = {
    challenge: challengeEcho,
    payload,
  };
  return `Payment ${base64UrlEncode(JSON.stringify(credential))}`;
}

export function buildX402SignatureHeader(input: {
  challenge: ParsedX402Challenge;
  txId: string;
  rawTx?: string;
  payerAddress: string;
  payerSignature: string;
}): string {
  const payload = {
    x402Version: input.challenge.x402Version,
    scheme: input.challenge.scheme,
    network: input.challenge.network,
    payload: {
      txId: input.txId,
      ...(input.rawTx ? { rawTx: input.rawTx } : {}),
      nonce: input.challenge.nonce,
      payerAddress: input.payerAddress,
      payerSignature: input.payerSignature,
    },
  };
  return Buffer.from(JSON.stringify(payload), "utf8").toString("base64");
}

export function parsePaymentReceipt(headers: Headers): {
  receipt: Record<string, unknown> | null;
  reference: string | null;
  txid: string | null;
} {
  const mppReceiptRaw = headers.get("payment-receipt");
  if (mppReceiptRaw) {
    try {
      const parsed = JSON.parse(base64UrlDecode(mppReceiptRaw.trim())) as unknown;
      if (isRecord(parsed)) {
        const ref = typeof parsed.reference === "string" ? parsed.reference : null;
        const txid =
          typeof parsed.txid === "string"
            ? parsed.txid
            : ref && /^[0-9a-f]{64}$/i.test(ref)
              ? ref
              : null;
        return { receipt: parsed, reference: ref, txid };
      }
    } catch {
      return { receipt: { raw: mppReceiptRaw }, reference: null, txid: null };
    }
  }

  const x402RespRaw = headers.get("payment-response");
  if (x402RespRaw) {
    try {
      const parsed = JSON.parse(Buffer.from(x402RespRaw.trim(), "base64").toString("utf8")) as unknown;
      if (isRecord(parsed)) {
        const txid =
          typeof parsed.transaction === "string"
            ? parsed.transaction
            : typeof parsed.txId === "string"
              ? parsed.txId
              : null;
        return { receipt: parsed, reference: txid, txid };
      }
    } catch {
      return { receipt: { raw: x402RespRaw }, reference: null, txid: null };
    }
  }

  return { receipt: null, reference: null, txid: null };
}
