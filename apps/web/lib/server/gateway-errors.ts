/** Error-body helpers for gateway responses (no request context needed, so route helpers and tests can share them). */

/** FastAPI errors: {detail: string} | {detail: [{loc, msg}]} | X402ErrorBody {error, message}. */
export function extractErrorMessage(text: string, status: number): string {
  try {
    const parsed: unknown = JSON.parse(text);
    if (parsed && typeof parsed === "object") {
      const obj = parsed as Record<string, unknown>;
      const detail = obj.detail;
      if (typeof detail === "string") return detail;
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

/** Machine-readable error code from an X402ErrorBody (`error`), when present. */
export function extractErrorCode(text: string): string | undefined {
  try {
    const parsed: unknown = JSON.parse(text);
    if (parsed && typeof parsed === "object") {
      const code = (parsed as Record<string, unknown>).error;
      if (typeof code === "string") return code;
    }
  } catch {
    /* no code */
  }
  return undefined;
}
