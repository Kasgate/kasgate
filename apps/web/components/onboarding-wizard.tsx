"use client";

import { ArrowRight, CheckCircle2, Code2, Fingerprint, LogIn, Mail, Store, Wallet } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { ADDRESS_PREFIX, GATEWAY_PUBLIC_URL, NETWORK_LABEL } from "@/lib/config";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import { persistOnboardingPathChoice, type OnboardingPath } from "@/lib/onboarding-checklist";
import { privateConfigErrorMessage } from "@/lib/private-402";
import { curlCreateEndpoint, curlDiscover, curlPaid, curlRegisterMerchant, pythonSnippet } from "@/lib/snippets";
import type {
  EmailOtpRequestResponse,
  EmailOtpVerifyResponse,
  EndpointCreate,
  EndpointRead,
  MerchantCreate,
  MerchantKeyIssued,
  MerchantRead,
  PasskeyOptionsResponse,
  SessionStarted,
} from "@/lib/types";
import { checkDisplayName, checkKaspaAddress, checkOptionalContact } from "@/lib/validation";
import { formatEndpointPrice } from "@/lib/format";
import {
  classifyPayout409Error,
  formatPayoutHeaderSummary,
  stashOneTimeApiKey,
  type Payout409Info,
} from "@/lib/walletless";
import {
  describeWebAuthnError,
  isWebAuthnSupported,
  serializeAuthenticationCredential,
  toRequestOptions,
  type RequestOptionsJson,
} from "@/lib/webauthn";
import { CodeBlock } from "./code-block";
import { KasGateHexagonLogo } from "./kasgate-hexagon-logo";
import { PayoutHelpLinks } from "./payout-help-links";
import { ApiKeyReveal } from "./api-key-reveal";
import { CopyButton } from "./copy-button";
import { EndpointForm } from "./endpoint-form";
import { GuidedStoreSetupCta } from "./guided-store-setup-cta";
import { PayoutRequiredBanner } from "./payout-required-banner";
import { ErrorBanner, Field } from "./ui";
import { WalletProofPanel, type WalletProof } from "./wallet-proof";

type Step = 1 | 2 | 3;
type AccountMethod = "email" | "passkey" | "wallet";

function stepsForPath(path: OnboardingPath): readonly { n: Step; title: string }[] {
  return [
    { n: 1, title: "Create account" },
    { n: 2, title: path === "store" ? "Your store" : "List your API" },
    { n: 3, title: "Go live" },
  ];
}

