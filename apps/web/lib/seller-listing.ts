/**
 * Pure helpers for the no code seller listing wizard (/sell): URL slug suggestions, upstream URL checks,
 * the POST /api/endpoints payload, plain English mapping of the gateway's public listing guard errors
 * (listing_guard.py and the admin approved listing switch), and the copy paste test snippets.
 * No React and no server only imports, so the unit tests can load this module directly.
 */
import { MAINNET_GATEWAY_URL, TESTNET_GATEWAY_URL } from "./seo";
import { checkEndpointName, checkOptionalSlug, checkOptionalText, checkUpstreamUrl } from "./validation";

export const SELLER_CATEGORIES = ["data", "ai", "finance", "weather", "geo", "media", "search", "dev-tools", "other"] as const;

/** Gateway slug rule (schemas.SLUG_RE): 3 to 64 lowercase letters, digits and hyphens, starting and ending alphanumeric. */
const SLUG_RE = /^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$/;

/** Suggests a URL slug from the endpoint name. Returns "" when the name has no usable characters. */
export function suggestSlug(name: string): string {
  let slug = name
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  if (slug.length > 64) slug = slug.slice(0, 64).replace(/-+$/g, "");
  if (slug.length === 1) slug = slug + slug;
  if (slug.length === 2) slug = slug + "-api";
  return SLUG_RE.test(slug) ? slug : "";
}

/** Live text sanitizer for the slug field: lowercase, spaces and underscores become hyphens, other characters drop. */
export function sanitizeSlugInput(value: string): string {
  return value
    .toLowerCase()
    .replace(/[\s_]+/g, "-")
    .replace(/[^a-z0-9-]/g, "")
    .replace(/-{2,}/g, "-")
    .slice(0, 64);
}

export interface UrlCheck {
  ok: boolean;
  error: string | null;
  /** True when the URL is fine for an unlisted endpoint but cannot be listed publicly (plain http). */
  publicOnly: boolean;
}

/**
 * Upstream URL check for the wizard. Mirrors the dashboard form (checkUpstreamUrl), and when the seller wants a public
 * listing it also asks for https, because public listings should only point at encrypted public HTTPS APIs.
 */
export function checkListingUpstreamUrl(input: string, wantsPublic: boolean): UrlCheck {
  const base = checkUpstreamUrl(input);
  if (!base.ok) return { ok: false, error: base.error, publicOnly: false };
  let url: URL;
  try {
    url = new URL(base.value);
  } catch {
    return { ok: false, error: "Enter a full URL such as https://api.example.com/v1", publicOnly: false };
  }
  if (url.username || url.password) {
    return { ok: false, error: "Do not put a username or password in the URL. Use the secret header below instead.", publicOnly: false };
  }
  if (wantsPublic && url.protocol !== "https:") {
    return { ok: false, error: "Public listings need an https:// URL. Use https, or turn off public listing.", publicOnly: true };
  }
  return { ok: true, error: null, publicOnly: false };
}

export type PriceCurrencyChoice = "KAS" | "USD";

export interface ListingDraft {
  name: string;
  slug: string;
  upstreamUrl: string;
  category: string;
  description: string;
  headerName: string;
  headerValue: string;
  currency: PriceCurrencyChoice;
  /** Sompi as a decimal string when currency is KAS. */
  priceSompi: string | null;
  /** USD micros as a decimal string when currency is USD. */
  priceUsdMicros: string | null;
  isPublicListed: boolean;
}

const HEADER_NAME_RE = /^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/;

export function checkHeaderPair(name: string, value: string): string | null {
  if (name.trim() === "" && value === "") return null;
  if (!HEADER_NAME_RE.test(name.trim())) return "Enter a valid header name, such as Authorization or X-API-Key";
  if (value === "" || /[\r\n]/.test(value)) return "Enter a single line header value";
  return null;
}

/** Field errors for step 1 (keyed by field). */
export function validateStepOne(draft: Pick<ListingDraft, "name" | "slug" | "upstreamUrl" | "description" | "category" | "headerName" | "headerValue" | "isPublicListed">): Record<string, string> {
  const errors: Record<string, string> = {};
  const url = checkListingUpstreamUrl(draft.upstreamUrl, draft.isPublicListed);
  if (!url.ok && url.error) errors.upstreamUrl = url.error;
  const name = checkEndpointName(draft.name);
  if (!name.ok) errors.name = name.error.replace("\u2013", "to");
  const slug = checkOptionalSlug(draft.slug);
  if (!slug.ok) errors.slug = "Use 3 to 64 lowercase letters, digits and hyphens";
  const description = checkOptionalText(draft.description, "Description", 2000);
  if (!description.ok) errors.description = description.error;
  if (draft.category.length > 60) errors.category = "Category must be at most 60 characters";
  const header = checkHeaderPair(draft.headerName, draft.headerValue);
  if (header) errors.header = header;
  return errors;
}

/** JSON body for POST /api/endpoints, which forwards to POST /v1/endpoints. */
export function buildListingPayload(draft: ListingDraft, listed: boolean = draft.isPublicListed): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    name: draft.name.trim(),
    upstream_url: draft.upstreamUrl.trim(),
    allowed_methods: ["GET"],
    is_public_listed: listed,
    upstream_headers: draft.headerName.trim() !== "" ? { [draft.headerName.trim()]: draft.headerValue } : {},
  };
  if (draft.currency === "USD") {
    payload.price_currency = "USD";
    payload.price_usd_micros = draft.priceUsdMicros;
  } else {
    payload.price_currency = "KAS";
    payload.price_sompi = draft.priceSompi;
  }
  const slug = draft.slug.trim().toLowerCase();
  if (slug) payload.slug = slug;
  if (draft.description.trim()) payload.description = draft.description.trim();
  if (draft.category.trim()) payload.category = draft.category.trim();
  return payload;
}

