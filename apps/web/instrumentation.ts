/**
 * Next.js writes its own Vary header on rendered app pages (the RSC router headers), which replaces any Vary set by
 * next.config headers or middleware. Docs pages negotiate on Accept (HTML or Markdown), so shared caches must see
 * Accept in Vary on the HTML response too. This hook wraps the Node response header writers and adds Accept to Vary
 * for /docs and /docs/* responses whenever a later write would otherwise drop it.
 */

type HeaderValue = number | string | readonly string[];

interface MinimalResponse {
  req?: { url?: string };
  getHeader(name: string): HeaderValue | undefined;
}

interface HeaderWriter {
  (this: MinimalResponse, name: string, value: HeaderValue): unknown;
}

const PATCHED = Symbol.for("kasgate.docsVaryAcceptPatched");

function isDocsPath(url: string | undefined): boolean {
  if (!url) return false;
  const path = url.split("?")[0] ?? "";
  return path === "/docs" || path === "/docs/" || path.startsWith("/docs/");
}

function varyTokens(value: HeaderValue | undefined): string[] {
  if (value === undefined) return [];
  const parts = Array.isArray(value) ? value.map(String) : [String(value)];
  return parts
    .flatMap((part) => part.split(","))
    .map((token) => token.trim())
    .filter((token) => token.length > 0);
}

function withAccept(value: HeaderValue): string {
  const tokens = varyTokens(value);
  if (!tokens.some((token) => token.toLowerCase() === "accept")) tokens.push("Accept");
  return tokens.join(", ");
}

export async function register(): Promise<void> {
  if (process.env.NEXT_RUNTIME !== "nodejs") return;
  const http = (await import(/* webpackIgnore: true */ "node:http")) as typeof import("node:http");
  const proto = http.ServerResponse.prototype as unknown as Record<string | symbol, unknown>;
  if (proto[PATCHED]) return;
  proto[PATCHED] = true;

  for (const method of ["setHeader", "appendHeader"] as const) {
    const original = proto[method] as HeaderWriter | undefined;
    if (typeof original !== "function") continue;
    proto[method] = function (this: MinimalResponse, name: string, value: HeaderValue) {
      if (typeof name === "string" && name.toLowerCase() === "vary" && isDocsPath(this.req?.url)) {
        return original.call(this, name, withAccept(value));
      }
      return original.call(this, name, value);
    } satisfies HeaderWriter;
  }
}
