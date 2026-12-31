import { NextResponse } from "next/server";
import { previewCurrency } from "@/lib/preview-fx";
import { getPreviewQuote } from "@/lib/server/preview-fx";

export const dynamic = "force-dynamic";

/** GET /api/pay/preview-quote?currency=EUR -> live rates only, never a session id or a payment address. */
export async function GET(request: Request): Promise<Response> {
  const currency = previewCurrency(new URL(request.url).searchParams.get("currency"));
  const headers = { "Cache-Control": "no-store" };
  if (!currency || currency === "USD") {
    return NextResponse.json({ available: false }, { status: 400, headers });
  }
  const result = await getPreviewQuote(currency);
  if (!result) return NextResponse.json({ available: false }, { headers });
  return NextResponse.json(
    {
      available: true,
      ...result.quote,
      kas_usd_rate_source: "oracle",
      valid_for_ms: result.remainingMs,
    },
    { headers },
  );
}
