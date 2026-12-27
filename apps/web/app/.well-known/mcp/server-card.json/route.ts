import { aiDiscoveryOptionsResponse, mcpServerCardResponse } from "@/lib/ai-discovery";

/** Network aware MCP server card (mainnet vs testnet 10), baked in at build time from NEXT_PUBLIC_KASPA_NETWORK. */
export const dynamic = "force-static";

/** GET /.well-known/mcp/server-card.json: MCP server card for @kasgate/mcp-server. */
export function GET(): Response {
  return mcpServerCardResponse();
}

export function OPTIONS(): Response {
  return aiDiscoveryOptionsResponse();
}
