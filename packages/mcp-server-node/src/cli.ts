#!/usr/bin/env node
/** CLI entrypoint for @kasgate/mcp-server (stdio MCP server + wallet, agent-key, earn, and ledger commands). */

import fs from "node:fs";
import { fileURLToPath } from "node:url";
import {
  agentKeyFilePath,
  buildAgentKeyPublicSummary,
  createAgentSubKey,
  defaultAgentKeysDir,
  defaultRevocationListPath,
  listAgentSubKeys,
  loadAgentSubKey,
  resolveAgentSubKeyPolicy,
  revokeAgentKey,
} from "./agent-keys.js";
import {
  defaultEarnLedgerPath,
  EarnLedger,
  exportUnifiedLedger,
  verifyAndRecordEarnedReceipt,
} from "./earn-ledger.js";
import { KasGateAgentClient } from "./gateway.js";
import { McpStdioServer } from "./mcp.js";
import {
  parseAllowlistMode,
  parseAllowlistSlugs,
  resolveEffectivePolicy,
} from "./policy.js";
import { generatePrivateKeyHex, KaspaAgentKey } from "./crypto.js";
import { defaultPolicy } from "./policy.js";
import {
  defaultLedgerPath,
  defaultWalletPath,
  expandHome,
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
import {
  redactSecrets,
  validateAgentBudgetKey,
  validateNetworkName,
  validateTagList,
} from "./validation.js";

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
  arg2: string | undefined;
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
    arg2: positionals[2],
    flags,
  };
}

function flagString(flags: Record<string, string | boolean>, key: string): string | undefined {
  const val = flags[key];
  return typeof val === "string" ? val : undefined;
}

export function buildClientConfigSnippets(opts: {
  walletPath?: string;
  agentKeyId?: string;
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
  if (opts.agentKeyId) envBlock.KASGATE_AGENT_KEY_ID = opts.agentKeyId;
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
    "  kasgate-mcp [serve] [--agent-key <id>]         Start stdio JSON-RPC 2.0 MCP server (default)",
    "  kasgate-mcp init [options]                     Create or configure local Agent Wallet (0600) and print MCP configs",
    "  kasgate-mcp policy show                        Show active Agent Wallet spend policy",
    "  kasgate-mcp policy set [options]               Update local spend caps or seller allowlist",
    "  kasgate-mcp status [--agent-key <id>]          Show public Kaspa address, balance, policy, and 24h spend",
    "  kasgate-mcp agent-key create [options]         Create a scoped, revocable agent sub-key signed by the owner wallet",
    "  kasgate-mcp agent-key list                     List all agent sub-keys and their scope/revocation status",
    "  kasgate-mcp agent-key revoke <id>              Immediately revoke an agent sub-key",
    "  kasgate-mcp earn record [options]              Verify a gateway delivery receipt and record verified earnings",
    "  kasgate-mcp earn list [--agent-key <id>]       List verified earned receipts",
    "  kasgate-mcp ledger export --format csv|json    Export unified per-agent earn and spend ledger",
    "",
    "Options for init / policy set:",
    "  --network <mainnet|testnet-10>                 Kaspa network (default: mainnet)",
    "  --max-per-payment <kas>                        Per-payment cap in KAS (default: 5)",
    "  --daily-cap <kas>                              Rolling 24h daily spend cap in KAS (default: 25)",
    "  --allow <slug1,slug2>                          Comma-separated approved seller slugs",
    "  --allowlist-mode <open|strict>                 Allowlist enforcement mode (default: open)",
    "  --gateway <url>                                Override KasGate gateway URL",
    "  --wallet <path>                                Wallet JSON path (default: ~/.kasgate/wallet.json)",
    "",
    "Options for agent-key create:",
    "  --label <name>                                 Human label for the agent sub-key",
    "  --max-per-payment <kas>                        Per-call spending ceiling in KAS",
    "  --daily-cap <kas>                              Rolling 24h spending cap in KAS",
    "  --expires-in <duration>                        Lifetime (e.g. 12h, 7d, 30m)",
    "  --allowed-slugs <slug1,slug2>                  Optional comma-separated seller slug allowlist",
    "  --tags <tag1,tag2>                             Optional comma-separated Kaspa node tags",
    "",
  ].join("\n");
}

