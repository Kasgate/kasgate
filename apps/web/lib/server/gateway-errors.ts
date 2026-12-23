/** Error-body helpers for gateway responses (no request context needed, so route helpers and tests can share them). */

/** FastAPI errors: {detail: string} | {detail: {error, message}} | {detail: [{loc, msg}]} | X402ErrorBody {error, message}. */
export function extractErrorMessage(text: string, status: number): string {
  try {
    const parsed: unknown = JSON.parse(text);
    if (parsed && typeof parsed === "object") {
      const obj = parsed as Record<string, unknown>;
      const detail = obj.detail;
      if (typeof detail === "string") return detail;
      if (detail && typeof detail === "object" && !Array.isArray(detail)) {
        const detailObj = detail as Record<string, unknown>;
        if (typeof detailObj.message === "string" && detailObj.message.trim()) return detailObj.message;
        if (typeof detailObj.detail === "string" && detailObj.detail.trim()) return detailObj.detail;
      }
      if (Array.isArray(detail)) {
        const parts = detail.map((item) => {
          if (item && typeof item === "object") {
            const rec = item as { loc?: unknown; msg?: unknown };
            const loc = Array.isArray(rec.loc) ? rec.loc.filter((p) => p !== "body").join(".") : "";
            const msg = typeof rec.msg === "string" ? rec.msg.replace(/^Value error, /, "") : "invalid value";
            return loc ? `${loc}: ${msg}` : msg;
          }
          return String(item);
        });
        if (parts.length > 0) return parts.join("; ");
      }
      if (typeof obj.message === "string") return obj.message;
    }
  } catch {
    /* fall through to the generic message */
  }
  return `Gateway responded with HTTP ${status}`;
}

/** Machine-readable error code from an X402ErrorBody ({error}), {code}, or FastAPI HTTPException ({detail: {error}} or {detail: {code}}), when present. */
export function extractErrorCode(text: string): string | undefined {
  try {
    const parsed: unknown = JSON.parse(text);
    if (parsed && typeof parsed === "object") {
      const obj = parsed as Record<string, unknown>;
      if (typeof obj.error === "string") return obj.error;
      if (typeof obj.code === "string") return obj.code;
      if (typeof obj.error_code === "string") return obj.error_code;
      if (obj.detail && typeof obj.detail === "object" && !Array.isArray(obj.detail)) {
        const detailObj = obj.detail as Record<string, unknown>;
        if (typeof detailObj.error === "string") return detailObj.error;
        if (typeof detailObj.code === "string") return detailObj.code;
        if (typeof detailObj.error_code === "string") return detailObj.error_code;
      }
    }
  } catch {
    /* no code */
  }
  return undefined;
}
