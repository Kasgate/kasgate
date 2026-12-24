/**
 * Directory category normalization.
 *
 * The gateway publishes five canonical category slugs. Older gateways or seller typed values may use
 * spaces, underscores, "&" or different casing (for example "market data" or "Network & Security").
 * Every variant is folded to one canonical slug so the directory never shows duplicate filters.
 */

export interface DirectoryCategory {
  slug: string;
  label: string;
}

/** The five canonical directory categories, in display order. */
export const DIRECTORY_CATEGORIES: readonly DirectoryCategory[] = [
  { slug: "kaspa", label: "Kaspa" },
  { slug: "market-data", label: "Market Data" },
  { slug: "web-tools", label: "Web Tools" },
  { slug: "network-security", label: "Network & Security" },
  { slug: "utilities", label: "Utilities" },
];

/** Official self hosted endpoints grouped by canonical category. */
export const DIRECTORY_CATEGORY_ENDPOINTS: Readonly<Record<string, readonly string[]>> = {
  kaspa: ["gatekeeper", "kaspa-network", "kaspa-address", "kaspa-tx"],
  "market-data": ["kas-price", "crypto-prices"],
  "web-tools": ["url-to-markdown", "url-screenshot", "pdf-to-markdown", "rss-to-json", "web-metadata"],
  "network-security": ["dns-whois", "domain-security"],
  utilities: ["weather"],
};

const CANONICAL_LABELS = new Map(DIRECTORY_CATEGORIES.map((c) => [c.slug, c.label]));
const CANONICAL_ORDER = new Map(DIRECTORY_CATEGORIES.map((c, i) => [c.slug, i]));

/**
 * Fold a raw category into a slug: lowercase, trim, turn "&" into "and", and join runs of spaces,
 * underscores and hyphens with a single hyphen. Returns null for empty or non string values.
 */
export function normalizeCategorySlug(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const slug = raw
    .trim()
    .toLowerCase()
    .replace(/&/g, " and ")
    .replace(/[\s_\-]+/g, "-")
    .replace(/^-+|-+$/g, "");
  if (!slug) return null;
  if (slug === "network-and-security") return "network-security";
  return slug;
}

/** Human readable label for a category. Unknown categories are title cased word by word. */
export function categoryLabel(raw: unknown): string {
  const slug = normalizeCategorySlug(raw);
  if (slug === null) return "";
  const known = CANONICAL_LABELS.get(slug);
  if (known) return known;
  return slug
    .split("-")
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}

/** True when an entry category belongs to the selected canonical slug ("all" matches everything). */
export function categoryMatches(entryCategory: unknown, selectedSlug: string): boolean {
  if (selectedSlug === "all") return true;
  return normalizeCategorySlug(entryCategory) === selectedSlug;
}

/**
 * Distinct categories present in a list, as { slug, label }. The five canonical categories come first in
 * their fixed order, followed by any other category sorted alphabetically by label.
 */
export function listDirectoryCategories(raws: Iterable<unknown>): DirectoryCategory[] {
  const seen = new Map<string, string>();
  for (const raw of raws) {
    const slug = normalizeCategorySlug(raw);
    if (slug !== null && !seen.has(slug)) seen.set(slug, categoryLabel(raw));
  }
  return [...seen.entries()]
    .map(([slug, label]) => ({ slug, label }))
    .sort((a, b) => {
      const ai = CANONICAL_ORDER.get(a.slug);
      const bi = CANONICAL_ORDER.get(b.slug);
      if (ai !== undefined && bi !== undefined) return ai - bi;
      if (ai !== undefined) return -1;
      if (bi !== undefined) return 1;
      return a.label.localeCompare(b.label, "en");
    });
}