function resolveAgentKeyPath(
  flags: Record<string, string | boolean>,
  agentKeysDir: string,
  env: NodeJS.ProcessEnv,
): string | null {
  const directPath = flagString(flags, "agent-key-path") ?? env.KASGATE_AGENT_KEY_PATH?.trim();
  if (directPath) {
    return expandHome(directPath);
  }
  const keyId = flagString(flags, "agent-key") ?? env.KASGATE_AGENT_KEY_ID?.trim();
  if (keyId) {
    return agentKeyFilePath(agentKeysDir, keyId);
  }
  return null;
}

export interface InitializeServeClientOptions {
  walletPath: string;
  ledgerPath?: string;
  earnLedgerPath?: string;
  agentKeysDir?: string;
  revocationListPath?: string;
  flags?: Record<string, string | boolean>;
  env?: NodeJS.ProcessEnv;
  io?: CliOutput;
}

/**
 * Initialize the KasGateAgentClient for MCP serve mode:
 * - Scoped local agent sub-key (--agent-key / KASGATE_AGENT_KEY_ID / KASGATE_AGENT_KEY_PATH)
 * - Explicit KASGATE_PRIVATE_KEY env var (in-memory key, does not write wallet.json)
 * - Scoped KASGATE_AGENT_BUDGET_KEY (kgb_..., forwarded via X-KasGate-Agent-Key on /p/{slug} calls)
 * - First-run auto-init when neither KASGATE_PRIVATE_KEY nor KASGATE_AGENT_BUDGET_KEY is set:
 *   creates ~/.kasgate (0700) and wallet.json (0600 via O_CREAT | O_EXCL), never overwriting an existing
 *   wallet, and prints ONLY the public Kaspa address + funding note to stderr.
 */
