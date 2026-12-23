import assert from "node:assert/strict";
import test from "node:test";
import {
  assertWalletNetworkMatch,
  createKaspaComAdapter,
  createKaswareAdapter,
  createKastleAdapter,
  createQrWalletAdapter,
  getWalletAdapters,
  isAllowedKaspaComOrigin,
  QR_SUPPORTED_WALLETS,
  WALLET_ORDER,
  WalletNetworkMismatchError,
} from "./index.ts";

const MAINNET_ADDR = "kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr";
const TESTNET_ADDR = "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5";
const VALID_PK = "02" + "a".repeat(64);
const VALID_SIG = "b".repeat(128);
const VALID_TXID = "c".repeat(64);

test("wallet registry returns adapters in canonical order: kasware, kastle, kaspacom, qr", () => {
  const adapters = getWalletAdapters();
  assert.deepEqual(
    adapters.map((a) => a.id),
    [...WALLET_ORDER],
  );
  assert.deepEqual(WALLET_ORDER, ["kasware", "kastle", "kaspacom", "qr"]);
});

test("QR adapter is always available and lists supported mobile and hardware wallets", async () => {
  let capturedUri = "";
  const qr = createQrWalletAdapter((uri) => {
    capturedUri = uri;
  });
  assert.equal(qr.isAvailable(), true);
  assert.equal(qr.capabilities.sendSingleOutput, true);
  assert.equal(qr.capabilities.sendMultiOutput, false);
  assert.equal(qr.capabilities.signMessage, false);
  for (const name of ["Kaspium", "Tangem", "Ledger (KasVault)", "OneKey", "Kaspa NG"]) {
    assert.ok(QR_SUPPORTED_WALLETS.includes(name), "missing " + name);
  }
  await assert.rejects(
    () => qr.sendKaspa(TESTNET_ADDR, 150_000_000n, { expectedGatewayNetwork: "kaspa:testnet-10" }),
    /QR handoff opened/,
  );
  assert.equal(capturedUri, `${TESTNET_ADDR}?amount=1.5`);
});

test("assertWalletNetworkMatch refuses mismatched reported network or address HRP prefix", () => {
  assert.equal(
    assertWalletNetworkMatch({
      walletLabel: "KasWare",
      reportedNetwork: "kaspa_testnet_10",
      address: TESTNET_ADDR,
      expectedGatewayNetwork: "kaspa:testnet-10",
    }),
    "testnet-10",
  );

  assert.throws(
    () =>
      assertWalletNetworkMatch({
        walletLabel: "Kastle",
        reportedNetwork: "kaspa_mainnet",
        expectedGatewayNetwork: "kaspa:testnet-10",
      }),
    WalletNetworkMismatchError,
  );

  assert.throws(
    () =>
      assertWalletNetworkMatch({
        walletLabel: "KaspaCom",
        reportedNetwork: "kaspa_testnet_10",
        address: MAINNET_ADDR,
        expectedGatewayNetwork: "kaspa:testnet-10",
      }),
    WalletNetworkMismatchError,
  );
});

test("KasWare adapter connects, signs, sends, and refuses mismatched networks", async () => {
  const kasware = createKaswareAdapter(() => ({
    async getNetwork() {
      return "kaspa_testnet_10";
    },
    async requestAccounts() {
      return [TESTNET_ADDR];
    },
    async getAccounts() {
      return [TESTNET_ADDR];
    },
    async getPublicKey() {
      return VALID_PK;
    },
    async signMessage() {
      return VALID_SIG;
    },
    async sendKaspa() {
      return JSON.stringify({ id: VALID_TXID });
    },
  }));

  assert.equal(kasware.isAvailable(), true);
  const acct = await kasware.connect("kaspa:testnet-10");
  assert.equal(acct.address, TESTNET_ADDR);
  assert.equal(acct.publicKey, VALID_PK);
  assert.equal(acct.network, "testnet-10");

  const sig = await kasware.signMessage("hello", "kaspa:testnet-10");
  assert.equal(sig.signature, VALID_SIG);

  const sent = await kasware.sendKaspa(TESTNET_ADDR, 100_000_000n, { expectedGatewayNetwork: "kaspa:testnet-10" });
  assert.equal(sent.txid, VALID_TXID);

  // Refuses mainnet site when wallet is on testnet-10
  await assert.rejects(() => kasware.connect("kaspa:mainnet"), WalletNetworkMismatchError);
  await assert.rejects(() => kasware.signMessage("hello", "kaspa:mainnet"), WalletNetworkMismatchError);
  await assert.rejects(
    () => kasware.sendKaspa(MAINNET_ADDR, 100_000_000n, { expectedGatewayNetwork: "kaspa:mainnet" }),
    WalletNetworkMismatchError,
  );
});

