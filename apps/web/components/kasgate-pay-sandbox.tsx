"use client";

import { CheckCircle2, CircleAlert, Receipt, ShoppingBag } from "lucide-react";
import Link from "next/link";
import Script from "next/script";
import { memo, useCallback, useEffect, useMemo, useState } from "react";
import { CodeBlock } from "@/components/code-block";
import { CopyButton } from "@/components/copy-button";
import { ItemizedReceipt } from "@/components/itemized-receipt";
import {
  buildEmbedSnippet,
  parseStablecoinEndpoint,
  DEFAULT_RAIL_ID,
  getRail,
  isKasgateReceiptV1,
  isValidOrderRef,
  ITEMIZED_RECEIPT_SCHEME,
  type ItemizedReceiptView,
  KASGATE_PAY_DEMO_RECEIPT_EVENT,
  KASGATE_PAY_NETWORK,
  KASGATE_PAY_ITEMIZED_RECEIPT_EVENT,
  KASGATE_PAY_RECEIPT_EVENT,
  MAX_MERCHANT_CHARS,
  KUSDT_TILE,
  RAIL_PICKER_RAILS,
  isComingSoonRail,
  type SettlementRailId,
  validateSettlementAddress,
} from "@/lib/kasgate-pay";
import { FIAT_CURRENCY_OPTIONS, readStoredPriceCurrency, type FiatCurrency } from "@/lib/fiat-currency";
import { isKasgateReceiptV2 } from "@/lib/kusdt-checkout";

interface KasGatePayApi {
  version: string;
  scan: () => number;
  openCheckout: (opts: { amount: string; item?: string; merchant?: string; merchantId?: string; settlement?: string; address?: string; demo?: boolean }) => unknown;
  configure: (next: { merchant?: string; merchantId?: string; settlement?: string; address?: string; demo?: boolean; orderId?: string; invoiceId?: string }) => unknown;
}

declare global {
  interface Window {
    KasGatePay?: KasGatePayApi;
  }
}

const DEFAULT_MERCHANT = "KasGate Demo Store";
const BUNDLE_ITEMS = JSON.stringify([
  { name: "Sticker pack", sku: "STK-5", quantity: 2, unit_usd: "4.99" },
  { name: "KasGate T-shirt", sku: "TEE-01", quantity: 1, unit_usd: "24.00" },
]);

/** Shape check of the kasgate-pay:itemized-receipt event detail (values are rendered as React text either way). */
function asItemizedReceipt(value: unknown): ItemizedReceiptView | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const r = value as Record<string, unknown>;
  const strings = ["session_id", "gross_usd", "kas_amount", "kas_usd_rate", "platform_fee_kas", "net_settlement_kas", "settlement_asset", "settlement_chain"];
  if (r.scheme !== ITEMIZED_RECEIPT_SCHEME || r.network !== KASGATE_PAY_NETWORK || !strings.every((k) => typeof r[k] === "string")) return null;
  if (!Array.isArray(r.line_items) || !r.proof || typeof r.proof !== "object") return null;
  return value as ItemizedReceiptView;
}

