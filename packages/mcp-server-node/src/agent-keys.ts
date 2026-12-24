/** Scoped, revocable KasGate Agent Sub-Keys, BIP-340 owner delegation attestations, and request provenance. */

import { randomBytes } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { utf8ToBytes } from "@noble/hashes/utils.js";
import {
  bip340TaggedHash,
  canonicalJson,
  generatePrivateKeyHex,
  KaspaAgentKey,
  verifyBip340Schnorr,
} from "./crypto.js";
import { compilePolicy, parseStrictEnvKasCap, PolicyError, type DailyCapWindow, type ParsedPolicy } from "./policy.js";
import { kasToSompi, parseSompiString, sompiToKas } from "./sompi.js";
import {
  atomicWriteSecureFile,
  ensureSecureDir,
  pathEntryExists,
  readSecureFileIfExists,
  expandHome,
  readSecureFile,
  StorageSecurityError,
  withFileLock,
  type FileLockOptions,
} from "./storage.js";
import type {
  AgentDelegationAttestation,
  AgentDelegationPayload,
  AgentKeyFile,
  AgentKeyPublicSummary,
  CaipNetwork,
  NetworkName,
  RevocationListFile,
  RevokedAgentKeyEntry,
} from "./types.js";
import {
  validateAgentKeyId,
  validateGatewayUrl,
  validateNetworkName,
  validateSlug,
  validateTagList,
} from "./validation.js";

export const AGENT_ATTESTATION_VERSION = 1 as const;
export const AGENT_ATTESTATION_TAG = "KasGate-Agent-Attestation-v1";
export const AGENT_PROVENANCE_TAG = "KasGate-Agent-Provenance-v1";
export const HEADER_AGENT_SIG = "X-KasGate-Agent-Sig";
export const HEADER_AGENT_ATTESTATION = "X-KasGate-Agent-Attestation";
export const DEFAULT_PROVENANCE_MAX_SKEW_SEC = 300;

const HEX64_RE = /^[0-9a-f]{64}$/;
const HEX128_RE = /^[0-9a-f]{128}$/;
const SIG_HEADER_RE = /^t=([0-9]{1,15}),sig=([0-9a-f]{128})$/;
const DURATION_RE = /^([1-9][0-9]*)(s|m|h|d|w)$/i;

export class AgentKeyError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "AgentKeyError";
  }
}

export class AgentKeyRevokedError extends AgentKeyError {
  readonly agentKeyId: string;
  constructor(agentKeyId: string) {
    super(`Agent sub-key "${agentKeyId}" has been revoked`);
    this.name = "AgentKeyRevokedError";
    this.agentKeyId = agentKeyId;
  }
}

export class AgentKeyExpiredError extends AgentKeyError {
  readonly agentKeyId: string;
  readonly expiresAt: string;
  constructor(agentKeyId: string, expiresAt: string) {
    super(`Agent sub-key "${agentKeyId}" expired at ${expiresAt}`);
    this.name = "AgentKeyExpiredError";
    this.agentKeyId = agentKeyId;
    this.expiresAt = expiresAt;
  }
}

export function defaultAgentKeysDir(walletPath: string, env: NodeJS.ProcessEnv = process.env): string {
  const configured = env.KASGATE_AGENT_KEYS_DIR?.trim();
  if (configured) {
    return expandHome(configured);
  }
  return path.join(path.dirname(walletPath), "agent-keys");
}

export function defaultRevocationListPath(walletPath: string, env: NodeJS.ProcessEnv = process.env): string {
  const configured = env.KASGATE_REVOCATION_LIST_PATH?.trim();
  if (configured) {
    return expandHome(configured);
  }
  return path.join(path.dirname(walletPath), "revoked-agent-keys.json");
}

/** Resolve and validate an agent key file path inside agentKeysDir (blocks path traversal). */
export function agentKeyFilePath(agentKeysDir: string, agentKeyId: string): string {
  const safeId = validateAgentKeyId(agentKeyId);
  const resolvedDir = path.resolve(agentKeysDir);
  const resolvedFile = path.resolve(resolvedDir, `${safeId}.json`);
  if (path.dirname(resolvedFile) !== resolvedDir) {
    throw new AgentKeyError(`Agent key path escaped agent-keys directory: ${safeId}`);
  }
  return resolvedFile;
}

/** Parse a duration string like "30m", "12h", "7d", "2w", or "90s" into milliseconds. */
export function parseDurationMs(input: string): number {
  const trimmed = input.trim();
  const match = DURATION_RE.exec(trimmed);
  if (match === null || match[1] === undefined || match[2] === undefined) {
    throw new AgentKeyError(
      `Invalid duration ${JSON.stringify(input)}: expected positive integer with unit s, m, h, d, or w (e.g. "24h", "7d")`,
    );
  }
  const amount = Number.parseInt(match[1], 10);
  const unit = match[2].toLowerCase();
  const multiplier: Record<string, number> = {
    s: 1_000,
    m: 60_000,
    h: 3_600_000,
    d: 86_400_000,
    w: 7 * 86_400_000,
  };
  const ms = amount * (multiplier[unit] ?? 0);
  if (!Number.isSafeInteger(ms) || ms <= 0) {
    throw new AgentKeyError(`Duration out of safe range: ${JSON.stringify(input)}`);
  }
  return ms;
}

