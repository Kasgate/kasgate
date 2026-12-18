import { KASPA_NETWORK } from "./config";
import type { KaspaNetwork } from "./types";

/**
 * Demo / sandbox flows (the no-wallet home demo, the /pay sandbox store, simulated payments and simulated refund
 * payouts) exist on Kaspa testnet-10 only. Mainnet Beta is a live service: none of them may run there.
 *
 * Pure: pass the build network and, on the server, the runtime KASPA_NETWORK value.
 */
export function isTestnetNetwork(value: string | null | undefined): boolean {
  return typeof value === "string" && value.trim().toLowerCase().includes("testnet");
}

/**
 * True only when this build targets testnet-10 AND, when the server sets KASPA_NETWORK at runtime, that value is
 * testnet-10 too. Anything that is not recognisably testnet fails closed (demo flows disabled).
 */
export function demoFlowsEnabled(buildNetwork: KaspaNetwork = KASPA_NETWORK, runtimeNetwork?: string | null): boolean {
  if (buildNetwork !== "kaspa:testnet-10") return false;
  if (runtimeNetwork !== undefined && runtimeNetwork !== null && runtimeNetwork.trim() !== "") return isTestnetNetwork(runtimeNetwork);
  return true;
}

/** Server-side check: build network (NEXT_PUBLIC_KASPA_NETWORK, inlined at build) plus runtime KASPA_NETWORK. */
export function serverDemoFlowsEnabled(): boolean {
  return demoFlowsEnabled(KASPA_NETWORK, process.env.KASPA_NETWORK);
}

export const DEMO_DISABLED_CODE = "demo_disabled_on_mainnet";
export const DEMO_DISABLED_MESSAGE = "Demo and sandbox flows are not available on Kaspa mainnet.";

/** 404 JSON for demo-only routes on mainnet (they do not exist there). */
export function demoDisabledResponse(): Response {
  return new Response(JSON.stringify({ error: DEMO_DISABLED_MESSAGE, code: DEMO_DISABLED_CODE }), {
    status: 404,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });
}
