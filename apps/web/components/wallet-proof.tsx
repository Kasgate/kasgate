"use client";

import { Loader2, LogIn, ShieldCheck, Wallet } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";
import { apiFetch, errorMessage } from "@/lib/api-client";
import { checkChallenge, parseChallenge } from "@/lib/challenge";
import { ADDRESS_PREFIX, EXPECTED_AUTH_DOMAIN, KASPA_NETWORK, NETWORK_LABEL } from "@/lib/config";
import { getKasware, isPublicKey, isSignatureToken, kaswareNetworkRefusal } from "@/lib/kasware";
import { getWalletAdapter, type WalletId } from "@/lib/wallets";
import type { AuthChallenge, AuthChallengeRequest, AuthPurpose } from "@/lib/types";
import { checkKaspaAddress } from "@/lib/validation";
import { CopyButton } from "./copy-button";
import { ErrorBanner, Field } from "./ui";
import { WalletConnectorModal } from "./wallet-connector-modal";

export interface WalletProof {
  kaspa_address: string;
  challenge: string;
  public_key: string;
  /** Exactly what the wallet (or the user) supplied. */
  signature: string;
}

interface Props {
  purpose: AuthPurpose;
  address: string;
  onAddressChange: (address: string) => void;
  onProof: (proof: WalletProof) => Promise<void>;
  /**
   * Runs before any challenge is requested; return a message to stop. With `skipAddress` the address requirement must be
   * ignored: the wallet has not been asked for its account yet and will fill the address in.
   */
  precheck?: (options?: { skipAddress?: boolean }) => string | null;
  showAddressField?: boolean;
  kaswareLabel: string;
  manualSubmitLabel: string;
  disabled?: boolean;
  collapseManual?: boolean;
}

type Busy = null | "challenge" | "wallet" | "submit";

const PURPOSE_HEADLINE: Record<AuthPurpose, string> = {
  login: "Sign in to the KasGate merchant dashboard",
  register: "Register this address as a KasGate merchant",
  payout_link: "Link this Kaspa address as your KasGate merchant payout address",
  step_up: "Confirm your identity to update your KasGate merchant payout settings",
};

