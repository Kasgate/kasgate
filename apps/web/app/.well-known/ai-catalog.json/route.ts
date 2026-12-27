import { aiCatalogResponse, aiDiscoveryOptionsResponse } from "@/lib/ai-discovery";

/** Network aware AI Catalog (mainnet vs testnet 10), baked in at build time from NEXT_PUBLIC_KASPA_NETWORK. */
export const dynamic = "force-static";

/** GET /.well-known/ai-catalog.json: AI Catalog listing the KasGate MCP server card. */
export function GET(): Response {
  return aiCatalogResponse();
}

export function OPTIONS(): Response {
  return aiDiscoveryOptionsResponse();
}
