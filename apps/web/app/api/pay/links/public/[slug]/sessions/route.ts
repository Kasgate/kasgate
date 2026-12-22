import { checkCreatePublicLinkSessionBody, normalizeLinkSlug } from "@/lib/pay-links";
import { opsError, PayOpsUpstreamError, proxyPayOpsJson, readCappedBytes } from "@/lib/server/pay-ops-proxy";
import { checkSameOrigin } from "@/lib/server/route";

export const dynamic = "force-dynamic";

const MAX_BODY_BYTES = 8 * 1024;

type Context = { params: Promise<{ slug: string }> };

/** POST /api/pay/links/public/{slug}/sessions -> gateway POST /v1/pay/links/public/{slug}/sessions. */
export async function POST(request: Request, context: Context): Promise<Response> {
  const blocked = checkSameOrigin(request);
  if (blocked) return blocked;
  const { slug } = await context.params;
  const normalized = normalizeLinkSlug(slug);
  if (!normalized) return opsError("Invalid payment link slug.", 400, "invalid_slug");

  // Streaming 8 KB cap: rejects on the declared Content-Length and cancels the stream as soon as it passes the cap.
  let bytes: Uint8Array;
  try {
    bytes = await readCappedBytes(request.body, MAX_BODY_BYTES, request.headers.get("content-length"));
  } catch (error) {
    if (error instanceof PayOpsUpstreamError && error.reason === "too_large") {
      return opsError("Request body must be a JSON object (max 8 KB).", 413, "payload_too_large");
    }
    return opsError("Request body could not be read.", 400, "invalid_request");
  }
  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return opsError("Request body must be valid JSON.", 400, "invalid_request");
  }
  // An empty or whitespace-only body is an empty object; anything else must parse as JSON (with or without Content-Length).
  let rawBody: unknown = {};
  if (text.trim() !== "") {
    try {
      rawBody = JSON.parse(text) as unknown;
    } catch {
      return opsError("Request body must be valid JSON.", 400, "invalid_request");
    }
  }
  const checked = checkCreatePublicLinkSessionBody(rawBody);
  if (!checked.ok) return opsError(checked.error, 422, "invalid_request");
  return proxyPayOpsJson("/v1/pay/links/public/" + encodeURIComponent(normalized) + "/sessions", {
    method: "POST",
    body: checked.value,
  });
}
