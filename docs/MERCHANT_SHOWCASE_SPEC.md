# Merchants Accepting KasGate Showcase

The showcase is an opt in public directory of merchants that accept KasGate payments. A merchant creates a profile, chooses whether to opt in, and a platform admin reviews every submission before it appears publicly. Profiles are hidden from the public listing by default.

## Data model

Migration `0036_merchant_showcase` creates the `merchant_showcase_profiles` table, chained after `0035_directory_category_cleanup`. Each merchant has at most one profile.

* `id` (UUID): Profile identifier, also used as the public `id`.
* `merchant_id` (UUID): Unique reference to the owning merchant. Removed when the merchant is removed.
* `opted_in` (boolean): Default `false`.
* `status` (string): One of `draft`, `pending`, `approved`, `rejected`. Default `draft`.
* `business_name` (string, up to 120): Plain text.
* `slug` (string, up to 80): Unique. Lowercase kebab case matching `^[a-z0-9][a-z0-9-]{1,78}[a-z0-9]$`.
* `channel_type` (string): One of `online_store`, `shopify`, `woocommerce`, `brick_and_mortar`, `website`.
* `website_url` (string, up to 500): Public `https://` URL.
* `category` (string): One of `retail`, `food-and-drink`, `digital-goods`, `services`, `hospitality`, `gaming`, `other`.
* `short_description` (string, 10 to 240): Plain text, single line.
* `city` (string, up to 80): Optional.
* `country` (string, up to 80): Optional.
* `logo_url` (string, up to 500): Optional public `https://` URL.
* `pay_link_slug` (string, up to 100): Optional payment link owned by the merchant.
* `submitted_at` (timestamp): Set when the profile enters review.
* `reviewed_at` (timestamp): Set by the latest admin decision.
* `reviewed_by_merchant_id` (UUID): Admin merchant that made the latest decision.
* `rejection_reason` (string, up to 300): Set when rejected.
* `created_at`, `updated_at` (timestamp): Managed automatically.

A composite index on `opted_in`, `status`, `category`, `channel_type` supports the public listing.

## Slugs

When `slug` is omitted on first save, it is derived from `business_name`: accents are folded to ASCII, letters and digits are kept, and other characters become hyphens. Names that are too short or contain no ASCII letters or digits fall back to a base such as `merchant`. If the derived slug is taken, a numeric suffix such as `-2` is added. When `slug` is omitted on a later save, the existing slug is kept. An explicit slug that does not match the pattern is rejected with `422`. An explicit slug already used by another merchant is rejected with `409`.

## URL rules

`website_url` and `logo_url` must:

* start with `https://` (plain `http://`, `javascript:`, `data:` and other schemes are rejected);
* contain no credentials and no fragment;
* use only printable ASCII without spaces or backslashes;
* not point at `localhost` or local name suffixes;
* not use a loopback, private, link local, carrier grade NAT, multicast, reserved, unspecified, or IPv6 mapped IPv4 address, including decimal, octal, and hexadecimal spellings of IPv4 addresses;
* use a domain name with a dot, or a public IP literal.

## Eligibility

A profile can be opted in only when both of these hold:

1. The merchant email address is verified.
2. The merchant owns at least one active payment link, or at least one open payment channel (a connected store).

A payment link is active when it is enabled, not expired, and, for single use links, not yet completed. Opting in while ineligible returns `422` with an explanation. Saving a profile with `opted_in` set to `false` does not require eligibility.

When `pay_link_slug` is given, it must name an active payment link owned by the same merchant, otherwise the request returns `422`.

## Review and anti bait and switch

* A new profile saved with `opted_in` true starts as `pending`, records `submitted_at`, and clears any rejection reason. A new profile saved with `opted_in` false starts as `draft`.
* Changing any public field of an approved profile (`business_name`, `slug`, `website_url`, `logo_url`, `short_description`, `channel_type`, `category`, `city`, `country`, `pay_link_slug`) returns it to `pending`, refreshes `submitted_at`, and clears the rejection reason. The listing disappears from the public directory until an admin approves it again.
* Saving an approved profile that is still opted in without changing any public field keeps it `approved`.
* Setting `opted_in` to `false` hides the profile from the public listing immediately.
* Opting an approved profile back in after opting out returns it to `pending`, so a profile cannot leave and rejoin the listing without a fresh review.
* Resubmitting a rejected or draft profile with `opted_in` true moves it to `pending`.
* Merchants can never set `status`, `reviewed_at`, `reviewed_by_merchant_id`, or `rejection_reason`. The request body rejects unknown fields with `422`.