function normalizeLabel(label: string): string {
  const trimmed = label.trim();
  if (trimmed.length === 0 || trimmed.length > 64) {
    throw new AgentKeyError("Agent key label must be 1 to 64 characters");
  }
  if (/[\x00-\x1f\x7f]/.test(trimmed)) {
    throw new AgentKeyError("Agent key label must not contain control characters");
  }
  return trimmed;
}

function normalizeSlugList(slugs?: readonly string[]): string[] {
  if (!slugs || slugs.length === 0) return [];
  const unique = new Set<string>();
  for (const slug of slugs) {
    unique.add(validateSlug(slug));
  }
  return [...unique].sort();
}

function parsePositiveKusdtCapUnits(raw: unknown, fieldName = "dailyCapKusdtUnits"): bigint {
  if (typeof raw === "bigint") {
    if (raw <= 0n) throw new AgentKeyError(`${fieldName} must be a positive integer`);
    return raw;
  }
  if (typeof raw !== "string" || !/^[0-9]+$/.test(raw.trim())) {
    throw new AgentKeyError(`${fieldName} must be a positive integer string in 6-decimal base units`);
  }
  const value = BigInt(raw.trim());
  if (value <= 0n) {
    throw new AgentKeyError(`${fieldName} must be a positive integer`);
  }
  return value;
}

export function extractAttestationPayload(attestation: AgentDelegationAttestation): AgentDelegationPayload {
  return {
    version: attestation.version,
    agentKeyId: attestation.agentKeyId,
    label: attestation.label,
    ownerPubkey: attestation.ownerPubkey,
    agentPubkey: attestation.agentPubkey,
    network: attestation.network,
    maxPerPaymentSompi: attestation.maxPerPaymentSompi,
    dailyCapSompi: attestation.dailyCapSompi,
    ...(attestation.dailyCapKusdtUnits !== undefined
      ? { dailyCapKusdtUnits: attestation.dailyCapKusdtUnits }
      : {}),
    allowedSlugs: [...attestation.allowedSlugs],
    tags: [...attestation.tags],
    issuedAt: attestation.issuedAt,
    expiresAt: attestation.expiresAt,
  };
}

/** Compute the 32-byte BIP-340 tagged hash over the canonical JSON of an owner delegation payload. */
export function attestationDigest(payload: AgentDelegationPayload): Uint8Array {
  return bip340TaggedHash(AGENT_ATTESTATION_TAG, utf8ToBytes(canonicalJson(payload)));
}

/** Sign an owner delegation payload using the owner's treasury KaspaAgentKey. */
export function signAgentAttestation(
  ownerKey: KaspaAgentKey,
  payload: AgentDelegationPayload,
): AgentDelegationAttestation {
  if (payload.ownerPubkey !== ownerKey.publicKeyHex) {
    throw new AgentKeyError("Delegation payload ownerPubkey does not match signing owner key");
  }
  if (payload.agentPubkey === ownerKey.publicKeyHex) {
    throw new AgentKeyError("Agent sub-key must be distinct from the owner treasury key");
  }
  const digest = attestationDigest(payload);
  const ownerSignature = ownerKey.signDigest(digest);
  return {
    ...payload,
    ownerSignature,
  };
}

export interface VerifyAttestationOptions {
  expectedOwnerPubkey?: string;
  expectedNetwork?: NetworkName;
  nowMs?: number;
  revokedIds?: ReadonlySet<string> | readonly string[];
}

export type VerifyAttestationResult =
  | { valid: true; attestation: AgentDelegationAttestation }
  | { valid: false; reason: string; code: "malformed" | "signature" | "expired" | "revoked" | "mismatch" };

