import type { NextRequest } from "next/server";
import { NextResponse } from "next/server";
import { prefersMarkdown } from "@/lib/docs-markdown";

const SLUG_RE = /^[a-z0-9-]+$/;

/**
 * Rewrites to the dynamic path route /api/docs-markdown/<slug> WITHOUT any query string.
 * Next.js standalone production drops the query string on middleware rewrites, so the
 * slug must travel in the path itself.
 */
function rewriteToMarkdown(request: NextRequest, slug: string): NextResponse {
  const url = request.nextUrl.clone();
  url.pathname = "/api/docs-markdown/" + slug;
  url.search = "";
  const response = NextResponse.rewrite(url);
  response.headers.set("Vary", "Accept");
  return response;
}

function markdownNotFound(): NextResponse {
  return new NextResponse("Not Found", {
    status: 404,
    headers: {
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "no-store",
      Vary: "Accept",
    },
  });
}

export function middleware(request: NextRequest) {
  const { pathname } = request.nextUrl;
  const method = request.method.toUpperCase();

  if (method !== "GET" && method !== "HEAD") {
    return NextResponse.next();
  }

  // Explicit .md endpoints (/docs.md, /docs/<slug>.md)
  if (pathname === "/docs.md" || pathname === "/docs.md/") {
    return rewriteToMarkdown(request, "index");
  }
  if (pathname.startsWith("/docs/") && pathname.endsWith(".md")) {
    const slug = pathname.slice("/docs/".length, -".md".length);
    if (SLUG_RE.test(slug)) {
      return rewriteToMarkdown(request, slug);
    }
    // Unknown shapes, nested segments, and traversal attempts never reach a docs page.
    return markdownNotFound();
  }

  // Content negotiation: Accept: text/markdown on /docs or /docs/<slug>
  if ((pathname === "/docs" || pathname.startsWith("/docs/")) && prefersMarkdown(request.headers.get("accept"))) {
    const trimmed = pathname.length > "/docs".length ? pathname.replace(/\/+$/, "") : pathname;
    if (trimmed === "/docs") {
      return rewriteToMarkdown(request, "index");
    }
    const slug = trimmed.slice("/docs/".length);
    if (SLUG_RE.test(slug)) {
      return rewriteToMarkdown(request, slug);
    }
  }

  const response = NextResponse.next();
  response.headers.append("Vary", "Accept");
  return response;
}

export const config = {
  matcher: ["/docs", "/docs.md", "/docs/:path*"],
};
