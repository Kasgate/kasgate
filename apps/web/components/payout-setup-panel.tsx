"use client";

import { CheckCircle2, ChevronDown, Coins, ShieldAlert, Smartphone, Wallet } from "lucide-react";
import { useEffect, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import { ADDRESS_PREFIX, NETWORK_LABEL } from "@/lib/config";
import { shortAddress } from "@/lib/format";
import type {
  MerchantRead,
  PayoutMode,
  PayoutSummaryRead,
  PayoutUpdateRequest,
  SettlementAssetSlug,
} from "@/lib/types";
import {
  SETTLEMENT_ASSET_OPTIONS,
  formatSettlementAssetLabel,
  isMerchantPayoutConfigured,
  requiresStepUpForPayoutChange,
} from "@/lib/walletless";
import { MerchantEmailVerifyCard } from "./merchant-email-verify-card";
import { StepUpModal } from "./step-up-modal";
import { PayoutHelpLinks } from "./payout-help-links";
import { ErrorBanner, Field } from "./ui";
import { WalletProofPanel, type WalletProof } from "./wallet-proof";

export function PayoutSetupPanel({
  merchant,
  onUpdated,
  onEmailVerified,
  onUnauthorized,
}: {
  merchant: MerchantRead;
  onUpdated: (summary: PayoutSummaryRead) => void;
  onEmailVerified?: (result: { email: string; email_verified_at: string }) => void;
  onUnauthorized: () => void;
}) {
  const initialMode: PayoutMode =
    merchant.payout_profile?.payout_mode === "stablecoin"
      ? "stablecoin"
      : merchant.kaspa_address
        ? "kas"
        : "stablecoin";

  const [mode, setMode] = useState<PayoutMode>(initialMode);
  const [settlementAsset, setSettlementAsset] = useState<SettlementAssetSlug>(
    merchant.payout_profile?.settlement_asset ?? "usdc:base",
  );
  const [settlementAddress, setSettlementAddress] = useState<string>(
    merchant.payout_profile?.settlement_address ?? "",
  );
  const [kaspaInput, setKaspaInput] = useState<string>(merchant.kaspa_address ?? "");
  const [walletHelperOpen, setWalletHelperOpen] = useState<boolean>(!merchant.kaspa_address);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [pendingRequest, setPendingRequest] = useState<PayoutUpdateRequest | null>(null);
  const [stepUpOpen, setStepUpOpen] = useState(false);

  useEffect(() => {
    if (merchant.payout_profile?.settlement_asset) {
      setSettlementAsset(merchant.payout_profile.settlement_asset);
    }
    if (merchant.payout_profile?.settlement_address) {
      setSettlementAddress(merchant.payout_profile.settlement_address);
    }
    if (merchant.kaspa_address) {
      setKaspaInput(merchant.kaspa_address);
    }
  }, [
    merchant.kaspa_address,
    merchant.payout_profile?.settlement_asset,
    merchant.payout_profile?.settlement_address,
  ]);

  const configured = isMerchantPayoutConfigured(merchant);
  const selectedAssetOption =
    SETTLEMENT_ASSET_OPTIONS.find((item) => item.slug === settlementAsset) ?? SETTLEMENT_ASSET_OPTIONS[0]!;

  const stablecoinRequiresStepUp = requiresStepUpForPayoutChange({
    payoutConfigured: merchant.payout_configured,
    currentKaspaAddress: merchant.kaspa_address,
    currentProfile: merchant.payout_profile,
    nextMode: "stablecoin",
    nextSettlementAsset: settlementAsset,
    nextSettlementAddress: settlementAddress.trim() || null,
  });

  const kaspaRequiresStepUp = requiresStepUpForPayoutChange({
    payoutConfigured: merchant.payout_configured,
    currentKaspaAddress: merchant.kaspa_address,
    currentProfile: merchant.payout_profile,
    nextMode: "kas",
    nextKaspaAddress: kaspaInput.trim() || null,
  });

  async function submitPayoutUpdate(payload: PayoutUpdateRequest, stepUpToken?: string) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const body: PayoutUpdateRequest = stepUpToken ? { ...payload, step_up_token: stepUpToken } : payload;
      const updated = await apiFetch<PayoutSummaryRead>("/api/merchants/me/payout", {
        method: "PUT",
        body,
      });
      setStepUpOpen(false);
      setPendingRequest(null);
      onUpdated(updated);
      setNotice(
        updated.payout_profile?.payout_mode === "stablecoin"
          ? `Payout destination saved: ${formatSettlementAssetLabel(updated.payout_profile.settlement_asset)}.`
          : "Kaspa payout destination saved.",
      );
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized();
        return;
      }
      if (err instanceof ApiError && err.status === 403 && err.code === "step_up_required") {
        setPendingRequest(payload);
        setStepUpOpen(true);
        return;
      }
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveStablecoin(e: React.FormEvent) {
    e.preventDefault();
    const cleaned = settlementAddress.trim();
    if (!cleaned) {
      setError("Paste the wallet address where you want to receive USDC or USDT.");
      return;
    }
    const payload: PayoutUpdateRequest = {
      payout_mode: "stablecoin",
      settlement_asset: settlementAsset,
      settlement_address: cleaned,
    };
    if (stablecoinRequiresStepUp) {
      setPendingRequest(payload);
      setStepUpOpen(true);
      return;
    }
    await submitPayoutUpdate(payload);
  }

  async function handleLinkKaspaProof(proof: WalletProof) {
    const payload: PayoutUpdateRequest = {
      payout_mode: "kas",
      kaspa_address: proof.kaspa_address,
      challenge: proof.challenge,
      signature: proof.signature,
      pubkey_hex: proof.public_key,
    };
    if (
      requiresStepUpForPayoutChange({
        payoutConfigured: merchant.payout_configured,
        currentKaspaAddress: merchant.kaspa_address,
        currentProfile: merchant.payout_profile,
        nextMode: "kas",
        nextKaspaAddress: proof.kaspa_address,
      })
    ) {
      setPendingRequest(payload);
      setStepUpOpen(true);
      return;
    }
    await submitPayoutUpdate(payload);
  }

  async function handleSwitchBackToExistingKas() {
    const payload: PayoutUpdateRequest = { payout_mode: "kas" };
    if (
      requiresStepUpForPayoutChange({
        payoutConfigured: merchant.payout_configured,
        currentKaspaAddress: merchant.kaspa_address,
        currentProfile: merchant.payout_profile,
        nextMode: "kas",
      })
    ) {
      setPendingRequest(payload);
      setStepUpOpen(true);
      return;
    }
    await submitPayoutUpdate(payload);
  }

  const stepUpSummary =
    pendingRequest?.payout_mode === "stablecoin"
      ? `You are updating your payout settings to ${formatSettlementAssetLabel(pendingRequest.settlement_asset)} (${shortAddress(pendingRequest.settlement_address ?? "")}). Complete one quick security check to save.`
      : pendingRequest?.kaspa_address
        ? `You are updating your Kaspa payout address to ${shortAddress(pendingRequest.kaspa_address)}. Complete one quick security check to save.`
        : "You are switching your active payout mode to Direct KAS. Complete one quick security check to save.";

  return (
    <section
      aria-labelledby="payout-setup-heading"
      data-testid="payout-setup-panel"
      className="card min-w-0 space-y-5 border-[#72b9a8]/30 p-5"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h2 id="payout-setup-heading" className="text-lg font-semibold text-zinc-100">
              Payout Setup
            </h2>
            {configured ? (
              <span className="badge border-kas-700/60 bg-kas-900/35 text-xs text-kas-300">
                <CheckCircle2 className="mr-1 inline h-3.5 w-3.5" aria-hidden />
                Payout active
              </span>
            ) : (
              <span className="badge border-amber-500/40 bg-amber-500/10 text-xs text-amber-200">
                <ShieldAlert className="mr-1 inline h-3.5 w-3.5" aria-hidden />
                Not configured yet
              </span>
            )}
          </div>
          <p className="mt-1 text-sm text-zinc-400">
            Choose where your store sales settle. Start with USDC or USDT on day one with zero Kaspa wallet needed, or settle directly in KAS.
          </p>
        </div>
      </div>

      {configured ? (
        <div className="grid gap-3 rounded-xl border border-zinc-800 bg-zinc-950/80 p-3.5 text-xs sm:grid-cols-2">
          <div className="min-w-0">
            <p className="text-zinc-500">Active payout mode</p>
            <p className="mt-0.5 font-medium text-zinc-100">
              {merchant.payout_profile?.payout_mode === "stablecoin"
                ? formatSettlementAssetLabel(merchant.payout_profile.settlement_asset)
                : "Direct KAS (Kaspa Layer 1)"}
            </p>
          </div>
          <div className="min-w-0">
            <p className="text-zinc-500">Current payout destination</p>
            <p className="mt-0.5 truncate font-mono text-zinc-200">
              {merchant.payout_profile?.payout_mode === "stablecoin" && merchant.payout_profile.settlement_address
                ? merchant.payout_profile.settlement_address
                : merchant.kaspa_address ?? "Not linked"}
            </p>
          </div>
        </div>
      ) : null}

      <MerchantEmailVerifyCard
        merchant={merchant}
        onUnauthorized={onUnauthorized}
        onVerified={(res) => {
          onEmailVerified?.(res);
        }}
      />

      <PayoutHelpLinks label="Need help choosing how you get paid?" />

      <div className="grid gap-2 sm:grid-cols-2" role="tablist" aria-label="Payout currency mode">
        <button
          type="button"
          role="tab"
          aria-selected={mode === "stablecoin"}
          data-testid="payout-mode-stablecoin"
          onClick={() => {
            setMode("stablecoin");
            setError(null);
            setNotice(null);
          }}
          className={
            mode === "stablecoin"
              ? "flex items-start gap-3 rounded-xl border border-[#72b9a8]/60 bg-[#72b9a8]/12 p-3.5 text-left transition"
              : "flex items-start gap-3 rounded-xl border border-zinc-800 bg-zinc-950/70 p-3.5 text-left text-zinc-400 transition hover:border-zinc-700"
          }
        >
          <Coins className={mode === "stablecoin" ? "mt-0.5 h-5 w-5 flex-none text-kas-300" : "mt-0.5 h-5 w-5 flex-none text-zinc-500"} aria-hidden />
          <div className="min-w-0">
            <p className="text-sm font-semibold text-zinc-100">Get paid in USDC / USDT</p>
            <p className="mt-0.5 text-xs text-zinc-400">
              Paste a Coinbase, Phantom, or MetaMask address. No Kaspa wallet required on day 1.
            </p>
          </div>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={mode === "kas"}
          data-testid="payout-mode-kas"
          onClick={() => {
            setMode("kas");
            setError(null);
            setNotice(null);
          }}
          className={
            mode === "kas"
              ? "flex items-start gap-3 rounded-xl border border-[#72b9a8]/60 bg-[#72b9a8]/12 p-3.5 text-left transition"
              : "flex items-start gap-3 rounded-xl border border-zinc-800 bg-zinc-950/70 p-3.5 text-left text-zinc-400 transition hover:border-zinc-700"
          }
        >
          <Wallet className={mode === "kas" ? "mt-0.5 h-5 w-5 flex-none text-kas-300" : "mt-0.5 h-5 w-5 flex-none text-zinc-500"} aria-hidden />
          <div className="min-w-0">
            <p className="text-sm font-semibold text-zinc-100">Get paid in KAS</p>
            <p className="mt-0.5 text-xs text-zinc-400">
              Receive payouts directly into your Kaspa wallet with no middleman.
            </p>
          </div>
        </button>
      </div>

      <ErrorBanner message={error} />
      {notice ? (
        <p className="rounded-lg border border-kas-500/35 bg-kas-500/10 px-3.5 py-2.5 text-xs text-kas-200">{notice}</p>
      ) : null}

      {mode === "stablecoin" ? (
        <form className="space-y-4" onSubmit={(e) => void handleSaveStablecoin(e)}>
          <div>
            <span className="label">Stablecoin & network</span>
            <div className="mt-1.5 grid grid-cols-2 gap-2 sm:grid-cols-4">
              {SETTLEMENT_ASSET_OPTIONS.map((opt) => {
                const active = settlementAsset === opt.slug;
                return (
                  <button
                    key={opt.slug}
                    type="button"
                    data-asset={opt.slug}
                    onClick={() => setSettlementAsset(opt.slug)}
                    className={
                      active
                        ? "rounded-lg border border-kas-500/70 bg-kas-500/15 px-3 py-2 text-left text-xs font-medium text-kas-100"
                        : "rounded-lg border border-zinc-800 bg-zinc-950 px-3 py-2 text-left text-xs text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
                    }
                  >
                    <span className="block font-semibold">{opt.symbol}</span>
                    <span className="block text-[11px] text-zinc-400">{opt.chain}</span>
                  </button>
                );
              })}
            </div>
          </div>

          <Field
            label={`${selectedAssetOption.label} receiving address`}
            htmlFor="stablecoin-settlement-address"
            hint={`Works with ${selectedAssetOption.walletHint}.`}
          >
            <input
              id="stablecoin-settlement-address"
              className="input font-mono text-xs sm:text-sm"
              value={settlementAddress}
              onChange={(e) => setSettlementAddress(e.target.value)}
              placeholder={selectedAssetOption.placeholder}
              autoComplete="off"
              spellCheck={false}
            />
          </Field>

          <div className="flex flex-wrap items-center justify-between gap-3">
            <button type="submit" className="btn-primary" disabled={busy}>
              {busy
                ? "Saving..."
                : stablecoinRequiresStepUp
                  ? "Verify & update payout address"
                  : "Save USDC / USDT payout"}
            </button>
            {stablecoinRequiresStepUp ? (
              <span className="text-xs text-zinc-400">
                Changing a live payout address asks for a quick security verification.
              </span>
            ) : null}
          </div>
        </form>
      ) : (
        <div className="space-y-5">
          {merchant.kaspa_address && merchant.payout_profile?.payout_mode === "stablecoin" ? (
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-zinc-800 bg-zinc-950 p-3.5 text-xs">
              <div className="min-w-0">
                <p className="font-medium text-zinc-200">Linked Kaspa address ready</p>
                <p className="mt-0.5 truncate font-mono text-zinc-400">{merchant.kaspa_address}</p>
              </div>
              <button
                type="button"
                className="btn-primary whitespace-nowrap text-xs"
                onClick={() => void handleSwitchBackToExistingKas()}
                disabled={busy}
              >
                Use this KAS address for payouts
              </button>
            </div>
          ) : null}

          <div className="space-y-3">
            <p className="text-xs text-zinc-400">
              A Kaspa address is the receiving address from your Kaspa wallet, starting with{" "}
              <code className="font-mono">{ADDRESS_PREFIX}</code>.{" "}
              {merchant.kaspa_address
                ? `To update your payout address on ${NETWORK_LABEL}, connect your wallet below or open Advanced: sign a challenge manually to verify ownership. Nothing is spent.`
                : `Connect your wallet below or open Advanced: sign a challenge manually to verify ownership on ${NETWORK_LABEL}. Nothing is spent.`}
            </p>
            <WalletProofPanel
              purpose="payout_link"
              address={kaspaInput}
              onAddressChange={setKaspaInput}
              onProof={handleLinkKaspaProof}
              kaswareLabel={kaspaRequiresStepUp ? "Verify & link new KasWare address" : "Link address with KasWare"}
              manualSubmitLabel={kaspaRequiresStepUp ? "Verify & update KAS payout" : "Verify & save KAS payout"}
              collapseManual
            />
          </div>

          <div
            data-testid="wallet-setup-helper"
            className="rounded-xl border border-zinc-800 bg-zinc-950/80 p-4"
          >
            <button
              type="button"
              className="flex w-full items-center justify-between gap-2 text-left"
              aria-expanded={walletHelperOpen}
              onClick={() => setWalletHelperOpen((v) => !v)}
            >
              <div className="flex items-center gap-2">
                <Smartphone className="h-4 w-4 flex-none text-kas-400" aria-hidden />
                <span className="text-sm font-medium text-zinc-100">Need a Kaspa wallet? 60 second setup guide</span>
              </div>
              <ChevronDown
                className={`h-4 w-4 flex-none text-zinc-400 transition-transform ${walletHelperOpen ? "rotate-180" : ""}`}
                aria-hidden
              />
            </button>

            {walletHelperOpen ? (
              <div className="mt-4 grid gap-3 sm:grid-cols-2">
                <div className="rounded-lg border border-zinc-800/90 bg-zinc-900/40 p-3.5">
                  <p className="text-xs font-semibold uppercase tracking-wide text-kas-300">Mobile: Kaspium</p>
                  <ol className="mt-2 list-decimal space-y-1.5 pl-4 text-xs text-zinc-300">
                    <li>Install Kaspium from the Apple App Store or Google Play.</li>
                    <li>Tap Create New Wallet and write down your recovery words on paper.</li>
                    <li>Tap Receive and copy your Kaspa receiving address (starts with <code className="font-mono text-kas-200">{ADDRESS_PREFIX}</code>).</li>
                    <li>Open <strong>Advanced: sign a challenge manually</strong> above, paste your address, and complete verification.</li>
                  </ol>
                </div>

                <div className="rounded-lg border border-zinc-800/90 bg-zinc-900/40 p-3.5">
                  <p className="text-xs font-semibold uppercase tracking-wide text-kas-300">Browser: KasWare</p>
                  <ol className="mt-2 list-decimal space-y-1.5 pl-4 text-xs text-zinc-300">
                    <li>Install the KasWare extension in Chrome or Brave.</li>
                    <li>Create a new wallet and back up your secret phrase offline.</li>
                    <li>Click <strong>Choose wallet</strong> (or <strong>{kaspaRequiresStepUp ? "Verify & link new KasWare address" : "Link address with KasWare"}</strong> if shown) above to connect and verify in one click.</li>
                  </ol>
                </div>
              </div>
            ) : null}
          </div>
        </div>
      )}

      <StepUpModal
        open={stepUpOpen}
        merchant={merchant}
        summaryText={stepUpSummary}
        onClose={() => {
          setStepUpOpen(false);
          setPendingRequest(null);
        }}
        onVerified={async (token) => {
          if (!pendingRequest) return;
          await submitPayoutUpdate(pendingRequest, token);
        }}
      />
    </section>
  );
}
