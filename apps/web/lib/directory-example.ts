import { IS_TESTNET } from "./config";
import type { DirectoryEntry } from "./types";

const MAINNET_SITE = "https://kasgate.app";
const TESTNET_SITE = "https://testnet.kasgate.app";

const MAINNET_SAMPLE_ADDRESS = "kaspa:pzef8e0msgwqg9ez225j3mrk33zwvmqs2gndugwhqwmk9p465je8ggjzpj9u5";
const TESTNET_SAMPLE_ADDRESS = "kaspatest:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en";
const MAINNET_SAMPLE_TXID = "1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8";
const TESTNET_SAMPLE_TXID = "<64_hex_tx_id>";
const STALE_TESTNET_SAMPLE_TXID = "8fef557fe91e58dc50046b195f599526d1073a16b341edb216494f4f8515e6e8";

/**
 * Resolves a working example URL for a directory card: prefers gateway-supplied item.example_url when valid,
 * otherwise constructs a network-aware working sample URL for known slugs or falls back to proxy_url.
 */
export function resolveDirectoryExampleUrl(entry: Pick<DirectoryEntry, "slug" | "proxy_url" | "example_url">, isTestnet: boolean = IS_TESTNET): string {
  const raw = entry.example_url?.trim();
  if (raw && (raw.startsWith("https://") || raw.startsWith("http://"))) {
    if (
      isTestnet &&
      (entry.slug === "kaspa-tx" || entry.slug === "kaspa-tx-decode" || entry.slug === "kcc20-decode") &&
      raw.includes(STALE_TESTNET_SAMPLE_TXID)
    ) {
      return raw.replace(STALE_TESTNET_SAMPLE_TXID, TESTNET_SAMPLE_TXID);
    }
    return raw;
  }
  const base = entry.proxy_url.replace(/\/+$/, "");
  const sampleSite = isTestnet ? TESTNET_SITE : MAINNET_SITE;
  switch (entry.slug) {
    case "url-screenshot":
      return base + "?url=https://example.com&format=png&width=1280&height=800";
    case "pdf-to-markdown":
      return base + "?url=" + sampleSite + "/sample.pdf&max_pages=25";
    case "domain-security":
      return base + "?domain=kasgate.app";
    case "rss-to-json":
      return base + "?url=" + sampleSite + "/feed.xml&limit=20";
    case "web-metadata":
      return base + "?url=https://example.com&include_sitemap=true&max_sitemap_urls=50";
    case "kaspa-utxos":
      return base + "?address=" + (isTestnet ? TESTNET_SAMPLE_ADDRESS : MAINNET_SAMPLE_ADDRESS);
    case "kaspa-tx-decode":
      return base + "?tx_id=" + (isTestnet ? TESTNET_SAMPLE_TXID : MAINNET_SAMPLE_TXID);
    default:
      return entry.proxy_url;
  }
}
