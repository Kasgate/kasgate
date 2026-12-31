// Opt-in live Testnet-10 interop runner for @kaspa-x402/client@1.0.3 against a live KasGate endpoint.
//
// Required env vars (never committed, never printed):
//   KASPA_X402_LIVE_URL            - Live Testnet-10 KasGate endpoint URL (e.g. https://.../p/<slug>)
//   KASPA_X402_TESTNET_PRIVATE_KEY - 64-hex-char funded Testnet-10 private key
// Optional env vars:
//   KASPA_X402_TESTNET_API         - Kaspa Testnet-10 REST API base (default https://api-tn10.kaspa.org)
//   KASPA_X402_LIVE_METHOD         - HTTP method (default GET)
//   KASPA_X402_LIVE_BODY           - Optional request body
//   KASPA_X402_PYTHON              - Python binary with kaspa package installed (default python3)
//
// Mainnet is always refused: allowMainnet is pinned to false and non-testnet challenges abort immediately.
import { execFileSync } from "node:child_process";
import { DirectModeClient, MemoryChannelStore } from "@kaspa-x402/client";
import {
  decodePaymentRequiredHeader,
  decodePaymentResponseHeader,
  encodePaymentSignatureHeader,
} from "@kaspa-x402/core";

const endpointUrl = process.env.KASPA_X402_LIVE_URL?.trim();
const privateKeyHex = process.env.KASPA_X402_TESTNET_PRIVATE_KEY?.trim();
const apiBase = (process.env.KASPA_X402_TESTNET_API ?? "https://api-tn10.kaspa.org").replace(/\/+$/, "");
const method = (process.env.KASPA_X402_LIVE_METHOD ?? "GET").toUpperCase();
const body = process.env.KASPA_X402_LIVE_BODY ?? undefined;
const pythonBin = process.env.KASPA_X402_PYTHON ?? "python3";

if (!endpointUrl || !privateKeyHex) {
  console.error("Set KASPA_X402_LIVE_URL and KASPA_X402_TESTNET_PRIVATE_KEY to run live Testnet-10 mode.");
  process.exit(2);
}

const signerScript = `
import json, sys, os
from kaspa import (
    Address, PrivateKey, Transaction, TransactionInput, TransactionOutpoint,
    TransactionOutput, ScriptPublicKey, UtxoEntry, pay_to_address_script,
    sign_message, sign_transaction,
)

req = json.loads(sys.stdin.read())
pk = PrivateKey(os.environ["KASPA_X402_TESTNET_PRIVATE_KEY"].strip())
pub = pk.to_public_key()
payer_addr = pub.to_address("testnet").to_string()

if req["op"] == "identity":
    print(json.dumps({
        "address": payer_addr,
        "script": pay_to_address_script(Address(req["payTo"])).to_hex() if req.get("payTo") else "",
    }))
    sys.exit(0)

pay_to = Address(req["payTo"])
pay_spk = pay_to_address_script(pay_to)
change_spk = pay_to_address_script(Address(payer_addr))
amount = int(req["amount"])
fee = int(req.get("fee", 5000))
utxos = req["utxos"]

selected = []
total = 0
for u in utxos:
    amt = int(u["utxoEntry"]["amount"])
    selected.append(u)
    total += amt
    if total >= amount + fee:
        break
if total < amount + fee:
    raise RuntimeError(f"insufficient testnet-10 funds: need {amount + fee} sompi, have {total}")

inputs = []
entries = []
outpoints = []
for u in selected:
    txid = u["outpoint"]["transactionId"]
    idx = int(u["outpoint"]["index"])
    outpoints.append({"txid": txid, "index": idx})
    inputs.append(TransactionInput(TransactionOutpoint(txid, idx), b"", 0, 1))
    entries.append(UtxoEntry(
        int(u["utxoEntry"]["amount"]),
        ScriptPublicKey.from_hex(u["utxoEntry"]["scriptPublicKey"]["scriptPublicKey"]),
        int(u["utxoEntry"]["blockDaaScore"]),
        bool(u["utxoEntry"].get("isCoinbase", False)),
    ))

outputs = [TransactionOutput(amount, pay_spk)]
change = total - amount - fee
if change > 1000:
    outputs.append(TransactionOutput(change, change_spk))

tx = Transaction(0, inputs, outputs, 0, "0" * 40, 0, b"")
signed = sign_transaction(tx, [pk], entries, True)
auth_sig = sign_message(
    req["authorizationMessage"],
    pk,
    no_aux_rand=True,
)
print(json.dumps({
    "transaction": signed.serialize_to_safe_json(),
    "transactionEncoding": "kaspa-sdk-safe-json-v2.0.0",
    "transactionId": signed.id,
    "paymentOutputIndex": 0,
    "authorization": {
        "scheme": "kaspa-schnorr-message-v1",
        "publicKey": pub.to_x_only_public_key().to_string(),
        "signature": auth_sig,
        "expiresAt": req["authorizationExpiresAt"],
    },
    "inputOutpoints": outpoints,
    "payerAddress": payer_addr,
}))
`;