/** Static markup that /pay/v1/auto.js scans. Memoised with no props so React never re-renders the nodes it decorates. */
const Storefront = memo(function Storefront() {
  return (
    <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
      <article className="card flex min-w-0 flex-col p-4" data-kasgate-item="KasGate sticker pack">
        <span className="badge w-fit border-zinc-700 bg-zinc-900 font-mono text-[11px] text-zinc-400">[data-kasgate-price]</span>
        <h3 className="mt-3 font-medium text-zinc-100">Sticker pack</h3>
        <p className="mt-1 text-sm text-zinc-500">Five holographic KasGate stickers.</p>
        <div className="mt-auto pt-4">
          <span className="text-2xl font-semibold text-zinc-50" data-kasgate-price="4.99">
            $4.99
          </span>
        </div>
      </article>

      <article className="card flex min-w-0 flex-col p-4" data-kasgate-item="KasGate T-shirt">
        <span className="badge w-fit border-zinc-700 bg-zinc-900 font-mono text-[11px] text-zinc-400">[itemprop=&quot;price&quot;]</span>
        <h3 className="mt-3 font-medium text-zinc-100" itemProp="name">
          KasGate T-shirt
        </h3>
        <p className="mt-1 text-sm text-zinc-500">itemprop price markup, as most shop themes emit.</p>
        <div className="mt-auto pt-4">
          <meta itemProp="priceCurrency" content="USD" />
          <span className="text-2xl font-semibold text-zinc-50" itemProp="price" content="29.00">
            $29.00
          </span>
        </div>
      </article>

      <article className="card flex min-w-0 flex-col p-4" data-kasgate-item="Kaspa node starter kit">
        <span className="badge w-fit border-zinc-700 bg-zinc-900 font-mono text-[11px] text-zinc-400">.kasgate-price</span>
        <h3 className="mt-3 font-medium text-zinc-100">Node starter kit</h3>
        <p className="mt-1 text-sm text-zinc-500">Plain text price inside a class hook.</p>
        <div className="mt-auto pt-4">
          <span className="kasgate-price text-2xl font-semibold text-zinc-50">$149.00</span>
        </div>
      </article>

      <article className="card flex min-w-0 flex-col p-4" data-kasgate-item="KasGate starter bundle" data-sku="BNDL-01" data-items={BUNDLE_ITEMS}>
        <span className="badge w-fit border-zinc-700 bg-zinc-900 font-mono text-[11px] text-zinc-400">[data-items] itemized</span>
        <h3 className="mt-3 font-medium text-zinc-100">Starter bundle</h3>
        <p className="mt-1 text-sm text-zinc-500">2 × sticker pack ($4.99) + 1 × T-shirt ($24.00). Line items must add up to the price.</p>
        <div className="mt-auto pt-4">
          <span className="text-2xl font-semibold text-zinc-50" data-kasgate-price="33.98">
            $33.98
          </span>
        </div>
      </article>

      <article className="card flex min-w-0 flex-col border-dashed p-4" data-kasgate-item="Malformed price example">
        <span className="badge w-fit border-red-900 bg-red-950/40 font-mono text-[11px] text-red-300">rejected</span>
        <h3 className="mt-3 font-medium text-zinc-100">Malformed price</h3>
        <p className="mt-1 text-sm text-zinc-500">Negative, NaN or malformed prices are rejected, so no button appears here.</p>
        <div className="mt-auto pt-4">
          <span className="kasgate-price text-2xl font-semibold text-zinc-500 line-through">$-5.00</span>
        </div>
      </article>
    </div>
  );
});

