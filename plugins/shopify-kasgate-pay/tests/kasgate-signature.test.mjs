import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { verifyKasgateWebhook, signatureHeader, computeSignature, parseSignatureHeader } from "../src/kasgate-signature.mjs";
import { startServer, envelope, postKasgate, SECRET, linkData } from "./helpers.mjs";

const signer = fileURLToPath(new URL("./gateway_sign.py", import.meta.url));

function gatewaySign(secret, t, body, prev = "") {
  return execFileSync("python3", [signer], {
    env: { ...process.env, KG_SECRET: secret, KG_T: String(t), KG_BODY_B64: Buffer.from(body).toString("base64"), KG_PREV: prev },
    encoding: "utf8",
  }).trim();
}

function headersFor(sig, t, network = "kaspa:testnet-10") {
  return { "x-kasgate-signature": sig, "x-kasgate-timestamp": String(t), "x-kasgate-network": network };
}

const NOW = 1_800_000_000;

test("kasgate signature: matches live vectors signed by apps/gateway/app/webhooks.py", () => {
  const bodies = [
    JSON.stringify(envelope("payment.confirmed", linkData("shopify-abc-0123456789ab"))),
    '{"unicode":"\u00e9 \ud83e\ude99","n":1}',
    "x",
  ];
  for (const body of bodies) {
    const header = gatewaySign(SECRET, NOW, body);
    assert.equal(header, signatureHeader(SECRET, NOW, body));
    const res = verifyKasgateWebhook({ secret: SECRET, headers: headersFor(header, NOW), body, expectedNetwork: "kaspa:testnet-10", now: NOW });
    if (!body.startsWith('{"id"')) assert.equal(res.ok, false); // signature valid, envelope invalid
    else assert.equal(res.ok, true, res.reason);
  }
});

test("kasgate signature: rotation header signed by gateway with previous secret verifies", () => {
  const body = JSON.stringify(envelope("payment.detected", linkData("shopify-abc-0123456789ab")));
  const rotated = gatewaySign("whsec_new_secret", NOW, body, SECRET);
  assert.equal(parseSignatureHeader(rotated).candidates.length, 2);
  // Receiver configured with the old secret accepts the previous-secret candidate.
  assert.equal(verifyKasgateWebhook({ secret: SECRET, headers: headersFor(rotated, NOW), body, now: NOW }).ok, true);
  // Receiver configured with the new secret plus previous accepts too.
  assert.equal(verifyKasgateWebhook({ secret: "whsec_new_secret", previousSecrets: [SECRET], headers: headersFor(rotated, NOW), body, now: NOW }).ok, true);
  // Unrelated secret rejects.
  assert.equal(verifyKasgateWebhook({ secret: "whsec_other", headers: headersFor(rotated, NOW), body, now: NOW }).reason, "invalid_signature");
  // Our own candidate second in the list.
  const ours = `t=${NOW},v1=${"0".repeat(64)},v1=${computeSignature(SECRET, NOW, body)}`;
  assert.equal(verifyKasgateWebhook({ secret: SECRET, headers: headersFor(ours, NOW), body, now: NOW }).ok, true);
});

test("kasgate signature: replay window is +/-300s", () => {
  const body = JSON.stringify(envelope("payment.detected", linkData("shopify-abc-0123456789ab")));
  for (const [delta, ok] of [[0, true], [300, true], [-300, true], [301, false], [-301, false], [86400, false]]) {
    const t = NOW + delta;
    const res = verifyKasgateWebhook({ secret: SECRET, headers: headersFor(signatureHeader(SECRET, t, body), t), body, now: NOW });
    assert.equal(res.ok, ok, `delta ${delta}`);
  }
});

test("kasgate signature: tampered body, wrong secret, missing or malformed header rejected", () => {
  const body = JSON.stringify(envelope("payment.confirmed", linkData("shopify-abc-0123456789ab")));
  const sig = signatureHeader(SECRET, NOW, body);
  assert.equal(verifyKasgateWebhook({ secret: SECRET, headers: headersFor(sig, NOW), body: body + " ", now: NOW }).ok, false);
  assert.equal(verifyKasgateWebhook({ secret: "nope", headers: headersFor(sig, NOW), body, now: NOW }).ok, false);
  assert.equal(verifyKasgateWebhook({ secret: SECRET, headers: {}, body, now: NOW }).reason, "missing_signature");
  for (const bad of ["v1=abc", `t=abc,v1=${"a".repeat(64)}`, `t=${NOW},v1=XYZ`, `t=${NOW},v1=${"A".repeat(64)}`, `t=${NOW},t=${NOW},v1=${"a".repeat(64)}`]) {
    assert.equal(verifyKasgateWebhook({ secret: SECRET, headers: headersFor(bad, NOW), body, now: NOW }).ok, false, bad);
  }
  assert.equal(verifyKasgateWebhook({ secret: "", headers: headersFor(sig, NOW), body, now: NOW }).status, 503);
});

test("kasgate signature: timestamp header mismatch rejected", () => {
  const body = JSON.stringify(envelope("payment.confirmed", linkData("shopify-abc-0123456789ab")));
  const h = headersFor(signatureHeader(SECRET, NOW, body), NOW + 1);
  assert.equal(verifyKasgateWebhook({ secret: SECRET, headers: h, body, now: NOW }).reason, "timestamp_header_mismatch");
});

test("kasgate signature: cross-network mismatch rejected (header, body network, livemode)", () => {
  const tn = envelope("payment.confirmed", linkData("shopify-abc-0123456789ab"));
  const body = JSON.stringify(tn);
  const sig = signatureHeader(SECRET, NOW, body);
  const check = (headers, b = body, expected = "kaspa:testnet-10") =>
    verifyKasgateWebhook({ secret: SECRET, headers, body: b, expectedNetwork: expected, now: NOW }).reason;
  assert.equal(check(headersFor(sig, NOW)), "ok");
  assert.equal(check(headersFor(sig, NOW), body, "kaspa:mainnet"), "network_mismatch");
  assert.equal(check(headersFor(sig, NOW, "kaspa:mainnet")), "network_mismatch");
  assert.equal(check({ "x-kasgate-signature": sig }), "network_mismatch");
  const live = JSON.stringify({ ...tn, livemode: true });
  assert.equal(check(headersFor(signatureHeader(SECRET, NOW, live), NOW), live), "network_mismatch");
});

test("kasgate webhook endpoint: 401 on invalid signature, 503 when secret unconfigured, 413 on oversized body", async () => {
  const srv = await startServer();
  try {
    const ev = envelope("payment.detected", linkData("shopify-abc-0123456789ab"));
    assert.equal((await postKasgate(srv.base, ev, { secret: "wrong" })).status, 401);
    assert.equal((await postKasgate(srv.base, ev, { t: Math.floor(Date.now() / 1000) - 1000 })).status, 401);
    assert.equal((await postKasgate(srv.base, ev, { networkHeader: "kaspa:mainnet" })).status, 401);
    assert.equal((await postKasgate(srv.base, ev, { signature: "" })).status, 401);
    const big = await postKasgate(srv.base, JSON.stringify({ pad: "x".repeat(300000) }));
    assert.equal(big.status, 413);
  } finally {
    await srv.close();
  }
  const unconfigured = await startServer();
  unconfigured.config.kasgateWebhookSecret = "";
  try {
    assert.equal((await postKasgate(unconfigured.base, envelope("payment.detected", {}))).status, 503);
  } finally {
    await unconfigured.close();
  }
});
