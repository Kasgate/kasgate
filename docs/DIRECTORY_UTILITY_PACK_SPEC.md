# Directory Utility Pack and Category Cleanup Specification

## Overview

This specification defines the normalized category taxonomy for built in KasGate directory endpoints, the additive database migration that updates live catalog rows, the idempotent registration helper, the mandatory outbound fetch security baseline, and the five self hosted utility endpoints served under `/internal/feeds/*`.

All five endpoints run with zero paid external API keys and require the shared `X-KasGate-Feed-Secret` header, returning HTTP `404` when the header is missing or invalid.

## 1. Normalized Directory Categories

All fourteen built in catalog slugs map to five lowercase kebab case categories:

| Category | Slugs |
| --- | --- |
| `kaspa` | `gatekeeper`, `kaspa-network`, `kaspa-address`, `kaspa-tx` |
| `market-data` | `kas-price`, `crypto-prices` |
| `web-tools` | `url-to-markdown`, `url-screenshot`, `pdf-to-markdown`, `rss-to-json`, `web-metadata` |
| `network-security` | `dns-whois`, `domain-security` |
| `utilities` | `weather` |

### Database Migration

Alembic revision `0035_directory_category_cleanup` (off `0034_pricing_abuse_resistance`) runs an idempotent `UPDATE endpoints SET category = :category WHERE slug = :slug AND (category IS DISTINCT FROM :category)` for every slug listed above. Its downgrade function is a safe no op so full upgrade and downgrade schema roundtrips remain clean.

### Registration Helper

`scripts/register_directory_utility_pack.py` registers the five new endpoints (`url-screenshot`, `pdf-to-markdown`, `domain-security`, `rss-to-json`, `web-metadata`) at `60000000` sompi (`0.6` KAS), listed publicly with one free trial call, `GET` method, and `upstream_headers` carrying `X-KasGate-Feed-Secret`. Existing slugs are updated in place unless `--skip-existing` is passed.

## 2. Mandatory Outbound Fetch Security Baseline

Every outbound HTTP request made by the utility pack enforces all six controls below:

1. **Strict URL validation:** Only printable ASCII `http` and `https` URLs up to `2048` characters are accepted. Embedded credentials, local hostnames (`localhost`, `.local`, `.internal`, and related suffixes), non FQDN labels, and ports outside `80` and `443` are rejected with HTTP `422`.
2. **DNS resolution and IP blocklist:** Every A and AAAA record is resolved before connecting. If any returned address is loopback, private, link local or cloud metadata (`169.254.169.254`), CGNAT (`100.64.0.0/10`), multicast, unspecified, reserved, IPv6 mapped IPv4, 6to4, Teredo, NAT64, SIIT, or the gateway's own public IP, the request is rejected with HTTP `422`.
3. **IP pinning:** Production transports and TLS inspection sockets connect directly to the validated IP address while preserving the original `Host` header and TLS `server_hostname` SNI with full certificate verification enabled.
4. **Manual redirect handling:** Automatic redirects are disabled (`follow_redirects=False`). Each `Location` hop is resolved safely, checked against redirect loops, and revalidated through full URL, DNS, and IP checks up to a maximum of `5` hops.
5. **Compressed and decompressed byte caps:** Responses are streamed from raw wire bytes (`aiter_raw`) with strict caps on both compressed wire size and incremental `zlib` decompressed output (`gzip` and `deflate`). Unsupported content encodings are rejected fail closed with HTTP `502`. Connect timeout is `5s`, read timeout is `10s`, and total fetch timeout is `15s`.
6. **XXE safe XML parsing:** All XML feeds and sitemaps are parsed through `defusedxml.ElementTree.fromstring` with `forbid_dtd=True`, `forbid_entities=True`, and `forbid_external=True`, rejecting DTDs, external entities, and entity expansion bombs with HTTP `422`.

## 3. Endpoint Contracts

### 3.1 `GET /internal/feeds/url-screenshot`

Category: `web-tools`. Display name: `URL Screenshot & PDF Render`.

Query parameters:

* `url` (string, required, max 2048 chars): Public HTTP or HTTPS page to render.
* `format` (`png` | `pdf`, default `png`): Output document format.
* `width` (int, `320..1920`, default `1280`): Viewport width in pixels.
* `height` (int, `240..1920`, default `800`): Viewport height in pixels.
* `full_page` (bool, default `false`): Expand capture height for PNG renders.

Isolation: Runs self hosted headless Chromium (`--headless=new --no-sandbox --disable-gpu --disable-dev-shm-usage --proxy-server=http://127.0.0.1:<port> --proxy-bypass-list=<-loopback>`) behind an in process local HTTP and CONNECT proxy (`SsrfEnforcingProxy`) that validates every target host, enforces ports `80` and `443`, blocks every private, loopback, link local, CGNAT, metadata, and IPv6 mapped address with `403 Forbidden`, and pins the resolved public IP for every document, subresource, iframe, redirect, and script request. Wall clock timeout is `20s` with process group termination; output size is capped at `10 MiB`.

Response JSON:

```json
{
  "url": "https://example.com/",
  "final_url": "https://example.com/",
  "format": "png",
  "content_type": "image/png",
  "width": 1280,
  "height": 800,
  "bytes": 42018,
  "sha256": "<64 lowercase hex>",
  "data_base64": "<base64 payload>",
  "fetched_at": "2026-12-24T10:00:00Z"
}
```

### 3.2 `GET /internal/feeds/pdf-to-markdown`

Category: `web-tools`. Display name: `PDF to Markdown & Table Extractor`.

Query parameters:

* `url` (string, required, max 2048 chars): Public HTTP or HTTPS PDF URL.
* `max_pages` (int, `1..50`, default `25`): Maximum number of pages to extract.