/** Verify an owner BIP-340 delegation attestation (structure, caps, expiry, revocation, and signature). */
export function verifyAgentAttestation(
  raw: unknown,
  opts: VerifyAttestationOptions = {},
): VerifyAttestationResult {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    return { valid: false, reason: "Attestation must be a JSON object", code: "malformed" };
  }
  const rec = raw as Record<string, unknown>;
  if (rec.version !== AGENT_ATTESTATION_VERSION) {
    return { valid: false, reason: `Unsupported attestation version: ${String(rec.version)}`, code: "malformed" };
  }

  let agentKeyId: string;
  let label: string;
  let network: NetworkName;
  let allowedSlugs: string[];
  let tags: string[];
  let maxPerPaymentSompi: bigint;
  let dailyCapSompi: bigint;
  let dailyCapKusdtUnits: bigint | undefined;

  try {
    agentKeyId = validateAgentKeyId(rec.agentKeyId);
    label = normalizeLabel(String(rec.label ?? ""));
    network = validateNetworkName(rec.network);
    if (!Array.isArray(rec.allowedSlugs) || !Array.isArray(rec.tags)) {
      return { valid: false, reason: "allowedSlugs and tags must be arrays", code: "malformed" };
    }
    allowedSlugs = normalizeSlugList(rec.allowedSlugs as string[]);
    tags = validateTagList(rec.tags);
    if (typeof rec.maxPerPaymentSompi !== "string" || typeof rec.dailyCapSompi !== "string") {
      return { valid: false, reason: "Cap fields must be sompi strings", code: "malformed" };
    }
    maxPerPaymentSompi = parseSompiString(rec.maxPerPaymentSompi, "maxPerPaymentSompi");
    dailyCapSompi = parseSompiString(rec.dailyCapSompi, "dailyCapSompi");
    if (rec.dailyCapKusdtUnits !== undefined) {
      if (network !== "testnet-10") {
        return {
          valid: false,
          reason: "dailyCapKusdtUnits is supported on testnet-10 only (Mainnet fails closed)",
          code: "malformed",
        };
      }
      dailyCapKusdtUnits = parsePositiveKusdtCapUnits(rec.dailyCapKusdtUnits, "dailyCapKusdtUnits");
    }
  } catch (err) {
    return { valid: false, reason: err instanceof Error ? err.message : String(err), code: "malformed" };
  }

  if (maxPerPaymentSompi <= 0n || dailyCapSompi <= 0n) {
    return { valid: false, reason: "Attestation caps must be positive", code: "malformed" };
  }
  if (maxPerPaymentSompi > dailyCapSompi) {
    return { valid: false, reason: "Attestation maxPerPaymentSompi exceeds dailyCapSompi", code: "malformed" };
  }

  const ownerPubkey = rec.ownerPubkey;
  const agentPubkey = rec.agentPubkey;
  const ownerSignature = rec.ownerSignature;
  const issuedAt = rec.issuedAt;
  const expiresAt = rec.expiresAt;

  if (typeof ownerPubkey !== "string" || !HEX64_RE.test(ownerPubkey)) {
    return { valid: false, reason: "ownerPubkey must be 64 lowercase hex characters", code: "malformed" };
  }
  if (typeof agentPubkey !== "string" || !HEX64_RE.test(agentPubkey)) {
    return { valid: false, reason: "agentPubkey must be 64 lowercase hex characters", code: "malformed" };
  }
  if (ownerPubkey === agentPubkey) {
    return { valid: false, reason: "agentPubkey must be distinct from ownerPubkey", code: "malformed" };
  }
  if (typeof ownerSignature !== "string" || !HEX128_RE.test(ownerSignature)) {
    return { valid: false, reason: "ownerSignature must be 128 lowercase hex characters", code: "malformed" };
  }
  if (typeof issuedAt !== "string" || typeof expiresAt !== "string") {
    return { valid: false, reason: "issuedAt and expiresAt must be ISO-8601 strings", code: "malformed" };
  }
  const issuedMs = Date.parse(issuedAt);
  const expiresMs = Date.parse(expiresAt);
  if (!Number.isFinite(issuedMs) || !Number.isFinite(expiresMs) || expiresMs <= issuedMs) {
    return { valid: false, reason: "Invalid issuedAt/expiresAt timestamps", code: "malformed" };
  }

  if (opts.expectedOwnerPubkey !== undefined && ownerPubkey !== opts.expectedOwnerPubkey.toLowerCase()) {
    return { valid: false, reason: "Attestation ownerPubkey does not match expected owner", code: "mismatch" };
  }
  if (opts.expectedNetwork !== undefined && network !== opts.expectedNetwork) {
    return { valid: false, reason: `Attestation network ${network} does not match expected ${opts.expectedNetwork}`, code: "mismatch" };
  }

  const revokedSet =
    opts.revokedIds === undefined
      ? null
      : opts.revokedIds instanceof Set
        ? opts.revokedIds
        : new Set(opts.revokedIds);
  if (revokedSet !== null && revokedSet.has(agentKeyId)) {
    return { valid: false, reason: `Agent sub-key "${agentKeyId}" is revoked`, code: "revoked" };
  }

  const nowMs = opts.nowMs ?? Date.now();
  if (nowMs >= expiresMs) {
    return { valid: false, reason: `Agent sub-key "${agentKeyId}" expired at ${expiresAt}`, code: "expired" };
  }

  // Verify signature over the exact original signed fields (excluding ownerSignature)
  const signedFields: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(rec)) {
    if (k !== "ownerSignature") signedFields[k] = v;
  }
  const digest = bip340TaggedHash(AGENT_ATTESTATION_TAG, utf8ToBytes(canonicalJson(signedFields)));
  if (!verifyBip340Schnorr(digest, ownerPubkey, ownerSignature)) {
    return { valid: false, reason: "Owner BIP-340 attestation signature is invalid", code: "signature" };
  }

  const attestation: AgentDelegationAttestation = {
    version: 1,
    agentKeyId,
    label,
    ownerPubkey,
    agentPubkey,
    network,
    maxPerPaymentSompi: maxPerPaymentSompi.toString(),
    dailyCapSompi: dailyCapSompi.toString(),
    ...(dailyCapKusdtUnits !== undefined ? { dailyCapKusdtUnits: dailyCapKusdtUnits.toString() } : {}),
    allowedSlugs,
    tags,
    issuedAt,
    expiresAt,
    ownerSignature,
  };
  return { valid: true, attestation };
}

/** Build the canonical provenance message signed by the agent sub-key for X-KasGate-Agent-Sig. */
export function buildProvenanceCanonicalMessage(input: {
  method: string;
  path: string;
  timestamp: number;
  agentPubkey: string;
}): string {
  return `${input.method.trim().toUpperCase()}\n${input.path}\n${input.timestamp}\n${input.agentPubkey.toLowerCase()}`;
}

/** Compute the 32-byte BIP-340 tagged hash for request provenance signing. */
export function provenanceDigest(input: {
  method: string;
  path: string;
  timestamp: number;
  agentPubkey: string;
}): Uint8Array {
  return bip340TaggedHash(AGENT_PROVENANCE_TAG, utf8ToBytes(buildProvenanceCanonicalMessage(input)));
}

/** Encode an owner delegation attestation as compact base64url for X-KasGate-Agent-Attestation. */
export function encodeAgentAttestationHeader(attestation: AgentDelegationAttestation): string {
  return Buffer.from(canonicalJson(attestation), "utf8").toString("base64url");
}

