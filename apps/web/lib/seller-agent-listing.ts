/**
 * Pure helpers for the "Agent" listing type in the /sell wizard: field limits, client and proxy validation,
 * the proposed POST body, and plain English mapping of a failed submit.
 * No React and no server only imports, so the wizard, the /api/endpoints proxy and the unit tests share it.
 */
import { safeHttpsUrl } from "./merchants-showcase";
import { SELLER_CATEGORIES, checkListingUpstreamUrl } from "./seller-listing";
import { DIRECTORY_CATEGORIES } from "./directory-categories";
import { parseUsdToMicros } from "./format";
import { formatKas, meetsOutputFloor, parseKasToSompi } from "./sompi";
import { checkPriceUsdMicros } from "./validation";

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

export const AGENT_CATEGORIES: string[] = [...SELLER_CATEGORIES, ...DIRECTORY_CATEGORIES.map((c) => c.slug)];

export function agentCategoryLabel(c: string): string {
  return DIRECTORY_CATEGORIES.find((d) => d.slug === c)?.label ?? c;
}

export type ListingTypeChoice = "api" | "agent";

export interface AgentListingDraft {
  name: string;
  framework: string;
  category: string;
  connectionType: string;
  logoUrl: string;
  description: string;
  visibility: string;
  upstreamUrl?: string;
  priceCurrency?: "KAS" | "USD";
  price?: string;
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
  upstream_url?: string;
  allowed_methods?: string[];
  price_currency?: "KAS" | "USD";
  price_sompi?: string;
  price_usd_micros?: string;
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
  else if (draft.category.trim() !== "" && !AGENT_CATEGORIES.includes(draft.category.trim())) errors.category = "Choose a category from the list";
  if (!isAgentConnectionType(draft.connectionType)) errors.connectionType = "Choose one connection type: REST, Webhook, MCP or A2A";
  const logo = draft.logoUrl.trim();
  if (logo !== "" && !isAgentLogo(logo)) errors.logoUrl = "Logo URL must be a full https:// image address, for example https://example.com/logo.png";
  const description = textError(draft.description, "Description", AGENT_DESCRIPTION_MAX);
  if (description) errors.description = description;
  if (!isAgentVisibility(draft.visibility)) errors.visibility = "Choose public or private visibility";
  const upstream = (draft.upstreamUrl ?? "").trim();
  if (upstream !== "") {
    const check = checkListingUpstreamUrl(upstream, draft.visibility === "public");
    if (!check.ok) errors.upstreamUrl = (check.error ?? "Enter a valid upstream URL").replace(" Use the secret header below instead.", "").replace("turn off public listing", "choose private visibility");
    const price = (draft.price ?? "").trim();
    if (price !== "") {
      const currency = draft.priceCurrency ?? "KAS";
      if (currency === "USD") {
        const micros = parseUsdToMicros(price);
        if (micros === null || !checkPriceUsdMicros(micros.toString()).ok) errors.price = "Enter a price in USD, for example 0.10";
      } else {
        const sompi = parseKasToSompi(price);
        if (sompi === null || sompi.toString().length > 18) errors.price = "Enter a price in KAS, for example 0.6";
      }
    }
  }
  return errors;
}

/** The gateway also rejects logo URLs with fragments or non ASCII characters. */
export function isAgentLogo(value: string): boolean {
  const safe = safeHttpsUrl(value);
  return safe !== null && !safe.includes("#") && /^[\x21-\x7e]+$/.test(safe);
}

export function agentPriceFloorError(draft: AgentListingDraft, minOutput: bigint, minPrice: bigint): string | null {
  if (!(draft.upstreamUrl ?? "").trim() || (draft.priceCurrency ?? "KAS") !== "KAS") return null;
  const price = (draft.price ?? "").trim();
  // An empty price means the gateway default of 0.6 KAS, which the gateway itself checks.
  if (price === "") return null;
  const sompi = parseKasToSompi(price);
  if (sompi !== null && !meetsOutputFloor(sompi, minOutput)) return "Minimum price is " + formatKas(minPrice) + " KAS per call";
  return null;
}

