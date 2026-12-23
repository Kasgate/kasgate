/**
 * Client-side WebAuthn / Passkey conversion helpers (zero external dependencies).
 * Converts between JSON options/responses (base64url strings) and browser ArrayBuffer APIs.
 */

export function isWebAuthnSupported(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.PublicKeyCredential !== "undefined" &&
    typeof navigator !== "undefined" &&
    typeof navigator.credentials !== "undefined" &&
    typeof navigator.credentials.get === "function" &&
    typeof navigator.credentials.create === "function"
  );
}

export function base64UrlToUint8Array(base64url: string): Uint8Array<ArrayBuffer> {
  const normalized = base64url.replace(/-/g, "+").replace(/_/g, "/");
  const pad = normalized.length % 4 === 0 ? "" : "=".repeat(4 - (normalized.length % 4));
  const binary = atob(normalized + pad);
  const buffer = new ArrayBuffer(binary.length);
  const bytes = new Uint8Array(buffer);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

export function arrayBufferToBase64Url(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i] ?? 0);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

interface DescriptorJson {
  id: string;
  type: PublicKeyCredentialType;
  transports?: AuthenticatorTransport[];
}

export interface CreationOptionsJson {
  rp: PublicKeyCredentialRpEntity;
  user: { id: string; name: string; displayName: string };
  challenge: string;
  pubKeyCredParams: PublicKeyCredentialParameters[];
  timeout?: number;
  excludeCredentials?: DescriptorJson[];
  authenticatorSelection?: AuthenticatorSelectionCriteria;
  attestation?: AttestationConveyancePreference;
}

export interface RequestOptionsJson {
  challenge: string;
  timeout?: number;
  rpId?: string;
  allowCredentials?: DescriptorJson[];
  userVerification?: UserVerificationRequirement;
}

export function toCreationOptions(json: CreationOptionsJson): PublicKeyCredentialCreationOptions {
  return {
    rp: json.rp,
    user: {
      id: base64UrlToUint8Array(json.user.id),
      name: json.user.name,
      displayName: json.user.displayName,
    },
    challenge: base64UrlToUint8Array(json.challenge),
    pubKeyCredParams: json.pubKeyCredParams,
    timeout: json.timeout,
    excludeCredentials: json.excludeCredentials?.map((item) => ({
      id: base64UrlToUint8Array(item.id),
      type: item.type,
      transports: item.transports,
    })),
    authenticatorSelection: json.authenticatorSelection,
    attestation: json.attestation,
  };
}

export function toRequestOptions(json: RequestOptionsJson): PublicKeyCredentialRequestOptions {
  return {
    challenge: base64UrlToUint8Array(json.challenge),
    timeout: json.timeout,
    rpId: json.rpId,
    allowCredentials: json.allowCredentials?.map((item) => ({
      id: base64UrlToUint8Array(item.id),
      type: item.type,
      transports: item.transports,
    })),
    userVerification: json.userVerification,
  };
}

export function serializeRegistrationCredential(cred: PublicKeyCredential): Record<string, unknown> {
  const response = cred.response as AuthenticatorAttestationResponse;
  const transports = typeof response.getTransports === "function" ? response.getTransports() : undefined;
  return {
    id: cred.id,
    rawId: arrayBufferToBase64Url(cred.rawId),
    type: cred.type,
    authenticatorAttachment: cred.authenticatorAttachment ?? undefined,
    response: {
      clientDataJSON: arrayBufferToBase64Url(response.clientDataJSON),
      attestationObject: arrayBufferToBase64Url(response.attestationObject),
      ...(transports ? { transports } : {}),
    },
    clientExtensionResults: cred.getClientExtensionResults(),
  };
}

export function serializeAuthenticationCredential(cred: PublicKeyCredential): Record<string, unknown> {
  const response = cred.response as AuthenticatorAssertionResponse;
  return {
    id: cred.id,
    rawId: arrayBufferToBase64Url(cred.rawId),
    type: cred.type,
    authenticatorAttachment: cred.authenticatorAttachment ?? undefined,
    response: {
      clientDataJSON: arrayBufferToBase64Url(response.clientDataJSON),
      authenticatorData: arrayBufferToBase64Url(response.authenticatorData),
      signature: arrayBufferToBase64Url(response.signature),
      userHandle: response.userHandle ? arrayBufferToBase64Url(response.userHandle) : null,
    },
    clientExtensionResults: cred.getClientExtensionResults(),
  };
}