/** Decode X-KasGate-Agent-Attestation header (base64url or raw JSON) into an unknown object. */
export function decodeAgentAttestationHeader(headerValue: string): unknown {
  const trimmed = headerValue.trim();
  if (trimmed.length === 0 || trimmed.length > 32_768) {
    throw new AgentKeyError("Invalid X-KasGate-Agent-Attestation header length");
  }
  const jsonText = trimmed.startsWith("{")
    ? trimmed
    : Buffer.from(trimmed, "base64url").toString("utf8");
  return JSON.parse(jsonText);
}

/** Sign X-KasGate-Agent-Sig and produce both provenance headers for an outgoing paid request. */
export function signAgentProvenance(input: {
  agentKey: KaspaAgentKey;
  attestation: AgentDelegationAttestation;
  method: string;
  path: string;
  timestampSec?: number;
}): {
  [HEADER_AGENT_SIG]: string;
  [HEADER_AGENT_ATTESTATION]: string;
  timestampSec: number;
  signatureHex: string;
} {
  if (input.agentKey.publicKeyHex !== input.attestation.agentPubkey) {
    throw new AgentKeyError("Signing agent key does not match attestation agentPubkey");
  }
  const timestampSec = input.timestampSec ?? Math.floor(Date.now() / 1000);
  const digest = provenanceDigest({
    method: input.method,
    path: input.path,
    timestamp: timestampSec,
    agentPubkey: input.agentKey.publicKeyHex,
  });
  const signatureHex = input.agentKey.signDigest(digest);
  return {
    [HEADER_AGENT_SIG]: `t=${timestampSec},sig=${signatureHex}`,
    [HEADER_AGENT_ATTESTATION]: encodeAgentAttestationHeader(input.attestation),
    timestampSec,
    signatureHex,
  };
}

export interface VerifyProvenanceInput {
  sigHeader: string;
  attestationHeader: string | AgentDelegationAttestation;
  method: string;
  path: string;
  nowMs?: number;
  maxSkewSec?: number;
  expectedOwnerPubkey?: string;
  expectedNetwork?: NetworkName;
  revokedIds?: ReadonlySet<string> | readonly string[];
}

export type VerifyProvenanceResult =
  | {
      valid: true;
      agentKeyId: string;
      ownerPubkey: string;
      agentPubkey: string;
      timestampSec: number;
      attestation: AgentDelegationAttestation;
    }
  | { valid: false; reason: string };

/**
 * Verify X-KasGate-Agent-Sig + X-KasGate-Agent-Attestation:
 * 1. Verifies owner delegation attestation (signature, expiry, revocation, owner/network match).
 * 2. Validates provenance timestamp freshness and attestation window.
 * 3. Verifies agent BIP-340 signature over canonical method + path + timestamp + agentPubkey.
 */
export function verifyAgentProvenance(input: VerifyProvenanceInput): VerifyProvenanceResult {
  let rawAttestation: unknown;
  if (typeof input.attestationHeader === "string") {
    try {
      rawAttestation = decodeAgentAttestationHeader(input.attestationHeader);
    } catch {
      return { valid: false, reason: "Malformed X-KasGate-Agent-Attestation header" };
    }
  } else {
    rawAttestation = input.attestationHeader;
  }

  const nowMs = input.nowMs ?? Date.now();
  const attResult = verifyAgentAttestation(rawAttestation, {
    expectedOwnerPubkey: input.expectedOwnerPubkey,
    expectedNetwork: input.expectedNetwork,
    nowMs,
    revokedIds: input.revokedIds,
  });
  if (!attResult.valid) {
    return { valid: false, reason: `Attestation rejected: ${attResult.reason}` };
  }

  const match = SIG_HEADER_RE.exec(input.sigHeader.trim());
  if (match === null || match[1] === undefined || match[2] === undefined) {
    return { valid: false, reason: "Malformed X-KasGate-Agent-Sig header (expected t=<unix>,sig=<128-hex>)" };
  }
  const timestampSec = Number.parseInt(match[1], 10);
  const signatureHex = match[2];
  if (!Number.isSafeInteger(timestampSec) || timestampSec <= 0) {
    return { valid: false, reason: "Invalid provenance timestamp" };
  }

  const maxSkewSec = input.maxSkewSec ?? DEFAULT_PROVENANCE_MAX_SKEW_SEC;
  const nowSec = Math.floor(nowMs / 1000);
  if (Math.abs(nowSec - timestampSec) > maxSkewSec) {
    return {
      valid: false,
      reason: `Provenance timestamp ${timestampSec} exceeds max skew of ${maxSkewSec}s from ${nowSec}`,
    };
  }

  const issuedSec = Math.floor(Date.parse(attResult.attestation.issuedAt) / 1000);
  const expiresSec = Math.ceil(Date.parse(attResult.attestation.expiresAt) / 1000);
  if (timestampSec < issuedSec - 5 || timestampSec > expiresSec) {
    return { valid: false, reason: "Provenance timestamp falls outside attestation validity window" };
  }

  const digest = provenanceDigest({
    method: input.method,
    path: input.path,
    timestamp: timestampSec,
    agentPubkey: attResult.attestation.agentPubkey,
  });
  if (!verifyBip340Schnorr(digest, attResult.attestation.agentPubkey, signatureHex)) {
    return { valid: false, reason: "Agent BIP-340 provenance signature does not verify" };
  }

  return {
    valid: true,
    agentKeyId: attResult.attestation.agentKeyId,
    ownerPubkey: attResult.attestation.ownerPubkey,
    agentPubkey: attResult.attestation.agentPubkey,
    timestampSec,
    attestation: attResult.attestation,
  };
}