/** Proposed JSON body for an agent listing. Optional empty fields are sent as null. */
export function buildAgentListingPayload(draft: AgentListingDraft): AgentListingPayload {
  if (!isAgentConnectionType(draft.connectionType)) throw new Error("connection type is not valid");
  if (!isAgentVisibility(draft.visibility)) throw new Error("visibility is not valid");
  const opt = (v: string) => (v.trim() === "" ? null : v.trim());
  const payload: AgentListingPayload = {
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
  const upstream = (draft.upstreamUrl ?? "").trim();
  // Without an upstream URL the listing is a profile only, so no price or methods are sent.
  if (upstream !== "") {
    payload.upstream_url = upstream;
    payload.allowed_methods = agentMethods(draft.connectionType);
    const price = (draft.price ?? "").trim();
    if (price !== "") {
      if (draft.priceCurrency === "USD") {
        const micros = parseUsdToMicros(price);
        if (micros === null) throw new Error("price is not valid");
        payload.price_currency = "USD";
        payload.price_usd_micros = micros.toString();
      } else {
        const sompi = parseKasToSompi(price);
        if (sompi === null) throw new Error("price is not valid");
        payload.price_currency = "KAS";
        payload.price_sompi = sompi.toString();
      }
    }
  }
  return payload;
}

/** Webhook, MCP and A2A agents receive POST requests; REST agents default to GET like API listings. */
export function agentMethods(type: AgentConnectionType): string[] {
  if (type === "rest") return ["GET"];
  if (type === "mcp") return ["GET", "POST"];
  return ["POST"];
}

const AGENT_TOP_KEYS = new Set(["listing_type", "agent", "visibility", "upstream_url", "allowed_methods", "price_currency", "price_sompi", "price_usd_micros"]);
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
  const payload = buildAgentListingPayload(draft);

  if (body.upstream_url !== undefined && body.upstream_url !== null && body.upstream_url !== "") {
    if (typeof body.upstream_url !== "string") return { ok: false, error: "Agent URL must be a string" };
    const upstream = body.upstream_url.trim();
    if (upstream === "") return { ok: false, error: "Agent URL must be a full URL" };
    const check = checkListingUpstreamUrl(upstream, draft.visibility === "public");
    if (!check.ok) return { ok: false, error: (check.error ?? "Enter a valid agent URL").replace(" Use the secret header below instead.", "").replace("turn off public listing", "choose private visibility") };
    payload.upstream_url = upstream;
    payload.allowed_methods = agentMethods(payload.agent.connection_type);
  }
  if (body.allowed_methods !== undefined) {
    if (!payload.upstream_url) return { ok: false, error: "Remove the request methods, or add an agent URL" };
    const m = body.allowed_methods;
    if (!Array.isArray(m) || m.length === 0 || !m.every((x) => typeof x === "string" && ["GET", "POST", "PUT", "PATCH", "DELETE"].includes(x))) {
      return { ok: false, error: "Choose valid request methods" };
    }
    payload.allowed_methods = Array.from(new Set(m as string[])).sort();
  }
  const hasPrice = body.price_currency !== undefined || body.price_sompi !== undefined || body.price_usd_micros !== undefined;
  if (hasPrice) {
    if (!payload.upstream_url) return { ok: false, error: "Add an agent URL before setting a price" };
    const currency = body.price_currency ?? "KAS";
    if (currency === "KAS") {
      if (body.price_usd_micros !== undefined) return { ok: false, error: "Send a price in only one currency" };
      if (typeof body.price_sompi !== "string" || !/^[1-9][0-9]{0,17}$/.test(body.price_sompi)) return { ok: false, error: "Enter a price in KAS, for example 0.6" };
      payload.price_currency = "KAS";
      payload.price_sompi = body.price_sompi;
    } else if (currency === "USD") {
      if (body.price_sompi !== undefined) return { ok: false, error: "Send a price in only one currency" };
      const usd = checkPriceUsdMicros(body.price_usd_micros);
      if (!usd.ok) return { ok: false, error: "Enter a price in USD, for example 0.10" };
      payload.price_currency = "USD";
      payload.price_usd_micros = usd.value;
    } else {
      return { ok: false, error: "Price currency must be KAS or USD" };
    }
  }
  return { ok: true, payload };
}