export function KasGatePaySandbox() {
  const [railId, setRailId] = useState<SettlementRailId | "kusdt:kaspa">(DEFAULT_RAIL_ID);
  const [address, setAddress] = useState<string>(getRail(DEFAULT_RAIL_ID).sampleAddress);
  const [merchant, setMerchant] = useState<string>(DEFAULT_MERCHANT);
  const [currency, setCurrency] = useState<FiatCurrency>("USD");
  useEffect(() => { setCurrency(readStoredPriceCurrency("USD")); }, []);
  const [ready, setReady] = useState(false);
  const [receipt, setReceipt] = useState<Record<string, unknown> | null>(null);
  const [receiptSession, setReceiptSession] = useState<string | null>(null);
  const [receiptIsLocalDemo, setReceiptIsLocalDemo] = useState(false);
  const [endpoint, setEndpoint] = useState("");
  const [orderId, setOrderId] = useState("ORD-1001");
  const [invoiceId, setInvoiceId] = useState("INV-2026-0001");
  const [itemized, setItemized] = useState<{ receipt: ItemizedReceiptView; raw: Record<string, unknown> | null; demo: boolean } | null>(null);
  const orderOk = orderId === "" || isValidOrderRef(orderId);
  const invoiceOk = invoiceId === "" || isValidOrderRef(invoiceId);

  const kusdtSelected = railId === "kusdt:kaspa";
  const baseRailId: SettlementRailId = railId === "kusdt:kaspa" ? "kas:kaspa" : railId;
  const rail = kusdtSelected ? { label: KUSDT_TILE.label, badge: KUSDT_TILE.label, sampleAddress: getRail("kas:kaspa").sampleAddress } : getRail(baseRailId);
  const check = useMemo(() => validateSettlementAddress(baseRailId, address), [baseRailId, address]);
  const merchantName = merchant.trim() || DEFAULT_MERCHANT;
  const endpointOk = endpoint.trim() === "" || parseStablecoinEndpoint(endpoint) !== null;
  const snippet = buildEmbedSnippet({ merchant: merchantName, settlement: railId, address: check.ok ? check.value : address.trim() || rail.sampleAddress, stablecoinEndpoint: endpoint });

  const onReady = useCallback(() => {
    setReady(Boolean(window.KasGatePay));
    window.KasGatePay?.scan();
  }, []);

  useEffect(() => {
    if (!ready || !window.KasGatePay) return;
    window.KasGatePay.configure({
      merchant: merchantName,
      settlement: railId,
      address: check.ok ? check.value : "",
      // kUSDT settles with real Testnet 10 L1 transactions only; the gateway refuses demo sessions on kusdt:kaspa.
      demo: !kusdtSelected,
      orderId: orderOk ? orderId : "",
      invoiceId: invoiceOk ? invoiceId : "",
    });
  }, [ready, merchantName, railId, check, orderId, invoiceId, orderOk, invoiceOk, kusdtSelected]);

  useEffect(() => {
    function onItemized(event: Event) {
      const detail = (event as CustomEvent<unknown>).detail;
      if (!detail || typeof detail !== "object" || Array.isArray(detail)) return;
      const d = detail as { itemized_receipt?: unknown; raw_itemized_receipt?: unknown; demo?: unknown };
      const receipt = asItemizedReceipt(d.itemized_receipt);
      const raw = d.raw_itemized_receipt && typeof d.raw_itemized_receipt === "object" && !Array.isArray(d.raw_itemized_receipt) ? (d.raw_itemized_receipt as Record<string, unknown>) : null;
      if (receipt) setItemized({ receipt, raw, demo: d.demo === true });
    }
    window.addEventListener(KASGATE_PAY_ITEMIZED_RECEIPT_EVENT, onItemized);
    return () => window.removeEventListener(KASGATE_PAY_ITEMIZED_RECEIPT_EVENT, onItemized);
  }, []);

  useEffect(() => {
    // kasgate-pay:receipt carries gateway-issued receipts; kasgate-pay:demo-receipt carries unsigned local demo receipts.
    function handle(event: Event, localDemo: boolean) {
      const detail = (event as CustomEvent<unknown>).detail;
      if (!detail || typeof detail !== "object" || Array.isArray(detail)) return;
      const { session_id: sessionId, receipt: value } = detail as { session_id?: unknown; receipt?: unknown };
      if (!value || typeof value !== "object" || Array.isArray(value)) return;
      setReceipt(value as Record<string, unknown>);
      setReceiptSession(typeof sessionId === "string" ? sessionId : null);
      setReceiptIsLocalDemo(localDemo);
    }
    const onReceipt = (event: Event) => handle(event, false);
    const onDemoReceipt = (event: Event) => handle(event, true);
    window.addEventListener(KASGATE_PAY_RECEIPT_EVENT, onReceipt);
    window.addEventListener(KASGATE_PAY_DEMO_RECEIPT_EVENT, onDemoReceipt);
    return () => {
      window.removeEventListener(KASGATE_PAY_RECEIPT_EVENT, onReceipt);
      window.removeEventListener(KASGATE_PAY_DEMO_RECEIPT_EVENT, onDemoReceipt);
    };
  }, []);

  function selectRail(id: SettlementRailId) {
    if (isComingSoonRail(id)) return;
    setRailId(id);
    setAddress(getRail(id).sampleAddress);
  }
  function selectKusdt() {
    // Direct kUSDT is offered on Kaspa Testnet 10 only; on Mainnet the tile stays disabled.
    if (!KUSDT_TILE.enabled) return;
    setRailId("kusdt:kaspa");
    setAddress(getRail("kas:kaspa").sampleAddress);
  }

  const receiptJson = receipt ? JSON.stringify(receipt, Object.keys(receipt).sort(), 2) : "";
  const receiptV2 = receipt ? isKasgateReceiptV2(receipt) : false;
  const receiptValid = receipt ? isKasgateReceiptV1(receipt) || receiptV2 : false;
  const receiptDemo = receiptIsLocalDemo || receipt?.demo === true;

  return (
    <div className="space-y-8">
      <Script
        src="/pay/v1/auto.js"
        strategy="afterInteractive"
        data-merchant={DEFAULT_MERCHANT}
        data-currency={currency}
        data-settlement={DEFAULT_RAIL_ID}
        data-address={getRail(DEFAULT_RAIL_ID).sampleAddress}
        data-usdc-base-address={getRail("usdc:base").sampleAddress}
        data-usdt-base-address={getRail("usdt:base").sampleAddress}
        data-usdt-bnb-address={getRail("usdt:bnb").sampleAddress}
        data-usdt-solana-address={getRail("usdt:solana").sampleAddress}
        data-stablecoin-endpoint="/api/pay/demo/stablecoin"
        data-mode="testnet"
        data-demo="true"
        onReady={onReady}
      />

      <section aria-labelledby="pay-settlement" className="card min-w-0 p-4 sm:p-6">
        <h2 id="pay-settlement" className="text-lg font-semibold text-zinc-50">
          1. Choose how the merchant is paid
        </h2>
        <p className="mt-1 text-sm text-zinc-400">Buyers always pay in testnet KAS. Pick the rail the merchant settles on; every rail is testnet-only here. Direct KAS, USDC on Base, USDT on Base, USDT on BNB Smart Chain, and USDT on Solana are live on Kaspa mainnet.</p>
        <div className="mt-4 grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4" role="radiogroup" aria-label="Settlement rail">
          {RAIL_PICKER_RAILS.map((r) => {
            const active = r.id === railId;
            const soon = isComingSoonRail(r.id);
            return (
              <button
                key={r.id}
                type="button"
                role="radio"
                aria-checked={active}
                aria-disabled={soon ? true : undefined}
                disabled={soon}
                data-rail={r.id}
                data-rail-status={soon ? "coming_soon" : "live"}
                title={soon ? r.label + ": Coming soon" : undefined}
                onClick={() => {
                  if (!soon) selectRail(r.id);
                }}
                className={
                  "min-h-11 min-w-0 rounded-lg border px-3 py-2 text-left text-sm transition " +
                  (soon
                    ? "cursor-not-allowed border-dashed border-zinc-800 bg-zinc-950/40 text-zinc-400 disabled:opacity-70"
                    : active
                      ? "border-kas-500 bg-kas-900/30 text-zinc-50"
                      : "border-zinc-800 bg-zinc-950 text-zinc-300 hover:border-zinc-600")
                }
              >
                <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <span className="font-medium">{r.label}</span>
                  {soon ? (
                    <span className="rounded-full border border-amber-700/70 bg-amber-950/50 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-amber-200">Coming soon</span>
                  ) : null}
                </span>
                <span className="block font-mono text-xs text-zinc-500">{r.id}</span>
              </button>
            );
          })}
          {KUSDT_TILE.enabled ? (
          <button
            type="button"
            role="radio"
            aria-checked={kusdtSelected}
            aria-disabled={KUSDT_TILE.disabled ? true : undefined}
            disabled={KUSDT_TILE.disabled}
            data-rail={KUSDT_TILE.id}
            data-rail-status={KUSDT_TILE.enabled ? "experimental" : "coming_soon"}
            title={KUSDT_TILE.title + ". " + KUSDT_TILE.sub}
            onClick={selectKusdt}
            className={
              "min-h-11 min-w-0 rounded-lg border px-3 py-2 text-left text-sm transition sm:col-span-2 " +
              (KUSDT_TILE.disabled
                ? "cursor-not-allowed border-dashed border-zinc-800 bg-zinc-950/40 text-zinc-400 disabled:opacity-70"
                : kusdtSelected
                  ? "border-kas-500 bg-kas-900/30 text-zinc-50"
                  : "border-zinc-800 bg-zinc-950 text-zinc-300 hover:border-zinc-600")
            }
          >
            <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="font-medium">{KUSDT_TILE.label}</span>
              <span className="rounded-full border border-amber-700/70 bg-amber-950/50 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-amber-200">{KUSDT_TILE.status}</span>
            </span>
            <span className="block text-xs text-zinc-500">{KUSDT_TILE.sub}</span>
          </button>
          ) : null}
        </div>

        <div className="mt-5 grid gap-4 md:grid-cols-2">
          <label className="block min-w-0">
            <span className="text-sm font-medium text-zinc-300">Merchant name</span>
            <input className="input mt-1 w-full" value={merchant} maxLength={MAX_MERCHANT_CHARS} onChange={(e) => setMerchant(e.target.value)} />
          </label>
          <label className="block min-w-0">
            <span className="text-sm font-medium text-zinc-300">Merchant settlement address ({rail.label})</span>
            <input
              className="input mt-1 w-full font-mono text-xs"
              value={address}
              spellCheck={false}
              autoComplete="off"
              aria-invalid={!check.ok}
              aria-describedby="pay-address-feedback"
              onChange={(e) => setAddress(e.target.value)}
            />
          </label>
        </div>
        <div className="mt-4 grid gap-4 md:grid-cols-3">
          <label className="block min-w-0">
            <span className="text-sm font-medium text-zinc-300">Price currency (data-currency)</span>
            <select
              className="input mt-1 w-full text-xs"
              value={currency}
              onChange={(e) => setCurrency(e.target.value as FiatCurrency)}
              data-testid="pay-setup-currency-select"
            >
              {FIAT_CURRENCY_OPTIONS.map((c) => (
                <option key={c.code} value={c.code}>
                  {c.code} ({c.name})
                </option>
              ))}
            </select>
          </label>
          <label className="block min-w-0">
            <span className="text-sm font-medium text-zinc-300">Order ID (data-order-id)</span>
            <input className="input mt-1 w-full font-mono text-xs" value={orderId} maxLength={128} spellCheck={false} aria-invalid={!orderOk} onChange={(e) => setOrderId(e.target.value.trim())} />
            {!orderOk ? <span className="mt-1 block text-xs text-red-300">1-128 characters of A-Z a-z 0-9 _ . : # / -</span> : null}
          </label>
          <label className="block min-w-0">
            <span className="text-sm font-medium text-zinc-300">Invoice ID (data-invoice-id)</span>
            <input className="input mt-1 w-full font-mono text-xs" value={invoiceId} maxLength={128} spellCheck={false} aria-invalid={!invoiceOk} onChange={(e) => setInvoiceId(e.target.value.trim())} />
            {!invoiceOk ? <span className="mt-1 block text-xs text-red-300">1-128 characters of A-Z a-z 0-9 _ . : # / -</span> : null}
          </label>
        </div>
        <div className="mt-4">
          <label className="block min-w-0">
            <span className="text-sm font-medium text-zinc-300">Stablecoin endpoint (data-stablecoin-endpoint, optional)</span>
            <input
              className="input mt-1 w-full font-mono text-xs"
              value={endpoint}
              placeholder="https://your-store.example/kasgate/stablecoin"
              spellCheck={false}
              autoComplete="off"
              aria-invalid={!endpointOk}
              aria-describedby="pay-endpoint-help"
              onChange={(e) => setEndpoint(e.target.value.trim())}
            />
          </label>
          <p id="pay-endpoint-help" className={"mt-1 text-xs " + (endpointOk ? "text-zinc-500" : "text-red-300")}>
            {endpointOk
              ? "Your own server's proxy for the gateway's stablecoin routes. Without it, USDC / USDT rails are disabled on your site (Direct KAS still works). See the docs."
              : "Use an https:// URL (http only for localhost) with no credentials, query or fragment."}
          </p>
        </div>
        <div id="pay-address-feedback" className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-sm" aria-live="polite">
          {check.ok ? (
            <span className="inline-flex items-center gap-1.5 text-kas-300">
              <CheckCircle2 className="h-4 w-4" aria-hidden /> Valid {rail.label} address
            </span>
          ) : (
            <span className="inline-flex items-center gap-1.5 text-red-300">
              <CircleAlert className="h-4 w-4" aria-hidden /> {check.error}
            </span>
          )}
          <span className="badge border-kas-800 bg-kas-900/30 text-kas-300">{rail.badge}</span>
          <button type="button" className="text-xs text-zinc-400 underline-offset-2 hover:text-zinc-200 hover:underline" onClick={() => setAddress(rail.sampleAddress)}>
            Use sample address
          </button>
        </div>
      </section>

      <section aria-labelledby="pay-store" className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <ShoppingBag className="h-5 w-5 text-kas-400" aria-hidden />
          <h2 id="pay-store" className="text-lg font-semibold text-zinc-50">
            2. Sandbox storefront: prices detected by auto.js
          </h2>
        </div>
        <p className="mt-1 text-sm text-zinc-400">
          The script finds each price in the page and adds a <span className="font-medium text-zinc-200">Pay with KasGate Pay</span> button. Tap one, then choose{" "}
          <span className="font-medium text-zinc-200">Direct KAS</span> and use <span className="font-medium text-zinc-200">Simulate TN10 Payment</span>, or pick{" "}
          <span className="font-medium text-zinc-200">USDC on Base</span> for the non-custodial stablecoin checkout.
        </p>
        <div className="mt-4">
          <Storefront />
        </div>
        <p className="mt-3 text-xs text-zinc-500" data-checkout-consent="">
          By paying you agree to the{" "}
          <Link href="/legal/terms" className="text-kas-400 hover:underline">
            Terms
          </Link>{" "}
          and the{" "}
          <Link href="/legal/risk" className="text-kas-400 hover:underline">
            Risk Disclosure
          </Link>
          . Every checkout shows the fee preview before you sign.
        </p>
        {!ready ? <p className="mt-3 text-xs text-zinc-500">Loading /pay/v1/auto.js…</p> : null}
      </section>

      <div className="grid min-w-0 gap-6 lg:grid-cols-2">
        <section aria-labelledby="pay-snippet" className="min-w-0">
          <h2 id="pay-snippet" className="text-lg font-semibold text-zinc-50">
            3. Your one-line embed
          </h2>
          <p className="mb-3 mt-1 text-sm text-zinc-400">Updates with the rail and address above. Paste it before {"</body>"}.</p>
          <CodeBlock code={snippet} title="html" />
        </section>

        <section aria-labelledby="pay-receipt" className="min-w-0">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 id="pay-receipt" className="flex items-center gap-2 text-lg font-semibold text-zinc-50">
              <Receipt className="h-5 w-5 text-kas-400" aria-hidden /> 4. Live kasgate-receipt-v1
            </h2>
            {receipt ? <CopyButton value={receiptJson} label="Copy JSON" /> : null}
          </div>
          {receipt ? (
            <div className="mt-3" data-testid="pay-receipt-viewer">
              <div className="mb-2 flex flex-wrap gap-2">
                <span className={"badge " + (receiptValid ? "border-kas-800 bg-kas-900/30 text-kas-300" : "border-red-900 bg-red-950/40 text-red-300")}>
                  {receiptValid ? (receiptV2 ? "Well formed kasgate-receipt-v2" : "Well formed kasgate-receipt-v1") : "Unexpected receipt shape"}
                </span>
                <span className={"badge " + (receiptDemo ? "border-amber-800 bg-amber-950/40 text-amber-300" : "border-kas-800 bg-kas-900/30 text-kas-300")}>
                  {receiptDemo ? "Unsigned local demo: not from the gateway" : "Signed by the gateway, verify server-side"}
                </span>
              </div>
              <p className="mb-2 text-xs text-zinc-500">
                {receiptDemo
                  ? "The payment backend was unreachable, so auto.js simulated this checkout locally (kasgate-pay:demo-receipt). Never fulfil an order from it."
                  : "Issued by the gateway (kasgate-pay:receipt). This page does not verify the signature in the browser; your server should verify it via GET /v1/pay/sessions/{session_id}."}
                {receiptSession ? (
                  <>
                    {" "}
                    Session <span className="break-all font-mono text-zinc-400">{receiptSession}</span>.
                  </>
                ) : null}
              </p>
              <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-zinc-800 bg-zinc-950 p-4 font-mono text-xs leading-relaxed text-zinc-300">
                {receiptJson}
              </pre>
            </div>
          ) : (
            <p className="mt-3 rounded-lg border border-dashed border-zinc-800 p-4 text-sm text-zinc-500">
              Complete a sandbox checkout and its receipt appears here, live, from the <span className="font-mono">kasgate-pay:receipt</span> event (or{" "}
              <span className="font-mono">kasgate-pay:demo-receipt</span> for an unsigned local demo).
            </p>
          )}
        </section>
      </div>

      <section aria-labelledby="pay-itemized" className="min-w-0">
        <h2 id="pay-itemized" className="text-lg font-semibold text-zinc-50">
          5. Itemized cryptographic receipt
        </h2>
        <p className="mb-3 mt-1 text-sm text-zinc-400">
          Rendered on settlement from the <span className="font-mono">kasgate-pay:itemized-receipt</span> event: order and invoice ids, line items, the locked KAS amount and spot rate,
          the platform fee (0% under 26.67 KAS, 0.75% from 26.67 KAS; 0% during the testnet-10 launch), net settlement, the L1 txid, the settlement hash and the signature proof.
        </p>
        {itemized ? (
          <div data-testid="pay-itemized-viewer">
            {itemized.demo ? <p className="mb-2 text-xs text-amber-300">Unsigned local demo receipt: never fulfil an order from it.</p> : null}
            <ItemizedReceipt receipt={itemized.receipt} raw={itemized.raw} />
          </div>
        ) : (
          <p className="rounded-lg border border-dashed border-zinc-800 p-4 text-sm text-zinc-500">Complete a sandbox checkout (try the itemized starter bundle) and its itemized receipt appears here.</p>
        )}
      </section>
    </div>
  );
}
