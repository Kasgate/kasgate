import type { NextRequest } from "next/server";
import { docsMarkdownResponse, getDocMarkdown } from "@/lib/docs-markdown";

export const dynamic = "force-dynamic";

export function GET(request: NextRequest): Response {
  // A missing or unknown path is a 404; never fall back to the /docs index.
  const path = request.nextUrl.searchParams.get("path");
  return docsMarkdownResponse(path ? getDocMarkdown(path) : null);
}
