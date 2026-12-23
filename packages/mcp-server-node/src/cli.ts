#!/usr/bin/env node
/** CLI entrypoint for @kasgate/mcp-server (stdio MCP server + wallet init/policy/status). */

import fs from "node:fs";
import { fileURLToPath } from "node:url";
import { KasGateAgentClient } from "./gateway.js";
import { McpStdioServer } from "./mcp.js";
import {
  parseAllowlistMode,
  parseAllowlistSlugs,
  resolveEffectivePolicy,
} from "./policy.js";
import {
  defaultLedgerPath,
  defaultWalletPath,
  loadOrCreateWallet,
  loadWallet,
  SpendLedger,
  updateWalletPolicy,
} from "./storage.js";
import {
  NETWORK_CONFIG,
  SERVER_NAME,
  SERVER_VERSION,
  type AllowlistMode,
  type NetworkName,
} from "./types.js";
import { redactSecrets, validateNetworkName } from "./validation.js";

export interface CliOutput {
  stdout: (text: string) => void;
  stderr: (text: string) => void;
}

const DEFAULT_OUTPUT: CliOutput = {
  stdout: (text) => process.stdout.write(text),
  stderr: (text) => process.stderr.write(text),
};

interface ParsedArgs {
  command: string;
  subcommand: string | undefined;
  flags: Record<string, string | boolean>;
}

function parseArgs(argv: readonly string[]): ParsedArgs {
  const positionals: string[] = [];
  const flags: Record<string, string | boolean> = {};

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]!;
    if (arg === "--help" || arg === "-h") {
      flags.help = true;
    } else if (arg === "--version" || arg === "-v") {
      flags.version = true;
    } else if (arg.startsWith("--")) {
      const eqIdx = arg.indexOf("=");
      if (eqIdx > 2) {
        flags[arg.slice(2, eqIdx)] = arg.slice(eqIdx + 1);
      } else {
        const key = arg.slice(2);
        const next = argv[i + 1];
        if (next !== undefined && !next.startsWith("--")) {
          flags[key] = next;
          i += 1;
        } else {
          flags[key] = true;
        }
      }
    } else {
      positionals.push(arg);
    }
  }

  return {
    command: positionals[0] ?? "serve",
    subcommand: positionals[1],
    flags,
  };
}

function flagString(flags: Record<string, string | boolean>, key: string): string | undefined {
  const val = flags[key];
  return typeof val === "string" ? val : undefined;
}

export function buildClientConfigSnippets(opts: {
  walletPath?: string;
  maxPerPaymentKas?: string;
  dailyCapKas?: string;
  allowedSlugs?: readonly string[];
}): {
  claudeDesktop: Record<string, unknown>;
  cursor: Record<string, unknown>;
  chatgpt: Record<string, unknown>;
} {
  const envBlock: Record<string, string> = {};
  if (opts.walletPath) envBlock.KASGATE_WALLET_PATH = opts.walletPath;
  if (opts.maxPerPaymentKas) envBlock.KASGATE_MAX_PER_PAYMENT_KAS = opts.maxPerPaymentKas;
  if (opts.dailyCapKas) envBlock.KASGATE_DAILY_CAP_KAS = opts.dailyCapKas;
  if (opts.allowedSlugs && opts.allowedSlugs.length > 0) {
    envBlock.KASGATE_ALLOWED_SLUGS = opts.allowedSlugs.join(",");
  }

  const serverEntry: Record<string, unknown> = {
    command: "npx",
    args: ["-y", "@kasgate/mcp-server"],
    ...(Object.keys(envBlock).length > 0 ? { env: envBlock } : {}),
  };

  return {
    claudeDesktop: { mcpServers: { kasgate: serverEntry } },
    cursor: { mcpServers: { kasgate: serverEntry } },
    chatgpt: { mcpServers: { kasgate: serverEntry } },
  };
}

function helpText(): string {
  return [
    `${SERVER_NAME} v${SERVER_VERSION}`,
    "",
    "Usage:",
    "  kasgate-mcp [serve]               Start stdio JSON-RPC 2.0 MCP server (default)",
    "  kasgate-mcp init [options]        Create or configure local Agent Wallet (0600) and print MCP configs",
    "  kasgate-mcp policy show           Show active Agent Wallet spend policy",
    "  kasgate-mcp policy set [options]  Update local spend caps or seller allowlist",
    "  kasgate-mcp status                Show public Kaspa address, balance, policy, and 24h spend",
    "",
    "Options for init / policy set:",
    "  --network <mainnet|testnet-10>    Kaspa network (default: mainnet)",
    "  --max-per-payment <kas>           Per-payment cap in KAS (default: 5)",
    "  --daily-cap <kas>                 Rolling 24h daily spend cap in KAS (default: 25)",
    "  --allow <slug1,slug2>             Comma-separated approved seller slugs",
    "  --allowlist-mode <open|strict>    Allowlist enforcement mode (default: open)",
    "  --gateway <url>                   Override KasGate gateway URL",
    "  --wallet <path>                   Wallet JSON path (default: ~/.kasgate/wallet.json)",
    "  --non-interactive                 Run init without prompts",
    "",
  ].join("\n");
}