export function OnboardingWizard({
  initialMerchant,
  initialPath = "store",
  guidedReturnPath = null,
}: {
  initialMerchant: MerchantRead | null;
  initialPath?: OnboardingPath;
  /** When set, account creation or sign in returns straight to Guided Store Setup. */
  guidedReturnPath?: string | null;
}) {
  const router = useRouter();
  const [path, setPath] = useState<OnboardingPath>(initialPath);
  const [step, setStep] = useState<Step>(initialMerchant ? 2 : 1);
  const [merchant, setMerchant] = useState<MerchantRead | null>(initialMerchant);
  const [endpoint, setEndpoint] = useState<EndpointRead | null>(null);
  const [revealedKey, setRevealedKey] = useState<string | null>(null);
  const [optionalStoreKey, setOptionalStoreKey] = useState<string | null>(null);
  const steps = stepsForPath(path);

  useEffect(() => {
    persistOnboardingPathChoice(window.localStorage, path, merchant?.id ?? null);
  }, [path, merchant?.id]);

  function choosePath(next: OnboardingPath) {
    setPath(next);
    persistOnboardingPathChoice(window.localStorage, next, merchant?.id ?? null);
  }

  return (
    <div className="mx-auto max-w-3xl px-4 py-10">
      <div className="mb-6 flex items-start gap-3" data-product-brand="">
        <KasGateHexagonLogo className="mt-0.5 h-9 w-auto flex-none" />
        <div className="min-w-0">
          <h1 className="text-2xl font-semibold text-zinc-100">
            {path === "store" ? "Open your store with KasGate" : "Get started with KasGate in 60 seconds"}
          </h1>
          <p className="mt-1 text-sm text-zinc-400">
            {path === "store"
              ? "Sign up with your email to create payment links, in person POS QR codes, or online store checkout. You can add how you get paid after signup."
              : `Choose your path first. Open a store with email and KAS, USDC, or USDT payouts, or list an HTTP 402 pay per call API on ${NETWORK_LABEL}. You can add how you get paid after signup.`}
          </p>
          <PayoutHelpLinks className="mt-2.5" />
        </div>
      </div>

      {/* Step 0: Choose path first (hidden when arriving directly on the store signup path) */}
      {initialPath === "store" && path === "store" ? null : (
      <div className="mb-6 grid gap-3 sm:grid-cols-2" role="radiogroup" aria-label="Choose what you are setting up" data-onboarding-path-picker="">
        <button
          type="button"
          role="radio"
          aria-checked={path === "store"}
          data-onboarding-path="store"
          onClick={() => choosePath("store")}
          className={`card flex min-h-[44px] items-start gap-3 p-4 text-left transition ${path === "store" ? "border-kas-500 bg-kas-500/10" : "hover:border-zinc-700"}`}
        >
          <Store className={`mt-0.5 h-5 w-5 shrink-0 ${path === "store" ? "text-kas-400" : "text-zinc-400"}`} aria-hidden />
          <div>
            <p className="font-medium text-zinc-100">I&apos;m a store</p>
            <p className="mt-1 text-xs text-zinc-400">
              Accept Kaspa checkout links, in person POS, WooCommerce, or Shopify with Direct KAS or auto settled USDC and USDT.
            </p>
          </div>
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={path === "api"}
          data-onboarding-path="api"
          onClick={() => choosePath("api")}
          className={`card flex min-h-[44px] items-start gap-3 p-4 text-left transition ${path === "api" ? "border-kas-500 bg-kas-500/10" : "hover:border-zinc-700"}`}
        >
          <Code2 className={`mt-0.5 h-5 w-5 shrink-0 ${path === "api" ? "text-kas-400" : "text-zinc-400"}`} aria-hidden />
          <div>
            <p className="font-medium text-zinc-100">I&apos;m selling an API</p>
            <p className="mt-1 text-xs text-zinc-400">
              Monetize any HTTP endpoint with pay per call HTTP 402 pricing and publish directly to the KasGate Directory.
            </p>
          </div>
        </button>
      </div>
      )}

      {path === "api" ? (
        <div className="mb-6 flex flex-col gap-3 rounded-xl border border-kas-500/30 bg-kas-500/5 p-4 sm:flex-row sm:items-center sm:justify-between" data-onboarding-sell-cta="">
          <div className="min-w-0">
            <p className="text-sm font-medium text-zinc-100">Ready to list your API?</p>
            <p className="mt-0.5 text-xs text-zinc-400">
              Jump straight to the guided API seller flow to configure your upstream URL, pricing, and directory listing.
            </p>
          </div>
          <Link href="/sell" className="btn-primary min-h-[44px] shrink-0 px-4 text-xs sm:text-sm">
            List your API on /sell
            <ArrowRight className="h-4 w-4" aria-hidden />
          </Link>
        </div>
      ) : (
        <GuidedStoreSetupCta className="mb-6" compact />
      )}

      <ol className="mb-8 grid grid-cols-3 gap-2" aria-label="Progress">
        {steps.map((s) => {
          const done = s.n < step;
          const active = s.n === step;
          return (
            <li
              key={s.n}
              className={`rounded-lg border px-3 py-2 text-sm ${active ? "border-kas-500/60 bg-kas-500/10 text-kas-200" : done ? "border-zinc-800 bg-zinc-900/60 text-zinc-300" : "border-zinc-800 text-zinc-600"}`}
              aria-current={active ? "step" : undefined}
            >
              <span className="mr-2 inline-flex items-center font-mono text-xs">
                {done ? <CheckCircle2 className="h-4 w-4 text-kas-400" aria-hidden /> : s.n}
              </span>
              {s.title}
            </li>
          );
        })}
      </ol>

      {step === 1 && !revealedKey ? (
        <MerchantStep
          path={path}
          guidedReturnPath={guidedReturnPath}
          onDone={(created) => {
            if (guidedReturnPath) {
              router.replace(guidedReturnPath);
              router.refresh();
              return;
            }
            setMerchant(created.merchant);
            persistOnboardingPathChoice(window.localStorage, path, created.merchant.id);
            if (path === "store") {
              setOptionalStoreKey(created.api_key);
              setStep(2);
            } else {
              setRevealedKey(created.api_key);
            }
          }}
        />
      ) : null}
      {revealedKey && path === "api" ? (
        <ApiKeyReveal
          apiKey={revealedKey}
          title="Your API key (shown once)"
          doneLabel="Continue to step 2"
          onDone={() => {
            setRevealedKey(null);
            setStep(2);
          }}
        />
      ) : null}
      {step === 2 && merchant && !revealedKey && path === "store" ? (
        <StoreSetupStep merchant={merchant} optionalApiKey={optionalStoreKey} />
      ) : null}
      {step === 2 && merchant && !revealedKey && path === "api" ? (
        <EndpointStep
          merchant={merchant}
          onDone={(e) => {
            setEndpoint(e);
            setStep(3);
          }}
        />
      ) : null}
      {step === 3 && endpoint ? (
        <LiveStep
          endpoint={endpoint}
          onAnother={() => {
            setEndpoint(null);
            setStep(2);
          }}
        />
      ) : null}

      {path === "api" ? (
        <section className="mt-12">
          <h2 className="mb-3 text-sm font-medium uppercase tracking-wide text-zinc-500">Prefer the API? Same thing in curl</h2>
          <div className="space-y-3">
            <CodeBlock title="1 · register" code={curlRegisterMerchant(GATEWAY_PUBLIC_URL)} />
            <CodeBlock title="2 · create endpoint" code={curlCreateEndpoint(GATEWAY_PUBLIC_URL)} />
          </div>
        </section>
      ) : null}
    </div>
  );
}

