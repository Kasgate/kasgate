import assert from "node:assert/strict";
import test from "node:test";
import {
  applyKeypadKey,
  applyKeypadPreset,
  checkCreatePosChargeBody,
  checkCreatePosPinBody,
  checkPosUnlockBody,
  formatKeypadDisplay,
  isValidPosMerchantId,
  isValidPosPin,
  isValidPosPinId,
  keypadToChargeAmount,
  posRegisterUrl,
  shortTxHash,
  stripPosToken,
  effectivePosQrSompi,
  fiatToCents,
  formatCentsUsd,
  posCookieAttributes,
  posCookieMaxAge,
  posPaymentView,
  shouldShowPosRefreshQuote,
  sumConfirmedReceiptCents,
  POS_SESSION_COOKIE_PATH,
} from "./pos.ts";
import { readFileSync } from "node:fs";

const VALID_TESTNET_ADDR =
  "kaspatest:qp0000000000000000000000000000000000000000000000000000002z2589a";

test("checkCreatePosPinBody validates label & 4-8 digit PIN and rejects unknown keys", () => {
  const good = checkCreatePosPinBody({ label: "  Front Counter  ", pin: "4829" });
  assert.equal(good.ok, true);
  assert.deepEqual(good.value, { label: "Front Counter", pin: "4829" });

  assert.equal(checkCreatePosPinBody({ label: "", pin: "1234" }).ok, false);
  assert.equal(checkCreatePosPinBody({ label: "x".repeat(65), pin: "1234" }).ok, false);
  assert.equal(checkCreatePosPinBody({ label: "Register", pin: "123" }).ok, false);
  assert.equal(checkCreatePosPinBody({ label: "Register", pin: "123456789" }).ok, false);
  assert.equal(checkCreatePosPinBody({ label: "Register", pin: "12ab" }).ok, false);
  assert.equal(checkCreatePosPinBody({ label: "Register", pin: "1234", role: "owner" }).ok, false);
});

test("checkPosUnlockBody validates merchant_id & PIN and rejects unknown keys", () => {
  const good = checkPosUnlockBody({ merchant_id: "  m_demo_01  ", pin: "123456" });
  assert.equal(good.ok, true);
  assert.deepEqual(good.value, { merchant_id: "m_demo_01", pin: "123456" });

  assert.equal(checkPosUnlockBody({ merchant_id: "", pin: "1234" }).ok, false);
  assert.equal(checkPosUnlockBody({ merchant_id: "bad/slash", pin: "1234" }).ok, false);
  assert.equal(checkPosUnlockBody({ merchant_id: "m_demo", pin: "12" }).ok, false);
  assert.equal(checkPosUnlockBody({ merchant_id: "m_demo", pin: "1234", extra: 1 }).ok, false);
});

test("checkCreatePosChargeBody validates fiat_amount, optional fields, and requires refund address on USDC/USDT", () => {
  const kasGood = checkCreatePosChargeBody({
    fiat_amount: "12.50",
    fiat_currency: "USD",
    settlement_asset: "KAS",
    item_label: "  Iced Latte  ",
  });
  assert.equal(kasGood.ok, true);
  assert.deepEqual(kasGood.value, {
    fiat_amount: "12.50",
    fiat_currency: "USD",
    settlement_asset: "KAS",
    item_label: "Iced Latte",
  });

  // Unescaped dot regression check: "12a50" must fail
  assert.equal(checkCreatePosChargeBody({ fiat_amount: "12a50" }).ok, false);
  assert.equal(checkCreatePosChargeBody({ fiat_amount: "0" }).ok, false);
  assert.equal(checkCreatePosChargeBody({ fiat_amount: "-5.00" }).ok, false);
  assert.equal(checkCreatePosChargeBody({ fiat_amount: "1000000.01" }).ok, false);
  assert.equal(checkCreatePosChargeBody({ fiat_amount: "10.00", fiat_currency: "EUR" }).ok, true);
  assert.equal(checkCreatePosChargeBody({ fiat_amount: "10.00", fiat_currency: "XXX" }).ok, false);
  assert.equal(checkCreatePosChargeBody({ fiat_amount: "10.00", settlement_asset: "BTC" }).ok, false);
  assert.equal(checkCreatePosChargeBody({ fiat_amount: "10.00", item_label: "a".repeat(121) }).ok, false);
  assert.equal(checkCreatePosChargeBody({ fiat_amount: "10.00", unknown: true }).ok, false);

  // USDC/USDT requires a valid checksummed Kaspa refund address
  assert.equal(
    checkCreatePosChargeBody({ fiat_amount: "25.00", settlement_asset: "USDC" }).ok,
    false,
  );
  assert.equal(
    checkCreatePosChargeBody({
      fiat_amount: "25.00",
      settlement_asset: "USDT",
      buyer_refund_address: "kaspa:notvalid",
    }).ok,
    false,
  );
});

