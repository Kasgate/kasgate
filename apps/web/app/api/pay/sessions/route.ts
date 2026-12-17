import { checkCreateSessionRequest } from "@/lib/kasgate-pay";
import { forwardPay, payError, payPreflight, readPayBody } from "@/lib/server/pay-proxy";

export const dynamic = "force-dynamic";

/** POST /api/pay/sessions -> gateway POST /v1/pay/sessions. Only the validated, whitelisted fields are forwarded. */
export async function POST(request: Request): Promise<Response> {
  const body = await readPayBody(request);
  if (body === null) return payError("Request body must be a JSON object (max 8 KB).", 400, "invalid_request");
  const checked = checkCreateSessionRequest(body);
  if (!checked.ok) return payError(checked.error, 422, checked.code ?? "invalid_request");
  return forwardPay("/v1/pay/sessions", { method: "POST", body: checked.value, notFoundMeansUnavailable: true });
}

export function OPTIONS(): Response {
  return payPreflight();
}
