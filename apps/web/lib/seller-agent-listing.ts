/**
 * Pure helpers for the "Agent" listing type in the /sell wizard: field limits, client and proxy validation,
 * the proposed POST body, and plain English mapping of a failed submit.
 * No React and no server only imports, so the wizard, the /api/endpoints proxy and the unit tests share it.
 */
import { safeHttpsUrl } from "./merchants-showcase";
import { SELLER_CATEGORIES } from "./seller-listing";

export const AGENT_CONNECTION_TYPES = ["rest", "webhook", "mcp", "a2a"] as const;
export type AgentConnectionType = (typeof AGENT_CONNECTION_TYPES)[number];

export const AGENT_CONNECTION_LABELS: Record<AgentConnectionType, string> = {
  rest: "REST",
  webhook: "Webhook",
  mcp: "MCP",
  a2a: "A2A",
};

export const AGENT_VISIBILITIES = ["public", "private"] as const;
export type AgentVisibility = (typeof AGENT_VISIBILITIES)[number];

export const AGENT_NAME_MAX = 120;
export const AGENT_FRAMEWORK_MAX = 60;
export const AGENT_CATEGORY_MAX = 60;
export const AGENT_LOGO_URL_MAX = 500;
export const AGENT_DESCRIPTION_MAX = 500;

/** Free text framework field with suggestions only (any text up to the limit is accepted). */
export const AGENT_FRAMEWORK_SUGGESTIONS = ["Custom framework", "Python", "TypeScript", "No framework"] as const;

export const AGENT_CATEGORIES = SELLER_CATEGORIES;

export type ListingTypeChoice = "api" | "agent";

export interface AgentListingDraft {
  name: string;
  framework: string;
  category: string;
  connectionType: string;
  logoUrl: string;
  description: string;
  visibility: string;
}

export interface AgentListingPayload {
  listing_type: "agent";
  agent: {
    name: string;
    framework: string | null;
    category: string | null;
    connection_type: AgentConnectionType;
    logo_url: string | null;
    description: string | null;
  };
  visibility: AgentVisibility;
}

export function isAgentConnectionType(value: unknown): value is AgentConnectionType {
  return typeof value === "string" && (AGENT_CONNECTION_TYPES as readonly string[]).includes(value);
}

export function isAgentVisibility(value: unknown): value is AgentVisibility {
  return typeof value === "string" && (AGENT_VISIBILITIES as readonly string[]).includes(value);
}

/** Control characters other than ordinary whitespace are never allowed in agent text fields. */
const CONTROL_RE = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]/;

function textError(value: string, label: string, max: number): string | null {
  const v = value.trim();
  if (CONTROL_RE.test(v)) return `${label} contains characters that are not allowed`;
  if (v.length > max) return `${label} must be at most ${max} characters`;
  return null;
}

/** Field errors for the agent form (keyed by draft field). */
export function validateAgentListing(draft: AgentListingDraft): Record<string, string> {
  const errors: Record<string, string> = {};
  const name = draft.name.trim();
  if (name === "") errors.name = "Enter a name for your agent";
  else {
    const e = textError(name, "Name", AGENT_NAME_MAX);
    if (e) errors.name = e;
  }
  const framework = textError(draft.framework, "Framework", AGENT_FRAMEWORK_MAX);
  if (framework) errors.framework = framework;
  const category = textError(draft.category, "Category", AGENT_CATEGORY_MAX);
  if (category) errors.category = category;
  if (!isAgentConnectionType(draft.connectionType)) errors.connectionType = "Choose one connection type: REST, Webhook, MCP or A2A";
  const logo = draft.logoUrl.trim();
  if (logo !== "" && safeHttpsUrl(logo) === null) errors.logoUrl = "Logo URL must be a full https:// image address, for example https://example.com/logo.png";
  const description = textError(draft.description, "Description", AGENT_DESCRIPTION_MAX);
  if (description) errors.description = description;
  if (!isAgentVisibility(draft.visibility)) errors.visibility = "Choose public or private visibility";
  return errors;
}

