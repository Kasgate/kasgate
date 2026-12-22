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
} from "./pos.ts";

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
  assert.equal(checkCreatePosChargeBody({ fiat_amount: "10.00", fiat_currency: "EUR" }).ok, false);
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