/** Read the revocation list with O_NOFOLLOW + 0600 checks; fails closed on corruption or insecure perms. */
export function loadRevocationList(revocationListPath: string): RevocationListFile {
  // Only a genuinely missing file (ENOENT) means "nothing revoked"; a dangling symlink or insecure file
  // throws so revocation checks fail closed.
  const text = readSecureFileIfExists(revocationListPath);
  if (text === null) {
    return { version: 1, revoked: [] };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new StorageSecurityError(`Revocation list at ${revocationListPath} contains invalid JSON`);
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw new StorageSecurityError(`Revocation list at ${revocationListPath} has invalid root structure`);
  }
  const rec = parsed as Record<string, unknown>;
  if (rec.version !== 1 || !Array.isArray(rec.revoked)) {
    throw new StorageSecurityError(`Revocation list at ${revocationListPath} has invalid version or revoked list`);
  }
  const entries: RevokedAgentKeyEntry[] = [];
  for (const item of rec.revoked) {
    if (typeof item !== "object" || item === null || Array.isArray(item)) {
      throw new StorageSecurityError("Revocation list contains malformed entry");
    }
    const entry = item as Record<string, unknown>;
    const agentKeyId = validateAgentKeyId(entry.agentKeyId);
    const revokedAt = typeof entry.revokedAt === "string" ? entry.revokedAt : new Date(0).toISOString();
    entries.push({
      agentKeyId,
      revokedAt,
      ...(typeof entry.reason === "string" ? { reason: entry.reason } : {}),
    });
  }
  return { version: 1, revoked: entries };
}

export function loadRevokedAgentKeyIds(revocationListPath: string): Set<string> {
  const list = loadRevocationList(revocationListPath);
  return new Set(list.revoked.map((entry) => entry.agentKeyId));
}

export function isAgentKeyRevoked(revocationListPath: string, agentKeyId: string): boolean {
  const safeId = validateAgentKeyId(agentKeyId);
  return loadRevokedAgentKeyIds(revocationListPath).has(safeId);
}

/** Atomically revoke an agent sub-key under file lock with 0600 permissions. */
export async function revokeAgentKey(
  revocationListPath: string,
  agentKeyId: string,
  reason?: string,
  lockOptions?: FileLockOptions,
): Promise<{ alreadyRevoked: boolean; entry: RevokedAgentKeyEntry }> {
  const safeId = validateAgentKeyId(agentKeyId);
  return withFileLock(
    revocationListPath,
    async () => {
      const list = loadRevocationList(revocationListPath);
      const existing = list.revoked.find((e) => e.agentKeyId === safeId);
      if (existing) {
        return { alreadyRevoked: true, entry: existing };
      }
      const entry: RevokedAgentKeyEntry = {
        agentKeyId: safeId,
        revokedAt: new Date().toISOString(),
        ...(reason && reason.trim().length > 0 ? { reason: reason.trim() } : {}),
      };
      const next: RevocationListFile = {
        version: 1,
        revoked: [...list.revoked, entry],
      };
      atomicWriteSecureFile(revocationListPath, JSON.stringify(next, null, 2) + "\n");
      return { alreadyRevoked: false, entry };
    },
    lockOptions,
  );
}