function StoreSetupStep({ merchant, optionalApiKey }: { merchant: MerchantRead; optionalApiKey?: string | null }) {
  const payoutSummary = formatPayoutHeaderSummary(merchant);
  return (
    <div className="card space-y-5 p-6" data-onboarding-store-step="">
      <div>
        <h2 className="text-lg font-medium text-zinc-100">Step 2 · Set up your store</h2>
        <p className="mt-1 text-sm text-zinc-400">
          Signed in as <span className="text-zinc-200">{merchant.display_name}</span> ·{" "}
          {payoutSummary ? (
            <span className="font-mono text-xs text-zinc-300">{payoutSummary}</span>
          ) : (
            <Link href="/dashboard#dash-payout" className="text-amber-300 hover:underline">
              Payout not set (configure in dashboard)
            </Link>
          )}
        </p>
      </div>
      <p className="text-sm text-zinc-400">
        Save your payout address or stablecoin rail, then create your first Pay Link, POS counter, or store embed directly in your dashboard.
      </p>
      <div className="flex flex-wrap gap-3">
        <Link href="/dashboard" className="btn-primary min-h-[44px] px-4">
          Open store dashboard
          <ArrowRight className="h-4 w-4" aria-hidden />
        </Link>
        <Link href="/docs/pay" className="btn-secondary min-h-[44px] px-4">
          Read KasGate Pay guide
        </Link>
      </div>
      {optionalApiKey ? (
        <details
          className="rounded-lg border border-zinc-800 bg-zinc-950/70 p-3 text-xs text-zinc-400"
          data-testid="store-optional-api-key"
        >
          <summary className="cursor-pointer select-none font-medium text-zinc-300">
            Optional: view developer API key for plugins and automation
          </summary>
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-md border border-zinc-800 bg-zinc-900/70 p-2.5">
            <code className="min-w-0 flex-1 break-all font-mono text-xs text-kas-200">{optionalApiKey}</code>
            <CopyButton value={optionalApiKey} label="Copy key" />
          </div>
        </details>
      ) : null}
    </div>
  );
}