export function initializeServeClient(opts: InitializeServeClientOptions): {
  client: KasGateAgentClient;
  createdWallet: boolean;
  walletPath: string;
} {
  const env = opts.env ?? process.env;
  const io = opts.io ?? DEFAULT_OUTPUT;
  const flags = opts.flags ?? {};
  const walletPath = expandHome(opts.walletPath);
  const ledgerPath = opts.ledgerPath ? expandHome(opts.ledgerPath) : defaultLedgerPath(walletPath, env);
  const earnLedgerPath = opts.earnLedgerPath ? expandHome(opts.earnLedgerPath) : defaultEarnLedgerPath(walletPath, env);
  const agentKeysDir = opts.agentKeysDir ? expandHome(opts.agentKeysDir) : defaultAgentKeysDir(walletPath, env);
  const revocationListPath = opts.revocationListPath
    ? expandHome(opts.revocationListPath)
    : defaultRevocationListPath(walletPath, env);

  const agentBudgetKey =
    env.KASGATE_AGENT_BUDGET_KEY !== undefined
      ? validateAgentBudgetKey(env.KASGATE_AGENT_BUDGET_KEY)
      : undefined;

  const ledger = new SpendLedger(ledgerPath);
  const earnLedger = new EarnLedger(earnLedgerPath);
  const agentKeyPath = resolveAgentKeyPath(flags, agentKeysDir, env);

  if (agentKeyPath !== null) {
    // Treasury key isolation: loads ONLY the scoped agent sub-key, NEVER ~/.kasgate/wallet.json
    const { agentKeyFile, key, attestation } = loadAgentSubKey({
      filePath: agentKeyPath,
      revocationListPath,
    });
    const effective = resolveAgentSubKeyPolicy(attestation, env);
    const client = new KasGateAgentClient({
      key,
      policy: effective,
      ledger,
      env,
      earnLedger,
      agentKey: {
        agentKeyId: agentKeyFile.agentKeyId,
        label: agentKeyFile.label,
        attestation,
        revocationListPath,
      },
      ...(agentBudgetKey !== undefined ? { agentBudgetKey } : {}),
      gatewayUrl: env.KASGATE_GATEWAY_URL ?? agentKeyFile.gatewayUrl,
      kaspaApiUrl: env.KASPA_REST_URL,
    });
    return { client, createdWallet: false, walletPath };
  }

  const envNetwork = env.KASGATE_NETWORK ? validateNetworkName(env.KASGATE_NETWORK) : "mainnet";

  if (env.KASGATE_PRIVATE_KEY !== undefined) {
    const rawKey = env.KASGATE_PRIVATE_KEY.trim();
    const key = KaspaAgentKey.fromHex(rawKey, envNetwork);
    const effective = resolveEffectivePolicy(defaultPolicy(), env);
    const client = new KasGateAgentClient({
      key,
      policy: effective,
      ledger,
      env,
      earnLedger,
      ...(agentBudgetKey !== undefined ? { agentBudgetKey } : {}),
      gatewayUrl: env.KASGATE_GATEWAY_URL,
      kaspaApiUrl: env.KASPA_REST_URL,
    });
    return { client, createdWallet: false, walletPath };
  }

  if (agentBudgetKey !== undefined) {
    if (fs.existsSync(walletPath)) {
      const { wallet, key } = loadWallet(walletPath);
      const effective = resolveEffectivePolicy(wallet.policy, env);
      const client = new KasGateAgentClient({
        key,
        policy: effective,
        ledger,
        env,
        earnLedger,
        agentBudgetKey,
        gatewayUrl: env.KASGATE_GATEWAY_URL ?? wallet.gatewayUrl,
        kaspaApiUrl: env.KASPA_REST_URL,
      });
      return { client, createdWallet: false, walletPath };
    }
    const ephemeralKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), envNetwork);
    const effective = resolveEffectivePolicy(defaultPolicy(), env);
    const client = new KasGateAgentClient({
      key: ephemeralKey,
      policy: effective,
      ledger,
      env,
      earnLedger,
      agentBudgetKey,
      gatewayUrl: env.KASGATE_GATEWAY_URL,
      kaspaApiUrl: env.KASPA_REST_URL,
    });
    return { client, createdWallet: false, walletPath };
  }

  const { wallet, key, created } = loadOrCreateWallet({
    walletPath,
    network: envNetwork,
    gatewayUrl: env.KASGATE_GATEWAY_URL,
  });
  const effective = resolveEffectivePolicy(wallet.policy, env);
  const client = new KasGateAgentClient({
    key,
    policy: effective,
    ledger,
    env,
    earnLedger,
    gatewayUrl: env.KASGATE_GATEWAY_URL ?? wallet.gatewayUrl,
    kaspaApiUrl: env.KASPA_REST_URL,
  });

  if (created) {
    io.stderr(
      redactSecrets(
        `[kasgate-mcp] Created new local wallet at ${walletPath} (mode 0600). Public address (${key.network}): ${key.address}. Fund this address with KAS to pay HTTP 402 endpoints.\n`,
        client.redactionTokens(),
      ),
    );
  }

  return { client, createdWallet: created, walletPath };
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
  const earnLedgerPath = defaultEarnLedgerPath(walletPath, env);
  const agentKeysDir = defaultAgentKeysDir(walletPath, env);
  const revocationListPath = defaultRevocationListPath(walletPath, env);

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

      const { wallet, key } = updateWalletPolicy(walletPath, {
        ...(networkFlag ? { network: validateNetworkName(networkFlag) } : {}),
        ...(maxPerPaymentKas ? { maxPerPaymentKas } : {}),
        ...(dailyCapKas ? { dailyCapKas } : {}),
        ...(allowFlag !== undefined ? { allowedSlugs: parseAllowlistSlugs(allowFlag) } : {}),
        ...(allowlistModeFlag !== undefined ? { allowlistMode: parseAllowlistMode(allowlistModeFlag) } : {}),
        ...(gatewayUrl !== undefined ? { gatewayUrl } : {}),
      });

      const text = JSON.stringify(
        {
          updated: true,
          walletPath,
          address: key.address,
          network: wallet.network,
          policy: wallet.policy,
        },
        null,
        2,
      );
      io.stdout(redactSecrets(text + "\n", key.redactionTokens()));
      return 0;
    }
    io.stderr(`Unknown policy subcommand: ${sub}. Expected "show" or "set".\n`);
    return 1;
  }

  if (parsed.command === "agent-key") {
    const sub = parsed.subcommand ?? "list";
    if (sub === "create") {
      const label = flagString(parsed.flags, "label");
      const maxPerPaymentKas = flagString(parsed.flags, "max-per-payment");
      const dailyCapKas = flagString(parsed.flags, "daily-cap");
      const expiresIn = flagString(parsed.flags, "expires-in");
      const expiresAt = flagString(parsed.flags, "expires-at");
      const allowedSlugsFlag = flagString(parsed.flags, "allowed-slugs") ?? flagString(parsed.flags, "allow");
      const tagsFlag = flagString(parsed.flags, "tags");
      const gatewayUrl = flagString(parsed.flags, "gateway");

      if (!label || !maxPerPaymentKas || !dailyCapKas || (!expiresIn && !expiresAt)) {
        io.stderr(
          "Usage: kasgate-mcp agent-key create --label <name> --max-per-payment <kas> --daily-cap <kas> --expires-in <duration> [--allowed-slugs <csv>] [--tags <csv>]\n",
        );
        return 1;
      }

      const { wallet, key: ownerKey } = loadWallet(walletPath);
      const created = createAgentSubKey({
        ownerKey,
        agentKeysDir,
        label,
        maxPerPaymentKas,
        dailyCapKas,
        ...(expiresIn ? { expiresIn } : {}),
        ...(expiresAt ? { expiresAt } : {}),
        ...(allowedSlugsFlag !== undefined ? { allowedSlugs: parseAllowlistSlugs(allowedSlugsFlag) } : {}),
        ...(tagsFlag !== undefined ? { tags: validateTagList(tagsFlag) } : {}),
        gatewayUrl: gatewayUrl ?? wallet.gatewayUrl,
      });

      const summary = buildAgentKeyPublicSummary(created.attestation);
      const text = JSON.stringify(
        {
          created: true,
          filePath: created.filePath,
          address: created.key.address,
          ...summary,
          attestation: created.attestation,
        },
        null,
        2,
      );
      io.stdout(
        redactSecrets(text + "\n", [
          ...ownerKey.redactionTokens(),
          ...created.key.redactionTokens(),
        ]),
      );
      return 0;
    }

    if (sub === "list") {
      const keys = listAgentSubKeys({ agentKeysDir, revocationListPath });
      io.stdout(JSON.stringify({ agentKeysDir, revocationListPath, keys }, null, 2) + "\n");
      return 0;
    }

    if (sub === "revoke") {
      const targetId = parsed.arg2 ?? flagString(parsed.flags, "id") ?? flagString(parsed.flags, "agent-key");
      if (!targetId) {
        io.stderr("Usage: kasgate-mcp agent-key revoke <agent-key-id> [--reason <text>]\n");
        return 1;
      }
      const reason = flagString(parsed.flags, "reason");
      const result = await revokeAgentKey(revocationListPath, targetId, reason);
      io.stdout(
        JSON.stringify(
          {
            revoked: true,
            alreadyRevoked: result.alreadyRevoked,
            revocationListPath,
            entry: result.entry,
          },
          null,
          2,
        ) + "\n",
      );
      return 0;
    }

    io.stderr(`Unknown agent-key subcommand: ${sub}. Expected "create", "list", or "revoke".\n`);
    return 1;
  }

  if (parsed.command === "earn") {
    const sub = parsed.subcommand ?? "list";
    const earnLedger = new EarnLedger(earnLedgerPath);

    if (sub === "list") {
      const filterAgentKeyId = flagString(parsed.flags, "agent-key");
      const entries = earnLedger.listEntries(filterAgentKeyId ? { agentKeyId: filterAgentKeyId } : undefined);
      io.stdout(JSON.stringify({ earnLedgerPath, count: entries.length, entries }, null, 2) + "\n");
      return 0;
    }

    if (sub === "record") {
      const receiptPath = flagString(parsed.flags, "receipt");
      const bodyPath = flagString(parsed.flags, "body");
      const destination = flagString(parsed.flags, "destination");
      const gatewayPubkey = flagString(parsed.flags, "gateway-pubkey");
      const amountSompi = flagString(parsed.flags, "amount-sompi");
      const agentKeyId = flagString(parsed.flags, "agent-key");
      const receiptDestination = flagString(parsed.flags, "receipt-destination");

      if (!receiptPath || !bodyPath || !destination || !gatewayPubkey) {
        io.stderr(
          "Usage: kasgate-mcp earn record --receipt <file.json> --body <file> --destination <addr> --gateway-pubkey <hex> [--amount-sompi <n>] [--agent-key <id>]\n",
        );
        return 1;
      }

      const receiptObj = JSON.parse(fs.readFileSync(expandHome(receiptPath), "utf8")) as unknown;
      const bodyBytes = fs.readFileSync(expandHome(bodyPath));
      const entry = await verifyAndRecordEarnedReceipt(
        receiptObj,
        bodyBytes,
        destination,
        gatewayPubkey,
        {
          earnLedger,
          ...(amountSompi ? { amountSompi } : {}),
          ...(agentKeyId ? { agentKeyId } : {}),
          ...(receiptDestination ? { receiptDestination } : {}),
        },
      );
      io.stdout(JSON.stringify({ recorded: true, earnLedgerPath, entry }, null, 2) + "\n");
      return 0;
    }

    io.stderr(`Unknown earn subcommand: ${sub}. Expected "record" or "list".\n`);
    return 1;
  }

  if (parsed.command === "ledger") {
    const sub = parsed.subcommand ?? "export";
    if (sub === "export") {
      const formatFlag = (flagString(parsed.flags, "format") ?? "json").trim().toLowerCase();
      if (formatFlag !== "json" && formatFlag !== "csv") {
        io.stderr(`Unsupported export format ${JSON.stringify(formatFlag)}; expected "json" or "csv".\n`);
        return 1;
      }
      const filterAgentKeyId = flagString(parsed.flags, "agent-key");
      const spendLedger = new SpendLedger(ledgerPath);
      const earnLedger = new EarnLedger(earnLedgerPath);
      const exported = exportUnifiedLedger({
        spendLedger,
        earnLedger,
        format: formatFlag,
        ...(filterAgentKeyId ? { agentKeyId: filterAgentKeyId } : {}),
      });
      io.stdout(exported);
      return 0;
    }

    io.stderr(`Unknown ledger subcommand: ${sub}. Expected "export".\n`);
    return 1;
  }

  if (parsed.command === "status") {
    const agentKeyPath = resolveAgentKeyPath(parsed.flags, agentKeysDir, env);
    const ledger = new SpendLedger(ledgerPath);
    const earnLedger = new EarnLedger(earnLedgerPath);

    if (agentKeyPath !== null) {
      // Strictly isolated: NEVER loads ~/.kasgate/wallet.json
      const { agentKeyFile, key, attestation } = loadAgentSubKey({
        filePath: agentKeyPath,
        revocationListPath,
      });
      const effective = resolveAgentSubKeyPolicy(attestation, env);
      const client = new KasGateAgentClient({
        key,
        policy: effective,
        ledger,
        env,
        earnLedger,
        agentKey: {
          agentKeyId: agentKeyFile.agentKeyId,
          label: agentKeyFile.label,
          attestation,
          revocationListPath,
        },
        gatewayUrl: env.KASGATE_GATEWAY_URL ?? agentKeyFile.gatewayUrl,
        kaspaApiUrl: env.KASPA_REST_URL,
      });
      const status = await client.getWalletStatus();
      io.stdout(redactSecrets(JSON.stringify(status, null, 2) + "\n", key.redactionTokens()));
      return 0;
    }

    const { wallet, key } = loadWallet(walletPath);
    const effective = resolveEffectivePolicy(wallet.policy, env);
    const client = new KasGateAgentClient({
      key,
      policy: effective,
      ledger,
      env,
      earnLedger,
      gatewayUrl: env.KASGATE_GATEWAY_URL ?? wallet.gatewayUrl,
      kaspaApiUrl: env.KASPA_REST_URL,
    });
    const status = await client.getWalletStatus();
    io.stdout(redactSecrets(JSON.stringify(status, null, 2) + "\n", key.redactionTokens()));
    return 0;
  }

  if (parsed.command === "serve") {
    const { client } = initializeServeClient({
      walletPath,
      ledgerPath,
      earnLedgerPath,
      agentKeysDir,
      revocationListPath,
      flags: parsed.flags,
      env,
      io,
    });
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