/** Create a new scoped agent sub-key signed by the owner's treasury key and persist with 0600 perms. */
export function createAgentSubKey(opts: {
  ownerKey: KaspaAgentKey;
  agentKeysDir: string;
  label: string;
  maxPerPaymentKas: string;
  dailyCapKas: string;
  dailyCapKusdtUnits?: string | bigint;
  expiresIn?: string;
  expiresAt?: string;
  allowedSlugs?: readonly string[];
  tags?: readonly string[];
  gatewayUrl?: string;
  agentKeyId?: string;
  nowMs?: number;
}): {
  filePath: string;
  agentKeyFile: AgentKeyFile;
  key: KaspaAgentKey;
  attestation: AgentDelegationAttestation;
} {
  const label = normalizeLabel(opts.label);
  const maxPerPaymentSompi = kasToSompi(opts.maxPerPaymentKas);
  const dailyCapSompi = kasToSompi(opts.dailyCapKas);
  if (maxPerPaymentSompi <= 0n || dailyCapSompi <= 0n) {
    throw new AgentKeyError("maxPerPaymentKas and dailyCapKas must be positive");
  }
  if (maxPerPaymentSompi > dailyCapSompi) {
    throw new AgentKeyError("maxPerPaymentKas cannot exceed dailyCapKas");
  }

  let dailyCapKusdtUnitsStr: string | undefined;
  if (opts.dailyCapKusdtUnits !== undefined) {
    if (opts.ownerKey.network !== "testnet-10") {
      throw new AgentKeyError("dailyCapKusdtUnits is supported on testnet-10 only (Mainnet fails closed)");
    }
    dailyCapKusdtUnitsStr = parsePositiveKusdtCapUnits(opts.dailyCapKusdtUnits, "dailyCapKusdtUnits").toString();
  }

  const nowMs = opts.nowMs ?? Date.now();
  const issuedAt = new Date(nowMs).toISOString();
  let expiresMs: number;
  if (opts.expiresAt !== undefined) {
    expiresMs = Date.parse(opts.expiresAt);
    if (!Number.isFinite(expiresMs) || expiresMs <= nowMs) {
      throw new AgentKeyError("expiresAt must be a valid future ISO-8601 timestamp");
    }
  } else if (opts.expiresIn !== undefined) {
    expiresMs = nowMs + parseDurationMs(opts.expiresIn);
  } else {
    throw new AgentKeyError("Either expiresIn or expiresAt must be provided");
  }
  const expiresAt = new Date(expiresMs).toISOString();

  const agentKeyId = opts.agentKeyId
    ? validateAgentKeyId(opts.agentKeyId)
    : `ak_${randomBytes(8).toString("hex")}`;
  const filePath = agentKeyFilePath(opts.agentKeysDir, agentKeyId);
  if (pathEntryExists(filePath)) {
    throw new AgentKeyError(`Agent sub-key "${agentKeyId}" already exists`);
  }

  const allowedSlugs = normalizeSlugList(opts.allowedSlugs);
  const tags = validateTagList(opts.tags);
  const gatewayUrl =
    opts.gatewayUrl !== undefined && opts.gatewayUrl.trim() !== ""
      ? validateGatewayUrl(opts.gatewayUrl)
      : undefined;

  // Generate a completely separate secp256k1/BIP-340 private key
  let privateKeyHex = generatePrivateKeyHex();
  let agentKey = KaspaAgentKey.fromHex(privateKeyHex, opts.ownerKey.network);
  while (agentKey.publicKeyHex === opts.ownerKey.publicKeyHex) {
    privateKeyHex = generatePrivateKeyHex();
    agentKey = KaspaAgentKey.fromHex(privateKeyHex, opts.ownerKey.network);
  }

  const payload: AgentDelegationPayload = {
    version: 1,
    agentKeyId,
    label,
    ownerPubkey: opts.ownerKey.publicKeyHex,
    agentPubkey: agentKey.publicKeyHex,
    network: opts.ownerKey.network,
    maxPerPaymentSompi: maxPerPaymentSompi.toString(),
    dailyCapSompi: dailyCapSompi.toString(),
    ...(dailyCapKusdtUnitsStr !== undefined ? { dailyCapKusdtUnits: dailyCapKusdtUnitsStr } : {}),
    allowedSlugs,
    tags,
    issuedAt,
    expiresAt,
  };
  const attestation = signAgentAttestation(opts.ownerKey, payload);

  const agentKeyFile: AgentKeyFile = {
    version: 1,
    agentKeyId,
    label,
    network: opts.ownerKey.network,
    privateKeyHex,
    address: agentKey.address,
    attestation,
    ...(gatewayUrl !== undefined ? { gatewayUrl } : {}),
  };

  ensureSecureDir(opts.agentKeysDir);
  atomicWriteSecureFile(filePath, JSON.stringify(agentKeyFile, null, 2) + "\n");

  return { filePath, agentKeyFile, key: agentKey, attestation };
}

/**
 * Load and verify a scoped agent sub-key file WITHOUT touching the owner's treasury wallet.
 * Fails closed on insecure permissions, symlinks, invalid owner attestation, expiry, or revocation.
 */
export function loadAgentSubKey(opts: {
  filePath: string;
  revocationListPath?: string;
  nowMs?: number;
}): {
  agentKeyFile: AgentKeyFile;
  key: KaspaAgentKey;
  attestation: AgentDelegationAttestation;
} {
  const text = readSecureFile(opts.filePath);
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new StorageSecurityError(`Agent key file at ${opts.filePath} contains invalid JSON`);
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw new StorageSecurityError("Agent key file must contain a JSON object");
  }
  const rec = parsed as Record<string, unknown>;
  if (rec.version !== 1) {
    throw new StorageSecurityError(`Unsupported agent key file version: ${String(rec.version)}`);
  }
  const agentKeyId = validateAgentKeyId(rec.agentKeyId);
  const network = validateNetworkName(rec.network);
  if (typeof rec.privateKeyHex !== "string") {
    throw new StorageSecurityError("Agent key file is missing privateKeyHex");
  }

  const key = KaspaAgentKey.fromHex(rec.privateKeyHex, network);
  if (typeof rec.address === "string" && rec.address !== key.address) {
    throw new StorageSecurityError("Agent key file address does not match derived public key");
  }

  const revokedIds = opts.revocationListPath
    ? loadRevokedAgentKeyIds(opts.revocationListPath)
    : undefined;

  const verification = verifyAgentAttestation(rec.attestation, {
    expectedNetwork: network,
    nowMs: opts.nowMs,
    revokedIds,
  });
  if (!verification.valid) {
    if (verification.code === "revoked") {
      throw new AgentKeyRevokedError(agentKeyId);
    }
    if (verification.code === "expired") {
      const exp =
        typeof (rec.attestation as Record<string, unknown> | undefined)?.expiresAt === "string"
          ? String((rec.attestation as Record<string, unknown>).expiresAt)
          : "unknown";
      throw new AgentKeyExpiredError(agentKeyId, exp);
    }
    throw new AgentKeyError(`Invalid agent key attestation: ${verification.reason}`);
  }

  if (verification.attestation.agentKeyId !== agentKeyId) {
    throw new AgentKeyError("Agent key file agentKeyId does not match signed attestation");
  }
  if (verification.attestation.agentPubkey !== key.publicKeyHex) {
    throw new AgentKeyError("Agent key private key does not match signed attestation agentPubkey");
  }

  const gatewayUrl =
    typeof rec.gatewayUrl === "string" && rec.gatewayUrl.trim() !== ""
      ? validateGatewayUrl(rec.gatewayUrl)
      : undefined;

  const agentKeyFile: AgentKeyFile = {
    version: 1,
    agentKeyId,
    label: verification.attestation.label,
    network,
    privateKeyHex: rec.privateKeyHex.trim().toLowerCase(),
    address: key.address,
    attestation: verification.attestation,
    ...(gatewayUrl !== undefined ? { gatewayUrl } : {}),
  };

  return { agentKeyFile, key, attestation: verification.attestation };
}

