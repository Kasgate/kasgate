import { ApiError } from "./api-client";

/** Seller X25519 public key: 64 lowercase hex characters (32 bytes). */
export const PRIVATE_PUBKEY_RE = /^[0-9a-f]{64}$/;
/** Watch-only extended public keys start with kpub (mainnet encoding) or ktub (testnet encoding). */
const XPUB_PREFIX_RE = /^(kpub|ktub)/;
/** Extended private keys (kprv/ktrv) and raw seeds or mnemonics must never be entered. */
const SECRET_PREFIX_RE = /^(kprv|ktrv|xprv|tprv)/;

export function checkPrivatePubkey(value: string): string | null {
  const v = value.trim();
  if (v === "") return "Enter your X25519 public key (64 lowercase hex characters)";
  if (/\s/.test(v)) return "That looks like a seed phrase. Enter only the X25519 public key (64 lowercase hex characters). Never enter a private key or seed.";
  if (!PRIVATE_PUBKEY_RE.test(v)) return "The public key must be 64 lowercase hex characters";
  return null;
}

export function checkPrivateXpub(value: string): string | null {
  const v = value.trim();
  if (v === "") return "Enter your account-level watch-only extended public key (kpub… or ktub…)";
  if (/\s/.test(v)) return "That looks like a seed phrase. Enter only the watch-only kpub or ktub. Never enter a private key or seed.";
  if (SECRET_PREFIX_RE.test(v)) return "That is an extended private key. Enter the watch-only kpub or ktub instead. Never enter a private key or seed.";
  if (!XPUB_PREFIX_RE.test(v)) return "The extended public key must start with kpub or ktub";
  if (v.length > 200) return "The extended public key is too long";
  return null;
}

/** Turns the gateway's Private 402 422 codes into plain messages. Other errors keep their message. */
export function privateConfigErrorMessage(error: unknown): string {
  // Name check as well: under some Node/tsx loaders the same module can be loaded twice, so instanceof alone misses.
  const apiError =
    error instanceof ApiError
      ? error
      : error instanceof Error && error.name === "ApiError" && typeof (error as ApiError).status === "number"
        ? (error as ApiError)
        : null;
  if (apiError) {
    const error = apiError;
    switch (error.code) {
      case "private_testnet_only":
        return "Private 402 is available on Kaspa testnet-10 only, and this gateway is not running on testnet-10.";
      case "private_unsupported":
        return /prepaid_only/.test(error.message)
          ? "Private 402 can be turned on only for prepaid-only endpoints with a fixed KAS price for now. Turn on \"Prepaid only\" and use a fixed KAS price, or turn off Private 402."
          : "Private 402 works on endpoints with a fixed KAS price only. USD-priced and metered endpoints can't use it.";
      case "private_keys_required":
        return "Turning on Private 402 needs both your X25519 public key and your watch-only xpub.";
      case "private_hd_xpub_invalid":
        if (/private key/.test(error.message)) return "The xpub is an extended private key. Enter the watch-only kpub or ktub instead. Never enter a private key or seed.";
        if (/kpub or ktub/.test(error.message)) return "The xpub must start with kpub or ktub.";
        if (/account-level/.test(error.message)) return "The xpub must be your account-level key (m/44'/111111'/0'), not a key derived below it.";
        return "The xpub is not a valid watch-only extended public key. Check that you copied the whole kpub or ktub.";
      default:
        break;
    }
    if (error.status === 422 && /private_pubkey/.test(error.message)) {
      return "The X25519 public key was rejected. It must be 64 lowercase hex characters and a valid X25519 public key.";
    }
    return error.message;
  }
  return error instanceof Error ? error.message : "Something went wrong";
}
