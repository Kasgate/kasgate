import type { NextConfig } from "next";
import { edgeCacheHeaders } from "./lib/edge-cache";

const config: NextConfig = {
  output: "standalone",
  async rewrites() {
    return {
      beforeFiles: [{ source: "/icon.svg", destination: "/brand/kasgate-mark.svg" }],
    };
  },
  reactStrictMode: true,
  poweredByHeader: false,
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "X-Frame-Options", value: "DENY" },
          { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
          { key: "Strict-Transport-Security", value: "max-age=31536000; includeSubDomains" },
        ],
      },
      {
        // Docs pages negotiate on Accept (HTML or Markdown), so shared caches must key on it.
        source: "/docs",
        headers: [{ key: "Vary", value: "Accept" }],
      },
      {
        source: "/docs/:path*",
        headers: [{ key: "Vary", value: "Accept" }],
      },
      {
        // Fiat redirect routes: never send the originating page as a referrer to the external target.
        source: "/go/:path*",
        headers: [{ key: "Referrer-Policy", value: "no-referrer" }],
      },
      ...["/icon.svg", "/brand/kasgate-mark.svg"].map((source) => ({
        source,
        headers: [{ key: "Cache-Control", value: "public, max-age=0, must-revalidate" }],
      })),
      ...edgeCacheHeaders(),
    ];
  },
};

export default config;
