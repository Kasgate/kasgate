import { describe, expect, it, vi } from "vitest";

// Simulate a runtime without node:http(s) (a browser or an edge worker).
vi.mock("node:http", () => {
  throw new Error("node:http is not available here");
});
vi.mock("node:https", () => {
  throw new Error("node:https is not available here");
});

const { KasGateClient } = await import("../src/client.js");
const { PrivateModeUnavailable } = await import("../src/errors.js");
const { nodeHttpFetch } = await import("../src/private402-transport.js");
const { PAYER_KEY } = await import("./helpers.js");

describe("privateMode without node:http", () => {
  it("raises PrivateModeUnavailable for a private GET and sends nothing when no GET-body fetch is given", async () => {
    const fetchSpy = vi.fn(globalThis.fetch);
    vi.stubGlobal("fetch", fetchSpy);
    try {
      const client = new KasGateClient(PAYER_KEY, { useFreeTrials: false, privateMode: true });
      const err = await client.get("https://gateway.test/p/demo").catch((e: unknown) => e);
      expect(err).toBeInstanceOf(PrivateModeUnavailable);
      expect(String((err as Error).message)).toContain("node:http");
      expect(fetchSpy).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("nodeHttpFetch itself raises PrivateModeUnavailable", async () => {
    await expect(nodeHttpFetch("http://127.0.0.1:1/p/demo", { method: "GET" })).rejects.toBeInstanceOf(PrivateModeUnavailable);
    await expect(nodeHttpFetch("https://127.0.0.1:1/p/demo", { method: "GET" })).rejects.toBeInstanceOf(PrivateModeUnavailable);
  });
});