export type WebAuthnErrorContext = "login" | "register" | "step_up";

export interface WebAuthnErrorInfo {
  /** Plain-English message safe to show to users (never the raw browser WebAuthn text or a W3C URL). */
  message: string;
  /** True when a Passkey sign-in failed because no Passkey was found, or the prompt was cancelled or timed out. */
  showEmailSwitch: boolean;
}

export const PASSKEY_LOGIN_NOT_FOUND_MESSAGE =
  "No Passkey found for KasGate on this device, or sign in was cancelled. New here? Sign up with the Email tab first, then add a Passkey in your dashboard.";
export const PASSKEY_PROMPT_CANCELLED_MESSAGE = "Passkey prompt was cancelled or timed out. Try again when ready.";
export const PASSKEY_ALREADY_REGISTERED_MESSAGE = "A Passkey for this device is already registered on your account.";
export const PASSKEY_INVALID_STATE_MESSAGE = "This Passkey cannot be used right now. Try again, or use the Email tab instead.";
export const PASSKEY_SECURITY_MESSAGE = "Passkeys require a secure HTTPS connection on this site.";
export const PASSKEY_NOT_SUPPORTED_MESSAGE = "This browser or device does not support Passkeys. Use the Email tab instead.";
const GENERIC_ERROR_MESSAGE = "Something went wrong. Please try again.";

function errorName(err: unknown): string {
  if (err && typeof err === "object" && "name" in err && typeof (err as { name: unknown }).name === "string") {
    return (err as { name: string }).name;
  }
  return "";
}

function errorText(err: unknown): string {
  if (typeof err === "string") return err;
  if (err instanceof Error) return err.message;
  if (err && typeof err === "object" && "message" in err && typeof (err as { message: unknown }).message === "string") {
    return (err as { message: string }).message;
  }
  return "";
}

/** True when the error looks like a browser WebAuthn cancel, timeout, or "no credential" result. */
export function isWebAuthnCancelOrTimeout(err: unknown): boolean {
  const name = errorName(err);
  if (name === "NotAllowedError" || name === "AbortError") return true;
  const text = errorText(err).toLowerCase();
  return text.includes("w3.org/tr/webauthn") || text.includes("timed out or was not allowed");
}

/** True when a /login Passkey error should offer the inline "Switch to Email sign up" action. */
export function shouldOfferEmailSignupFromPasskeyError(err: unknown): boolean {
  return isWebAuthnCancelOrTimeout(err);
}

/**
 * Maps browser WebAuthn DOMExceptions (and any message carrying the raw W3C WebAuthn URL) to plain-English copy.
 * Normal server or API errors pass through unchanged.
 */
export function describeWebAuthnError(err: unknown, context: WebAuthnErrorContext): WebAuthnErrorInfo {
  if (isWebAuthnCancelOrTimeout(err)) {
    return {
      message: context === "login" ? PASSKEY_LOGIN_NOT_FOUND_MESSAGE : PASSKEY_PROMPT_CANCELLED_MESSAGE,
      showEmailSwitch: context === "login",
    };
  }
  const name = errorName(err);
  if (name === "InvalidStateError") {
    return {
      message: context === "register" ? PASSKEY_ALREADY_REGISTERED_MESSAGE : PASSKEY_INVALID_STATE_MESSAGE,
      showEmailSwitch: false,
    };
  }
  if (name === "SecurityError") return { message: PASSKEY_SECURITY_MESSAGE, showEmailSwitch: false };
  if (name === "NotSupportedError") return { message: PASSKEY_NOT_SUPPORTED_MESSAGE, showEmailSwitch: false };

  const text = errorText(err).trim();
  if (text.toLowerCase().includes("w3.org")) {
    return {
      message: context === "login" ? PASSKEY_LOGIN_NOT_FOUND_MESSAGE : PASSKEY_PROMPT_CANCELLED_MESSAGE,
      showEmailSwitch: context === "login",
    };
  }
  return { message: text || GENERIC_ERROR_MESSAGE, showEmailSwitch: false };
}

export function formatWebAuthnError(err: unknown, context: WebAuthnErrorContext): string {
  return describeWebAuthnError(err, context).message;
}