/** Build a safe public summary (never includes private keys) for an attestation. */
export function buildAgentKeyPublicSummary(
  attestation: AgentDelegationAttestation,
  opts: { revoked?: boolean; nowMs?: number } = {},
): AgentKeyPublicSummary {
  const nowMs = opts.nowMs ?? Date.now();
  const expiresMs = Date.parse(attestation.expiresAt);
  const maxPerPaymentSompi = parseSompiString(attestation.maxPerPaymentSompi, "maxPerPaymentSompi");
  const dailyCapSompi = parseSompiString(attestation.dailyCapSompi, "dailyCapSompi");
  return {
    agentKeyId: attestation.agentKeyId,
    label: attestation.label,
    ownerPubkey: attestation.ownerPubkey,
    agentPubkey: attestation.agentPubkey,
    network: attestation.network,
    maxPerPaymentSompi: attestation.maxPerPaymentSompi,
    maxPerPaymentKas: sompiToKas(maxPerPaymentSompi),
    dailyCapSompi: attestation.dailyCapSompi,
    dailyCapKas: sompiToKas(dailyCapSompi),
    ...(attestation.dailyCapKusdtUnits !== undefined
      ? { dailyCapKusdtUnits: attestation.dailyCapKusdtUnits }
      : {}),
    allowedSlugs: [...attestation.allowedSlugs],
    tags: [...attestation.tags],
    issuedAt: attestation.issuedAt,
    expiresAt: attestation.expiresAt,
    revoked: Boolean(opts.revoked),
    expired: !Number.isFinite(expiresMs) || nowMs >= expiresMs,
  };
}

/** List all agent sub-keys in agentKeysDir as safe public summaries (never exposes private keys). */
export function listAgentSubKeys(opts: {
  agentKeysDir: string;
  revocationListPath?: string;
  nowMs?: number;
}): AgentKeyPublicSummary[] {
  let dirStat: fs.Stats;
  try {
    dirStat = fs.lstatSync(opts.agentKeysDir);
  } catch (err) {
    if ((err as NodeJS.ErrnoException | undefined)?.code === "ENOENT") return [];
    throw err;
  }
  if (!dirStat.isDirectory()) {
    throw new StorageSecurityError(`Refusing agent keys path that is not a real directory: ${opts.agentKeysDir}`);
  }
  const revokedIds = opts.revocationListPath
    ? loadRevokedAgentKeyIds(opts.revocationListPath)
    : new Set<string>();
  const nowMs = opts.nowMs ?? Date.now();
  const files = fs
    .readdirSync(opts.agentKeysDir)
    .filter((name) => name.endsWith(".json") && !name.startsWith("."))
    .sort();

  const summaries: AgentKeyPublicSummary[] = [];
  for (const name of files) {
    const filePath = path.join(opts.agentKeysDir, name);
    const text = readSecureFile(filePath);
    const parsed = JSON.parse(text) as Partial<AgentKeyFile>;
    if (!parsed.attestation) continue;
    const att = parsed.attestation;
    summaries.push(
      buildAgentKeyPublicSummary(att, {
        revoked: revokedIds.has(att.agentKeyId),
        nowMs,
      }),
    );
  }
  return summaries;
}

/**
 * Compile effective spend policy for a scoped agent sub-key.
 * Environment overrides may ONLY NARROW the attested limits; they can NEVER widen caps or allowlists.
 */
