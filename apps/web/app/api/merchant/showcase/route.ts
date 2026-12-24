import type { NextRequest } from "next/server";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, isAuth, jsonError, jsonOk, readJsonBody, requireSession } from "@/lib/server/route";
import {
  MERCHANT_CATEGORIES,
  MERCHANT_CHANNELS,
  SHOWCASE_DESCRIPTION_MAX,
  isMerchantCategory,
  isMerchantChannel,
  normalizeShowcaseSelf,
  safeHttpsUrl,
  safePayLinkHref,
} from "@/lib/merchants-showcase";

export const dynamic = "force-dynamic";

/** Upstream gateway path for the signed in merchant's own showcase profile. */
const UPSTREAM = "/v1/merchant/showcase";

/** GET /api/merchant/showcase -> gateway GET /v1/merchant/showcase ({ profile, eligibility }). */
export async function GET(request: NextRequest): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const result = await gatewayRequest<unknown>(UPSTREAM, { bearer: auth.token });
  // Older gateways without the showcase answer 404/405: return an empty listing (200) so the dashboard logs no failed request.
  if (!result.ok && (result.status === 404 || result.status === 405)) {
    return jsonOk({ ...normalizeShowcaseSelf(null), unavailable: true });
  }
  if (!result.ok) return fromGatewayFailure(result);
  return jsonOk(normalizeShowcaseSelf(result.data));
}

const ALLOWED = new Set(["opted_in", "business_name", "channel_type", "website_url", "category", "short_description", "city", "country", "logo_url", "pay_link_slug"]);

function optionalText(value: unknown, max: number): { ok: true; value: string | null } | { ok: false } {
  if (value === undefined || value === null) return { ok: true, value: null };
  if (typeof value !== "string") return { ok: false };
  const s = value.trim();
  if (s.length > max) return { ok: false };
  return { ok: true, value: s || null };
}

/** PUT /api/merchant/showcase -> gateway PUT /v1/merchant/showcase. Validates https URLs and enum slugs first. */
export async function PUT(request: NextRequest): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400);
  const unknown = Object.keys(body).filter((k) => !ALLOWED.has(k));
  if (unknown.length > 0) return jsonError("Unknown field(s): " + unknown.join(", "), 422, "invalid_request");
  if (typeof body.opted_in !== "boolean") return jsonError("opted_in must be true or false", 422, "invalid_request");
  const optedIn = body.opted_in;

  const text = (key: string, max: number): string | null => (typeof body[key] === "string" ? (body[key] as string).trim().slice(0, max + 1) : null);
  const businessName = text("business_name", 120) ?? "";
  const website = text("website_url", 500) ?? "";
  const description = typeof body.short_description === "string" ? body.short_description.trim() : "";
  const channel = typeof body.channel_type === "string" ? body.channel_type.trim().toLowerCase() : "";
  const category = typeof body.category === "string" ? body.category.trim().toLowerCase() : "";

  if (businessName.length > 120) return jsonError("business_name must be 120 characters or fewer", 422, "invalid_request");
  if ([...description].length > SHOWCASE_DESCRIPTION_MAX) return jsonError("short_description must be 240 characters or fewer", 422, "invalid_request");
  if (channel && !isMerchantChannel(channel)) return jsonError("channel_type must be one of " + MERCHANT_CHANNELS.map((c) => c.slug).join(", "), 422, "invalid_request");
  if (category && !isMerchantCategory(category)) return jsonError("category must be one of " + MERCHANT_CATEGORIES.map((c) => c.slug).join(", "), 422, "invalid_request");
  if (website && !safeHttpsUrl(website)) return jsonError("website_url must be an https:// URL", 422, "invalid_request");

  if (optedIn) {
    if (!businessName) return jsonError("business_name is required", 422, "invalid_request");
    if (!website) return jsonError("website_url is required", 422, "invalid_request");
    if (!channel) return jsonError("channel_type is required", 422, "invalid_request");
    if (!category) return jsonError("category is required", 422, "invalid_request");
    if (!description) return jsonError("short_description is required", 422, "invalid_request");
  }

  const city = optionalText(body.city, 80);
  const country = optionalText(body.country, 80);
  if (!city.ok) return jsonError("city must be 80 characters or fewer", 422, "invalid_request");
  if (!country.ok) return jsonError("country must be 80 characters or fewer", 422, "invalid_request");
  const logo = optionalText(body.logo_url, 500);
  if (!logo.ok) return jsonError("logo_url must be 500 characters or fewer", 422, "invalid_request");
  if (logo.value && !safeHttpsUrl(logo.value)) return jsonError("logo_url must be an https:// URL", 422, "invalid_request");
  const pay = optionalText(body.pay_link_slug, 100);
  if (!pay.ok) return jsonError("pay_link_slug must be 100 characters or fewer", 422, "invalid_request");
  if (pay.value && !safePayLinkHref(pay.value)) return jsonError("pay_link_slug is not a valid Pay Link slug", 422, "invalid_request");

  const payload = {
    opted_in: optedIn,
    business_name: businessName,
    channel_type: channel,
    website_url: website,
    category,
    short_description: description,
    city: city.value,
    country: country.value,
    logo_url: logo.value,
    pay_link_slug: pay.value ? pay.value.toLowerCase() : null,
  };
  const result = await gatewayRequest<unknown>(UPSTREAM, { method: "PUT", bearer: auth.token, body: JSON.stringify(payload) });
  if (!result.ok) return fromGatewayFailure(result);
  return jsonOk(normalizeShowcaseSelf(result.data));
}
