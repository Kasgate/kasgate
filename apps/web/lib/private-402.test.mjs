// Unit tests for the Private 402 form helpers and the private fields of the web API payload builders.
import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError } from "./api-client.ts";
import { checkPrivatePubkey, checkPrivateXpub, privateConfigErrorMessage } from "./private-402.ts";
import { buildCreatePayload, buildUpdatePayload } from "./server/endpoint-input.ts";

const PUBKEY = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90";
const XPUB =
  "kpub2J6TELreGqzHDnLhBTPoeLtXk8JU4kqGDuTewqGpgh9Dbju83DWuhbuSd8Tha5DeGTt3QHy2BouW5Vrj1A25qieWCikmGanFrcfM5RzFP54";
const SEED = "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about";

const createBase = () => ({
  name: "Private demo API",
  upstream_url: "https://api.example.com/private",
  price_sompi: "1000000",
  prepaid_only: true,
});

test("pubkey check accepts 64 lowercase hex and trims spaces around it", () => {
  assert.equal(checkPrivatePubkey(PUBKEY), null);
  assert.equal(checkPrivatePubkey(`  ${PUBKEY}\n`), null);
});

test("pubkey check rejects empty, seed phrases, uppercase and wrong length", () => {
  assert.match(checkPrivatePubkey("") ?? "", /Enter your X25519 public key/);
  assert.match(checkPrivatePubkey(SEED) ?? "", /seed phrase/);
  assert.match(checkPrivatePubkey(PUBKEY.toUpperCase()) ?? "", /64 lowercase hex/);
  assert.match(checkPrivatePubkey(PUBKEY.slice(0, 63)) ?? "", /64 lowercase hex/);
  assert.match(checkPrivatePubkey(`${PUBKEY}0`) ?? "", /64 lowercase hex/);
});

test("xpub check accepts kpub and ktub", () => {
  assert.equal(checkPrivateXpub(XPUB), null);
  assert.equal(checkPrivateXpub(`ktub${XPUB.slice(4)}`), null);
});

test("xpub check rejects empty, seed phrases, extended private keys, other prefixes and overlong values", () => {
  assert.match(checkPrivateXpub("") ?? "", /Enter your account-level/);
  assert.match(checkPrivateXpub(SEED) ?? "", /seed phrase/);
  for (const prefix of ["kprv", "ktrv", "xprv", "tprv"]) {
    assert.match(checkPrivateXpub(`${prefix}${XPUB.slice(4)}`) ?? "", /extended private key/);
  }
  assert.match(checkPrivateXpub(`xpub${XPUB.slice(4)}`) ?? "", /start with kpub or ktub/);
  assert.match(checkPrivateXpub(`kpub${"a".repeat(200)}`) ?? "", /too long/);
});

test("gateway 422 codes map to plain messages", () => {
  assert.match(privateConfigErrorMessage(new ApiError("x", 422, "private_testnet_only")), /testnet-10 only/);
  assert.match(privateConfigErrorMessage(new ApiError("Private 402 supports fixed-price KAS endpoints only", 422, "private_unsupported")), /fixed KAS price only/);
  assert.match(privateConfigErrorMessage(new ApiError("Private 402 is not supported for USD or metered endpoints", 422, "private_unsupported")), /fixed KAS price only/);
  assert.doesNotMatch(privateConfigErrorMessage(new ApiError("Private 402 supports fixed-price KAS endpoints only", 422, "private_unsupported")), /prepaid/i);
  assert.match(privateConfigErrorMessage(new ApiError("x", 422, "private_keys_required")), /needs both/);
  assert.match(privateConfigErrorMessage(new ApiError("private_hd_xpub is an extended private key", 422, "private_hd_xpub_invalid")), /extended private key/);
  assert.match(privateConfigErrorMessage(new ApiError("private_hd_xpub must start with kpub or ktub", 422, "private_hd_xpub_invalid")), /must start with kpub or ktub/);
  assert.match(privateConfigErrorMessage(new ApiError("private_hd_xpub must be account-level", 422, "private_hd_xpub_invalid")), /account-level/);
  assert.match(privateConfigErrorMessage(new ApiError("invalid checksum", 422, "private_hd_xpub_invalid")), /not a valid watch-only/);
  assert.match(privateConfigErrorMessage(new ApiError("body.private_pubkey: String should match pattern", 422)), /X25519 public key was rejected/);
});

