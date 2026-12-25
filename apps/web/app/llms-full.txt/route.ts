import { llmsFullTxt } from "@/lib/docs-markdown";

export const dynamic = "force-static";

export function GET(): Response {
  return new Response(llmsFullTxt(), {
    status: 200,
    headers: {
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "public, max-age=300, s-maxage=300",
      "X-Content-Type-Options": "nosniff",
    },
  });
}