export type ListingFailureKind =
  | "settled_payment_required"
  | "limit_reached"
  | "upstream_not_public"
  | "upstream_unreachable"
  | "admin_approved_only"
  | "payout_required"
  | "slug_taken"
  | "signed_out"
  | "other";

export interface ListingFailure {
  kind: ListingFailureKind;
  title: string;
  message: string;
  /** True when resubmitting the same listing with public listing off can succeed. */
  offerUnlisted: boolean;
}

export const LISTING_GUARD_CODES = [
  "public_listing_settled_payment_required",
  "public_listing_limit_reached",
  "public_listing_upstream_not_public",
  "public_listing_upstream_unreachable",
] as const;

const ADMIN_ONLY_RE = /admin[- ]approved only/i;

/**
 * Maps a failed POST /api/endpoints response ({status, code, message}) to a plain English explanation.
 * `wantedPublic` says whether the failed request asked for a public listing; the unlisted fallback is only
 * offered when it did.
 */
export function mapListingFailure(status: number, code: string | undefined, message: string, wantedPublic: boolean): ListingFailure {
  const text = message ?? "";
  const guard = wantedPublic;
  if (code === "public_listing_settled_payment_required" || /public listing requires at least \d+ settled payment/i.test(text)) {
    return {
      kind: "settled_payment_required",
      title: "Public listing opens after your first paid call",
      message:
        "The public directory lists sellers who already have at least one settled payment. Create this API as unlisted now, share its paid link, and switch on public listing from your dashboard once a payment has settled.",
      offerUnlisted: guard,
    };
  }
  if (code === "public_listing_limit_reached" || /may have at most \d+ active public listing/i.test(text)) {
    return {
      kind: "limit_reached",
      title: "You reached the public listing limit",
      message:
        "Your account already has the maximum number of active public listings. Create this API as unlisted now, or unlist an older public listing in your dashboard and try again.",
      offerUnlisted: guard,
    };
  }
  if (code === "public_listing_upstream_not_public" || /upstream_url (is not a valid URL|must|may not)/i.test(text)) {
    return {
      kind: "upstream_not_public",
      title: "This API URL cannot be listed publicly",
      message:
        "Public listings need a public HTTPS API on the internet, with no localhost, private network address or login details in the URL. Check the URL, or create this API as unlisted now.",
      offerUnlisted: guard,
    };
  }
  if (code === "public_listing_upstream_unreachable" || /did not answer the reachability check/i.test(text)) {
    return {
      kind: "upstream_unreachable",
      title: "Your API did not answer our check",
      message:
        "Before a public listing goes live, KasGate sends a quick request to your API URL and it must answer. Make sure the API is online and reachable from the internet, then try again, or create this API as unlisted now.",
      offerUnlisted: guard,
    };
  }
  if (status === 403 && (ADMIN_ONLY_RE.test(text) || code === "public_listing_admin_approved_only")) {
    return {
      kind: "admin_approved_only",
      title: "Public listings on this network are admin approved",
      message:
        "On this network the public directory only shows listings approved by the KasGate team. Create this API as unlisted now and share its paid link directly. You can ask for a public listing through the contact page.",
      offerUnlisted: guard,
    };
  }
  if (status === 409 && (code === "kaspa_payout_required" || /payout address is required/i.test(text))) {
    return {
      kind: "payout_required",
      title: "Add your Kaspa payout address first",
      message: "Paid API calls settle in KAS to your own Kaspa address. Add a Kaspa payout address in your dashboard, then come back and publish.",
      offerUnlisted: false,
    };
  }
  if (status === 409 && /slug is already taken/i.test(text)) {
    return {
      kind: "slug_taken",
      title: "That URL slug is already taken",
      message: "Another API already uses this slug. Go back to step 1 and choose a different URL slug.",
      offerUnlisted: false,
    };
  }
  if (status === 401) {
    return {
      kind: "signed_out",
      title: "Please sign in again",
      message: "Sign in to publish your listing and return here automatically.",
      offerUnlisted: false,
    };
  }
  return {
    kind: "other",
    title: "We could not create this API",
    message: text.trim() || "Something went wrong. Please try again in a moment.",
    offerUnlisted: false,
  };
}

/** Public gateway origin for the site's network (falls back to the well known hosts when the build has no public URL). */
export function publicGatewayOrigin(configured: string, isTestnet: boolean): string {
  const value = configured.replace(/\/+$/, "");
  if (/^https:\/\//.test(value)) return value;
  return isTestnet ? TESTNET_GATEWAY_URL : MAINNET_GATEWAY_URL;
}

export function proxyUrlFor(gatewayOrigin: string, slug: string): string {
  return `${gatewayOrigin.replace(/\/+$/, "")}/p/${slug}`;
}

/** One click copyable quick test: an unpaid request should answer HTTP 402 with the payment terms. */
export function testSnippet(proxyUrl: string): string {
  return `curl -i "${proxyUrl}"`;
}

/** Safe same site return path for sign in links (?next=). Only allows plain site paths. */
export function safeNextPath(value: string | null | undefined, fallback = "/dashboard"): string {
  if (!value || value.startsWith("//")) return fallback;
  const qIndex = value.indexOf("?");
  const path = qIndex === -1 ? value : value.slice(0, qIndex);
  const query = qIndex === -1 ? null : value.slice(qIndex + 1);
  if (!/^\/[A-Za-z0-9\-._~\/]*$/.test(path) || path.startsWith("//")) return fallback;
  // An optional plain query string (for example /dashboard?tab=showcase) is allowed; fragments and other characters are not.
  if (query !== null && !/^[A-Za-z0-9\-._~=&%]*$/.test(query)) return fallback;
  return value;
}
