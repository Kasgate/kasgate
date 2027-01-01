import { IS_TESTNET } from "./config";
import {
  MAINNET_GATEWAY_URL,
  MAINNET_SITE_URL,
  TESTNET_GATEWAY_URL,
  TESTNET_SITE_URL,
} from "./seo";

/**
 * AI agent discovery documents:
 *   /.well-known/ai-catalog.json      (AI Catalog, served at the well known discovery URI)
 *   /.well-known/mcp/server-card.json (MCP server card for @kasgate/mcp-server)
 * Both are network aware: each host describes the network it serves.
 */

export const AI_CATALOG_PATH = "/.well-known/ai-catalog.json";
export const MCP_SERVER_CARD_PATH = "/.well-known/mcp/server-card.json";
export const AGENT_FRAMEWORK_EXAMPLE_URL = "https://github.com/Kasgate/kasgate#agent-framework-example";
export const KASGATE_REPOSITORY_URL = "https://github.com/Kasgate/kasgate";
export const MCP_GLAMA_URL = "https://glama.ai/mcp/servers/Kasgate/kasgate";
export const MCP_NPM_URL = "https://www.npmjs.com/package/@kasgate/mcp-server";
export const MCP_SERVER_NAME = "app.kasgate/mcp-server";
export const MCP_PACKAGE_NAME = "@kasgate/mcp-server";
export const MCP_SERVER_VERSION = "0.1.7";

export const AI_DISCOVERY_CONTENT_TYPE = "application/json; charset=utf-8";
export const AI_DISCOVERY_CACHE_CONTROL = "public, max-age=300, s-maxage=300";

export const AI_DISCOVERY_HEADERS: Readonly<Record<string, string>> = {
  "Content-Type": AI_DISCOVERY_CONTENT_TYPE,
  "Cache-Control": AI_DISCOVERY_CACHE_CONTROL,
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
  "X-Content-Type-Options": "nosniff",
};

/** Tools documented for the KasGate MCP server on /docs/mcp. */
export const MCP_DOCUMENTED_TOOLS: readonly { name: string; description: string }[] = [
  {
    name: "list_directory",
    description: "List public paid endpoints from the KasGate directory with pricing in KAS and sompi.",
  },
  {
    name: "quote_endpoint",
    description: "Quote the current price, supported payment rails, and local spend policy for an endpoint without paying.",
  },
  {
    name: "call_paid_endpoint",
    description: "Call a KasGate paid endpoint through the fail closed Agent Wallet guardrails.",
  },
  {
    name: "wallet_status",
    description: "Return the Agent Wallet public Kaspa address, network, balance, active spend caps, and seller allowlist.",
  },
  {
    name: "budget_status",
    description: "Return the active agent budget: effective per call and daily spend caps, spend committed today, reserved spend, and remaining daily budget.",
  },
  {
    name: "pay_invoice_with_kas",
    description: "Quote, pay, or track an external invoice with KAS within local spending limits. The wallet owner must enable this tool locally.",
  },
];

interface DiscoveryEnv {
  isTestnet: boolean;
  site: string;
  gateway: string;
  network: string;
  networkName: string;
}

function discoveryEnv(isTestnet: boolean): DiscoveryEnv {
  return {
    isTestnet,
    site: isTestnet ? TESTNET_SITE_URL : MAINNET_SITE_URL,
    gateway: isTestnet ? TESTNET_GATEWAY_URL : MAINNET_GATEWAY_URL,
    network: isTestnet ? "kaspa:testnet-10" : "kaspa:mainnet",
    networkName: isTestnet ? "Kaspa Testnet 10" : "Kaspa Mainnet",
  };
}

function links(env: DiscoveryEnv): Record<string, string> {
  return {
    website: env.site,
    gateway: env.gateway,
    docs: env.site + "/docs",
    mcpDocs: env.site + "/docs/mcp",
    llmsTxt: env.site + "/llms.txt",
    llmsFullTxt: env.site + "/llms-full.txt",
    aiCatalog: env.site + AI_CATALOG_PATH,
    mcpServerCard: env.site + MCP_SERVER_CARD_PATH,
    repository: KASGATE_REPOSITORY_URL,
    glama: MCP_GLAMA_URL,
    npm: MCP_NPM_URL,
    agentFrameworkExample: AGENT_FRAMEWORK_EXAMPLE_URL,
  };
}