export function resolveAgentSubKeyPolicy(
  attestation: AgentDelegationAttestation,
  env: NodeJS.ProcessEnv = process.env,
): ParsedPolicy {
  const attestedMax = parseSompiString(attestation.maxPerPaymentSompi, "attestation.maxPerPaymentSompi");
  const attestedDaily = parseSompiString(attestation.dailyCapSompi, "attestation.dailyCapSompi");

  let effectiveMax = attestedMax;
  const envMaxPerCall = parseStrictEnvKasCap(env.KASGATE_MAX_PER_CALL_KAS, "KASGATE_MAX_PER_CALL_KAS");
  if (envMaxPerCall !== undefined && envMaxPerCall < effectiveMax) {
    effectiveMax = envMaxPerCall;
  }
  if (env.KASGATE_MAX_PER_PAYMENT_KAS?.trim()) {
    const envMax = parseStrictEnvKasCap(env.KASGATE_MAX_PER_PAYMENT_KAS, "KASGATE_MAX_PER_PAYMENT_KAS")!;
    if (envMax < effectiveMax) {
      effectiveMax = envMax;
    }
  }

  let effectiveDaily = attestedDaily;
  let dailyCapWindow: DailyCapWindow = "rolling24h";
  const envDailyLimit = parseStrictEnvKasCap(env.KASGATE_DAILY_LIMIT_KAS, "KASGATE_DAILY_LIMIT_KAS");
  if (envDailyLimit !== undefined) {
    dailyCapWindow = "utc_day";
    if (envDailyLimit < effectiveDaily) {
      effectiveDaily = envDailyLimit;
    }
  }
  if (env.KASGATE_DAILY_CAP_KAS?.trim()) {
    const envDaily = parseStrictEnvKasCap(env.KASGATE_DAILY_CAP_KAS, "KASGATE_DAILY_CAP_KAS")!;
    if (envDaily < effectiveDaily) {
      effectiveDaily = envDaily;
    }
  }

  if (effectiveMax > effectiveDaily) {
    effectiveMax = effectiveDaily;
  }

  const attestedSlugs = normalizeSlugList(attestation.allowedSlugs);
  const envSlugsRaw = env.KASGATE_ALLOWED_SLUGS?.trim();
  const envSlugs = envSlugsRaw
    ? normalizeSlugList(
        envSlugsRaw
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
      )
    : null;

  let effectiveSlugs: string[];
  let effectiveMode: "open" | "strict";
  if (attestedSlugs.length > 0) {
    // Attested allowlist is always strict; env can only intersect (narrow), never add new slugs or open it
    effectiveMode = "strict";
    if (envSlugs !== null && envSlugs.length > 0) {
      const envSet = new Set(envSlugs);
      effectiveSlugs = attestedSlugs.filter((s) => envSet.has(s));
    } else {
      effectiveSlugs = attestedSlugs;
    }
  } else if (envSlugs !== null && envSlugs.length > 0) {
    effectiveMode = "strict";
    effectiveSlugs = envSlugs;
  } else {
    effectiveMode = env.KASGATE_ALLOWLIST_MODE?.trim().toLowerCase() === "strict" ? "strict" : "open";
    effectiveSlugs = [];
  }

  return {
    ...compilePolicy({
      maxPerPaymentKas: sompiToKas(effectiveMax),
      dailyCapKas: sompiToKas(effectiveDaily),
      allowlistMode: effectiveMode,
      allowedSlugs: effectiveSlugs,
    }),
    dailyCapWindow,
  };
}

export interface AgentKusdtSpendCapResult {
  allowed: boolean;
  reason?: string;
  capUnits: bigint;
  remainingUnits: bigint;
}

/**
 * Evaluate a scoped agent sub-key's dailyCapKusdtUnits spend cap using strict BigInt math.
 * Always fails closed on Mainnet and when no dailyCapKusdtUnits was delegated.
 */
export function evaluateAgentKusdtSpendCap(input: {
  attestation: AgentDelegationAttestation;
  amountUnits: bigint;
  usedKusdtUnits24h: bigint;
  network?: NetworkName | CaipNetwork;
}): AgentKusdtSpendCapResult {
  const effectiveNetwork = input.network ?? input.attestation.network;
  if (
    (effectiveNetwork !== "testnet-10" && effectiveNetwork !== "kaspa:testnet-10") ||
    input.attestation.network !== "testnet-10"
  ) {
    return {
      allowed: false,
      reason: "kusdt:kaspa spend is supported on testnet-10 only (Mainnet fails closed)",
      capUnits: 0n,
      remainingUnits: 0n,
    };
  }
  if (input.attestation.dailyCapKusdtUnits === undefined) {
    return {
      allowed: false,
      reason: "Agent sub-key has no delegated dailyCapKusdtUnits",
      capUnits: 0n,
      remainingUnits: 0n,
    };
  }
  // Runtime type guards: non-bigint amounts (Infinity, NaN, number, string, null, ...) compare without throwing.
  const rawCap: unknown = input.attestation.dailyCapKusdtUnits;
  if (typeof rawCap !== "bigint" && typeof rawCap !== "string") {
    return {
      allowed: false,
      reason: "dailyCapKusdtUnits must be a bigint or a positive integer string",
      capUnits: 0n,
      remainingUnits: 0n,
    };
  }
  if (typeof input.amountUnits !== "bigint") {
    return {
      allowed: false,
      reason: "kUSDT spend amountUnits must be a bigint",
      capUnits: 0n,
      remainingUnits: 0n,
    };
  }
  if (typeof input.usedKusdtUnits24h !== "bigint") {
    return {
      allowed: false,
      reason: "usedKusdtUnits24h must be a bigint",
      capUnits: 0n,
      remainingUnits: 0n,
    };
  }
  const capUnits = parsePositiveKusdtCapUnits(input.attestation.dailyCapKusdtUnits, "dailyCapKusdtUnits");
  if (input.amountUnits <= 0n) {
    return {
      allowed: false,
      reason: "kUSDT spend amountUnits must be positive",
      capUnits,
      remainingUnits: capUnits > input.usedKusdtUnits24h ? capUnits - input.usedKusdtUnits24h : 0n,
    };
  }
  if (input.usedKusdtUnits24h < 0n) {
    return {
      allowed: false,
      reason: "usedKusdtUnits24h must be non-negative",
      capUnits,
      remainingUnits: 0n,
    };
  }
  const remainingUnits = capUnits > input.usedKusdtUnits24h ? capUnits - input.usedKusdtUnits24h : 0n;
  if (input.usedKusdtUnits24h + input.amountUnits > capUnits) {
    return {
      allowed: false,
      reason: `kUSDT spend ${input.amountUnits.toString()} units exceeds remaining dailyCapKusdtUnits (${remainingUnits.toString()} remaining of ${capUnits.toString()})`,
      capUnits,
      remainingUnits,
    };
  }
  return {
    allowed: true,
    capUnits,
    remainingUnits: remainingUnits - input.amountUnits,
  };
}
