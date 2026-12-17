/**
 * Multi-wallet support for paying a Kaspa address: the KasWare browser extension (window.kasware) and a universal
 * kaspa: payment URI (QR code, deep link and copyable text) that works with Kaspium, Kaspa NG, Tangem and any other
 * Kaspa wallet on mobile or desktop. The URI path needs no extension and is always available.
 */
import { getKasware, txIdFromSendResult, isWalletRejection, walletErrorText } from "./kasware";

export type WalletAdapterId = "kasware" | "kaspa-uri";

export interface WalletPaymentRequest {
  /** Recipient address with its network prefix (kaspa: or kaspatest:). */
  address: string;
  /** Exact amount in sompi (1 KAS = 100,000,000 sompi). */
  amountSompi: bigint;
  /** Optional short label / message for wallets that show it. */
  label?: string;
  message?: string;
}

export type WalletPayResult =
  | { kind: "broadcast"; txid: string }
  | { kind: "handoff"; uri: string }
  | { kind: "rejected"; message: string }
  | { kind: "error"; message: string };

export interface WalletAdapter {
  id: WalletAdapterId;
  name: string;
  /** True when the wallet can be used in this browser right now. */
  isAvailable(): boolean;
  pay(request: WalletPaymentRequest): Promise<WalletPayResult>;
}

const ADDRESS_RE = /^(kaspa|kaspatest|kaspadev|kaspasim):[a-z0-9]{61,63}$/;

export function isPayableKaspaAddress(address: string): boolean {
  return ADDRESS_RE.test(address);
}

/** Sompi as a plain KAS decimal string with no trailing zeros ("12.5", "0.00000001"). */
export function sompiToUriAmount(sompi: bigint): string {
  if (sompi <= 0n) throw new Error("amount must be positive");
  const whole = sompi / 100_000_000n;
  const frac = (sompi % 100_000_000n).toString().padStart(8, "0").replace(/0+$/, "");
  return whole.toString() + (frac ? "." + frac : "");
}

/** kaspa:<address>?amount=<KAS>[&label=..][&message=..] (the address already carries the scheme prefix). */
export function buildKaspaUri(request: WalletPaymentRequest): string {
  const address = request.address.trim().toLowerCase();
  if (!isPayableKaspaAddress(address)) throw new Error("not a Kaspa address");
  const params = ["amount=" + sompiToUriAmount(request.amountSompi)];
  if (request.label) params.push("label=" + encodeURIComponent(request.label.slice(0, 80)));
  if (request.message) params.push("message=" + encodeURIComponent(request.message.slice(0, 120)));
  return address + "?" + params.join("&");
}

/** KasWare: builds, signs and broadcasts in the extension; resolves to the broadcast txid. */
export function kaswareAdapter(): WalletAdapter {
  return {
    id: "kasware",
    name: "KasWare",
    isAvailable() {
      const wallet = getKasware();
      return Boolean(wallet && typeof wallet.sendKaspa === "function");
    },
    async pay(request) {
      const wallet = getKasware();
      if (!wallet || typeof wallet.sendKaspa !== "function") return { kind: "error", message: "KasWare is not installed in this browser." };
      if (!isPayableKaspaAddress(request.address.trim().toLowerCase())) return { kind: "error", message: "Not a Kaspa address." };
      const amount = Number(request.amountSompi);
      if (request.amountSompi <= 0n || !Number.isSafeInteger(amount)) return { kind: "error", message: "Amount is out of range for this wallet." };
      try {
        await wallet.requestAccounts();
        const txid = txIdFromSendResult(await wallet.sendKaspa(request.address.trim(), amount));
        return txid ? { kind: "broadcast", txid } : { kind: "error", message: "KasWare did not return a transaction id." };
      } catch (error) {
        return isWalletRejection(error) ? { kind: "rejected", message: "You cancelled the payment in KasWare." } : { kind: "error", message: walletErrorText(error) };
      }
    },
  };
}

/** Any Kaspa wallet: hands the kaspa: URI to the OS (deep link); the same URI drives the QR code and copy button. */
export function kaspaUriAdapter(open?: (uri: string) => void): WalletAdapter {
  return {
    id: "kaspa-uri",
    name: "Any Kaspa wallet (QR / link)",
    isAvailable() {
      return true;
    },
    async pay(request) {
      let uri: string;
      try {
        uri = buildKaspaUri(request);
      } catch (error) {
        return { kind: "error", message: error instanceof Error ? error.message : "Invalid payment request." };
      }
      const launch = open ?? (typeof window !== "undefined" ? (u: string) => window.location.assign(u) : undefined);
      if (launch) launch(uri);
      return { kind: "handoff", uri };
    },
  };
}

/** Wallets to offer, best first: KasWare when installed, then the universal URI / QR path (always present). */
export function availableWalletAdapters(open?: (uri: string) => void): WalletAdapter[] {
  return [kaswareAdapter(), kaspaUriAdapter(open)].filter((a) => a.isAvailable());
}
