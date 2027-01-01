/** Stdio JSON-RPC 2.0 MCP server exposing 5 safe read/pay KasGate Agent Wallet tools. */

import { createInterface } from "node:readline";
import type { Readable, Writable } from "node:stream";
import type { VaultClosePath } from "./covenant-vault.js";
import type { KasGateAgentClient } from "./gateway.js";
import { SERVER_NAME, SERVER_VERSION, type HttpMethod, type PaidCallResult } from "./types.js";
import { redactSecrets } from "./validation.js";
import { INVOICE_TOOL_INPUT_SCHEMA } from "./invoice-payments.js";

const SUPPORTED_PROTOCOL_VERSIONS = ["2025-03-26", "2024-11-05"] as const;

export interface JsonRpcRequest {
  jsonrpc: "2.0";
  id?: string | number | null;
  method: string;
  params?: Record<string, unknown>;
}

export interface JsonRpcResponse {
  jsonrpc: "2.0";
  id: string | number | null;
  result?: unknown;
  error?: {
    code: number;
    message: string;
  };
}

export interface McpToolDefinition {
  name: string;
  description: string;
  inputSchema: Record<string, unknown>;
}

/**
 * Strictly limited to 5 read/pay tools.
 * Prompt-injection guardrail: no tool exists to raise caps, clear the spend ledger,
 * modify the seller allowlist, or export the wallet private key.
 */
