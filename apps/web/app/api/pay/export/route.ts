import type { NextRequest } from "next/server";
import { checkExportQuery, exportFileName } from "@/lib/pay-ops";
import { opsError, proxyPayOpsExport } from "@/lib/server/pay-ops-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

/**
 * GET /api/pay/export?format=csv|json&from_ts=&to_ts=&status= -> gateway /v1/pay/export.csv or /v1/pay/export.json,
 * returned as an attachment with Cache-Control: no-store.
 */
export async function GET(request: NextRequest): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const checked = checkExportQuery(request.nextUrl.searchParams);
  if (!checked.ok) return opsError(checked.error, 422, "invalid_request");
  const { format, path, query } = checked.value;
  return proxyPayOpsExport(path, format, exportFileName(format, query), { bearer: auth.token, query });
}
