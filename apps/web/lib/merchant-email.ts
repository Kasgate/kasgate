/**
 * Pure validation and error mapping helpers for authenticated merchant email verification.
 */

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;
const OTP_RE = /^[0-9]{6}$/;

export interface MerchantEmailRequestResponse {
  sent: boolean;
  already_verified?: boolean;
  email?: string;
}

export interface MerchantEmailVerifyResponse {
  email: string;
  email_verified: boolean;
  email_verified_at: string;
}

export function validateMerchantEmailInput(
  raw: unknown,
): { ok: true; email: string } | { ok: false; error: string } {
  if (typeof raw !== "string") {
    return { ok: false, error: "Enter a valid email address." };
  }
  const email = raw.trim().toLowerCase();
  if (!email || email.length > 254 || !EMAIL_RE.test(email)) {
    return { ok: false, error: "Enter a valid email address." };
  }
  return { ok: true, email };
}

export function validateEmailOtpCode(
  raw: unknown,
): { ok: true; code: string } | { ok: false; error: string } {
  if (typeof raw !== "string") {
    return { ok: false, error: "Enter the 6 digit verification code." };
  }
  const code = raw.trim();
  if (!OTP_RE.test(code)) {
    return { ok: false, error: "Enter the 6 digit verification code." };
  }
  return { ok: true, code };
}

export function mapGatewayEmailStatus(
  status: number,
  code?: string,
  message?: string,
): { status: number; code: string; error: string } | null {
  if (status === 404 || status === 405) {
    return {
      status: 503,
      code: "email_delivery_unavailable",
      error: "Email verification delivery is temporarily unavailable. Please try again shortly.",
    };
  }
  if (status === 503 && code === "email_delivery_unavailable") {
    return {
      status: 503,
      code: "email_delivery_unavailable",
      error: message || "Email verification delivery is temporarily unavailable. Please try again shortly.",
    };
  }
  return null;
}

export function describeMerchantEmailError(
  status: number,
  code?: string,
  fallback?: string,
): string {
  if (status === 409 || code === "email_already_registered") {
    return "That email address is already registered to another KasGate account.";
  }
  if (code === "invalid_or_expired_code") {
    return "That 6 digit code is invalid or expired. Request a new code and try again.";
  }
  if (status === 429) {
    return "Too many verification attempts. Wait a minute and try again.";
  }
  if (status === 503 || code === "email_delivery_unavailable") {
    return "Email delivery is temporarily unavailable. Please try again in a few minutes.";
  }
  if (status === 422) {
    return fallback || "Check your email address and 6 digit code and try again.";
  }
  return fallback || "Could not complete email verification right now.";
}