export async function runCli(
  argv: readonly string[],
  env: NodeJS.ProcessEnv = process.env,
  io: CliOutput = DEFAULT_OUTPUT,
): Promise<number> {
  const parsed = parseArgs(argv);

  if (parsed.flags.version) {
    io.stdout(`${SERVER_NAME} ${SERVER_VERSION}\n`);
    return 0;
  }
  if (parsed.flags.help || parsed.command === "help") {
    io.stdout(helpText());
    return 0;
  }

  const walletPath = flagString(parsed.flags, "wallet") ?? defaultWalletPath(env);
  const ledgerPath = defaultLedgerPath(walletPath, env);

  if (parsed.command === "init") {
    const networkFlag = flagString(parsed.flags, "network");
    const network: NetworkName | undefined = networkFlag ? validateNetworkName(networkFlag) : undefined;
    const maxPerPaymentKas = flagString(parsed.flags, "max-per-payment");
    const dailyCapKas = flagString(parsed.flags, "daily-cap");
    const allowFlag = flagString(parsed.flags, "allow");
    const allowlistModeFlag = flagString(parsed.flags, "allowlist-mode");
    const gatewayUrl = flagString(parsed.flags, "gateway");

    const allowedSlugs = allowFlag !== undefined ? parseAllowlistSlugs(allowFlag) : undefined;
    const allowlistMode: AllowlistMode | undefined =
      allowlistModeFlag !== undefined ? parseAllowlistMode(allowlistModeFlag) : undefined;

    const envNetwork = env.KASGATE_NETWORK?.trim() ? validateNetworkName(env.KASGATE_NETWORK.trim()) : undefined;
    const initial = loadOrCreateWallet({
      walletPath,
      network: network ?? envNetwork ?? "mainnet",
      policy: {
        ...(maxPerPaymentKas ? { maxPerPaymentKas } : {}),
        ...(dailyCapKas ? { dailyCapKas } : {}),
        ...(allowedSlugs !== undefined ? { allowedSlugs } : {}),
        ...(allowlistMode !== undefined ? { allowlistMode } : {}),
      },
      gatewayUrl,
    });

    const finalState =
      !initial.created &&
      (network !== undefined ||
        maxPerPaymentKas !== undefined ||
        dailyCapKas !== undefined ||
        allowedSlugs !== undefined ||
        allowlistMode !== undefined ||
        gatewayUrl !== undefined)
        ? updateWalletPolicy(walletPath, {
            ...(network !== undefined ? { network } : {}),
            ...(maxPerPaymentKas !== undefined ? { maxPerPaymentKas } : {}),
            ...(dailyCapKas !== undefined ? { dailyCapKas } : {}),
            ...(allowedSlugs !== undefined ? { allowedSlugs } : {}),
            ...(allowlistMode !== undefined ? { allowlistMode } : {}),
            ...(gatewayUrl !== undefined ? { gatewayUrl } : {}),
          })
        : initial;

    const effectiveGateway =
      finalState.wallet.gatewayUrl ?? NETWORK_CONFIG[finalState.wallet.network].defaultGatewayUrl;
    const snippets = buildClientConfigSnippets({
      maxPerPaymentKas: finalState.wallet.policy.maxPerPaymentKas,
      dailyCapKas: finalState.wallet.policy.dailyCapKas,
      allowedSlugs: finalState.wallet.policy.allowedSlugs,
    });

    const output = [
      initial.created
        ? `Created KasGate Agent Wallet at ${walletPath} (mode 0600)`
        : `Loaded KasGate Agent Wallet at ${walletPath} (mode 0600)`,
      `Network:         ${finalState.wallet.network} (${NETWORK_CONFIG[finalState.wallet.network].caip})`,
      `Public Address:  ${finalState.key.address}`,
      `Gateway URL:     ${effectiveGateway}`,
      `Per-Payment Cap: ${finalState.wallet.policy.maxPerPaymentKas} KAS`,
      `24h Daily Cap:   ${finalState.wallet.policy.dailyCapKas} KAS`,
      `Allowlist Mode:  ${finalState.wallet.policy.allowlistMode}`,
      `Allowed Slugs:   ${finalState.wallet.policy.allowedSlugs.length > 0 ? finalState.wallet.policy.allowedSlugs.join(", ") : "(none)"}`,
      "",
      "Fund this Kaspa address before calling paid endpoints. Your private key is stored locally with 0600 permissions and is never printed.",
      "",
      "Claude Desktop (~/.config/Claude/claude_desktop_config.json or ~/Library/Application Support/Claude/claude_desktop_config.json):",
      JSON.stringify(snippets.claudeDesktop, null, 2),
      "",
      "Cursor (.cursor/mcp.json):",
      JSON.stringify(snippets.cursor, null, 2),
      "",
      "ChatGPT Desktop / MCP Client:",
      JSON.stringify(snippets.chatgpt, null, 2),
      "",
    ].join("\n");

    io.stdout(redactSecrets(output, finalState.key.redactionTokens()));
    return 0;
  }

  if (parsed.command === "policy") {
    const sub = parsed.subcommand ?? "show";
    if (sub === "show") {
      const { wallet, key } = loadWallet(walletPath);
      const effective = resolveEffectivePolicy(wallet.policy, env);
      const text = JSON.stringify(
        {
          walletPath,
          address: key.address,
          network: wallet.network,
          storedPolicy: wallet.policy,
          effectivePolicy: effective.raw,
        },
        null,
        2,
      );
      io.stdout(redactSecrets(text + "\n", key.redactionTokens()));
      return 0;
    }

    if (sub === "set") {
      const networkFlag = flagString(parsed.flags, "network");
      const maxPerPaymentKas = flagString(parsed.flags, "max-per-payment");
      const dailyCapKas = flagString(parsed.flags, "daily-cap");
      const allowFlag = flagString(parsed.flags, "allow");
      const allowlistModeFlag = flagString(parsed.flags, "allowlist-mode");
      const gatewayUrl = flagString(parsed.flags, "gateway");

      const updated = updateWalletPolicy(walletPath, {
        ...(networkFlag !== undefined ? { network: validateNetworkName(networkFlag) } : {}),
        ...(maxPerPaymentKas !== undefined ? { maxPerPaymentKas } : {}),
        ...(dailyCapKas !== undefined ? { dailyCapKas } : {}),
        ...(allowFlag !== undefined ? { allowedSlugs: parseAllowlistSlugs(allowFlag) } : {}),
        ...(allowlistModeFlag !== undefined ? { allowlistMode: parseAllowlistMode(allowlistModeFlag) } : {}),
        ...(gatewayUrl !== undefined ? { gatewayUrl } : {}),
      });
      const text = JSON.stringify(
        {
          walletPath,
          address: updated.key.address,
          network: updated.wallet.network,
          policy: updated.wallet.policy,
        },
        null,
        2,
      );
      io.stdout(redactSecrets(text + "\n", updated.key.redactionTokens()));
      return 0;
    }

    io.stderr(`Unknown policy subcommand: ${sub}. Use "policy show" or "policy set".\n`);
    return 1;
  }

  if (parsed.command === "status") {
    const { wallet, key } = loadWallet(walletPath);
    const effective = resolveEffectivePolicy(wallet.policy, env);
    const ledger = new SpendLedger(ledgerPath);
    const client = new KasGateAgentClient({
      key,
      policy: effective,
      ledger,
      gatewayUrl: env.KASGATE_GATEWAY_URL ?? wallet.gatewayUrl,
      kaspaApiUrl: env.KASPA_REST_URL,
    });
    const status = await client.getWalletStatus();
    io.stdout(redactSecrets(JSON.stringify(status, null, 2) + "\n", key.redactionTokens()));
    return 0;
  }

  if (parsed.command === "serve") {
    const envNetwork = env.KASGATE_NETWORK ? validateNetworkName(env.KASGATE_NETWORK) : undefined;
    const { wallet, key, created } = loadOrCreateWallet({
      walletPath,
      network: envNetwork ?? "mainnet",
      gatewayUrl: env.KASGATE_GATEWAY_URL,
    });
    const effective = resolveEffectivePolicy(wallet.policy, env);
    const ledger = new SpendLedger(ledgerPath);
    const client = new KasGateAgentClient({
      key,
      policy: effective,
      ledger,
      gatewayUrl: env.KASGATE_GATEWAY_URL ?? wallet.gatewayUrl,
      kaspaApiUrl: env.KASPA_REST_URL,
    });

    if (created) {
      io.stderr(
        redactSecrets(
          `[kasgate-mcp] Created new Agent Wallet at ${walletPath} (0600). Public address: ${key.address}\n`,
          key.redactionTokens(),
        ),
      );
    }

    const server = new McpStdioServer(client);
    await server.serveStdio();
    return 0;
  }

  io.stderr(`Unknown command: ${parsed.command}\n`);
  io.stderr(helpText());
  return 1;
}

/** Symlink-safe direct execution check so npx and node_modules/.bin/kasgate-mcp symlinks run the CLI. */
function isDirectCliExecution(): boolean {
  if (process.argv[1] === undefined) return false;
  try {
    const invokedReal = fs.realpathSync(process.argv[1]);
    const selfReal = fs.realpathSync(fileURLToPath(import.meta.url));
    return invokedReal === selfReal;
  } catch {
    try {
      return process.argv[1] === fileURLToPath(import.meta.url);
    } catch {
      return false;
    }
  }
}

if (isDirectCliExecution()) {
  runCli(process.argv.slice(2))
    .then((code) => {
      process.exitCode = code;
    })
    .catch((err) => {
      const msg = err instanceof Error ? err.message : String(err);
      process.stderr.write(`[kasgate-mcp] error: ${msg}\n`);
      process.exitCode = 1;
    });
}
