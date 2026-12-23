/** Copy paste MCP client configs for the KasGate agent wallet MCP server (/docs/mcp). Pure module, unit tested. */
import { MAINNET_GATEWAY_URL, TESTNET_GATEWAY_URL } from "./seo";

export type McpNetwork = "testnet" | "mainnet";
export type McpClient = "claude" | "cursor" | "chatgpt";

export const MCP_CLIENTS: readonly { id: McpClient; label: string; file: string; where: string }[] = [
  { id: "claude", label: "Claude Desktop", file: "claude_desktop_config.json", where: "Open Claude Desktop settings, go to Developer, choose Edit Config, and paste this file." },
  { id: "cursor", label: "Cursor", file: ".cursor/mcp.json", where: "Save this as .cursor/mcp.json in your project, or in your home folder for every project." },
  { id: "chatgpt", label: "ChatGPT", file: "ChatGPT desktop MCP settings", where: "In the ChatGPT desktop app, turn on developer mode in settings, add a new MCP server that runs locally over stdio, and use this command and environment." },
];

export const MCP_DEFAULT_ENV = {
  maxPerPaymentKas: "1",
  dailyCapKas: "10",
  allowedSlugs: "weather-forecast-api",
} as const;

export function mcpNetworkId(network: McpNetwork): string {
  return network === "testnet" ? "kaspa:testnet-10" : "kaspa:mainnet";
}

export function mcpGatewayUrl(network: McpNetwork): string {
  return network === "testnet" ? TESTNET_GATEWAY_URL : MAINNET_GATEWAY_URL;
}

export function mcpEnv(network: McpNetwork): Record<string, string> {
  return {
    KASGATE_NETWORK: mcpNetworkId(network),
    KASGATE_GATEWAY_URL: mcpGatewayUrl(network),
    KASGATE_MAX_PER_PAYMENT_KAS: MCP_DEFAULT_ENV.maxPerPaymentKas,
    KASGATE_DAILY_CAP_KAS: MCP_DEFAULT_ENV.dailyCapKas,
    KASGATE_ALLOWED_SLUGS: MCP_DEFAULT_ENV.allowedSlugs,
  };
}

/** JSON config shared by Claude Desktop and Cursor (mcpServers map). */
export function mcpJsonConfig(network: McpNetwork): string {
  return JSON.stringify({ mcpServers: { kasgate: { command: "npx", args: ["-y", "@kasgate/mcp-server"], env: mcpEnv(network) } } }, null, 2);
}

/** ChatGPT desktop: the stdio command plus environment, written as copy paste lines. */
export function mcpChatGptConfig(network: McpNetwork): string {
  const env = mcpEnv(network);
  return ["Command: npx", "Arguments: -y @kasgate/mcp-server", "Environment:", ...Object.entries(env).map(([k, v]) => `  ${k}=${v}`)].join("\n");
}

export function mcpClientConfig(client: McpClient, network: McpNetwork): string {
  return client === "chatgpt" ? mcpChatGptConfig(network) : mcpJsonConfig(network);
}
