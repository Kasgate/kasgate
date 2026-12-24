import type { NextRequest } from "next/server";
import { NextResponse } from "next/server";
import { isValidDirectorySlug, type PlaygroundTrialResponse } from "@/lib/directory-playground";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, jsonError, jsonOk, requireStrictSameOrigin } from "@/lib/server/route";

export const dynamic = "force-dynamic";

const NO_STORE = { "Cache-Control": "no-store" } as const;

export async function POST(
  request: NextRequest,
  context: { params: Promise<{ slug: string }> },
): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;

  const { slug } = await context.params;
  if (!isValidDirectorySlug(slug)) {
    return jsonError("Invalid endpoint slug.", 400, "invalid_slug");
  }

  let forwardedBody: string | undefined;
  const rawText = await request.text();
  if (rawText.trim().length > 0) {
    try {
      const parsed: unknown = JSON.parse(rawText);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        return jsonError("Request body must be a JSON object.", 400, "invalid_request");
      }
      forwardedBody = JSON.stringify(parsed);
    } catch {
      return jsonError("Request body must be valid JSON.", 400, "invalid_request");
    }
  }

  const result = await gatewayRequest<PlaygroundTrialResponse>(
    `/v1/directory/${encodeURIComponent(slug)}/playground-trial`,
    {
      method: "POST",
      body: forwardedBody,
    },
  );

  if (!result.ok) {
    if (result.status === 404 || result.status === 405 || result.status === 502 || result.status === 503 || result.status === 0) {
      return NextResponse.json(
        { error: "Playground trial is temporarily unavailable.", unavailable: true },
        { status: 503, headers: NO_STORE },
      );
    }
    return fromGatewayFailure(result);
  }

  return jsonOk(result.data, 200);
}
