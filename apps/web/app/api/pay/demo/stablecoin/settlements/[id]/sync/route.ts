import { demoStablecoinSyncSettlement } from "@/lib/server/pay-stablecoin-demo";

export const dynamic = "force-dynamic";

export async function POST(request: Request, context: { params: Promise<{ id: string }> }): Promise<Response> {
  const { id } = await context.params;
  return demoStablecoinSyncSettlement(id, request);
}
