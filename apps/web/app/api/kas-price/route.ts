import { NextResponse } from "next/server";
import { KAS_USD_CACHE_CONTROL, getLiveKasUsd, kasUsdResponseBody } from "@/lib/server/kas-usd-price";

export const dynamic = "force-dynamic";

/**
 * GET /api/kas-price -> { available: true, kas_usd: 0.0244 } from the gateway's public pay config,
 * or { available: false, kas_usd: null }. Always 200 so an offline gateway never shows up as a browser error.
 */
export async function GET(): Promise<Response> {
  const rate = await getLiveKasUsd();
  return NextResponse.json(kasUsdResponseBody(rate), {
    status: 200,
    headers: { "Cache-Control": KAS_USD_CACHE_CONTROL },
  });
}