function MerchantStep({ onDone, path, guidedReturnPath = null }: { onDone: (created: MerchantKeyIssued) => void; path: OnboardingPath; guidedReturnPath?: string | null }) {
  const isApiSeller = path === "api";
  const router = useRouter();
  const [accountMethod, setAccountMethod] = useState<AccountMethod>("email");

  // Email OTP state
  const [email, setEmail] = useState("");
  const [storeName, setStoreName] = useState("");
  const [otpStep, setOtpStep] = useState<"request" | "verify">("request");
  const [otpCode, setOtpCode] = useState("");
  const [emailBusy, setEmailBusy] = useState(false);
  const [emailError, setEmailError] = useState<string | null>(null);
  const [emailNotice, setEmailNotice] = useState<string | null>(null);

  // Passkey state
  const [passkeyBusy, setPasskeyBusy] = useState(false);
  const [passkeyError, setPasskeyError] = useState<string | null>(null);
  const [passkeyOfferEmail, setPasskeyOfferEmail] = useState(false);
  const passkeyAbortRef = useRef<AbortController | null>(null);
  const webAuthnReady = isWebAuthnSupported();

  useEffect(() => {
    return () => {
      passkeyAbortRef.current?.abort();
    };
  }, []);

  // Wallet registration state
  const [address, setAddress] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [contact, setContact] = useState("");
  const [touched, setTouched] = useState(false);

  const addressCheck = checkKaspaAddress(address);
  const nameCheck = checkDisplayName(displayName);
  const contactCheck = checkOptionalContact(contact);

  function precheck(options?: { skipAddress?: boolean }): string | null {
    setTouched(true);
    if (!options?.skipAddress && !addressCheck.ok) return addressCheck.error;
    if (!nameCheck.ok) return nameCheck.error;
    if (!contactCheck.ok) return contactCheck.error;
    return null;
  }

  async function requestEmailOtp(e: React.FormEvent) {
    e.preventDefault();
    if (!email.trim()) {
      setEmailError("Enter your email address.");
      return;
    }
    setEmailBusy(true);
    setEmailError(null);
    setEmailNotice(null);
    try {
      const res = await apiFetch<EmailOtpRequestResponse>("/api/auth/email/request", {
        method: "POST",
        body: {
          email: email.trim(),
          ...(storeName.trim() ? { display_name: storeName.trim() } : {}),
        },
      });
      setOtpStep("verify");
      setEmailNotice(res.message || "If that email can be used, a 6 digit code has been sent.");
    } catch (err) {
      setEmailError(errorMessage(err));
    } finally {
      setEmailBusy(false);
    }
  }

  async function verifyEmailOtp(e: React.FormEvent) {
    e.preventDefault();
    if (!/^[0-9]{6}$/.test(otpCode.trim())) {
      setEmailError("Enter the 6 digit code from your email.");
      return;
    }
    setEmailBusy(true);
    setEmailError(null);
    try {
      const res = await apiFetch<EmailOtpVerifyResponse>("/api/auth/email/verify", {
        method: "POST",
        body: {
          email: email.trim(),
          code: otpCode.trim(),
          ...(storeName.trim() ? { display_name: storeName.trim() } : {}),
        },
      });
      persistOnboardingPathChoice(window.localStorage, path, res.merchant?.id ?? null);
      if (isApiSeller && res.is_new && res.api_key) {
        stashOneTimeApiKey(res.api_key);
      }
      router.replace(guidedReturnPath ?? "/dashboard#dash-payout");
      router.refresh();
    } catch (err) {
      setEmailError(errorMessage(err));
    } finally {
      setEmailBusy(false);
    }
  }

  function cancelPasskeySignIn() {
    passkeyAbortRef.current?.abort();
    passkeyAbortRef.current = null;
    setPasskeyBusy(false);
    setPasskeyError("Passkey sign in was cancelled. You can try again or switch to Email.");
    setPasskeyOfferEmail(true);
  }

  async function signInPasskey() {
    if (!webAuthnReady) {
      setPasskeyError("Passkeys are not supported in this browser. Use Email or Kaspa Wallet instead.");
      return;
    }
    passkeyAbortRef.current?.abort();
    const controller = new AbortController();
    passkeyAbortRef.current = controller;
    let timedOut = false;
    const timeoutId = window.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, 30_000);
    setPasskeyBusy(true);
    setPasskeyError(null);
    setPasskeyOfferEmail(false);
    try {
      const opts = await apiFetch<PasskeyOptionsResponse>("/api/auth/passkey/login/options", {
        method: "POST",
        body: {},
      });
      const cred = await navigator.credentials.get({
        publicKey: toRequestOptions(opts.options as unknown as RequestOptionsJson),
        signal: controller.signal,
      });
      if (!(cred instanceof PublicKeyCredential)) throw new Error("Passkey sign in was cancelled.");
      await apiFetch<SessionStarted>("/api/auth/passkey/login/verify", {
        method: "POST",
        body: { challenge_id: opts.challenge_id, credential: serializeAuthenticationCredential(cred) },
      });
      persistOnboardingPathChoice(window.localStorage, path);
      router.replace(guidedReturnPath ?? "/dashboard");
      router.refresh();
    } catch (err) {
      if (timedOut) {
        setPasskeyError("Passkey prompt timed out. Try again on an existing device or switch to Email.");
        setPasskeyOfferEmail(true);
      } else {
        const info = describeWebAuthnError(err, "login");
        setPasskeyError(info.message);
        setPasskeyOfferEmail(info.showEmailSwitch);
      }
    } finally {
      window.clearTimeout(timeoutId);
      if (passkeyAbortRef.current === controller) {
        passkeyAbortRef.current = null;
      }
      setPasskeyBusy(false);
    }
  }

  async function register(proof: WalletProof): Promise<void> {
    if (!nameCheck.ok || !contactCheck.ok) throw new Error("Fix the highlighted fields first");
    const body: MerchantCreate = { ...proof, display_name: nameCheck.value };
    if (contactCheck.value.email) body.email = contactCheck.value.email;
    if (contactCheck.value.contact_handle) body.contact_handle = contactCheck.value.contact_handle;
    try {
      const created = await apiFetch<MerchantKeyIssued>("/api/merchants", { method: "POST", body });
      onDone(created);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        throw new Error("That address or email is already registered. Sign in instead.");
      }
      throw e;
    }
  }

  return (
    <div className="card space-y-5 p-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-lg font-medium text-zinc-100">Step 1 · Create or sign in to your account</h2>
      </div>

      <div className="grid grid-cols-3 gap-2" role="tablist" aria-label="Onboarding method">
        <button
          type="button"
          role="tab"
          aria-selected={accountMethod === "email"}
          onClick={() => setAccountMethod("email")}
          className={
            accountMethod === "email"
              ? "flex items-center justify-center gap-1.5 rounded-lg border border-[#72b9a8]/60 bg-[#72b9a8]/15 px-3 py-2 text-xs font-semibold text-kas-100"
              : "flex items-center justify-center gap-1.5 rounded-lg border border-zinc-800 bg-zinc-950 px-3 py-2 text-xs font-medium text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
          }
        >
          <Mail className="h-3.5 w-3.5 flex-none" aria-hidden />
          <span>{isApiSeller ? "Email (Account / API Seller)" : "Email (Store)"}</span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={accountMethod === "passkey"}
          onClick={() => setAccountMethod("passkey")}
          className={
            accountMethod === "passkey"
              ? "flex items-center justify-center gap-1.5 rounded-lg border border-[#72b9a8]/60 bg-[#72b9a8]/15 px-3 py-2 text-xs font-semibold text-kas-100"
              : "flex items-center justify-center gap-1.5 rounded-lg border border-zinc-800 bg-zinc-950 px-3 py-2 text-xs font-medium text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
          }
        >
          <Fingerprint className="h-3.5 w-3.5 flex-none" aria-hidden />
          <span>Passkey (existing device)</span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={accountMethod === "wallet"}
          onClick={() => setAccountMethod("wallet")}
          className={
            accountMethod === "wallet"
              ? "flex items-center justify-center gap-1.5 rounded-lg border border-[#72b9a8]/60 bg-[#72b9a8]/15 px-3 py-2 text-xs font-semibold text-kas-100"
              : "flex items-center justify-center gap-1.5 rounded-lg border border-zinc-800 bg-zinc-950 px-3 py-2 text-xs font-medium text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
          }
        >
          <Wallet className="h-3.5 w-3.5 flex-none" aria-hidden />
          <span>Kaspa Wallet</span>
        </button>
      </div>

      {accountMethod === "email" ? (
        <div className="space-y-4">
          <p className="text-sm text-zinc-400">
            {isApiSeller
              ? "Best for API sellers. Start with email, then list your HTTP 402 pay per call API and publish it to the KasGate Directory."
              : "Best for retail stores, cafes, and online shops. Start with email and configure USDC, USDT, or KAS payouts inside your dashboard."}
          </p>
          <ErrorBanner message={emailError} />
          {emailNotice ? (
            <p className="rounded-lg border border-kas-500/35 bg-kas-500/10 px-3 py-2 text-xs text-kas-200">{emailNotice}</p>
          ) : null}
          {otpStep === "request" ? (
            <form className="space-y-4" onSubmit={(e) => void requestEmailOtp(e)}>
              <div className="grid gap-4 sm:grid-cols-2">
                <Field label={isApiSeller ? "Account email" : "Store email"} htmlFor="onboard-email">
                  <input
                    id="onboard-email"
                    type="email"
                    required
                    className="input"
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    placeholder={isApiSeller ? "you@example.com" : "owner@yourstore.com"}
                    autoComplete="email"
                  />
                </Field>
                <Field label="Store name (optional)" htmlFor="onboard-store-name">
                  <input
                    id="onboard-store-name"
                    type="text"
                    className="input"
                    maxLength={120}
                    value={storeName}
                    onChange={(e) => setStoreName(e.target.value)}
                    placeholder="Sunrise Coffee Roasters"
                    autoComplete="organization"
                  />
                </Field>
              </div>
              <button type="submit" className="btn-primary" disabled={emailBusy}>
                <Mail className="h-4 w-4" aria-hidden />
                {emailBusy ? "Sending code..." : "Send 6 digit code"}
              </button>
            </form>
          ) : (
            <form className="space-y-4" onSubmit={(e) => void verifyEmailOtp(e)}>
              <Field label="6 digit verification code" htmlFor="onboard-otp-code">
                <input
                  id="onboard-otp-code"
                  className="input font-mono tracking-widest"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  maxLength={6}
                  value={otpCode}
                  onChange={(e) => setOtpCode(e.target.value.replace(/[^0-9]/g, "").slice(0, 6))}
                  placeholder="123456"
                />
              </Field>
              <div className="flex flex-wrap items-center gap-3">
                <button type="submit" className="btn-primary" disabled={emailBusy}>
                  {emailBusy ? "Creating store..." : "Verify & open dashboard"}
                </button>
                <button type="button" className="btn-ghost text-xs" onClick={() => setOtpStep("request")}>
                  Change email
                </button>
              </div>
            </form>
          )}
        </div>
      ) : null}

      {accountMethod === "passkey" ? (
        <div className="space-y-4">
          <p className="text-sm text-zinc-400">
            Already registered a Passkey on this device? Jump straight into your merchant dashboard with one tap.
          </p>
          {passkeyError && passkeyOfferEmail ? (
            <div className="space-y-2 rounded-lg border border-red-900/70 bg-red-950/40 px-3 py-2 text-sm text-red-300" role="alert">
              <p>{passkeyError}</p>
              <button
                type="button"
                className="inline-flex items-center rounded-md border border-red-800/70 bg-red-900/30 px-2.5 py-1 text-xs font-semibold text-red-100 hover:bg-red-900/50"
                onClick={() => {
                  setPasskeyError(null);
                  setPasskeyOfferEmail(false);
                  setAccountMethod("email");
                }}
              >
                Switch to Email sign up
              </button>
            </div>
          ) : (
            <ErrorBanner message={passkeyError} />
          )}
          <div className="flex flex-wrap items-center gap-3">
            <button type="button" className="btn-primary" onClick={() => void signInPasskey()} disabled={passkeyBusy || !webAuthnReady}>
              <Fingerprint className="h-4 w-4" aria-hidden />
              {passkeyBusy ? "Waiting for Passkey..." : "Sign in with Passkey (existing device)"}
            </button>
            {passkeyBusy ? (
              <button type="button" className="btn-secondary text-xs" onClick={cancelPasskeySignIn} data-testid="onboarding-passkey-cancel">
                Cancel
              </button>
            ) : null}
          </div>
        </div>
      ) : null}

      {accountMethod === "wallet" ? (
        <div className="space-y-5">
          <Field
            label="Kaspa payout address"
            htmlFor="kaspa-address"
            error={touched && address.trim() !== "" && !addressCheck.ok ? addressCheck.error : null}
            hint={`Must start with "${ADDRESS_PREFIX}" on ${NETWORK_LABEL}. Payments land here directly onchain; you will sign a message to prove you own it.`}
          >
            <input
              id="kaspa-address"
              className="input font-mono"
              value={address}
              onChange={(e) => setAddress(e.target.value)}
              placeholder={`${ADDRESS_PREFIX}q...`}
              autoComplete="off"
              spellCheck={false}
            />
          </Field>
          <div className="grid gap-5 sm:grid-cols-2">
            <Field
              label={isApiSeller ? "Display name" : "Store name"}
              htmlFor="display-name"
              error={touched && !nameCheck.ok ? nameCheck.error : null}
              hint={isApiSeller ? "Shown next to your endpoints in the directory" : "Shown to customers on your checkout page"}
            >
              <input
                id="display-name"
                className="input"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder={isApiSeller ? "Acme Data" : "Sunrise Coffee Roasters"}
                maxLength={120}
                autoComplete="organization"
              />
            </Field>
            <Field
              label={isApiSeller ? "Email or X handle (optional)" : "Contact email (optional)"}
              htmlFor="contact"
              error={touched && !contactCheck.ok ? contactCheck.error : null}
              hint={
                isApiSeller
                  ? "Leave your email or handle if you want setup help or a featured spot in /directory."
                  : "Optional email for payout updates and /merchants Showcase eligibility."
              }
            >
              <input
                id="contact"
                type="text"
                className="input"
                value={contact}
                onChange={(e) => setContact(e.target.value)}
                placeholder={isApiSeller ? "you@example.com or @builderhandle" : "owner@yourstore.com"}
                autoComplete="email"
                spellCheck={false}
              />
            </Field>
          </div>
          <p className="rounded-lg border border-zinc-800 bg-zinc-950 p-3 text-xs text-zinc-500">
            {isApiSeller
              ? "Registration signs a one time message that proves ownership of your address. You will then receive an automation API key, shown once. Your browser session stays in a secure httpOnly cookie."
              : "Registration signs a one time message that proves ownership of your address. Nothing is spent, your private key never leaves your wallet, and your browser session stays in a secure httpOnly cookie."}
          </p>
          <WalletProofPanel
            purpose="register"
            address={address}
            onAddressChange={setAddress}
            showAddressField={false}
            precheck={precheck}
            onProof={register}
            kaswareLabel="Register with KasWare"
            manualSubmitLabel="Verify & register"
            collapseManual={!isApiSeller}
          />
        </div>
      ) : null}

      <div>
        <Link href={guidedReturnPath ? "/login?next=" + encodeURIComponent(guidedReturnPath) : "/login"} className="btn-ghost">
          <LogIn className="h-4 w-4" aria-hidden />
          I already have an account
        </Link>
      </div>
    </div>
  );
}

