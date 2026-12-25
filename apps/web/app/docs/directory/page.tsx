import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { DIRECTORY_CATEGORIES, DIRECTORY_CATEGORY_ENDPOINTS } from "@/lib/directory-categories";
import { MAINNET_GATEWAY_URL, TESTNET_GATEWAY_URL, pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: IS_TESTNET ? "Directory categories and utility pack (Testnet)" : "Directory categories and utility pack (Mainnet Beta)",
  description: IS_TESTNET
    ? "The five KasGate directory categories and the self hosted utility endpoints, with copy pasteable curl examples. Kaspa testnet-10."
    : "The five KasGate directory categories and the self hosted utility endpoints, with copy pasteable curl examples. Kaspa mainnet.",
  path: "/docs/directory",
});

const GATEWAY = IS_TESTNET ? TESTNET_GATEWAY_URL : MAINNET_GATEWAY_URL;
/** Self hosted live sample files, so every curl example below runs as written. */
const SAMPLE_SITE = IS_TESTNET ? "https://testnet.kasgate.app" : "https://kasgate.app";

const UTILITIES: { slug: string; title: string; body: string; query: string; params: string[] }[] = [
  {
    slug: "url-screenshot",
    title: "URL Screenshot and PDF Render",
    body: "Render a public web page as a PNG image or a PDF document.",
    query: "/p/url-screenshot?url=https://example.com&format=png&width=1280&height=800",
    params: [
      "url: the public page to render (required).",
      "format: png or pdf.",
      "width and height: viewport size in pixels.",
      "full_page=true: capture the full page instead of the viewport.",
    ],
  },
  {
    slug: "pdf-to-markdown",
    title: "PDF to Markdown and Table Extractor",
    body: "Download a public PDF and convert its text and tables to Markdown.",
    query: `/p/pdf-to-markdown?url=${SAMPLE_SITE}/sample.pdf&max_pages=25`,
    params: ["url: the public PDF to convert (required).", "max_pages: how many pages to read, up to 25 in this example."],
  },
  {
    slug: "domain-security",
    title: "Domain Security and TLS Audit",
    body: "Check a domain's TLS certificate expiry, issuer and SANs, its HTTP security headers, and its SPF and DMARC records.",
    query: "/p/domain-security?domain=kasgate.app",
    params: ["domain: the domain to audit (required).", "dkim_selector: optional selector to also check the DKIM record."],
  },
  {
    slug: "rss-to-json",
    title: "RSS and Atom Feed Normalizer",
    body: "Fetch a public RSS or Atom feed and return its items as normalized JSON.",
    query: `/p/rss-to-json?url=${SAMPLE_SITE}/feed.xml&limit=20`,
    params: ["url: the public feed URL (required).", "limit: the maximum number of items to return."],
  },
  {
    slug: "web-metadata",
    title: "Structured Metadata and Sitemap Extractor",
    body: "Extract OpenGraph tags, Twitter cards and JSON LD from a public page, plus the sitemap URLs when asked.",
    query: "/p/web-metadata?url=https://example.com&include_sitemap=true&max_sitemap_urls=50",
    params: [
      "url: the public page to inspect (required).",
      "include_sitemap=true: also return sitemap URLs.",
      "max_sitemap_urls: the maximum number of sitemap URLs to return.",
    ],
  },
];

export default function DirectoryDocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Directory categories and utility pack</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet Beta</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        The public{" "}
        <Link href="/directory" className="text-kas-400 hover:underline">
          directory
        </Link>{" "}
        groups endpoints into five categories. Each card shows a human readable category badge, and the category filters match older
        spellings such as &quot;market data&quot; to the same category.
      </p>

      <h2 id="categories" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">
        Directory categories
      </h2>
      <div className="mt-3 overflow-x-auto">
        <table className="w-full text-left text-sm text-zinc-400">
          <thead className="text-xs uppercase text-zinc-500">
            <tr>
              <th className="py-2 pr-4">Category</th>
              <th className="py-2 pr-4">Slug</th>
              <th className="py-2">Endpoints</th>
            </tr>
          </thead>
          <tbody>
            {DIRECTORY_CATEGORIES.map((c) => (
              <tr key={c.slug} className="border-t border-zinc-800" data-directory-category-row={c.slug}>
                <td className="py-2 pr-4 text-zinc-200">{c.label}</td>
                <td className="py-2 pr-4">
                  <code className="font-mono text-zinc-300">{c.slug}</code>
                </td>
                <td className="py-2">
                  <span className="flex flex-wrap gap-1.5">
                    {(DIRECTORY_CATEGORY_ENDPOINTS[c.slug] ?? []).map((slug) => (
                      <code key={slug} className="rounded border border-zinc-800 bg-zinc-950 px-1.5 font-mono text-xs text-zinc-300">
                        {slug}
                      </code>
                    ))}
                  </span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <h2 id="utility-pack" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">
        Self hosted utility pack
      </h2>
      <p className="mt-3 text-sm text-zinc-400">
        These utility endpoints are served by the KasGate gateway on {IS_TESTNET ? "Kaspa testnet-10" : "Kaspa mainnet"}. Like every paid
        endpoint, a request without payment gets HTTP 402 with the payment terms. The examples below show the exact query parameters.
      </p>
      <div className="mt-4 space-y-8">
        {UTILITIES.map((u) => (
          <section key={u.slug} id={u.slug} className="scroll-mt-20" data-utility-endpoint={u.slug}>
            <h3 className="text-base font-medium text-zinc-100">{u.title}</h3>
            <p className="mt-1 text-sm text-zinc-400">{u.body}</p>
            <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-zinc-400">
              {u.params.map((p) => (
                <li key={p}>
                  <code className="font-mono text-zinc-300">{p.split(":")[0]}</code>
                  {p.slice(p.indexOf(":"))}
                </li>
              ))}
            </ul>
            <div className="mt-3">
              <CodeBlock code={`curl -i "${GATEWAY}${u.query}"`} title="curl" />
            </div>
          </section>
        ))}
      </div>

      <section className="mt-8 rounded-xl border border-zinc-800 bg-zinc-950/60 p-5 space-y-2">
        <h2 className="text-base font-medium text-zinc-100">Kaspa L1 webhooks and pay per call APIs</h2>
        <p className="text-sm text-zinc-400">
          Under the <code className="font-mono text-zinc-200">kaspa</code> category, KasGate also serves pay per call Layer 1 endpoints (<code className="font-mono text-kas-300">/p/kaspa-utxos</code> and <code className="font-mono text-kas-300">/p/kaspa-tx-decode</code>{IS_TESTNET ? <>, plus <code className="font-mono text-amber-300">/p/kcc20-decode</code> on Testnet 10 only</> : null}) alongside real time Kaspa L1 UTXO webhooks.{" "}
          <Link href="/docs/kaspa-l1" className="text-kas-400 hover:underline">
            Read the Kaspa L1 webhooks and APIs guide
          </Link>
          .
        </p>
      </section>

      <p className="mt-10 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">
          Back to docs
        </Link>
      </p>
    </div>
  );
}
