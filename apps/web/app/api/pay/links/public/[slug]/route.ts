import { normalizeLinkSlug } from "@/lib/pay-links";
import { opsError, proxyPayOpsJson } from "@/lib/server/pay-ops-proxy";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ slug: string }> };

/** GET /api/pay/links/public/{slug} -> gateway GET /v1/pay/links/public/{slug}. */
export async function GET(_request: Request, context: Context): Promise<Response> {
  const { slug } = await context.params;
  const normalized = normalizeLinkSlug(slug);
  if (!normalized) return opsError("Invalid payment link slug.", 400, "invalid_slug");
  return proxyPayOpsJson("/v1/pay/links/public/" + encodeURIComponent(normalized), {});
}
