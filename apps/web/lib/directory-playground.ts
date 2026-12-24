/**
 * Pure helpers and response types for the /directory one click Free Trial Playground.
 */

export const DIRECTORY_SLUG_RE = /^[a-z0-9][a-z0-9-]{0,79}$/;

export function isValidDirectorySlug(raw: unknown): raw is string {
  return typeof raw === "string" && DIRECTORY_SLUG_RE.test(raw);
}

export interface PlaygroundTrialResponse {
  slug: string;
  upstream_status: number;
  latency_ms: number;
  content_type: string | null;
  body: unknown;
  truncated: boolean;
  trial_mode: string | null;
}

export interface FormattedPlaygroundBody {
  text: string;
  isJson: boolean;
}

export function formatPlaygroundBody(body: unknown, contentType?: string | null): FormattedPlaygroundBody {
  if (body === null || body === undefined) {
    return { text: "(empty response body)", isJson: false };
  }
  if (typeof body === "string") {
    const trimmed = body.trim();
    if (!trimmed) return { text: "(empty response body)", isJson: false };
    const looksJson =
      (contentType?.toLowerCase().includes("json") ?? false) ||
      trimmed.startsWith("{") ||
      trimmed.startsWith("[");
    if (looksJson) {
      try {
        return { text: JSON.stringify(JSON.parse(trimmed), null, 2), isJson: true };
      } catch {
        return { text: body, isJson: false };
      }
    }
    return { text: body, isJson: false };
  }
  try {
    return { text: JSON.stringify(body, null, 2), isJson: true };
  } catch {
    return { text: String(body), isJson: false };
  }
}

export function statusBadgeTone(status: number): "ok" | "warn" | "error" {
  if (status >= 200 && status < 300) return "ok";
  if (status >= 400 && status < 500) return "warn";
  return "error";
}