export const MCP_TOOLS: readonly McpToolDefinition[] = [
  {
    name: "list_directory",
    description:
      "List public paid endpoints from the KasGate directory with pricing in KAS and sompi. Supports optional search and category filters.",
    inputSchema: {
      type: "object",
      properties: {
        search: {
          type: "string",
          description: "Optional case-insensitive keyword filter across slug, title, and description.",
        },
        category: {
          type: "string",
          description: "Optional category filter.",
        },
      },
      additionalProperties: false,
    },
  },
  {
    name: "quote_endpoint",
    description:
      "Probe a KasGate endpoint to quote its current price in KAS and sompi, supported payment rails (MPP and x402), and whether it passes local wallet spend policy, without paying.",
    inputSchema: {
      type: "object",
      properties: {
        slug: {
          type: "string",
          description: "Endpoint slug (lowercase alphanumeric and hyphens, e.g. 'kas-price').",
        },
        subpath: {
          type: "string",
          description: "Optional safe subpath under /p/<slug>/ (no traversal or query strings).",
        },
        method: {
          type: "string",
          enum: ["GET", "POST", "PUT", "DELETE"],
          description: "HTTP method to probe (default GET).",
        },
      },
      required: ["slug"],
      additionalProperties: false,
    },
  },
  {
    name: "call_paid_endpoint",
    description:
      "Call a KasGate paid endpoint through the fail-closed Agent Wallet guardrail layer. Enforces seller allowlist, per-payment cap, and persistent 24h daily spend cap before signing.",
    inputSchema: {
      type: "object",
      properties: {
        slug: {
          type: "string",
          description: "Endpoint slug (lowercase alphanumeric and hyphens).",
        },
        subpath: {
          type: "string",
          description: "Optional safe subpath under /p/<slug>/.",
        },
        method: {
          type: "string",
          enum: ["GET", "POST", "PUT", "DELETE"],
          description: "HTTP method (default GET).",
        },
        body: {
          description: "Optional JSON object or string request body for POST/PUT/DELETE.",
        },
        headers: {
          type: "object",
          additionalProperties: { type: "string" },
          description: "Optional extra request headers (auth and payment headers cannot be overridden).",
        },
        query: {
          type: "object",
          additionalProperties: {
            type: ["string", "number", "boolean"],
          },
          description:
            "Optional query parameters appended to /p/<slug> before quoting or paying. Values must be strings, finite numbers, or booleans.",
        },
      },
      required: ["slug"],
      additionalProperties: false,
    },
  },
  {
    name: "wallet_status",
    description:
      "Return the Agent Wallet public Kaspa address, network, balance, active spend caps, 24h spend usage, and seller allowlist. Never exposes private keys.",
    inputSchema: {
      type: "object",
      properties: {},
      additionalProperties: false,
    },
  },
  {
    name: "budget_status",
    description:
      "Return the active agent key budget: effective per call and daily caps with their source (local or server), spent today, reserved in flight spend, remaining UTC daily budget, and server lookup status. Never exposes private keys or agent budget keys.",
    inputSchema: {
      type: "object",
      properties: {},
      additionalProperties: false,
    },
  },
  {
    name: "agent_ledger_summary",
    description:
      "Return a read-only summary of verified earned receipts, spend totals, net KAS balance, and active agent sub-key scope. Never mutates policy or exposes private keys.",
    inputSchema: {
      type: "object",
      properties: {
        agentKeyId: {
          type: "string",
          description: "Optional agent key ID to filter earn and spend totals.",
        },
      },
      additionalProperties: false,
    },
  },
  {
    name: "vault_open",
    description:
      "Register a user-funded non-custodial testnet-10 Streaming Micro-Call Vault UTXO under Agent Wallet guardrails (minimum 0.41 KAS capacity, scoped to active key).",
    inputSchema: {
      type: "object",
      properties: {
        vaultId: { type: "string", description: "Unique vault identifier (1..128 alphanumeric/._-)." },
        covenantId: { type: "string", description: "64-hex non-zero L1 covenant ID." },
        utxoTxid: { type: "string", description: "64-hex funding UTXO transaction ID." },
        utxoVout: { type: "integer", description: "Funding UTXO output index (>= 0)." },
        sellerPubkey: { type: "string", description: "64-hex BIP-340 x-only seller public key." },
        capacitySompi: { type: "string", description: "Funded vault capacity in sompi (>= 41000000)." },
        expiryDaa: { type: "string", description: "Vault timeout expiry DAA score." },
        closeBufferDaa: { type: "string", description: "Optional close cut-off buffer in DAA (default 36000)." },
        sessionCapSompi: { type: "string", description: "Optional session spend cap in sompi." },
      },
      required: ["vaultId", "covenantId", "utxoTxid", "utxoVout", "sellerPubkey", "capacitySompi", "expiryDaa"],
      additionalProperties: false,
    },
  },
  {
    name: "vault_check",
    description:
      "Return the public status, sequence, cumulative settled sompi, remaining allowance, and close cut-off of a registered covenant vault owned by the active key.",
    inputSchema: {
      type: "object",
      properties: {
        vaultId: { type: "string", description: "Vault identifier to inspect." },
      },
      required: ["vaultId"],
      additionalProperties: false,
    },
  },
  {
    name: "vault_close",
    description:
      "Sign and close a non-custodial covenant vault via coop_close, batch_close (before cut-off), or timeout refund (at/after expiryDaa). Enforces 0.41 KAS minimum close.",
    inputSchema: {
      type: "object",
      properties: {
        vaultId: { type: "string", description: "Vault identifier to close." },
        closePath: {
          type: "string",
          enum: ["coop_close", "batch_close", "refund"],
          description: "Close path: coop_close, batch_close, or refund.",
        },
        settledSompi: {
          type: "string",
          description: "Optional final settled sompi for coop_close or batch_close (>= 41000000).",
        },
        currentDaa: {
          type: "string",
          description: "Current network DAA score (required for batch_close and refund).",
        },
      },
      required: ["vaultId", "closePath"],
      additionalProperties: false,
    },
  },
  {
    name: "pay_invoice_with_kas",
    description:
      "Quote, pay, or track an external invoice with KAS under the local wallet and per agent spending limits. The wallet owner must enable this tool locally. Supports invoices and x402 transaction proof payments; standard x402 signed payments are refused.",
    inputSchema: INVOICE_TOOL_INPUT_SCHEMA,
  },
];

/** vault_open utxoVout must be a JSON number that is a non-negative safe integer (no coercion of booleans/strings/null). */
export function requireUtxoVout(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) {
    throw new Error("Invalid utxoVout: expected a non-negative integer JSON number");
  }
  return value;
}

export class McpStdioServer {
  readonly #client: KasGateAgentClient;
  readonly #secrets: readonly string[];

  constructor(client: KasGateAgentClient) {
    this.#client = client;
    this.#secrets = client.key.redactionTokens();
  }