test("stripPosToken removes pos_token and preserves safe unlock metadata", () => {
  const safe = stripPosToken({
    pos_token: "kgpos_super_secret_token_value_1234567890",
    expires_at: "2026-12-23T00:00:00Z",
    merchant_id: "m_demo",
    merchant_name: "Demo Roasters",
    pin_label: "Front Counter",
    default_settlement_asset: "KAS",
    supported_assets: ["KAS", "USDC", "INVALID"],
  });
  assert.ok(safe);
  assert.equal("pos_token" in safe, false);
  assert.deepEqual(safe, {
    expires_at: "2026-12-23T00:00:00Z",
    merchant_id: "m_demo",
    merchant_name: "Demo Roasters",
    pin_label: "Front Counter",
    default_settlement_asset: "KAS",
    supported_assets: ["KAS", "USDC"],
  });

  assert.equal(stripPosToken({ pos_token: "only" }), null);
});

test("keypad helpers handle digits, single decimal, max 2 decimals, presets, backspace, and clear", () => {
  let s = "";
  s = applyKeypadKey(s, "1");
  s = applyKeypadKey(s, "2");
  s = applyKeypadKey(s, ".");
  s = applyKeypadKey(s, "."); // duplicate dot ignored
  s = applyKeypadKey(s, "5");
  s = applyKeypadKey(s, "0");
  s = applyKeypadKey(s, "9"); // 3rd decimal ignored
  assert.equal(s, "12.50");
  assert.equal(formatKeypadDisplay(s), "$12.50");
  assert.equal(keypadToChargeAmount(s), "12.50");

  s = applyKeypadKey(s, "backspace");
  assert.equal(s, "12.5");
  assert.equal(formatKeypadDisplay(s), "$12.5");
  assert.equal(keypadToChargeAmount(s), "12.50");

  s = applyKeypadKey(s, "clear");
  assert.equal(s, "");
  assert.equal(formatKeypadDisplay(s), "$0.00");
  assert.equal(keypadToChargeAmount(s), null);

  // Leading dot -> "0."
  assert.equal(applyKeypadKey("", "."), "0.");
  assert.equal(keypadToChargeAmount("0."), null);
  assert.equal(applyKeypadKey("0", "0"), "0");
  assert.equal(applyKeypadKey("0", "5"), "5");

  // Presets
  assert.equal(applyKeypadPreset("25"), "25.00");
  assert.equal(applyKeypadPreset("50.00"), "50.00");
  assert.equal(applyKeypadPreset("0"), "");
});

test("id validators, register URL builder, and shortTxHash work as expected", () => {
  assert.equal(isValidPosPin("4829"), true);
  assert.equal(isValidPosPin("12345678"), true);
  assert.equal(isValidPosPin("123"), false);

  assert.equal(isValidPosPinId("pin_abc123"), true);
  assert.equal(isValidPosPinId("../etc"), false);

  assert.equal(isValidPosMerchantId("m_demo-1"), true);
  assert.equal(isValidPosMerchantId("bad/path"), false);

  assert.equal(
    posRegisterUrl("m_demo", "https://kasgate.app"),
    "https://kasgate.app/pos?merchant=m_demo",
  );
  assert.equal(shortTxHash(null), "—");
  assert.equal(shortTxHash("abcdef1234567890fedcba9876543210"), "abcdef12…543210");
  assert.equal(typeof VALID_TESTNET_ADDR, "string");
});