export function hasAgentUpdate(body: Record<string, unknown>): boolean {
  return body.agent !== undefined || body.visibility !== undefined || body.listing_type !== undefined;
}

export type AgentUpdateSplit =
  | { ok: true; agent: Record<string, unknown>; rest: Record<string, unknown> }
  | { ok: false; error: string };

/** Splits a PATCH body into validated agent fields and the remaining endpoint fields. */
export function splitAgentUpdate(body: Record<string, unknown>): AgentUpdateSplit {
  const rest = { ...body };
  const out: Record<string, unknown> = {};
  if (body.listing_type !== undefined) {
    if (body.listing_type !== "api" && body.listing_type !== "agent") return { ok: false, error: "Listing type must be API or agent" };
    // The gateway refuses a change of type and accepts the unchanged type.
    out.listing_type = body.listing_type;
    delete rest.listing_type;
  }
  if (body.visibility !== undefined) {
    if (!isAgentVisibility(body.visibility)) return { ok: false, error: "Choose public or private visibility" };
    if (body.is_public_listed !== undefined && body.is_public_listed !== (body.visibility === "public")) {
      return { ok: false, error: "Visibility conflicts with the public directory setting" };
    }
    out.visibility = body.visibility;
    delete rest.visibility;
  }
  if (body.agent !== undefined) {
    const a = body.agent;
    if (!a || typeof a !== "object" || Array.isArray(a)) return { ok: false, error: "agent must be an object" };
    const patch: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(a as Record<string, unknown>)) {
      if (!AGENT_KEYS.has(key)) return { ok: false, error: "Unknown agent field: " + key };
      if (value === null) {
        if (key === "name" || key === "connection_type") return { ok: false, error: key === "name" ? "Name cannot be cleared" : "Connection type cannot be cleared" };
        patch[key] = null;
        continue;
      }
      if (typeof value !== "string") return { ok: false, error: "agent." + key + " must be a string" };
      const v = value.trim();
      let error: string | null = null;
      if (key === "name") error = v === "" ? "Enter a name for your agent" : textError(v, "Name", AGENT_NAME_MAX);
      else if (key === "framework") error = textError(v, "Framework", AGENT_FRAMEWORK_MAX);
      else if (key === "description") error = textError(v, "Description", AGENT_DESCRIPTION_MAX);
      else if (key === "category") error = AGENT_CATEGORIES.includes(v) ? null : "Choose a category from the list";
      else if (key === "connection_type") error = isAgentConnectionType(value) ? null : "Choose one connection type: REST, Webhook, MCP or A2A";
      else if (key === "logo_url") error = isAgentLogo(v) ? null : "Logo URL must be a full https:// image address";
      if (error) return { ok: false, error };
      patch[key] = v;
    }
    out.agent = patch;
    delete rest.agent;
  }
  return { ok: true, agent: out, rest };
}

/**
 * True when a successful create response confirms the gateway stored an agent listing. A gateway that ignores
 * listing_type would answer with a plain endpoint, so the wizard treats that as "not saved as an agent".
 */
export function confirmsAgentListing(response: unknown): boolean {
  return !!response && typeof response === "object" && (response as Record<string, unknown>).listing_type === "agent";
}

export interface AgentListingFailure {
  kind: "unsupported" | "signed_out" | "payout_required" | "validation" | "other";
  title: string;
  message: string;
}

