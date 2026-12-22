import { buildFiatRedirectResponse } from "@/lib/server/fiat-redirect";

export const dynamic = "force-dynamic";

export function GET(): Response {
  return buildFiatRedirectResponse(process.env.FIAT_ONRAMP_URL);
}
