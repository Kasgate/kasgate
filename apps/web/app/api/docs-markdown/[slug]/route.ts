import { docsMarkdownResponse, getDocMarkdownForSlug } from "@/lib/docs-markdown";

export const dynamic = "force-dynamic";

/**
 * Serves the Markdown version of one docs page by path segment.
 * "index" maps to /docs; any other slug maps to /docs/<slug> and must be allowlisted.
 */
export async function GET(
  _request: Request,
  context: { params: Promise<{ slug: string }> },
): Promise<Response> {
  const { slug } = await context.params;
  return docsMarkdownResponse(getDocMarkdownForSlug(slug));
}