function runSigner(payload) {
  const out = execFileSync(pythonBin, ["-c", signerScript], {
    input: JSON.stringify(payload),
    encoding: "utf8",
    env: process.env,
  });
  return JSON.parse(out);
}

// 1. Initial unpaid probe with redirect: "error" (no-redirects rule).
const probe = await fetch(endpointUrl, {
  method,
  ...(body !== undefined ? { body } : {}),
  redirect: "error",
  cache: "no-store",
});
if (probe.status !== 402) {
  throw new Error(`Expected HTTP 402 from ${endpointUrl}, got ${probe.status}`);
}
const paymentRequiredHeader = probe.headers.get("payment-required");
if (!paymentRequiredHeader) {
  throw new Error("Missing PAYMENT-REQUIRED header on 402 response");
}

const envelope = decodePaymentRequiredHeader(paymentRequiredHeader);
const exactEntry = envelope.accepts.find(
  (entry) => entry.scheme === "exact" && entry.extra?.binding === "kaspa-exact-v2",
);
if (!exactEntry) {
  throw new Error("No kaspa-exact-v2 requirement found in PAYMENT-REQUIRED");
}
if (exactEntry.network !== "kaspa:testnet-10") {
  throw new Error(`Refusing non-testnet-10 network: ${exactEntry.network}`);
}

const identity = runSigner({ op: "identity", payTo: exactEntry.payTo });
const utxoResp = await fetch(`${apiBase}/addresses/${identity.address}/utxos`, { redirect: "error" });
if (!utxoResp.ok) {
  throw new Error(`Failed to fetch Testnet-10 UTXOs: HTTP ${utxoResp.status}`);
}
const utxos = await utxoResp.json();

const client = new DirectModeClient({
  addressCodec: {
    scriptPublicKeyForAddress: (address) => {
      if (address !== exactEntry.payTo) throw new Error(`Unexpected address ${address}`);
      return identity.script;
    },
  },
  fundingProvider: {
    networkId: "kaspa:testnet-10",
    sourceKind: "hot-wallet",
    getPublicIdentity: async () => ({ address: identity.address }),
    payExactTransaction: async (request) =>
      runSigner({
        op: "sign",
        payTo: request.payTo,
        amount: request.amount,
        authorizationMessage: request.authorizationMessage,
        authorizationExpiresAt: request.authorizationExpiresAt,
        utxos,
      }),
    finalizeExactPaymentAttempt: async () => {},
    getUtxos: async () => [],
    prepareEscrowDeposit: async () => { throw new Error("not used"); },
    prepareEscrowTopUp: async () => { throw new Error("not used"); },
  },
  store: new MemoryChannelStore(),
  supportedNetworks: ["kaspa:testnet-10"],
  allowMainnet: false,
  confirmationThreshold: 30,
  authorizeExactPayment: ({ intentDigest }) => ({ intentDigest }),
});

const payment = await client.createPayment(paymentRequiredHeader, {
  url: endpointUrl,
  method,
  ...(body !== undefined ? { body } : {}),
});

// 2. Paid request with redirect: "error" (no-redirects rule).
const paid = await fetch(endpointUrl, {
  method,
  ...(body !== undefined ? { body } : {}),
  headers: {
    "PAYMENT-SIGNATURE": encodePaymentSignatureHeader(payment.paymentPayload),
  },
  redirect: "error",
  cache: "no-store",
});
if (!paid.ok) {
  const errBody = await paid.text();
  throw new Error(`Paid request failed with HTTP ${paid.status}: ${errBody}`);
}
const paymentResponseHeader = paid.headers.get("payment-response");
if (!paymentResponseHeader) {
  throw new Error("Missing PAYMENT-RESPONSE header on 200 response");
}
const settled = await client.applySettlement(payment, decodePaymentResponseHeader(paymentResponseHeader));
console.log(JSON.stringify({
  ok: true,
  status: paid.status,
  network: "kaspa:testnet-10",
  transactionId: payment.transactionId,
  chargedAmount: settled.chargedAmount.toString(),
}));