const FIELD_LABELS: Record<string, string> = {
  "agent.name": "Name",
  "agent.framework": "Framework",
  "agent.category": "Category",
  "agent.connection_type": "Connection type",
  "agent.logo_url": "Logo URL",
  "agent.description": "Description",
  name: "Name",
  category: "Category",
  description: "Description",
  upstream_url: "Agent URL",
  price_sompi: "Price",
  price_usd_micros: "Price",
  price_currency: "Price currency",
  visibility: "Visibility",
};

/** Older gateways reject the new agent fields as extra inputs. Match whole field names only. */
function rejectsAgentFields(status: number, code: string | undefined, text: string): boolean {
  if (code === "agent_listing_unsupported") return true;
  if (code === "invalid_request") return false;
  if (status !== 422 && status !== 400) return false;
  return text.split("; ").some((part) => /^(listing_type|agent|visibility):\s*(Extra inputs are not permitted|extra_forbidden)/i.test(part.trim()));
}

export function readableAgentValidation(text: string): string {
  return text
    .split("; ")
    .map((part) => {
      const m = /^([a-z_]+(?:\.[a-z_]+)?)\s*:\s*(.+)$/i.exec(part.trim());
      if (!m) return part.trim();
      const label = FIELD_LABELS[m[1] ?? ""];
      let detail = (m[2] ?? "").trim();
      detail = detail
        .replace(/^logo_url\s+/, "")
        .replace(/^Input should be 'rest', 'webhook', 'mcp' or 'a2a'$/i, "choose REST, Webhook, MCP or A2A")
        .replace(/^Input should be 'public' or 'private'$/i, "choose public or private");
      return label ? label + ": " + detail.charAt(0).toUpperCase() + detail.slice(1) : part.trim();
    })
    .filter(Boolean)
    .join(". ");
}

/** Maps a failed agent listing submit to a plain English explanation. Nothing is ever saved as a plain API instead. */
export function mapAgentListingFailure(status: number, code: string | undefined, message: string): AgentListingFailure {
  const text = (message ?? "").trim();
  if (status === 401) {
    return { kind: "signed_out", title: "Please sign in again", message: "Sign in to publish your agent listing and return here automatically." };
  }
  if (rejectsAgentFields(status, code, text)) {
    return {
      kind: "unsupported",
      title: "Agent listings are not available yet",
      message: "This network does not accept agent listings yet, so nothing was saved. Your details are still in the form. You can list an API instead, or try again later.",
    };
  }
  if (code === "kaspa_payout_required" || /payout address is required/i.test(text)) {
    return {
      kind: "payout_required",
      title: "Add your Kaspa payout address first",
      message: "Every agent listing, including a profile only listing, needs a Kaspa payout address. Add one in your dashboard, then come back and publish.",
    };
  }
  if (status === 422 || status === 400) {
    const detail = readableAgentValidation(text);
    return {
      kind: "validation",
      title: "Check your agent listing",
      message: (detail ? detail + (/[.!?]$/.test(detail) ? "" : ".") + " " : "Some of the details are not valid. ") + "Nothing was saved, and your details are still in the form.",
    };
  }
  if (status === 0 || status >= 500) {
    return {
      kind: "other",
      title: "We could not confirm this agent listing",
      message: (text ? text + (/[.!?]$/.test(text) ? "" : ".") + " " : "") + "Your details are still in the form. Check your dashboard before trying again.",
    };
  }
  return {
    kind: "other",
    title: "We could not save this agent listing",
    message: (text ? text + (/[.!?]$/.test(text) ? "" : ".") + " " : "Something went wrong. Please try again in a moment. ") + "Nothing was saved.",
  };
}

/** Public directory entries: private agent listings are never shown. */
export function publicDirectoryEntries<T extends { visibility?: string | null }>(entries: T[]): T[] {
  return entries.filter((e) => e.visibility !== "private");
}