test("Kastle adapter connects, signs, sends, and refuses mismatched networks", async () => {
  const kastle = createKastleAdapter(() => ({
    async getNetwork() {
      return "mainnet";
    },
    async connect() {
      return { address: MAINNET_ADDR, publicKey: VALID_PK };
    },
    async getAccount() {
      return { address: MAINNET_ADDR, publicKey: VALID_PK };
    },
    async signMessage() {
      return { signature: VALID_SIG, publicKey: VALID_PK };
    },
    async sendKaspa() {
      return VALID_TXID;
    },
  }));

  assert.equal(kastle.isAvailable(), true);
  const acct = await kastle.connect("kaspa:mainnet");
  assert.equal(acct.address, MAINNET_ADDR);
  assert.equal(acct.network, "mainnet");

  const sig = await kastle.signMessage("challenge", "kaspa:mainnet");
  assert.equal(sig.signature, VALID_SIG);

  const sent = await kastle.sendKaspa(MAINNET_ADDR, 250_000_000n, { expectedGatewayNetwork: "kaspa:mainnet" });
  assert.equal(sent.txid, VALID_TXID);

  await assert.rejects(() => kastle.connect("kaspa:testnet-10"), WalletNetworkMismatchError);
  await assert.rejects(() => kastle.signMessage("challenge", "kaspa:testnet-10"), WalletNetworkMismatchError);
  await assert.rejects(
    () => kastle.sendKaspa(TESTNET_ADDR, 100_000_000n, { expectedGatewayNetwork: "kaspa:testnet-10" }),
    WalletNetworkMismatchError,
  );
});

test("KaspaCom adapter enforces origin allowlist and network mismatch refusal", async () => {
  assert.equal(isAllowedKaspaComOrigin("https://wallet.kaspa.com"), true);
  assert.equal(isAllowedKaspaComOrigin("https://kaspa.com"), true);
  assert.equal(isAllowedKaspaComOrigin("https://evil.example"), false);
  assert.equal(isAllowedKaspaComOrigin("*"), false);

  const kaspacom = createKaspaComAdapter(() => ({
    async getNetwork() {
      return "testnet-10";
    },
    async connect() {
      return { address: TESTNET_ADDR, publicKey: VALID_PK, network: "testnet-10" };
    },
    async getAccount() {
      return { address: TESTNET_ADDR, publicKey: VALID_PK, network: "testnet-10" };
    },
    async signMessage() {
      return { signature: VALID_SIG, publicKey: VALID_PK };
    },
    async sendKaspa() {
      return { txid: VALID_TXID };
    },
  }));

  const acct = await kaspacom.connect("kaspa:testnet-10");
  assert.equal(acct.address, TESTNET_ADDR);
  assert.equal(acct.network, "testnet-10");

  await assert.rejects(() => kaspacom.connect("kaspa:mainnet"), WalletNetworkMismatchError);
  await assert.rejects(
    () => kaspacom.sendKaspa(MAINNET_ADDR, 100_000_000n, { expectedGatewayNetwork: "kaspa:mainnet" }),
    WalletNetworkMismatchError,
  );
});

test("assertWalletNetworkMatch fails closed when the expected network is unrecognized", () => {
  for (const bad of ["", "kaspa:unknown", "nonsense", "kaspa:testnet-99"]) {
    assert.throws(
      () => assertWalletNetworkMatch({ walletLabel: "KasWare", expectedGatewayNetwork: bad }),
      WalletNetworkMismatchError,
      "expected network " + JSON.stringify(bad) + " must be refused",
    );
  }
});

test("Kastle declares sendMultiOutput false and does not expose sendAtomicTwoOutput or signAndBroadcastTx", async () => {
  const kastle = createKastleAdapter(() => ({
    async getNetwork() {
      return "testnet-10";
    },
    async connect() {
      return TESTNET_ADDR;
    },
    async signAndBroadcastTx() {
      throw new Error("undocumented signAndBroadcastTx must not be called");
    },
  }));
  assert.equal(kastle.capabilities.sendMultiOutput, false);
  assert.equal(kastle.sendAtomicTwoOutput, undefined);
  const { readFileSync } = await import("node:fs");
  const src = readFileSync(new URL("./kastle.ts", import.meta.url), "utf8");
  assert.doesNotMatch(src, /signAndBroadcastTx/);
  const checkout = readFileSync(new URL("../../components/pay-v2-checkout.tsx", import.meta.url), "utf8");
  assert.match(checkout, /!adapter\.capabilities\.sendMultiOutput \|\| !adapter\.sendAtomicTwoOutput/);
});
