import { checkCreatePublicLinkSessionBody, isValidLinkSlug } from "@/lib/pay-links";
import { opsError, proxyPayOpsJson, readOpsBody } from "@/lib/server/pay-ops-proxy";
import { checkSameOrigin } from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ slug: string }> };

/** POST /api/pay/links/public/{slug}/sessions -> gateway POST /v1/pay/links/public/{slug}/sessions. */
export async function POST(request: Request, context: Context): Promise<Response> {
  const blocked = checkSameOrigin(request);
  if (blocked) return blocked;
  const { slug } = await context.params;
  if (!isValidLinkSlug(slug)) return opsError("Invalid payment link slug.", 400, "invalid_slug");
  const contentLength = request.headers.get("content-length");
  let rawBody: Record<string, unknown> = {};
  if (contentLength !== "0") {
    const parsed = await readOpsBody(request);
    if (parsed !== null) {
      rawBody = parsed;
    } else if (contentLength && Number(contentLength) > 0) {
      return opsError("Request body must be a JSON object (max 8 KB).", 400, "invalid_request");
    }
  }
  const checked = checkCreatePublicLinkSessionBody(rawBody);
  if (!checked.ok) return opsError(checked.error, 422, "invalid_request");
  return proxyPayOpsJson("/v1/pay/links/public/" + encodeURIComponent(slug) + "/sessions", {
    method: "POST",
    body: checked.value,
  });
}