  private redact(text: string): string {
    return redactSecrets(text, this.#secrets);
  }

  /** Handle a single parsed JSON-RPC 2.0 request. Returns null for notifications. */
  async handleRequest(msg: unknown): Promise<JsonRpcResponse | null> {
    if (typeof msg !== "object" || msg === null || Array.isArray(msg)) {
      return {
        jsonrpc: "2.0",
        id: null,
        error: { code: -32600, message: "Invalid JSON-RPC request" },
      };
    }

    const req = msg as Partial<JsonRpcRequest>;
    const hasId = req.id !== undefined;
    const id = req.id ?? null;

    if (req.jsonrpc !== "2.0" || typeof req.method !== "string") {
      if (!hasId) return null;
      return {
        jsonrpc: "2.0",
        id,
        error: { code: -32600, message: "Invalid JSON-RPC 2.0 envelope" },
      };
    }

    if (!hasId || req.method.startsWith("notifications/")) {
      return null;
    }

    const params =
      typeof req.params === "object" && req.params !== null && !Array.isArray(req.params)
        ? req.params
        : {};

    switch (req.method) {
      case "initialize": {
        const requestedVersion =
          typeof params.protocolVersion === "string" ? params.protocolVersion : SUPPORTED_PROTOCOL_VERSIONS[0];
        const negotiated = (SUPPORTED_PROTOCOL_VERSIONS as readonly string[]).includes(requestedVersion)
          ? requestedVersion
          : SUPPORTED_PROTOCOL_VERSIONS[0];
        return {
          jsonrpc: "2.0",
          id,
          result: {
            protocolVersion: negotiated,
            capabilities: {
              tools: {},
            },
            serverInfo: {
              name: SERVER_NAME,
              version: SERVER_VERSION,
            },
          },
        };
      }

      case "ping":
        return { jsonrpc: "2.0", id, result: {} };

      case "tools/list":
        return {
          jsonrpc: "2.0",
          id,
          result: {
            tools: MCP_TOOLS,
          },
        };

      case "tools/call":
        return this.handleToolCall(id, params);

      default:
        return {
          jsonrpc: "2.0",
          id,
          error: { code: -32601, message: `Method not found: ${req.method}` },
        };
    }
  }

  private async handleToolCall(
    id: string | number | null,
    params: Record<string, unknown>,
  ): Promise<JsonRpcResponse> {
    const toolName = typeof params.name === "string" ? params.name : "";
    const args =
      typeof params.arguments === "object" && params.arguments !== null && !Array.isArray(params.arguments)
        ? (params.arguments as Record<string, unknown>)
        : {};

    try {
      let data: unknown;
      let isError = false;
      switch (toolName) {
        case "list_directory":
          data = await this.#client.listDirectory({
            ...(typeof args.search === "string" ? { search: args.search } : {}),
            ...(typeof args.category === "string" ? { category: args.category } : {}),
          });
          break;

        case "quote_endpoint":
          data = await this.#client.quoteEndpoint({
            slug: String(args.slug ?? ""),
            ...(typeof args.subpath === "string" ? { subpath: args.subpath } : {}),
            ...(typeof args.method === "string" ? { method: args.method as HttpMethod } : {}),
          });
          break;

