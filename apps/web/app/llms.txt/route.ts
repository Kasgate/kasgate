import { llmsTxt } from "@/lib/seo";

/** Network-aware /llms.txt (mainnet vs testnet-10), baked in at build time from NEXT_PUBLIC_KASPA_NETWORK. */
export const dynamic = "force-static";

export function GET(): Response {
  return new Response(llmsTxt(), {
    status: 200,
    headers: {
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "public, max-age=300, s-maxage=300",
    },
  });
}
