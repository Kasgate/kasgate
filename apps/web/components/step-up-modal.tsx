"use client";

import { Fingerprint, Mail, ShieldCheck, Wallet, X } from "lucide-react";
import { useState } from "react";
import { createPortal } from "react-dom";
import { apiFetch, errorMessage } from "@/lib/api-client";
import type {
  MerchantRead,
  PasskeyOptionsResponse,
  StepUpEmailRequestResponse,
  StepUpVerifyResponse,
} from "@/lib/types";
import {
  formatWebAuthnError,
  isWebAuthnSupported,
  serializeAuthenticationCredential,
  toRequestOptions,
  type RequestOptionsJson,
} from "@/lib/webauthn";
import { ErrorBanner, Field } from "./ui";
import { WalletProofPanel, type WalletProof } from "./wallet-proof";

type StepUpMethod = "email_otp" | "passkey" | "wallet";

export function StepUpModal({
  open,
  merchant,
  summaryText,
  onClose,
  onVerified,
}: {
  open: boolean;
  merchant: MerchantRead;
  summaryText: string;
  onClose: () => void;
  onVerified: (stepUpToken: string) => Promise<void> | void;
}) {
  const hasVerifiedEmail = Boolean(merchant.email && merchant.email_verified_at);
  const hasPasskey = Boolean(merchant.has_passkey);
  const hasWallet = Boolean(merchant.kaspa_address);

  const defaultMethod: StepUpMethod = hasPasskey ? "passkey" : hasVerifiedEmail ? "email_otp" : "wallet";
  const [method, setMethod] = useState<StepUpMethod>(defaultMethod);
  const [emailSent, setEmailSent] = useState(false);
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  if (!open) return null;

  const webAuthnReady = isWebAuthnSupported();

  async function requestEmailCode() {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await apiFetch<StepUpEmailRequestResponse>("/api/auth/step-up/email/request", { method: "POST" });
      setEmailSent(true);
      setNotice(res.message || "Verification code sent to your verified email.");
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function verifyEmailCode(e: React.FormEvent) {
    e.preventDefault();
    const cleaned = code.trim();
    if (!/^[0-9]{6}$/.test(cleaned)) {
      setError("Enter the 6-digit code from your email.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await apiFetch<StepUpVerifyResponse>("/api/auth/step-up/verify", {
        method: "POST",
        body: { method: "email_otp", code: cleaned },
      });
      await onVerified(res.step_up_token);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function verifyWithPasskey() {
    if (!webAuthnReady) {
      setError("This browser does not support Passkeys. Use your email code or Kaspa wallet instead.");
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const opts = await apiFetch<PasskeyOptionsResponse>("/api/auth/step-up/passkey/options", { method: "POST" });
      const cred = await navigator.credentials.get({
        publicKey: toRequestOptions(opts.options as unknown as RequestOptionsJson),
      });
      if (!(cred instanceof PublicKeyCredential)) {
        throw new Error("Passkey confirmation was cancelled.");
      }
      const res = await apiFetch<StepUpVerifyResponse>("/api/auth/step-up/verify", {
        method: "POST",
        body: {
          method: "passkey",
          challenge_id: opts.challenge_id,
          credential: serializeAuthenticationCredential(cred),
        },
      });
      await onVerified(res.step_up_token);
    } catch (err) {
      setError(formatWebAuthnError(err, "step_up"));
    } finally {
      setBusy(false);
    }
  }

  async function verifyWithWallet(proof: WalletProof) {
    setBusy(true);
    setError(null);
    try {
      const res = await apiFetch<StepUpVerifyResponse>("/api/auth/step-up/verify", {
        method: "POST",
        body: {
          method: "wallet",
          challenge: proof.challenge,
          signature: proof.signature,
          pubkey_hex: proof.public_key,
        },
      });
      await onVerified(res.step_up_token);
    } catch (err) {
      setError(errorMessage(err));
      throw err;
    } finally {
      setBusy(false);
    }
  }

  if (typeof document === "undefined") return null;

  return createPortal(
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="step-up-modal-title"
      data-testid="step-up-modal"
      className="fixed inset-0 z-[100] flex items-center justify-center bg-zinc-950/85 p-4 backdrop-blur-sm"
    >
      <div className="card max-h-[90vh] w-full max-w-lg overflow-y-auto border-[#72b9a8]/40 bg-zinc-950 p-5 sm:p-6">
        <div className="flex items-start justify-between gap-3">
          <div className="flex min-w-0 items-start gap-2.5">
            <ShieldCheck className="mt-0.5 h-5 w-5 flex-none text-kas-400" aria-hidden />
            <div className="min-w-0">
              <h2 id="step-up-modal-title" className="text-lg font-semibold text-zinc-100">
                Confirm payout change
              </h2>
              <p className="mt-1 text-xs text-zinc-400">{summaryText}</p>
            </div>
          </div>
          <button type="button" className="btn-ghost p-1.5" onClick={onClose} aria-label="Close security verification">
            <X className="h-4 w-4" aria-hidden />
          </button>
        </div>

        <div className="mt-4 flex flex-wrap gap-2" role="tablist" aria-label="Verification method">
          {hasVerifiedEmail ? (
            <button
              type="button"
              role="tab"
              aria-selected={method === "email_otp"}
              className={method === "email_otp" ? "btn-primary px-3 py-1.5 text-xs" : "btn-secondary px-3 py-1.5 text-xs"}
              onClick={() => {
                setMethod("email_otp");
                setError(null);
              }}
            >
              <Mail className="h-3.5 w-3.5" aria-hidden />
              Email code
            </button>
          ) : null}
          {hasPasskey ? (
            <button
              type="button"
              role="tab"
              aria-selected={method === "passkey"}
              className={method === "passkey" ? "btn-primary px-3 py-1.5 text-xs" : "btn-secondary px-3 py-1.5 text-xs"}
              onClick={() => {
                setMethod("passkey");
                setError(null);
              }}
            >
              <Fingerprint className="h-3.5 w-3.5" aria-hidden />
              Passkey
            </button>
          ) : null}
          {hasWallet ? (
            <button
              type="button"
              role="tab"
              aria-selected={method === "wallet"}
              className={method === "wallet" ? "btn-primary px-3 py-1.5 text-xs" : "btn-secondary px-3 py-1.5 text-xs"}
              onClick={() => {
                setMethod("wallet");
                setError(null);
              }}
            >
              <Wallet className="h-3.5 w-3.5" aria-hidden />
              Kaspa wallet
            </button>
          ) : null}
        </div>

        <div className="mt-4 space-y-4">
          <ErrorBanner message={error} />
          {notice ? (
            <p className="rounded-lg border border-kas-500/35 bg-kas-500/10 px-3 py-2 text-xs text-kas-200">{notice}</p>
          ) : null}

          {method === "email_otp" && hasVerifiedEmail ? (
            <div className="space-y-4">
              <p className="text-xs text-zinc-400">
                We will send a 6-digit security code to <span className="font-mono text-zinc-200">{merchant.email}</span>.
              </p>
              {!emailSent ? (
                <button type="button" className="btn-primary w-full" onClick={() => void requestEmailCode()} disabled={busy}>
                  <Mail className="h-4 w-4" aria-hidden />
                  {busy ? "Sending code..." : "Send 6-digit security code"}
                </button>
              ) : (
                <form className="space-y-3" onSubmit={(e) => void verifyEmailCode(e)}>
                  <Field label="6-digit verification code" htmlFor="stepup-email-code">
                    <input
                      id="stepup-email-code"
                      className="input font-mono tracking-widest"
                      inputMode="numeric"
                      autoComplete="one-time-code"
                      maxLength={6}
                      value={code}
                      onChange={(e) => setCode(e.target.value.replace(/[^0-9]/g, "").slice(0, 6))}
                      placeholder="123456"
                    />
                  </Field>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <button type="submit" className="btn-primary" disabled={busy}>
                      {busy ? "Verifying..." : "Confirm & save payout"}
                    </button>
                    <button type="button" className="btn-ghost text-xs" onClick={() => void requestEmailCode()} disabled={busy}>
                      Resend code
                    </button>
                  </div>
                </form>
              )}
            </div>
          ) : null}

          {method === "passkey" && hasPasskey ? (
            <div className="space-y-3">
              <p className="text-xs text-zinc-400">
                Confirm this payout update using your device Passkey (Touch ID, Face ID, Windows Hello, or hardware key).
              </p>
              <button type="button" className="btn-primary w-full" onClick={() => void verifyWithPasskey()} disabled={busy}>
                <Fingerprint className="h-4 w-4" aria-hidden />
                {busy ? "Waiting for Passkey..." : "Verify with Passkey"}
              </button>
            </div>
          ) : null}

          {method === "wallet" && merchant.kaspa_address ? (
            <div className="space-y-3">
              <p className="text-xs text-zinc-400">
                Sign a one-time security message with your linked Kaspa address to authorize this payout change.
              </p>
              <WalletProofPanel
                purpose="step_up"
                address={merchant.kaspa_address}
                onAddressChange={() => {}}
                showAddressField={false}
                onProof={verifyWithWallet}
                kaswareLabel="Sign confirmation in KasWare"
                manualSubmitLabel="Verify signature & save"
              />
            </div>
          ) : null}
        </div>
      </div>
    </div>,
    document.body,
  );
}
