"use client";

import { CheckCircle2, Mail } from "lucide-react";
import { useEffect, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import {
  describeMerchantEmailError,
  validateEmailOtpCode,
  validateMerchantEmailInput,
  type MerchantEmailRequestResponse,
  type MerchantEmailVerifyResponse,
} from "@/lib/merchant-email";
import type { MerchantRead } from "@/lib/types";
import { ErrorBanner, Field } from "./ui";

export function MerchantEmailVerifyCard({
  merchant,
  onVerified,
  onUnauthorized,
}: {
  merchant: MerchantRead;
  onVerified: (result: { email: string; email_verified_at: string }) => void;
  onUnauthorized: () => void;
}) {
  const isVerified = Boolean(merchant.email && merchant.email_verified_at);
  const [email, setEmail] = useState(merchant.email ?? "");
  const [code, setCode] = useState("");
  const [step, setStep] = useState<"request" | "verify">("request");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (merchant.email && !email) {
      setEmail(merchant.email);
    }
  }, [merchant.email, email]);

  if (isVerified) {
    return (
      <div
        className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-kas-700/40 bg-kas-950/25 px-3.5 py-2.5 text-xs"
        data-testid="payout-email-verified-badge"
      >
        <div className="flex min-w-0 items-center gap-2 text-kas-200">
          <CheckCircle2 className="h-4 w-4 shrink-0 text-kas-400" aria-hidden />
          <span className="font-medium">Email verified</span>
          <span className="truncate font-mono text-zinc-300">{merchant.email}</span>
        </div>
        <span className="text-zinc-400">Eligible for /merchants Showcase</span>
      </div>
    );
  }

  async function handleRequestCode(e?: React.FormEvent) {
    if (e) e.preventDefault();
    const check = validateMerchantEmailInput(email);
    if (!check.ok) {
      setError(check.error);
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await apiFetch<MerchantEmailRequestResponse>("/api/merchant/email/request", {
        method: "POST",
        body: { email: check.email },
      });
      if (res.already_verified) {
        const verifiedEmail = res.email || check.email;
        setNotice("Your email is already verified.");
        onVerified({ email: verifiedEmail, email_verified_at: new Date().toISOString() });
        return;
      }
      setEmail(check.email);
      setStep("verify");
      setNotice("We sent a 6 digit code to " + check.email + ". Enter it below to verify.");
    } catch (err) {
      if (err instanceof ApiError && err.status === 401 && err.code !== "invalid_or_expired_code") {
        onUnauthorized();
        return;
      }
      if (err instanceof ApiError) {
        setError(describeMerchantEmailError(err.status, err.code, err.message));
      } else {
        setError(errorMessage(err));
      }
    } finally {
      setBusy(false);
    }
  }

  async function handleVerifyCode(e: React.FormEvent) {
    e.preventDefault();
    const emailCheck = validateMerchantEmailInput(email);
    if (!emailCheck.ok) {
      setError(emailCheck.error);
      return;
    }
    const codeCheck = validateEmailOtpCode(code);
    if (!codeCheck.ok) {
      setError(codeCheck.error);
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await apiFetch<MerchantEmailVerifyResponse>("/api/merchant/email/verify", {
        method: "POST",
        body: { email: emailCheck.email, code: codeCheck.code },
      });
      setCode("");
      setStep("request");
      setNotice("Email verified.");
      onVerified({
        email: res.email || emailCheck.email,
        email_verified_at: res.email_verified_at || new Date().toISOString(),
      });
    } catch (err) {
      if (err instanceof ApiError && err.status === 401 && err.code !== "invalid_or_expired_code") {
        onUnauthorized();
        return;
      }
      if (err instanceof ApiError) {
        setError(describeMerchantEmailError(err.status, err.code, err.message));
      } else {
        setError(errorMessage(err));
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      className="space-y-3 rounded-xl border border-zinc-800 bg-zinc-950/70 p-4"
      data-testid="payout-email-verify-card"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <Mail className="h-4 w-4 text-kas-400" aria-hidden />
            <h3 className="text-sm font-semibold text-zinc-100">Verify your email address</h3>
          </div>
          <p className="mt-1 text-xs text-zinc-400">
            Add and verify an email address to unlock your /merchants Showcase listing and email security checks.
          </p>
        </div>
      </div>

      <ErrorBanner message={error} />
      {notice ? (
        <p
          className="rounded-lg border border-kas-500/35 bg-kas-500/10 px-3 py-2 text-xs text-kas-200"
          data-testid="payout-email-notice"
        >
          {notice}
        </p>
      ) : null}

      {step === "request" ? (
        <form className="flex flex-col gap-3 sm:flex-row sm:items-end" onSubmit={(e) => void handleRequestCode(e)}>
          <div className="min-w-0 flex-1">
            <Field label="Account email" htmlFor="payout-verify-email">
              <input
                id="payout-verify-email"
                type="email"
                required
                className="input"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="owner@yourstore.com"
                autoComplete="email"
                data-testid="payout-email-input"
              />
            </Field>
          </div>
          <button
            type="submit"
            className="btn-primary min-h-[42px] shrink-0 px-4 text-xs sm:text-sm"
            disabled={busy}
            data-testid="payout-email-send"
          >
            <Mail className="h-3.5 w-3.5" aria-hidden />
            {busy ? "Sending code..." : "Send 6 digit code"}
          </button>
        </form>
      ) : (
        <form className="space-y-3" onSubmit={(e) => void handleVerifyCode(e)}>
          <div className="flex flex-col gap-3 sm:flex-row sm:items-end">
            <div className="min-w-0 flex-1">
              <Field label="6 digit verification code" htmlFor="payout-verify-otp">
                <input
                  id="payout-verify-otp"
                  className="input font-mono text-base tracking-widest"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  maxLength={6}
                  value={code}
                  onChange={(e) => setCode(e.target.value.replace(/[^0-9]/g, "").slice(0, 6))}
                  placeholder="123456"
                  data-testid="payout-email-otp-input"
                />
              </Field>
            </div>
            <button
              type="submit"
              className="btn-primary min-h-[42px] shrink-0 px-4 text-xs sm:text-sm"
              disabled={busy}
              data-testid="payout-email-verify-btn"
            >
              {busy ? "Verifying..." : "Verify email"}
            </button>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
            <button
              type="button"
              className="text-zinc-400 hover:text-zinc-200"
              onClick={() => {
                setStep("request");
                setCode("");
                setError(null);
                setNotice(null);
              }}
            >
              Use a different email
            </button>
            <button
              type="button"
              className="text-kas-400 hover:underline"
              disabled={busy}
              onClick={() => void handleRequestCode()}
            >
              Resend code
            </button>
          </div>
        </form>
      )}
    </div>
  );
}