        case "call_paid_endpoint": {
          const result: PaidCallResult = await this.#client.callPaidEndpoint({
            slug: String(args.slug ?? ""),
            ...(typeof args.subpath === "string" ? { subpath: args.subpath } : {}),
            ...(typeof args.method === "string" ? { method: args.method as HttpMethod } : {}),
            ...(args.body !== undefined ? { body: args.body } : {}),
            ...(typeof args.headers === "object" && args.headers !== null
              ? { headers: args.headers as Record<string, string> }
              : {}),
            ...(Object.hasOwn(args, "query") ? { query: args.query as Record<string, string | number | boolean> } : {}),
          });
          data = result;
          if (result.status === 402 || result.status >= 400) {
            isError = true;
          }
          break;
        }

        case "pay_invoice_with_kas":
          data = await this.#client.payInvoiceWithKas(args);
          if (
            typeof data === "object" &&
            data !== null &&
            (data as Record<string, unknown>).ok === false &&
            (data as Record<string, unknown>).available !== false
          ) {
            isError = true;
          }
          break;

        case "wallet_status":
          data = await this.#client.getWalletStatus();
          break;

        case "budget_status":
          data = await this.#client.getBudgetStatus();
          break;

        case "agent_ledger_summary":
          data = this.#client.getLedgerSummary({
            ...(typeof args.agentKeyId === "string" && args.agentKeyId.trim() !== ""
              ? { agentKeyId: args.agentKeyId.trim() }
              : {}),
          });
          break;

        case "vault_open":
          data = await this.#client.vaultOpen({
            vaultId: String(args.vaultId ?? ""),
            covenantId: String(args.covenantId ?? ""),
            utxoTxid: String(args.utxoTxid ?? ""),
            utxoVout: requireUtxoVout(args.utxoVout),
            sellerPubkey: String(args.sellerPubkey ?? ""),
            capacitySompi: args.capacitySompi as string | number | bigint,
            expiryDaa: args.expiryDaa as string | number | bigint,
            ...(args.closeBufferDaa !== undefined
              ? { closeBufferDaa: args.closeBufferDaa as string | number | bigint }
              : {}),
            ...(args.sessionCapSompi !== undefined && args.sessionCapSompi !== null
              ? { sessionCapSompi: args.sessionCapSompi as string | number | bigint }
              : {}),
          });
          break;

        case "vault_check":
          data = await this.#client.vaultCheck(String(args.vaultId ?? ""));
          break;

        case "vault_close": {
          const cp = String(args.closePath ?? "");
          if (cp !== "coop_close" && cp !== "batch_close" && cp !== "refund") {
            throw new Error("Invalid closePath: expected coop_close, batch_close, or refund");
          }
          data = await this.#client.vaultClose({
            vaultId: String(args.vaultId ?? ""),
            closePath: cp as VaultClosePath,
            ...(args.settledSompi !== undefined
              ? { settledSompi: args.settledSompi as string | number | bigint }
              : {}),
            ...(args.currentDaa !== undefined
              ? { currentDaa: args.currentDaa as string | number | bigint }
              : {}),
          });
          break;
        }

        default:
          return {
            jsonrpc: "2.0",
            id,
            error: { code: -32602, message: `Unknown tool: ${toolName}` },
          };
      }

      const safeJson = this.redact(JSON.stringify(data, null, 2));
      return {
        jsonrpc: "2.0",
        id,
        result: {
          ...(isError ? { isError: true } : {}),
          content: [
            {
              type: "text",
              text: safeJson,
            },
          ],
        },
      };
    } catch (err) {
      const rawMessage = err instanceof Error ? `${err.name}: ${err.message}` : String(err);
      const safeMessage = this.redact(rawMessage);
      return {
        jsonrpc: "2.0",
        id,
        result: {
          isError: true,
          content: [
            {
              type: "text",
              text: safeMessage,
            },
          ],
        },
      };
    }
  }

  /** Attach newline-delimited JSON-RPC 2.0 transport to stdin/stdout. All logs go to stderr only. */
  serveStdio(
    stdin: Readable = process.stdin,
    stdout: Writable = process.stdout,
    stderr: Writable = process.stderr,
  ): Promise<void> {
    return new Promise((resolve) => {
      const rl = createInterface({
        input: stdin,
        crlfDelay: Infinity,
      });

      let chain = Promise.resolve();

      rl.on("line", (line) => {
        const trimmed = line.trim();
        if (trimmed.length === 0) return;

        chain = chain.then(async () => {
          let parsed: unknown;
          try {
            parsed = JSON.parse(trimmed);
          } catch {
            const parseErr: JsonRpcResponse = {
              jsonrpc: "2.0",
              id: null,
              error: { code: -32700, message: "Parse error: invalid JSON" },
            };
            stdout.write(JSON.stringify(parseErr) + "\n");
            return;
          }

          try {
            const response = await this.handleRequest(parsed);
            if (response !== null) {
              const serialized = this.redact(JSON.stringify(response));
              stdout.write(serialized + "\n");
            }
          } catch (err) {
            const msg = this.redact(err instanceof Error ? err.message : String(err));
            stderr.write(`[kasgate-mcp] internal error: ${msg}\n`);
          }
        });
      });

      rl.on("close", () => {
        void chain.then(() => resolve());
      });
    });
  }
}
