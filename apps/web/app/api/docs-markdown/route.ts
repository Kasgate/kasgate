import type { NextRequest } from "next/server";
import { getDocMarkdown } from "@/lib/docs-markdown";

export const dynamic = "force-dynamic";

export function GET(request: NextRequest): Response {
  const path = request.nextUrl.searchParams.get("path") ?? "/docs";
  const markdown = getDocMarkdown(path);
  if (!markdown) {
    return new Response("Not Found\n", {
      status: 404,
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
      },
    });
  }
  return new Response(markdown, {
    status: 200,
    headers: {
      "Content-Type": "text/markdown; charset=utf-8",
      "Cache-Control": "public, max-age=300, stale-while-revalidate=600",
      Vary: "Accept",
      "X-Content-Type-Options": "nosniff",
    },
  });
}
