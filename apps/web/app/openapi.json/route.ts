import { proxyOpenApi } from "@/lib/server/openapi-proxy";

export const dynamic = "force-dynamic";

/** GET /openapi.json -> gateway GET /v1/openapi.json (OpenAPI 3.1, cached 5 minutes). */
export async function GET(): Promise<Response> {
  return proxyOpenApi("json");
}
