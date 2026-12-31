import { getDocMarkdown } from "@/lib/docs-markdown";

export const dynamic = "force-static";

export function GET(): Response {
  const markdown = getDocMarkdown("/docs") ?? "";
  return new Response(markdown, {
    status: 200,
    headers: {
      "Content-Type": "text/markdown; charset=utf-8",
      "Cache-Control": "public, max-age=300, s-maxage=300, stale-while-revalidate=600",
      Vary: "Accept",
      "X-Content-Type-Options": "nosniff",
      "X-Robots-Tag": "noindex",
    },
  });
}
