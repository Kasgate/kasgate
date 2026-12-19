import { serializeJsonLd } from "@/lib/seo";

/** Inline JSON-LD structured data. Renders nothing visible. */
export function JsonLd({ data }: { data: unknown | readonly unknown[] }) {
  const items = Array.isArray(data) ? data : [data];
  return (
    <>
      {items.map((item, i) => (
        <script key={i} type="application/ld+json" dangerouslySetInnerHTML={{ __html: serializeJsonLd(item) }} />
      ))}
    </>
  );
}
