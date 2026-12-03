import { formatDateTime } from "./format";
import { formatKas } from "./sompi";

export type ChannelStatusName = "open" | "closed" | "refunded";

const CHANNEL_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;

/** Chip text and tone for a channel status. */
export function channelStatusChip(status: ChannelStatusName): { label: string; tone: string } {
  switch (status) {
    case "open":
      return { label: "open", tone: "border-emerald-800 bg-emerald-950/50 text-emerald-300" };
    case "closed":
      return { label: "closed", tone: "border-zinc-700 bg-zinc-900 text-zinc-300" };
    case "refunded":
      return { label: "refunded", tone: "border-amber-800 bg-amber-950/50 text-amber-300" };
  }
}

/** Closable state in words. Only an open channel can be closed; the gateway sets `closable` once settled minus fee is at least 0.2 KAS. */
export function closableLabel(status: ChannelStatusName, closable: boolean): string {
  if (status !== "open") return "Not applicable";
  return closable ? "Closable now" : "Not yet closable";
}

/** Threshold shown next to closable, e.g. "closable from 0.4 KAS". */
export function closableFromLabel(minClosableSettledSompi: string | bigint): string {
  return `closable from ${formatKas(minClosableSettledSompi, 1)} KAS`;
}

/** "DAA 12,345 · ≈ 2026-12-03 10:00:00 UTC" for an open channel, "DAA 12,345 · unknown" when the node could not estimate, "—" when not open. */
export function closeByLabel(status: ChannelStatusName, daa: number, approxAt: string | null): string {
  if (status !== "open") return "—";
  const daaText = `DAA ${Math.trunc(daa).toLocaleString("en-US")}`;
  if (approxAt === null || Number.isNaN(new Date(approxAt).getTime())) return `${daaText} · unknown`;
  return `${daaText} · ≈ ${formatDateTime(approxAt)}`;
}

/**
 * The provisional merchant close command (05's CLI). It is the only place the command is built, so a CLI change is a one-line edit here.
 * Returns null when the channel id is not shell-safe. The key file path is a placeholder: the key never reaches this app.
 */
export function buildCloseCommand(channelId: string, gatewayUrl: string): string | null {
  if (!CHANNEL_ID_PATTERN.test(channelId)) return null;
  if (!/^https?:\/\/[A-Za-z0-9.:\-_[\]]+$/.test(gatewayUrl)) return null;
  return `KASGATE_MERCHANT_KEY_FILE=/path/to/merchant.key KASGATE_API_KEY=kg_... kasgate-channel close --channel-id ${channelId} --network testnet-10 --gateway ${gatewayUrl}`;
}
