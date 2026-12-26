import fs from "node:fs";
import { describe, expect, it } from "vitest";
import { SERVER_VERSION } from "../src/types.js";

const readJson = (url: URL): any => JSON.parse(fs.readFileSync(url, "utf8"));

const pkg = readJson(new URL("../package.json", import.meta.url));
const lock = readJson(new URL("../package-lock.json", import.meta.url));
const server = readJson(new URL("../server.json", import.meta.url));
const glama = readJson(new URL("../../../glama.json", import.meta.url));
const mcpConfig = readJson(new URL("../../../.mcp.json", import.meta.url));

const DASHES = /[\u2013\u2014]/;
const SECRET_PATTERNS = [/kgb_[A-Za-z0-9]/, /\b[0-9a-fA-F]{64}\b/, /gh[pousr]_[A-Za-z0-9]/, /npm_[A-Za-z0-9]/];

describe("MCP registry metadata for 0.1.4", () => {
  it("keeps every version constant in sync at 0.1.4", () => {
    expect(pkg.version).toBe("0.1.4");
    expect(server.version).toBe(pkg.version);
    expect(server.packages[0].version).toBe(pkg.version);
    expect(SERVER_VERSION).toBe(pkg.version);
    expect(lock.version).toBe(pkg.version);
    expect(lock.packages[""].version).toBe(pkg.version);
  });

  it("declares the registry name in package.json and server.json", () => {
    expect(pkg.mcpName).toBe("app.kasgate/mcp-server");
    expect(server.name).toBe(pkg.mcpName);
    expect(server.$schema).toBe("https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json");
    expect(server.title).toBe("KasGate MCP Server");
  });

  it("uses a short, dash free description", () => {
    expect(server.description).toBe("MCP server and Kaspa agent wallet for KasGate HTTP 402 and MPP endpoints.");
    expect(server.description.length).toBeLessThanOrEqual(100);
    expect(server.description).not.toMatch(DASHES);
  });

  it("points at the npm package over stdio and the GitHub source folder", () => {
    const p = server.packages[0];
    expect(p.registryType).toBe("npm");
    expect(p.identifier).toBe("@kasgate/mcp-server");
    expect(p.transport).toEqual({ type: "stdio" });
    expect(server.repository).toEqual({
      url: "https://github.com/Kasgate/kasgate",
      source: "github",
      subfolder: "packages/mcp-server-node",
    });
  });

  it("lists only real, optional environment variables read by src", () => {
    const envVars = server.packages[0].environmentVariables as Array<Record<string, unknown>>;
    const names = envVars.map((e) => e.name as string);
    expect(new Set(names).size).toBe(names.length);
    for (const expected of [
      "KASGATE_GATEWAY_URL",
      "KASGATE_NETWORK",
      "KASGATE_PRIVATE_KEY",
      "KASGATE_AGENT_BUDGET_KEY",
      "KASGATE_MAX_PER_CALL_KAS",
      "KASGATE_DAILY_LIMIT_KAS",
    ]) {
      expect(names).toContain(expected);
    }
    const srcDir = new URL("../src/", import.meta.url);
    const srcText = fs
      .readdirSync(srcDir)
      .filter((f) => f.endsWith(".ts"))
      .map((f) => fs.readFileSync(new URL(f, srcDir), "utf8"))
      .join("\n");
    for (const e of envVars) {
      expect(srcText).toMatch(new RegExp(`env\\.${e.name}\\b`));
      expect(e.isRequired).toBe(false);
      expect(e).not.toHaveProperty("value");
    }
    for (const secret of ["KASGATE_PRIVATE_KEY", "KASGATE_AGENT_BUDGET_KEY"]) {
      expect(envVars.find((e) => e.name === secret)?.isSecret).toBe(true);
    }
  });

  it("keeps the bin entry and ships server.json in the npm package", () => {
    expect(pkg.bin["kasgate-mcp"]).toBe("dist/cli.js");
    expect(pkg.files).toContain("server.json");
  });

  it("ships root glama.json and .mcp.json with expected fields and no secrets", () => {
    expect(glama).toEqual({
      $schema: "https://glama.ai/mcp/schemas/server.json",
      maintainers: ["kfryster420-afk"],
    });
    expect(mcpConfig).toEqual({
      mcpServers: { kasgate: { command: "npx", args: ["-y", "@kasgate/mcp-server@latest"] } },
    });
    for (const file of ["../../../glama.json", "../../../.mcp.json", "../server.json"]) {
      const text = fs.readFileSync(new URL(file, import.meta.url), "utf8");
      expect(text.endsWith("\n")).toBe(true);
      expect(text).not.toMatch(DASHES);
      for (const pattern of SECRET_PATTERNS) {
        expect(text).not.toMatch(pattern);
      }
    }
  });
});
