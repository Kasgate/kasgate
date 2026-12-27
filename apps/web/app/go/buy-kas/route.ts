import { buildFiatRedirectResponse } from "@/lib/server/fiat-redirect";

export const dynamic = "force-dynamic";

export function GET(request: Request): Response {
  let rawAmount: string | null = null;
  if (request?.url) {
    try {
      rawAmount = new URL(request.url).searchParams.get("amount");
    } catch {
      rawAmount = null;
    }
  }
  return buildFiatRedirectResponse(process.env.FIAT_ONRAMP_URL, {
    allowAmountParam: true,
    rawAmount,
  });
}