Guards: Enforces `%PDF-` magic bytes, `10 MiB` raw size cap, `512 KiB` extracted text cap, `500` table row cap, encrypted PDF rejection, and a `10s` extraction timeout in a worker thread.

Response JSON:

```json
{
  "url": "https://example.com/report.pdf",
  "final_url": "https://example.com/report.pdf",
  "page_count": 4,
  "pages_extracted": 4,
  "truncated": false,
  "markdown": "## Page 1\n\n...",
  "tables": [
    { "page": 1, "headers": ["Metric", "Value"], "rows": [["Uptime", "99.9%"]] }
  ],
  "metadata": {
    "title": "Report",
    "author": null,
    "subject": null,
    "creator": null,
    "producer": null,
    "creation_date": null
  },
  "fetched_at": "2026-12-24T10:00:00Z"
}
```

### 3.3 `GET /internal/feeds/domain-security`

Category: `network-security`. Display name: `Domain Security & TLS Audit`.

Query parameters:

* `domain` (string, required, max 253 chars): Public FQDN (IP literals and local suffixes rejected).
* `dkim_selector` (string, optional, max 63 chars): Validated DNS label matching `^[a-zA-Z0-9](?:[a-zA-Z0-9_-]{0,61}[a-zA-Z0-9])?$`.

Checks: Resolves and pins a public IP, inspects the TLS certificate directly on port `443` with `server_hostname=domain` and CA verification, audits HTTPS security headers (`strict-transport-security`, `content-security-policy`, `x-frame-options`, `x-content-type-options`, `referrer-policy`, `permissions-policy`), and queries DNS TXT records for `spf`, `dmarc`, and optional `dkim`.

Response JSON:

```json
{
  "domain": "example.com",
  "resolved_ip": "93.184.216.34",
  "tls": {
    "verified": true,
    "subject": "CN=example.com",
    "issuer": "CN=Example CA",
    "sans": ["example.com"],
    "not_before": "2026-01-01T00:00:00Z",
    "not_after": "2027-01-01T00:00:00Z",
    "days_until_expiry": 7,
    "tls_version": "TLSv1.3",
    "expired": false,
    "error": null
  },
  "security_headers": {
    "final_url": "https://example.com/",
    "status_code": 200,
    "strict_transport_security": "max-age=31536000",
    "content_security_policy": null,
    "x_frame_options": "DENY",
    "x_content_type_options": "nosniff",
    "referrer_policy": "strict-origin-when-cross-origin",
    "permissions_policy": null,
    "error": null
  },
  "dns_auth": {
    "spf": { "present": true, "records": ["v=spf1 -all"] },
    "dmarc": { "present": true, "records": ["v=DMARC1; p=reject"] },
    "dkim": null
  },
  "fetched_at": "2026-12-24T10:00:00Z"
}
```

### 3.4 `GET /internal/feeds/rss-to-json`

Category: `web-tools`. Display name: `RSS & Atom Feed Normalizer`.

Query parameters:

* `url` (string, required, max 2048 chars): Public HTTP or HTTPS feed URL.
* `limit` (int, `1..50`, default `20`): Maximum items to return.

Supports RSS 2.0 (`feed_type: "rss"`), Atom 1.0 (`feed_type: "atom"`), and RDF / RSS 1.0 (`feed_type: "rdf"`). Caps wire bytes at `2 MiB` and decompressed XML at `4 MiB`.

Response JSON:

```json
{
  "url": "https://example.com/feed.xml",
  "final_url": "https://example.com/feed.xml",
  "feed_type": "rss",
  "title": "Example Feed",
  "link": "https://example.com/",
  "description": "Latest updates",
  "updated_at": "Thu, 24 Dec 2026 10:00:00 GMT",
  "item_count": 1,
  "items": [
    {
      "title": "Post 1",
      "link": "https://example.com/post-1",
      "summary": "Summary text",
      "published_at": "Thu, 24 Dec 2026 09:00:00 GMT",
      "author": "Editor",
      "guid": "post-1",
      "categories": ["news"]
    }
  ],
  "fetched_at": "2026-12-24T10:00:00Z"
}
```

### 3.5 `GET /internal/feeds/web-metadata`

Category: `web-tools`. Display name: `Structured Metadata & Sitemap Extractor`.

Query parameters:

* `url` (string, required, max 2048 chars): Public HTTP or HTTPS page URL.
* `include_sitemap` (bool, default `true`): Fetch `/robots.txt` and `/sitemap.xml` on the final origin.
* `max_sitemap_urls` (int, `1..200`, default `50`): Maximum sitemap URLs returned.

Extracts `title`, `description`, `canonical`, `opengraph` (`og:*`), `twitter` (`twitter:*`), and bounded `json_ld` blocks using the standard library HTML parser. When `include_sitemap` is `true`, fetches `/robots.txt` and sitemaps through the SSRF safe client, parsing XML with `defusedxml` and bounding sitemap index child fetches to at most `3`.

Response JSON:

```json
{
  "url": "https://example.com/",
  "final_url": "https://example.com/",
  "title": "Example",
  "description": "Example description",
  "canonical": "https://example.com/",
  "opengraph": { "og:title": "Example" },
  "twitter": { "twitter:card": "summary" },
  "json_ld": [{ "@context": "https://schema.org", "@type": "WebSite" }],
  "robots": {
    "url": "https://example.com/robots.txt",
    "sitemaps": ["https://example.com/sitemap.xml"],
    "disallow_count": 1,
    "allow_count": 0
  },
  "sitemap_urls": ["https://example.com/"],
  "fetched_at": "2026-12-24T10:00:00Z"
}
```
