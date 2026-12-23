/** Planned commands and MCP config for scoped agent sub keys (/docs/agent-keys). Pure module, unit tested. */
import { mcpNetworkId, type McpNetwork } from "./mcp-docs";

export const AGENT_KEY_EXAMPLE_ID = "agent_research_bot";

/** Network aware create command, matching the bare network names used by the MCP server. */
export function agentKeyCreateCommand(network: McpNetwork): string {
  return (
    "kasgate-mcp agent-key create --label research-bot --max-per-payment 1 --daily-cap 10 --expires-in 7d --allowed-slugs weather,kaspa-network --network " +
    mcpNetworkId(network)
  );
}

export const AGENT_KEY_LIST_COMMAND = "kasgate-mcp agent-key list";
export const AGENT_KEY_REVOKE_COMMAND = "kasgate-mcp agent-key revoke <id>";
export const AGENT_KEY_SERVE_COMMAND = "kasgate-mcp serve --agent-key <id>";

export const LEDGER_EXPORT_COMMANDS = ["kasgate-mcp ledger export --format csv", "kasgate-mcp ledger export --format json"].join("\n");

/** MCP client config that runs the server with one scoped agent sub key. */
export function agentKeyMcpConfig(network: McpNetwork): string {
  return JSON.stringify(
    {
      mcpServers: {
        kasgate: {
          command: "npx",
          args: ["-y", "@kasgate/mcp-server", "serve", "--agent-key", AGENT_KEY_EXAMPLE_ID],
          env: {
            KASGATE_AGENT_KEY_ID: AGENT_KEY_EXAMPLE_ID,
            KASGATE_NETWORK: mcpNetworkId(network),
          },
        },
      },
    },
    null,
    2,
  );
}
