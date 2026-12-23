/** Commands and MCP config for scoped agent sub keys (/docs/agent-keys). Pure module, unit tested. */
import { mcpNetworkId, type McpNetwork } from "./mcp-docs";

export const AGENT_KEY_EXAMPLE_ID = "<agent-key-id>";

/** Owner wallet setup. The agent sub key inherits the network of this owner wallet (agent-key create takes no network flag). */
export function ownerWalletInitCommand(network: McpNetwork): string {
  return "npx @kasgate/mcp-server init --network " + mcpNetworkId(network);
}

/** Matches the agent-key create usage in @kasgate/mcp-server: no --network flag. */
export const AGENT_KEY_CREATE_COMMAND =
  "kasgate-mcp agent-key create --label research-bot --max-per-payment 1 --daily-cap 10 --expires-in 7d --allowed-slugs weather,kaspa-network --tags research";

export const AGENT_KEY_LIST_COMMAND = "kasgate-mcp agent-key list";
export const AGENT_KEY_REVOKE_COMMAND = "kasgate-mcp agent-key revoke <agent-key-id>";
export const AGENT_KEY_SERVE_COMMAND = "kasgate-mcp serve --agent-key <agent-key-id>";

export const EARN_COMMANDS = [
  "kasgate-mcp earn record --receipt ./receipt.json --body ./response.json --destination <owner-kas-or-pay-destination> --gateway-pubkey <gateway-pubkey-hex>",
  "kasgate-mcp earn list",
  "kasgate-mcp earn list --agent-key <agent-key-id>",
].join("\n");

export const LEDGER_EXPORT_COMMANDS = [
  "kasgate-mcp ledger export --format csv",
  "kasgate-mcp ledger export --format json --agent-key <agent-key-id>",
].join("\n");

/** MCP client config that runs the server with one scoped agent sub key, matching the README snippet. */
export function agentKeyMcpConfig(network: McpNetwork): string {
  return JSON.stringify(
    {
      mcpServers: {
        kasgate: {
          command: "npx",
          args: ["-y", "@kasgate/mcp-server"],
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