test("other errors keep their own message", () => {
  assert.equal(privateConfigErrorMessage(new ApiError("Endpoint not found", 404, "not_found")), "Endpoint not found");
  assert.equal(privateConfigErrorMessage(new Error("boom")), "boom");
  assert.equal(privateConfigErrorMessage("?"), "Something went wrong");
});

test("create forwards the private fields when set and trims them", async () => {
  const r = await buildCreatePayload({ ...createBase(), private_402_enabled: true, private_pubkey: ` ${PUBKEY} `, private_hd_xpub: XPUB });
  assert.equal(r.ok, true);
  if (!r.ok) return;
  assert.equal(r.payload.private_402_enabled, true);
  assert.equal(r.payload.private_pubkey, PUBKEY);
  assert.equal(r.payload.private_hd_xpub, XPUB);
});

test("create leaves the private fields out when they are not set", async () => {
  const r = await buildCreatePayload(createBase());
  assert.equal(r.ok, true);
  if (!r.ok) return;
  for (const k of ["private_402_enabled", "private_pubkey", "private_hd_xpub"]) assert.equal(k in r.payload, false);
});

test("create refuses bad keys, secrets and a non-boolean toggle", async () => {
  const bad = async (extra) => {
    const r = await buildCreatePayload({ ...createBase(), ...extra });
    assert.equal(r.ok, false);
    return r.ok ? "" : r.error;
  };
  assert.match(await bad({ private_pubkey: "abc" }), /private_pubkey must be 64 lowercase hex/);
  assert.match(await bad({ private_pubkey: SEED }), /private_pubkey must be 64 lowercase hex/);
  assert.match(await bad({ private_hd_xpub: `kprv${XPUB.slice(4)}` }), /never a private key or seed/);
  assert.match(await bad({ private_hd_xpub: SEED }), /never a private key or seed/);
  assert.match(await bad({ private_hd_xpub: `kpub${"a".repeat(200)}` }), /too long/);
  assert.match(await bad({ private_402_enabled: "yes" }), /private_402_enabled must be a boolean/);
  assert.match(await bad({ private_pubkey: null }), /private_pubkey must be a string/);
});

test("update forwards the toggle and keys, and null clears a key", async () => {
  const r = await buildUpdatePayload({ private_402_enabled: false, private_pubkey: null, private_hd_xpub: `  ${XPUB}` });
  assert.equal(r.ok, true);
  if (!r.ok) return;
  assert.equal(r.payload.private_402_enabled, false);
  assert.equal(r.payload.private_pubkey, null);
  assert.equal(r.payload.private_hd_xpub, XPUB);
});

test("update refuses bad keys and secrets", async () => {
  for (const [body, re] of [
    [{ private_pubkey: "XYZ" }, /private_pubkey must be 64 lowercase hex/],
    [{ private_hd_xpub: `ktrv${XPUB.slice(4)}` }, /never a private key or seed/],
    [{ private_hd_xpub: SEED }, /never a private key or seed/],
    [{ private_402_enabled: 1 }, /private_402_enabled must be a boolean/],
  ]) {
    const r = await buildUpdatePayload(body);
    assert.equal(r.ok, false);
    if (!r.ok) assert.match(r.error, re);
  }
});

test("update leaves the private fields out when they are not sent", async () => {
  const r = await buildUpdatePayload({ name: "Renamed" });
  assert.equal(r.ok, true);
  if (!r.ok) return;
  for (const k of ["private_402_enabled", "private_pubkey", "private_hd_xpub"]) assert.equal(k in r.payload, false);
});
