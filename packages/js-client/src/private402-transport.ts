/**
 * GET with a body over node:http(s), for kasgate-private-402-v1.
 *
 * The contract sends an envelope even for a GET without a body, so the seller
 * always receives the buyer's epk. WHATWG fetch refuses a GET body, so the
 * client sends private GETs through this FetchLike when no custom fetch is set.
 * Errors mirror fetch: a network failure rejects with a TypeError, an abort with
 * the signal's reason. It never follows redirects (a 3xx is returned as is).
 * Outside a runtime with node:http it raises PrivateModeUnavailable.
 */

import type { IncomingMessage } from "node:http";
import { PrivateModeUnavailable } from "./errors.js";

type HttpModule = typeof import("node:http");

let available: Promise<boolean> | undefined;

/** Whether node:http can be loaded here (Node, Bun, Deno with node compat). Cached. */
export function nodeHttpAvailable(): Promise<boolean> {
  available ??= import("node:http").then(
    () => true,
    () => false,
  );
  return available;
}

async function loadTransport(protocol: string): Promise<HttpModule> {
  try {
    return protocol === "https:" ? ((await import("node:https")) as unknown as HttpModule) : await import("node:http");
  } catch {
    throw new PrivateModeUnavailable(
      "a private GET needs node:http(s) or a custom fetch that can send a GET body; this runtime has neither",
    );
  }
}

const NULL_BODY_STATUS = new Set([101, 103, 204, 205, 304]);

function abortReason(signal: AbortSignal): unknown {
  return signal.reason ?? new DOMException("The operation was aborted", "AbortError");
}

export async function nodeHttpFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const url = new URL(input);
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new TypeError("only http: and https: URLs are supported");
  }
  const signal = init.signal ?? undefined;
  if (signal?.aborted) throw abortReason(signal);
  const body = init.body;
  let bytes: Uint8Array | undefined;
  if (body === undefined || body === null) bytes = undefined;
  else if (typeof body === "string") bytes = new TextEncoder().encode(body);
  else if (body instanceof Uint8Array) bytes = body;
  else throw new TypeError("nodeHttpFetch sends only string or Uint8Array bodies");
  const headers: Record<string, string> = {};
  new Headers(init.headers).forEach((value, key) => {
    headers[key] = value;
  });
  if (bytes !== undefined) headers["content-length"] = String(bytes.length);
  const transport = await loadTransport(url.protocol);
  return new Promise<Response>((resolve, reject) => {
    let settled = false;
    const fail = (err: unknown) => {
      if (settled) return;
      settled = true;
      signal?.removeEventListener("abort", onAbort);
      reject(err);
    };
    const onAbort = () => {
      request.destroy();
      fail(abortReason(signal!));
    };
    const request = transport.request(
      url,
      { method: init.method ?? "GET", headers },
      (res: IncomingMessage) => {
        const chunks: Uint8Array[] = [];
        res.on("data", (chunk: Uint8Array) => chunks.push(new Uint8Array(chunk)));
        res.on("error", (err) => fail(new TypeError("fetch failed", { cause: err })));
        res.on("end", () => {
          if (settled) return;
          settled = true;
          signal?.removeEventListener("abort", onAbort);
          const size = chunks.reduce((n, c) => n + c.length, 0);
          const all = new Uint8Array(size);
          let offset = 0;
          for (const chunk of chunks) {
            all.set(chunk, offset);
            offset += chunk.length;
          }
          const out = new Headers();
          for (let i = 0; i + 1 < res.rawHeaders.length; i += 2) out.append(res.rawHeaders[i]!, res.rawHeaders[i + 1]!);
          const status = res.statusCode ?? 0;
          if (status < 200 || status > 599) {
            reject(new TypeError(`fetch failed: unsupported HTTP status ${status}`));
            return;
          }
          resolve(new Response(NULL_BODY_STATUS.has(status) ? null : all, { status, headers: out }));
        });
      },
    );
    request.on("error", (err) => fail(new TypeError("fetch failed", { cause: err })));
    signal?.addEventListener("abort", onAbort, { once: true });
    request.end(bytes);
  });
}