/** Challenge, Domain/Purpose check, then browser wallet (KasWare, Kastle, KaspaCom) or manual signing. */
export function WalletProofPanel({ purpose, address, onAddressChange, onProof, precheck, showAddressField = true, kaswareLabel, manualSubmitLabel, disabled = false, collapseManual = false }: Props) {
  const [hasWallet, setHasWallet] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [modalBusyId, setModalBusyId] = useState<WalletId | null>(null);
  const [modalError, setModalError] = useState<string | null>(null);
  const [challenge, setChallenge] = useState<AuthChallenge | null>(null);
  const [publicKey, setPublicKey] = useState("");
  const [signature, setSignature] = useState("");
  const [busy, setBusy] = useState<Busy>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const detect = () => setHasWallet(getKasware() !== null);
    detect();
    window.addEventListener("kasware#initialized", detect);
    const timer = window.setTimeout(detect, 800);
    return () => {
      window.removeEventListener("kasware#initialized", detect);
      window.clearTimeout(timer);
    };
  }, []);

  /** Fetches a challenge and refuses it unless Domain, Purpose, Address and Expires are as expected. */
  async function fetchChallenge(addr: string): Promise<AuthChallenge> {
    const checked = checkKaspaAddress(addr);
    if (!checked.ok) throw new Error(checked.error);
    const body: AuthChallengeRequest = { kaspa_address: checked.value, purpose };
    const result = await apiFetch<AuthChallenge>("/api/auth/challenge", { method: "POST", body });
    const refusal = checkChallenge(result.challenge, { purpose, address: checked.value, domain: EXPECTED_AUTH_DOMAIN, expiresAt: result.expires_at });
    if (refusal) throw new Error(refusal);
    setChallenge(result);
    setSignature("");
    return result;
  }

  function startGuard(options?: { skipAddress?: boolean }): boolean {
    const problem = precheck?.(options) ?? null;
    if (problem) {
      setError(problem);
      return false;
    }
    setError(null);
    return true;
  }

  async function getChallengeClick() {
    if (!startGuard()) return;
    setBusy("challenge");
    try {
      await fetchChallenge(address);
    } catch (e) {
      setChallenge(null);
      setError(errorMessage(e));
    } finally {
      setBusy(null);
    }
  }

  /** Auto fill only when the address field is empty; refuse a wallet account that differs from a typed or fixed address. */
  function acceptWalletAddress(account: string, label: string): void {
    if (address.trim() === "") {
      onAddressChange(account);
      return;
    }
    if (address.trim().toLowerCase() !== account.toLowerCase()) {
      throw new Error(`The connected ${label} account is not the address you entered. Switch accounts in ${label} or fix the address.`);
    }
  }

  async function signWithKasware() {
    if (!startGuard({ skipAddress: address.trim() === "" })) return;
    const wallet = getKasware();
    if (!wallet) {
      setError("KasWare was not detected. Choose another wallet or sign the challenge below.");
      return;
    }
    setBusy("wallet");
    try {
      const wrongNetBefore = await kaswareNetworkRefusal(wallet, KASPA_NETWORK);
      if (wrongNetBefore) throw new Error(wrongNetBefore);
      const accounts = await wallet.requestAccounts();
      const addr = accounts[0]?.trim();
      if (!addr) throw new Error("KasWare returned no account.");
      const wrongNetAfter = await kaswareNetworkRefusal(wallet, KASPA_NETWORK);
      if (wrongNetAfter) throw new Error(wrongNetAfter);
      const checked = checkKaspaAddress(addr);
      if (!checked.ok) {
        throw new Error(`KasWare is on the wrong network: expected a ${NETWORK_LABEL} address (${ADDRESS_PREFIX}…).`);
      }
      acceptWalletAddress(checked.value, "KasWare");
      let pk = "";
      if (wallet.getPublicKey) {
        pk = (await wallet.getPublicKey()).trim();
        if (pk) setPublicKey(pk);
      }
      if (!isPublicKey(pk)) {
        throw new Error("KasWare did not return a public key. Paste it manually below and sign the challenge.");
      }
      const ch = await fetchChallenge(checked.value);
      const sig = await wallet.signMessage(ch.challenge, { type: "auto" });
      if (!isSignatureToken(sig)) throw new Error("KasWare returned an unexpected signature format.");
      setSignature(sig.trim());
      await onProof({ kaspa_address: checked.value, challenge: ch.challenge, public_key: pk, signature: sig.trim() });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(null);
    }
  }

  async function signWithSelectedWallet(walletId: WalletId) {
    if (walletId === "qr") {
      setModalOpen(false);
      setError("Mobile and hardware wallets can use the manual challenge sign option below.");
      return;
    }
    if (!startGuard({ skipAddress: address.trim() === "" })) {
      setModalOpen(false);
      return;
    }
    setModalBusyId(walletId);
    setModalError(null);
    setBusy("wallet");
    try {
      const adapter = getWalletAdapter(walletId);
      const acct = await adapter.connect(KASPA_NETWORK);
      const checked = checkKaspaAddress(acct.address);
      if (!checked.ok) {
        throw new Error(`${adapter.label} returned an address that does not match ${NETWORK_LABEL} (${ADDRESS_PREFIX}…).`);
      }
      acceptWalletAddress(checked.value, adapter.label);
      const ch = await fetchChallenge(checked.value);
      const signed = await adapter.signMessage(ch.challenge, KASPA_NETWORK);
      const pk = (signed.publicKey ?? acct.publicKey ?? "").trim();
      if (pk) setPublicKey(pk);
      if (!isPublicKey(pk)) {
        throw new Error(`${adapter.label} did not return a public key. Paste it manually below and sign the challenge.`);
      }
      if (!isSignatureToken(signed.signature)) {
        throw new Error(`${adapter.label} returned an unexpected signature format.`);
      }
      setSignature(signed.signature.trim());
      setModalOpen(false);
      await onProof({
        kaspa_address: checked.value,
        challenge: ch.challenge,
        public_key: pk,
        signature: signed.signature.trim(),
      });
    } catch (e) {
      const msg = errorMessage(e);
      setModalError(msg);
      setError(msg);
    } finally {
      setModalBusyId(null);
      setBusy(null);
    }
  }

  async function submitManual(event: FormEvent) {
    event.preventDefault();
    if (!startGuard()) return;
    const checked = checkKaspaAddress(address);
    if (!checked.ok) {
      setError(checked.error);
      return;
    }
    if (!challenge) {
      setError("Request a fresh sign in challenge first.");
      return;
    }
    const refusal = checkChallenge(challenge.challenge, { purpose, address: checked.value, domain: EXPECTED_AUTH_DOMAIN, expiresAt: challenge.expires_at });
    if (refusal) {
      setError(refusal);
      return;
    }
    if (!isPublicKey(publicKey)) {
      setError("Public key must be 64 hex chars (x only) or 66 hex chars (compressed, starting with 02 or 03).");
      return;
    }
    if (!isSignatureToken(signature)) {
      setError("Paste the signature returned by your wallet (hex or base64, no spaces).");
      return;
    }
    setBusy("submit");
    try {
      await onProof({ kaspa_address: checked.value, challenge: challenge.challenge, public_key: publicKey.trim(), signature: signature.trim() });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(null);
    }
  }

  const parsed = challenge ? parseChallenge(challenge.challenge) : null;
  const anyBusy = busy !== null || disabled;

  return (
    <div className="space-y-4">
      <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0">
            <p className="text-sm font-medium text-zinc-100">Browser wallet</p>
            <p className="text-xs text-zinc-400">
              Connect KasWare, Kastle, or KaspaCom. Verify the challenge text in your wallet prompt before signing.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {hasWallet ? (
              <button
                type="button"
                disabled={anyBusy}
                onClick={signWithKasware}
                className="btn-primary shrink-0"
                data-testid="kasware-sign-btn"
              >
                {busy === "wallet" ? <Loader2 className="h-4 w-4 animate-spin" /> : <Wallet className="h-4 w-4" />}
                {busy === "wallet" ? "Waiting for wallet…" : kaswareLabel}
              </button>
            ) : null}
            <button
              type="button"
              disabled={anyBusy}
              onClick={() => {
                setModalError(null);
                setModalOpen(true);
              }}
              className={hasWallet ? "btn-secondary shrink-0" : "btn-primary shrink-0"}
              data-testid="open-wallet-modal-btn"
            >
              <Wallet className="h-4 w-4" aria-hidden />
              Choose wallet
            </button>
          </div>
        </div>
      </div>

      <WalletConnectorModal
        open={modalOpen}
        onClose={() => setModalOpen(false)}
        onSelect={(id) => void signWithSelectedWallet(id)}
        mode="connect"
        busyId={modalBusyId}
        error={modalError}
        hideQrOption
      />

{collapseManual ? (
        <details
          className="rounded-lg border border-zinc-800/80 bg-zinc-900/40 p-4"
          data-testid="wallet-proof-manual-advanced"
        >
          <summary className="cursor-pointer select-none text-xs font-medium text-zinc-300">
            Advanced: sign a challenge manually
          </summary>
                <form onSubmit={submitManual} className={collapseManual ? "mt-4 space-y-4" : "space-y-4 rounded-lg border border-zinc-800/80 bg-zinc-900/40 p-4"}>
        {collapseManual ? null : <p className="text-xs font-medium uppercase tracking-wider text-zinc-400">Or sign a challenge manually</p>}
        {showAddressField ? (
          <Field htmlFor="wallet-proof-address" label={`Kaspa address (${NETWORK_LABEL})`} hint={`The receiving address from your Kaspa wallet, starting with ${ADDRESS_PREFIX}`}>
            <input
              id="wallet-proof-address"
              type="text"
              value={address}
              onChange={(e) => {
                onAddressChange(e.target.value);
                setChallenge(null);
              }}
              placeholder={`${ADDRESS_PREFIX}qz…`}
              className="input font-mono text-xs"
              autoComplete="off"
              spellCheck={false}
              disabled={anyBusy}
            />
          </Field>
        ) : null}

        <div className="flex flex-wrap items-center gap-3">
          <button type="button" onClick={getChallengeClick} disabled={anyBusy || !address.trim()} className="btn-secondary">
            {busy === "challenge" ? <Loader2 className="h-4 w-4 animate-spin" /> : <ShieldCheck className="h-4 w-4" />}
            {challenge ? "Get a fresh challenge" : "Get sign in challenge"}
          </button>
          {challenge ? <span className="text-xs text-zinc-500">Expires {new Date(challenge.expires_at).toLocaleTimeString()}</span> : null}
        </div>

        {challenge && parsed ? (
          <div className="space-y-2 rounded-lg border border-kas-800/50 bg-zinc-950 p-3">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-medium text-kas-300">Verify before signing: {PURPOSE_HEADLINE[purpose]}</span>
              <CopyButton value={challenge.challenge} label="Copy challenge" />
            </div>
            <pre className="overflow-x-auto whitespace-pre-wrap break-all font-mono text-xs text-zinc-300">{challenge.challenge}</pre>
            <p className="text-xs text-zinc-500">
              Domain <span className="font-mono text-zinc-300">{parsed.domain}</span> · Purpose <span className="font-mono text-zinc-300">{parsed.purpose}</span>
            </p>
          </div>
        ) : null}

        <Field htmlFor="wallet-proof-pubkey" label="Public key (hex)" hint="64 hex chars (Schnorr x only) or 66 hex chars (compressed, starting with 02 or 03).">
          <input id="wallet-proof-pubkey" type="text" value={publicKey} onChange={(e) => setPublicKey(e.target.value)} placeholder="02…" className="input font-mono text-xs" autoComplete="off" spellCheck={false} disabled={anyBusy} />
        </Field>
        <Field htmlFor="wallet-proof-sig" label="Signature" hint="Sign the exact challenge text above with the key for that address (Schnorr or ECDSA).">
          <textarea id="wallet-proof-sig" value={signature} onChange={(e) => setSignature(e.target.value)} rows={2} placeholder="Paste the signature from your wallet" className="input font-mono text-xs" spellCheck={false} disabled={anyBusy} />
        </Field>

        <ErrorBanner message={error} />

        <button type="submit" disabled={anyBusy || !challenge} className="btn-primary">
          {busy === "submit" ? <Loader2 className="h-4 w-4 animate-spin" /> : <LogIn className="h-4 w-4" />}
          {busy === "submit" ? "Verifying…" : manualSubmitLabel}
        </button>
      </form>
        </details>
      ) : (
              <form onSubmit={submitManual} className={collapseManual ? "mt-4 space-y-4" : "space-y-4 rounded-lg border border-zinc-800/80 bg-zinc-900/40 p-4"}>
        {collapseManual ? null : <p className="text-xs font-medium uppercase tracking-wider text-zinc-400">Or sign a challenge manually</p>}
        {showAddressField ? (
          <Field htmlFor="wallet-proof-address" label={`Kaspa address (${NETWORK_LABEL})`} hint={`Starts with ${ADDRESS_PREFIX}`}>
            <input
              id="wallet-proof-address"
              type="text"
              value={address}
              onChange={(e) => {
                onAddressChange(e.target.value);
                setChallenge(null);
              }}
              placeholder={`${ADDRESS_PREFIX}qz…`}
              className="input font-mono text-xs"
              autoComplete="off"
              spellCheck={false}
              disabled={anyBusy}
            />
          </Field>
        ) : null}

        <div className="flex flex-wrap items-center gap-3">
          <button type="button" onClick={getChallengeClick} disabled={anyBusy || !address.trim()} className="btn-secondary">
            {busy === "challenge" ? <Loader2 className="h-4 w-4 animate-spin" /> : <ShieldCheck className="h-4 w-4" />}
            {challenge ? "Get a fresh challenge" : "Get sign in challenge"}
          </button>
          {challenge ? <span className="text-xs text-zinc-500">Expires {new Date(challenge.expires_at).toLocaleTimeString()}</span> : null}
        </div>

        {challenge && parsed ? (
          <div className="space-y-2 rounded-lg border border-kas-800/50 bg-zinc-950 p-3">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-medium text-kas-300">Verify before signing: {PURPOSE_HEADLINE[purpose]}</span>
              <CopyButton value={challenge.challenge} label="Copy challenge" />
            </div>
            <pre className="overflow-x-auto whitespace-pre-wrap break-all font-mono text-xs text-zinc-300">{challenge.challenge}</pre>
            <p className="text-xs text-zinc-500">
              Domain <span className="font-mono text-zinc-300">{parsed.domain}</span> · Purpose <span className="font-mono text-zinc-300">{parsed.purpose}</span>
            </p>
          </div>
        ) : null}

        <Field htmlFor="wallet-proof-pubkey" label="Public key (hex)" hint="64 hex chars (Schnorr x only) or 66 hex chars (compressed, starting with 02 or 03).">
          <input id="wallet-proof-pubkey" type="text" value={publicKey} onChange={(e) => setPublicKey(e.target.value)} placeholder="02…" className="input font-mono text-xs" autoComplete="off" spellCheck={false} disabled={anyBusy} />
        </Field>
        <Field htmlFor="wallet-proof-sig" label="Signature" hint="Sign the exact challenge text above with the key for that address (Schnorr or ECDSA).">
          <textarea id="wallet-proof-sig" value={signature} onChange={(e) => setSignature(e.target.value)} rows={2} placeholder="Paste the signature from your wallet" className="input font-mono text-xs" spellCheck={false} disabled={anyBusy} />
        </Field>

        <ErrorBanner message={error} />

        <button type="submit" disabled={anyBusy || !challenge} className="btn-primary">
          {busy === "submit" ? <Loader2 className="h-4 w-4 animate-spin" /> : <LogIn className="h-4 w-4" />}
          {busy === "submit" ? "Verifying…" : manualSubmitLabel}
        </button>
      </form>
      )}
    </div>
  );
}