test("H1: 2-output stablecoin charge suppresses the single QR and lists per-output entries", () => {
  const session = {
    session_id: "pay_" + "0".repeat(32),
    quoted_sompi: "25000000000",
    stablecoin_settlement: {
      outputs: [
        { role: "swap_deposit", address: "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5", amount_sompi: "24800000000" },
        { role: "protocol_fee", address: "kaspatest:qq00000000000000000000000000000000000000000000000000000000000", amount_sompi: "200000000" },
      ],
    },
  };
  const view = posPaymentView(session);
  assert.equal(view.showSingleQr, false);
  assert.equal(view.outputs.length, 2);
  assert.equal(view.outputs[0].index, 1);
  assert.equal(view.outputs[0].label, "Swap deposit");
  assert.equal(view.outputs[0].amountKas, "248");
  assert.equal(view.outputs[1].label, "KasGate service fee");
  assert.equal(view.outputs[1].amountKas, "2");

  const single = posPaymentView({ session_id: "x", quoted_sompi: "100", stablecoin_settlement: { outputs: [session.stablecoin_settlement.outputs[0]] } });
  assert.equal(single.showSingleQr, true);
  assert.deepEqual(single.outputs, []);
  assert.equal(posPaymentView({ session_id: "x", quoted_sompi: "100" }).showSingleQr, true);
});

test("M1: Refresh Quote is shown only for quote_expired", () => {
  assert.equal(shouldShowPosRefreshQuote("quote_expired"), true);
  for (const state of ["ready_to_pay", "payment_detected", "underpaid", "confirmed", "failed", "refunded", null, undefined]) {
    assert.equal(shouldShowPosRefreshQuote(state), false, String(state));
  }
});

test("M2: effective QR sompi uses underpaid_sompi while underpaid, quoted_sompi otherwise", () => {
  const session = { session_id: "x", quoted_sompi: "25000000000", underpaid_sompi: "5000000000" };
  assert.equal(effectivePosQrSompi(session, "underpaid"), 5000000000n);
  assert.equal(effectivePosQrSompi(session, "ready_to_pay"), 25000000000n);
  assert.equal(effectivePosQrSompi(session, "quote_expired"), 25000000000n);
  assert.equal(effectivePosQrSompi({ ...session, underpaid_sompi: "0" }, "underpaid"), 25000000000n);
  assert.equal(effectivePosQrSompi({ session_id: "x", quoted_sompi: "25000000000" }, "underpaid"), 25000000000n);
});

test("L1: POS cookie set/clear attributes are scoped to path /api/pos", () => {
  assert.equal(POS_SESSION_COOKIE_PATH, "/api/pos");
  assert.deepEqual(posCookieAttributes(), { httpOnly: true, sameSite: "lax", path: "/api/pos" });
  const proxySrc = readFileSync(new URL("./server/pos-proxy.ts", import.meta.url), "utf8");
  assert.doesNotMatch(proxySrc, /path: "\/"/);
  assert.equal((proxySrc.match(/\.\.\.posCookieAttributes\(\)/g) ?? []).length, 2);
});

test("L2: POS cookie max-age honours short remaining lifetimes and caps at 8 hours", () => {
  const now = Date.parse("2026-12-22T10:00:00Z");
  const at = (sec) => new Date(now + sec * 1000).toISOString();
  assert.equal(posCookieMaxAge(at(15), now), 15);
  assert.equal(posCookieMaxAge(at(59), now), 59);
  assert.equal(posCookieMaxAge(at(0), now), 1);
  assert.equal(posCookieMaxAge(at(-120), now), 1);
  assert.equal(posCookieMaxAge(at(3600), now), 3600);
  assert.equal(posCookieMaxAge(at(60 * 60 * 24), now), 8 * 3600);
  assert.equal(posCookieMaxAge(undefined, now), 8 * 3600);
  assert.equal(posCookieMaxAge("not-a-date", now), 8 * 3600);
});