function EndpointStep({ merchant, onDone }: { merchant: MerchantRead; onDone: (endpoint: EndpointRead) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [payout409, setPayout409] = useState<Payout409Info | null>(null);

  const payoutSummary = formatPayoutHeaderSummary(merchant);

  async function create(payload: EndpointCreate) {
    setBusy(true);
    setError(null);
    setPayout409(null);
    try {
      const endpoint = await apiFetch<EndpointRead>("/api/endpoints", { method: "POST", body: payload });
      onDone(endpoint);
    } catch (e) {
      const p409 = classifyPayout409Error(e);
      if (p409) {
        setPayout409(p409);
      } else if (e instanceof ApiError && e.status === 401) {
        setError("Your session expired. Sign in again.");
      } else {
        setError(privateConfigErrorMessage(e));
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="card space-y-4 p-6">
      <div>
        <h2 className="text-lg font-medium text-zinc-100">Step 2 · Register your API</h2>
        <p className="mt-1 text-sm text-zinc-400">
          Signed in as <span className="text-zinc-200">{merchant.display_name}</span> ·{" "}
          {payoutSummary ? (
            <span className="font-mono text-xs text-zinc-300">{payoutSummary}</span>
          ) : (
            <Link href="/dashboard#dash-payout" className="text-amber-300 hover:underline">
              Payout not set (configure in dashboard)
            </Link>
          )}
        </p>
      </div>
      <PayoutRequiredBanner info={payout409} />
      <EndpointForm mode="create" busy={busy} error={error} onSubmit={create} />
    </div>
  );
}

function LiveStep({ endpoint, onAnother }: { endpoint: EndpointRead; onAnother: () => void }) {
  const method = endpoint.allowed_methods[0] ?? "GET";
  return (
    <div className="space-y-6">
      <div className="card border-kas-500/40 p-6">
        <div className="flex items-center gap-2 text-kas-300">
          <CheckCircle2 className="h-5 w-5" aria-hidden />
          <h2 className="text-lg font-medium">Step 3 · You are live</h2>
        </div>
        <p className="mt-1 text-sm text-zinc-400">
          <span className="text-zinc-200">{endpoint.name}</span> now charges {formatEndpointPrice(endpoint)} per call. Unpaid requests receive HTTP 402.
        </p>
        <div className="mt-5">
          <span className="label">Live proxy URL</span>
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
            <code className="flex-1 overflow-x-auto rounded-lg border border-zinc-800 bg-zinc-950 px-3 py-2.5 font-mono text-sm text-kas-300">
              {endpoint.proxy_url}
            </code>
            <CopyButton value={endpoint.proxy_url} label="Copy URL" />
          </div>
        </div>
        <div className="mt-4 flex flex-wrap gap-3">
          <Link href="/dashboard" className="btn-primary">
            Open dashboard
            <ArrowRight className="h-4 w-4" aria-hidden />
          </Link>
          <button type="button" className="btn-secondary" onClick={onAnother}>
            Add another endpoint
          </button>
        </div>
      </div>

      <div className="space-y-3">
        <CodeBlock title="curl · discover the price" code={curlDiscover(endpoint.proxy_url, method)} />
        <CodeBlock title="curl · paid call" code={curlPaid(endpoint.proxy_url, method)} />
        <CodeBlock title="python · requests" code={pythonSnippet(endpoint.proxy_url, method)} />
      </div>
    </div>
  );
}
