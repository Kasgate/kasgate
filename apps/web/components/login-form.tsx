"use client";

import { Fingerprint, Mail, Wallet } from "lucide-react";
import { useRouter } from "next/navigation";
import { safeNextPath } from "@/lib/seller-listing";
import { resolveGuidedLoginReturn } from "@/lib/guided-onboarding";
import { useCallback, useEffect, useRef, useState } from "react";
import { apiFetch, errorMessage } from "@/lib/api-client";
import type {
  AuthVerifyRequest,
  EmailOtpRequestResponse,
  EmailOtpVerifyResponse,
  PasskeyOptionsResponse,
  SessionStarted,
} from "@/lib/types";
import { stashOneTimeApiKey } from "@/lib/walletless";
import {
  describeWebAuthnError,
  isWebAuthnSupported,
  serializeAuthenticationCredential,
  toRequestOptions,
  type RequestOptionsJson,
} from "@/lib/webauthn";
import { ErrorBanner, Field } from "./ui";
import { WalletProofPanel, type WalletProof } from "./wallet-proof";

type LoginMethod = "email" | "passkey" | "wallet";

export function LoginForm() {
  const [method, setMethod] = useState<LoginMethod>("email");

  return (
    <div className="card space-y-5 p-5 sm:p-6">
      <div className="grid grid-cols-3 gap-1.5 sm:gap-2" role="tablist" aria-label="Sign-in method">
        <button
          type="button"
          role="tab"
          aria-selected={method === "email"}
          data-testid="login-tab-email"
          onClick={() => setMethod("email")}
          className={
            method === "email"
              ? "flex items-center justify-center gap-1 whitespace-nowrap rounded-lg border border-[#72b9a8]/60 bg-[#72b9a8]/15 px-1.5 py-2 text-xs sm:gap-1.5 sm:px-3 sm:text-sm font-semibold text-kas-100"
              : "flex items-center justify-center gap-1 whitespace-nowrap rounded-lg border border-zinc-800 bg-zinc-950 px-1.5 py-2 text-xs sm:gap-1.5 sm:px-3 sm:text-sm font-medium text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
          }
        >
          <Mail className="h-3.5 w-3.5 flex-none" aria-hidden />
          <span>Email</span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={method === "passkey"}
          data-testid="login-tab-passkey"
          onClick={() => setMethod("passkey")}
          className={
            method === "passkey"
              ? "flex items-center justify-center gap-1 whitespace-nowrap rounded-lg border border-[#72b9a8]/60 bg-[#72b9a8]/15 px-1.5 py-2 text-xs sm:gap-1.5 sm:px-3 sm:text-sm font-semibold text-kas-100"
              : "flex items-center justify-center gap-1 whitespace-nowrap rounded-lg border border-zinc-800 bg-zinc-950 px-1.5 py-2 text-xs sm:gap-1.5 sm:px-3 sm:text-sm font-medium text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
          }
        >
          <Fingerprint className="h-3.5 w-3.5 flex-none" aria-hidden />
          <span>Passkey</span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={method === "wallet"}
          data-testid="login-tab-wallet"
          onClick={() => setMethod("wallet")}
          className={
            method === "wallet"
              ? "flex items-center justify-center gap-1 whitespace-nowrap rounded-lg border border-[#72b9a8]/60 bg-[#72b9a8]/15 px-1.5 py-2 text-xs sm:gap-1.5 sm:px-3 sm:text-sm font-semibold text-kas-100"
              : "flex items-center justify-center gap-1 whitespace-nowrap rounded-lg border border-zinc-800 bg-zinc-950 px-1.5 py-2 text-xs sm:gap-1.5 sm:px-3 sm:text-sm font-medium text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
          }
        >
          <Wallet className="h-3.5 w-3.5 flex-none" aria-hidden />
          <span>Kaspa Wallet</span>
        </button>
      </div>

      {method === "email" ? <EmailLogin /> : null}
      {method === "passkey" ? <PasskeyLogin onFallbackToEmail={() => setMethod("email")} /> : null}
      {method === "wallet" ? <WalletLogin /> : null}
    </div>
  );
}

function useSignedIn() {
  const router = useRouter();
  return useCallback(() => {
    // Optional same site return path, e.g. /login?next=/sell from the seller listing wizard.
    const search = new URLSearchParams(window.location.search);
    const next = resolveGuidedLoginReturn(search, safeNextPath(search.get("next")));
    router.replace(next);
    router.refresh();
  }, [router]);
}