/** Proposed JSON body for an agent listing. Optional empty fields are sent as null. */
export function buildAgentListingPayload(draft: AgentListingDraft): AgentListingPayload {
  if (!isAgentConnectionType(draft.connectionType)) throw new Error("connection type is not valid");
  if (!isAgentVisibility(draft.visibility)) throw new Error("visibility is not valid");
  const opt = (v: string) => (v.trim() === "" ? null : v.trim());
  return {
    listing_type: "agent",
    agent: {
      name: draft.name.trim(),
      framework: opt(draft.framework),
      category: opt(draft.category),
      connection_type: draft.connectionType,
      logo_url: opt(draft.logoUrl),
      description: opt(draft.description),
    },
    visibility: draft.visibility,
  };
}

const AGENT_TOP_KEYS = new Set(["listing_type", "agent", "visibility"]);
const AGENT_KEYS = new Set(["name", "framework", "category", "connection_type", "logo_url", "description"]);

export type AgentBodyResult = { ok: true; payload: AgentListingPayload } | { ok: false; error: string };

/**
 * Proxy side check of an agent listing body from the browser. Rejects unknown keys and invalid values instead of
 * dropping them, and returns the normalized proposed body.
 */
export function parseAgentListingBody(body: Record<string, unknown>): AgentBodyResult {
  const unknownTop = Object.keys(body).filter((k) => !AGENT_TOP_KEYS.has(k));
  if (unknownTop.length > 0) return { ok: false, error: "Unknown field(s): " + unknownTop.join(", ") };
  if (body.listing_type !== "agent") return { ok: false, error: "listing_type must be agent" };
  const agent = body.agent;
  if (!agent || typeof agent !== "object" || Array.isArray(agent)) return { ok: false, error: "agent must be an object" };
  const a = agent as Record<string, unknown>;
  const unknownAgent = Object.keys(a).filter((k) => !AGENT_KEYS.has(k));
  if (unknownAgent.length > 0) return { ok: false, error: "Unknown agent field(s): " + unknownAgent.join(", ") };

  const errors: string[] = [];
  const str = (key: string, value: unknown): string => {
    if (value === undefined || value === null) return "";
    if (typeof value !== "string") {
      errors.push(`agent.${key} must be a string`);
      return "";
    }
    return value;
  };
  const draft: AgentListingDraft = {
    name: str("name", a.name),
    framework: str("framework", a.framework),
    category: str("category", a.category),
    connectionType: typeof a.connection_type === "string" ? a.connection_type : "",
    logoUrl: str("logo_url", a.logo_url),
    description: str("description", a.description),
    visibility: typeof body.visibility === "string" ? body.visibility : "",
  };
  if (errors.length > 0) return { ok: false, error: errors.join("; ") };
  const fieldErrors = Object.values(validateAgentListing(draft));
  if (fieldErrors.length > 0) return { ok: false, error: fieldErrors.join("; ") };
  return { ok: true, payload: buildAgentListingPayload(draft) };
}

/**
 * True when a successful create response confirms the gateway stored an agent listing. A gateway that ignores
 * listing_type would answer with a plain endpoint, so the wizard treats that as "not saved as an agent".
 */
export function confirmsAgentListing(response: unknown): boolean {
  return !!response && typeof response === "object" && (response as Record<string, unknown>).listing_type === "agent";
}

export interface AgentListingFailure {
  kind: "unsupported" | "signed_out" | "other";
  title: string;
  message: string;
}

const UNSUPPORTED_RE = /extra inputs are not permitted|extra_forbidden|unknown field|listing_type|upstream_url.*(required|missing)|field required/i;

/** Maps a failed agent listing submit to a plain English explanation. Nothing is ever saved as a plain API instead. */
export function mapAgentListingFailure(status: number, code: string | undefined, message: string): AgentListingFailure {
  const text = message ?? "";
  if (status === 401) {
    return { kind: "signed_out", title: "Please sign in again", message: "Sign in to publish your agent listing and return here automatically." };
  }
  if (status === 404 || status === 405 || status === 422 || status === 400 || code === "agent_listing_unsupported" || UNSUPPORTED_RE.test(text)) {
    if (status !== 401 && status < 500) {
      return {
        kind: "unsupported",
        title: "Agent listings are not available yet",
        message:
          "This network does not accept agent listings yet, so nothing was saved. Your details are still in the form. You can list an API instead, or try again later." +
          (text.trim() ? ` (Server said: ${text.trim()})` : ""),
      };
    }
  }
  return {
    kind: "other",
    title: "We could not save this agent listing",
    message: (text.trim() || "Something went wrong. Please try again in a moment.") + " Nothing was saved.",
  };
}
