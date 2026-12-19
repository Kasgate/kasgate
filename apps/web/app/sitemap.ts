import type { MetadataRoute } from "next";
import { sitemapEntries } from "@/lib/seo";

export const dynamic = "force-static";

/** Public routes on kasgate.app; empty on the testnet-10 sandbox. */
export default function sitemap(): MetadataRoute.Sitemap {
  return sitemapEntries();
}