test("N1: confirmed receipts are summed in integer cents without float drift", () => {
  const receipts = [
    { amount_usd: "0.10", display_state: "confirmed" },
    { amount_usd: "0.20", display_state: "confirmed" },
    { amount_usd: "99.99", display_state: "quote_expired" },
  ];
  const total = sumConfirmedReceiptCents(receipts);
  assert.equal(total, 30n);
  assert.equal(formatCentsUsd(total), "$0.30");
  assert.equal(fiatToCents("1250"), 125000n);
  assert.equal(fiatToCents("12.5"), 1250n);
  assert.equal(fiatToCents("abc"), null);
  assert.equal(formatCentsUsd(sumConfirmedReceiptCents([{ amount_usd: "1234.56", display_state: "settled" }])), "$1,234.56");
  assert.equal(formatCentsUsd(0n), "$0.00");
});


test("POS customer charge and confirmation views highlight USD total and clear Kaspa wallet scan prompt", async () => {
  const { readFileSync } = await import("node:fs");
  const pos = readFileSync(new URL("../components/pos-counter.tsx", import.meta.url), "utf8");
  assert.match(pos, /data-testid="pos-scan-prompt"/);
  assert.ok(pos.includes("Scan with your Kaspa wallet to pay"), "customer scan prompt is present and dash free");
  assert.match(pos, /text-5xl font-bold tracking-tight sm:text-6xl" data-testid="pos-qr-fiat"/);
  assert.match(pos, /text-5xl font-bold tracking-tight sm:text-6xl" data-testid="pos-confirmed-amount"/);
  // Confirmation chime, signed receipt, and multi-output rules remain intact
  assert.match(pos, /data-testid="pos-confirmed-receipt-link"/);
  assert.match(pos, /data-testid="pos-multi-output"/);
  assert.match(pos, /data-testid="pos-sound-toggle"/);
});

test("POS amount and preset buttons show the selected currency symbol and code", async () => {
  const { readFileSync } = await import("node:fs");
  const { formatPosFiat, POS_PRESET_AMOUNTS } = await import("./pos.ts");
  const { FIAT_CURRENCY_META, SUPPORTED_FIAT_CURRENCIES, formatFiatDisplay } = await import("./fiat-currency.ts");
  assert.equal(formatPosFiat("", "RON"), "0.00 lei RON");
  assert.equal(formatPosFiat("50.00", "RON"), "50.00 lei RON");
  assert.equal(formatPosFiat("50.00", "EUR"), "€50.00 EUR");
  assert.equal(formatPosFiat("50.00", "USD"), "$50.00 USD");
  assert.equal(formatPosFiat("50.00", "JPY"), "¥50 JPY");
  assert.equal(formatPosFiat("5.00", "CAD"), "CA$5.00 CAD");
  for (const currency of SUPPORTED_FIAT_CURRENCIES) {
    for (const amount of ["", ...POS_PRESET_AMOUNTS]) {
      const shown = formatPosFiat(amount, currency);
      assert.ok(shown.includes(formatFiatDisplay(amount || 0, currency)), currency + ": " + shown);
      assert.ok(shown.includes(FIAT_CURRENCY_META[currency].symbol.trim()), currency + ": " + shown);
      assert.ok(shown.includes(currency), currency + ": " + shown);
      if (currency !== "USD") assert.ok(!shown.includes("USD"));
      if (currency !== "USD" && currency !== "CAD" && currency !== "AUD" && currency !== "NZD" && currency !== "SGD" && currency !== "HKD") {
        assert.ok(!shown.includes("$"), currency + ": " + shown);
      }
    }
  }
  const pos = readFileSync(new URL("../components/pos-counter.tsx", import.meta.url), "utf8");
  assert.ok(pos.includes("Sale Total ({selectedCurrency})"));
  assert.ok(pos.includes("{formatPosFiat(posDisplayAmount, selectedCurrency)}"));
  assert.ok(pos.includes("const shortLabel = formatPosFiat(preset, selectedCurrency);"));
  assert.doesNotMatch(pos, /Sale Total \(USD\)/);
});