Writes to one merchant profile are serialized with row locks. `PUT /api/merchant/showcase` is rate limited per merchant (default 30 requests per hour, configurable with `RL_MERCHANT_SHOWCASE_UPDATE_PER_MERCHANT_PER_HOUR`).

## Public listing

`GET /v1/merchants`

Query parameters:

* `category` (none): Must be a known category.
* `channel_type` (none): Must be a known channel type.
* `q` (none): Case insensitive search over business name, short description, city, and country. The characters `%`, `_`, and `\` are matched literally.
* `limit` (50): 1 to 100.
* `offset` (0): Zero or greater.

Only profiles that are opted in, approved, and owned by a merchant whose email is verified and whose account is active are returned. Results are ordered by approval time, newest first.

Response:

```json
{
  "merchants": [
    {
      "id": "5d0c8a52-0d7e-4a55-9a51-3f0f7c1f2b10",
      "slug": "blue-lagoon-coffee",
      "business_name": "Blue Lagoon Coffee",
      "channel_type": "online_store",
      "website_url": "https://bluelagoon.example.com",
      "category": "food-and-drink",
      "short_description": "Specialty coffee roasted daily and shipped worldwide.",
      "city": "Hanoi",
      "country": "Vietnam",
      "logo_url": null,
      "pay_link_slug": "blue-lagoon",
      "approved_at": "2026-12-24T10:00:00Z"
    }
  ],
  "total": 1,
  "categories": [{ "slug": "retail", "label": "Retail", "count": 0 }],
  "channel_types": [{ "slug": "online_store", "label": "Online Store", "count": 1 }]
}
```

`approved_at` is the time of the approving review. `categories` and `channel_types` list every known value with a readable label and the number of publicly visible merchants in it, independent of the filters. `total` counts the merchants matching the filters. Internal or test merchants stay in the listing, but they are excluded from `total` and from the category and channel type counts. The public listing never includes merchant identifiers, email addresses, wallet addresses, API keys, or profiles that are not approved and opted in.

## Merchant self service

Both endpoints require the merchant API key or session as a bearer token.

`GET /api/merchant/showcase` returns the merchant profile, or `null` when none exists, plus eligibility:

```json
{
  "profile": null,
  "eligibility": {
    "email_verified": true,
    "has_active_pay_link": true,
    "has_connected_store": false,
    "eligible": true,
    "reasons": []
  }
}
```

`PUT /api/merchant/showcase` creates or replaces the profile and returns the same shape. Body fields: `opted_in` (default `false`), `business_name`, `slug` (optional), `channel_type`, `website_url`, `category`, `short_description`, `city`, `country`, `logo_url`, `pay_link_slug`. Optional fields that are omitted are cleared. The owner view of `profile` includes `opted_in`, `status`, `submitted_at`, `reviewed_at`, `rejection_reason`, `created_at`, and `updated_at` in addition to the public fields.

## Admin moderation

Admin endpoints require a bearer token of a merchant listed in `UPSTREAM_ADMIN_MERCHANT_IDS`. Other merchants receive `403`.

`GET /api/admin/merchants/showcase?status=pending` accepts `pending`, `approved`, `rejected`, or `all` (default `pending`), plus `limit` and `offset`. It returns `status`, `total`, and `profiles`. Each entry contains the owner view of the profile plus `merchant_email`, `email_verified`, `has_active_pay_link`, `has_connected_store`, `eligible`, and `reviewed_by_merchant_id`.

`POST /api/admin/merchants/showcase/{profile_id}/review` takes `{ "decision": "approve" | "reject", "reason": "..." }`.

* `approve` sets `approved`, clears `rejection_reason`, and records `reviewed_at` and the reviewing admin. Approval is refused with `422` when the merchant is no longer eligible.
* `reject` requires a non empty `reason` (`422` otherwise), sets `rejected`, and stores the reason.

Both return `{ "profile": ... }` with the admin view. An unknown profile returns `404`.

## Command line helper

`scripts/review_merchant_showcase.py` calls the admin API with an admin merchant API key.

```
KASGATE_ADMIN_API_KEY=kg_... python3 scripts/review_merchant_showcase.py --list --status pending
KASGATE_ADMIN_API_KEY=kg_... python3 scripts/review_merchant_showcase.py --approve blue-lagoon-coffee
KASGATE_ADMIN_API_KEY=kg_... python3 scripts/review_merchant_showcase.py --reject blue-lagoon-coffee --reason "Website is unreachable"
```

The gateway base URL defaults to `https://api.kasgate.app` and can be changed with `--base-url` or `KASGATE_GATEWAY_URL`. The key can also be passed with `--api-key`. The helper is idempotent: approving an already approved profile, or rejecting an already rejected profile with the same reason, makes no change.
