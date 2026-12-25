import type { NextRequest } from "next/server";
import { NextResponse } from "next/server";
import { normalizeDocPath, prefersMarkdown } from "@/lib/docs-markdown";

export function middleware(request: NextRequest) {
  const { pathname } = request.nextUrl;
  const method = request.method.toUpperCase();

  if (method !== "GET" && method !== "HEAD") {
    return NextResponse.next();
  }

  // Explicit .md endpoints (/docs.md, /docs/<slug>.md)
  if (pathname === "/docs.md" || (pathname.startsWith("/docs/") && pathname.endsWith(".md"))) {
    const url = request.nextUrl.clone();
    url.pathname = "/api/docs-markdown";
    url.search = "?path=" + encodeURIComponent(pathname);
    return NextResponse.rewrite(url);
  }

  // Content negotiation: Accept: text/markdown on /docs or /docs/<slug>
  if ((pathname === "/docs" || pathname.startsWith("/docs/")) && prefersMarkdown(request.headers.get("accept"))) {
    const normalized = normalizeDocPath(pathname);
    if (normalized) {
      const url = request.nextUrl.clone();
      url.pathname = "/api/docs-markdown";
      url.search = "?path=" + encodeURIComponent(normalized);
      return NextResponse.rewrite(url);
    }
  }

  const response = NextResponse.next();
  response.headers.append("Vary", "Accept");
  return response;
}

export const config = {
  matcher: ["/docs", "/docs.md", "/docs/:path*"],
};
