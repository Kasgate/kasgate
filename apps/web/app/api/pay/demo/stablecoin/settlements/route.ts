import { demoStablecoinCreateSettlement } from "@/lib/server/pay-stablecoin-demo";

export const dynamic = "force-dynamic";

export async function POST(request: Request): Promise<Response> {
  return demoStablecoinCreateSettlement(request);
}