function networks(): Record<string, unknown> {
  return {
    mainnet: {
      network: "kaspa:mainnet",
      website: MAINNET_SITE_URL,
      gateway: MAINNET_GATEWAY_URL,
      mcpServerCard: MAINNET_SITE_URL + MCP_SERVER_CARD_PATH,
      aiCatalog: MAINNET_SITE_URL + AI_CATALOG_PATH,
    },
    testnet10: {
      network: "kaspa:testnet-10",
      website: TESTNET_SITE_URL,
      gateway: TESTNET_GATEWAY_URL,
      mcpServerCard: TESTNET_SITE_URL + MCP_SERVER_CARD_PATH,
      aiCatalog: TESTNET_SITE_URL + AI_CATALOG_PATH,
    },
  };
}

const NON_CUSTODIAL_MODEL =
  "Non custodial: the local Agent Wallet signs payments on the user's own machine, the private key never leaves that machine, and KasGate never holds user funds. Local key and environment configuration is optional.";

/** AI Catalog document for /.well-known/ai-catalog.json. */
export function aiCatalog(isTestnet: boolean = IS_TESTNET): Record<string, unknown> {
  const env = discoveryEnv(isTestnet);
  const l = links(env);
  return {
    specVersion: "0.9",
    host: {
      displayName: "KasGate",
      identifier: env.isTestnet ? "testnet.kasgate.app" : "kasgate.app",
      documentationUrl: env.site + "/docs",
    },
    entries: [
      {
        identifier: "urn:air:kasgate.app:mcp:mcp-server",
        displayName: "KasGate MCP Server",
        type: "application/mcp-server-card+json",
        url: l.mcpServerCard,
        version: MCP_SERVER_VERSION,
        description:
          "MCP server and local Kaspa Agent Wallet for KasGate HTTP 402 pay per call APIs. Runs over stdio with npx -y @kasgate/mcp-server.",
        tags: ["mcp", "kaspa", "payments", "http 402"],
      },
    ],
    extensions: {
      "app.kasgate/discovery": {
        name: "KasGate",
        description:
          "Non custodial Kaspa payments for merchants, APIs and autonomous agents: KasGate Pay checkout and GateKeeper HTTP 402 pay per call APIs.",
        activeNetwork: env.network,
        activeNetworkName: env.networkName,
        mcpServer: {
          name: MCP_SERVER_NAME,
          package: MCP_PACKAGE_NAME,
          version: MCP_SERVER_VERSION,
          transport: "stdio",
          install: "npx -y @kasgate/mcp-server",
        },
        links: l,
        networks: networks(),
      },
    },
  };
}

/** MCP server card for /.well-known/mcp/server-card.json. */
export function mcpServerCard(isTestnet: boolean = IS_TESTNET): Record<string, unknown> {
  const env = discoveryEnv(isTestnet);
  const l = links(env);
  return {
    $schema: "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json",
    name: MCP_SERVER_NAME,
    title: "KasGate MCP Server",
    description: "MCP server and local Kaspa Agent Wallet for KasGate HTTP 402 pay per call APIs.",
    version: MCP_SERVER_VERSION,
    websiteUrl: l.mcpDocs,
    repository: {
      url: KASGATE_REPOSITORY_URL,
      source: "github",
      subfolder: "packages/mcp-server-node",
    },
    packages: [
      {
        registryType: "npm",
        registryBaseUrl: "https://registry.npmjs.org",
        identifier: MCP_PACKAGE_NAME,
        version: MCP_SERVER_VERSION,
        runtimeHint: "npx",
        runtimeArguments: [{ type: "positional", value: "-y" }],
        transport: { type: "stdio" },
      },
    ],
    transport: {
      type: "stdio",
      command: "npx",
      args: ["-y", "@kasgate/mcp-server"],
      invocation: "npx -y @kasgate/mcp-server",
    },
    tools: MCP_DOCUMENTED_TOOLS,
    authentication: {
      required: false,
      type: "none",
      model: "non custodial",
      description: NON_CUSTODIAL_MODEL,
    },
    activeNetwork: env.network,
    activeNetworkName: env.networkName,
    links: l,
    networks: networks(),
  };
}

function jsonResponse(body: Record<string, unknown>): Response {
  return new Response(JSON.stringify(body, null, 2) + "\n", {
    status: 200,
    headers: { ...AI_DISCOVERY_HEADERS },
  });
}

export function aiCatalogResponse(isTestnet: boolean = IS_TESTNET): Response {
  return jsonResponse(aiCatalog(isTestnet));
}

export function mcpServerCardResponse(isTestnet: boolean = IS_TESTNET): Response {
  return jsonResponse(mcpServerCard(isTestnet));
}

/** CORS preflight for the discovery documents. */
export function aiDiscoveryOptionsResponse(): Response {
  return new Response(null, {
    status: 204,
    headers: {
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
      "Access-Control-Allow-Headers": "Accept, Content-Type",
      "Cache-Control": AI_DISCOVERY_CACHE_CONTROL,
    },
  });
}
