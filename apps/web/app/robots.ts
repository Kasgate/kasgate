import type { MetadataRoute } from "next";
import { robotsRules } from "@/lib/seo";

export const dynamic = "force-static";

/** Mainnet: allow public pages, disallow account/API paths, advertise the sitemap. Testnet: disallow everything. */
export default function robots(): MetadataRoute.Robots {
  return robotsRules();
}