function EmailLogin() {
  const done = useSignedIn();
  const [step, setStep] = useState<"request" | "verify">("request");
  const [email, setEmail] = useState("");
  const [storeName, setStoreName] = useState("");
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  async function requestCode(e: React.FormEvent) {
    e.preventDefault();
    const cleanedEmail = email.trim();
    if (!cleanedEmail) {
      setError("Enter your email address.");
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await apiFetch<EmailOtpRequestResponse>("/api/auth/email/request", {
        method: "POST",
        body: {
          email: cleanedEmail,
          ...(storeName.trim() ? { display_name: storeName.trim() } : {}),
        },
      });
      setStep("verify");
      setNotice(res.message || "If that email can be used, a 6-digit code has been sent.");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function verifyCode(e: React.FormEvent) {
    e.preventDefault();
    const cleanedCode = code.trim();
    if (!/^[0-9]{6}$/.test(cleanedCode)) {
      setError("Enter the 6-digit code sent to your email.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await apiFetch<EmailOtpVerifyResponse>("/api/auth/email/verify", {
        method: "POST",
        body: {
          email: email.trim(),
          code: cleanedCode,
          ...(storeName.trim() ? { display_name: storeName.trim() } : {}),
        },
      });
      if (res.is_new && res.api_key) {
        stashOneTimeApiKey(res.api_key);
      }
      done();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-4">
      <p className="text-sm text-zinc-400">
        Sign in or create a store account with a 6-digit email code. No crypto wallet needed to get started.
      </p>
      <ErrorBanner message={error} />
      {notice ? (
        <p className="rounded-lg border border-kas-500/35 bg-kas-500/10 px-3 py-2 text-xs text-kas-200">{notice}</p>
      ) : null}

      {step === "request" ? (
        <form className="space-y-4" onSubmit={(e) => void requestCode(e)}>
          <Field label="Email address" htmlFor="login-email">
            <input
              id="login-email"
              type="email"
              required
              className="input"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="owner@yourstore.com"
              autoComplete="email"
            />
          </Field>
          <Field
            label="Store name (optional, for new stores)"
            htmlFor="login-store-name"
            hint="Leave blank if you already have a KasGate account."
          >
            <input
              id="login-store-name"
              type="text"
              className="input"
              maxLength={120}
              value={storeName}
              onChange={(e) => setStoreName(e.target.value)}
              placeholder="Sunrise Coffee Roasters"
              autoComplete="organization"
            />
          </Field>
          <button type="submit" className="btn-primary w-full" disabled={busy}>
            <Mail className="h-4 w-4" aria-hidden />
            {busy ? "Sending code..." : "Send 6-digit code"}
          </button>
        </form>
      ) : (
        <form className="space-y-4" onSubmit={(e) => void verifyCode(e)}>
          <p className="text-xs text-zinc-400">
            Enter the 6-digit code sent to <span className="font-mono text-zinc-200">{email}</span>.
          </p>
          <Field label="6-digit code" htmlFor="login-otp-code">
            <input
              id="login-otp-code"
              className="input font-mono text-base tracking-widest"
              inputMode="numeric"
              autoComplete="one-time-code"
              maxLength={6}
              value={code}
              onChange={(e) => setCode(e.target.value.replace(/[^0-9]/g, "").slice(0, 6))}
              placeholder="123456"
            />
          </Field>
          <button type="submit" className="btn-primary w-full" disabled={busy}>
            {busy ? "Signing in..." : "Verify & open dashboard"}
          </button>
          <div className="flex items-center justify-between gap-2 text-xs">
            <button
              type="button"
              className="text-zinc-400 hover:text-zinc-200"
              onClick={() => {
                setStep("request");
                setCode("");
                setError(null);
              }}
            >
              Use a different email
            </button>
            <button type="button" className="text-kas-400 hover:underline" onClick={(e) => void requestCode(e)} disabled={busy}>
              Resend code
            </button>
          </div>
        </form>
      )}
    </div>
  );
}

function PasskeyLogin({ onFallbackToEmail }: { onFallbackToEmail: () => void }) {
  const done = useSignedIn();
  const [emailHint, setEmailHint] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [offerEmailSwitch, setOfferEmailSwitch] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const webAuthnReady = isWebAuthnSupported();

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  function cancelPasskey() {
    abortRef.current?.abort();
    abortRef.current = null;
    setBusy(false);
    setError("Passkey sign in was cancelled. You can try again or switch to Email.");
    setOfferEmailSwitch(true);
  }

  async function signInWithPasskey(e: React.FormEvent) {
    e.preventDefault();
    if (!webAuthnReady) {
      setError("Passkeys are not supported in this browser. Use a 6 digit Email code or Kaspa Wallet instead.");
      return;
    }
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    let timedOut = false;
    const timeoutId = window.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, 30_000);
    setBusy(true);
    setError(null);
    setOfferEmailSwitch(false);
    try {
      const opts = await apiFetch<PasskeyOptionsResponse>("/api/auth/passkey/login/options", {
        method: "POST",
        body: emailHint.trim() ? { email: emailHint.trim() } : {},
      });
      const cred = await navigator.credentials.get({
        publicKey: toRequestOptions(opts.options as unknown as RequestOptionsJson),
        signal: controller.signal,
      });
      if (!(cred instanceof PublicKeyCredential)) {
        throw new Error("Passkey sign in was cancelled.");
      }
      await apiFetch<SessionStarted>("/api/auth/passkey/login/verify", {
        method: "POST",
        body: {
          challenge_id: opts.challenge_id,
          credential: serializeAuthenticationCredential(cred),
        },
      });
      done();
    } catch (err) {
      if (timedOut) {
        setError("Passkey prompt timed out. Try again on an existing device or switch to Email.");
        setOfferEmailSwitch(true);
      } else {
        const info = describeWebAuthnError(err, "login");
        setError(info.message);
        setOfferEmailSwitch(info.showEmailSwitch);
      }
    } finally {
      window.clearTimeout(timeoutId);
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
      setBusy(false);
    }
  }

  return (
    <form className="space-y-4" onSubmit={(e) => void signInWithPasskey(e)}>
      <div className="space-y-1.5">
        <p className="text-sm text-zinc-400">
          Sign in with one tap using Face ID, Touch ID, Windows Hello, or a hardware security key.
        </p>
        <p className="text-xs text-zinc-500" data-testid="passkey-first-time-note">
          First time here? Create your account with Email first, then add a Passkey in one tap inside Security &amp; Passkeys.
        </p>
      </div>
      {error && offerEmailSwitch ? (
        <div
          className="space-y-2 rounded-lg border border-red-900/70 bg-red-950/40 px-3 py-2 text-sm text-red-300"
          role="alert"
          data-testid="passkey-login-error"
        >
          <p>{error}</p>
          <button
            type="button"
            data-testid="passkey-switch-to-email"
            className="inline-flex items-center rounded-md border border-red-800/70 bg-red-900/30 px-2.5 py-1 text-xs font-semibold text-red-100 hover:bg-red-900/50"
            onClick={() => {
              setError(null);
              setOfferEmailSwitch(false);
              onFallbackToEmail();
            }}
          >
            Switch to Email sign up
          </button>
        </div>
      ) : (
        <ErrorBanner message={error} />
      )}
      {!webAuthnReady ? (
        <div className="rounded-lg border border-amber-500/35 bg-amber-500/10 p-3 text-xs text-amber-200">
          This browser does not support WebAuthn Passkeys.{" "}
          <button type="button" className="underline" onClick={onFallbackToEmail}>
            Sign in with a 6-digit Email code
          </button>{" "}
          instead.
        </div>
      ) : null}
      <div className="space-y-2">
        <button type="submit" className="btn-primary w-full" disabled={busy || !webAuthnReady} data-testid="passkey-login-submit">
          <Fingerprint className="h-4 w-4" aria-hidden />
          {busy ? "Waiting for Passkey..." : "Sign in with Passkey (existing device)"}
        </button>
        {busy ? (
          <button type="button" className="btn-secondary w-full text-xs" onClick={cancelPasskey} data-testid="passkey-login-cancel">
            Cancel Passkey prompt
          </button>
        ) : null}
      </div>
      <details className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-3 text-xs text-zinc-400">
        <summary className="cursor-pointer select-none font-medium text-zinc-300">
          Optional: narrow by email address
        </summary>
        <div className="mt-3">
          <Field label="Email (optional)" htmlFor="passkey-email-hint" hint="Only needed if your browser does not show discoverable passkeys.">
            <input
              id="passkey-email-hint"
              type="email"
              className="input"
              value={emailHint}
              onChange={(e) => setEmailHint(e.target.value)}
              placeholder="owner@yourstore.com"
              autoComplete="username webauthn"
            />
          </Field>
        </div>
      </details>
    </form>
  );
}

function WalletLogin() {
  const done = useSignedIn();
  const [address, setAddress] = useState("");

  async function login(proof: WalletProof): Promise<void> {
    const body: AuthVerifyRequest = { ...proof };
    await apiFetch<SessionStarted>("/api/auth/verify", { method: "POST", body });
    done();
  }

  return (
    <div className="space-y-4">
      <p className="text-sm text-zinc-400">
        Prove you own your Kaspa payout address by signing a one-time message. Nothing is spent, your private key never leaves the wallet, and your API key is not changed.
      </p>
      <WalletProofPanel
        purpose="login"
        address={address}
        onAddressChange={setAddress}
        onProof={login}
        kaswareLabel="Sign in with KasWare"
        manualSubmitLabel="Verify & sign in"
      />
    </div>
  );
}
