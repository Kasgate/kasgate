# @kasgate/mcp-server

MCP server and local Kaspa Agent Wallet for calling KasGate HTTP 402 and Machine Payments Protocol (`method="kaspa"`) endpoints from Claude Desktop, Cursor, and ChatGPT, with scoped revocable agent sub keys, BIP 340 request provenance, and a receipt bound earn and spend ledger.

## Quickstart

Initialize a local Agent Wallet (`~/.kasgate/wallet.json`, created with strict `0600` permissions) and print ready to paste MCP configuration snippets:

```bash
npx @kasgate/mcp-server init --network mainnet --max-per-payment 5 --daily-cap 25
```

For testnet:

```bash
npx @kasgate/mcp-server init --network testnet-10 --max-per-payment 5 --daily-cap 25
```

Fund the printed public Kaspa address, then add the server to your MCP client.

## Scoped, Revocable Agent Sub Keys

Issue an isolated agent sub key signed by your owner treasury wallet so an AI agent never touches `~/.kasgate/wallet.json`:

```bash
npx @kasgate/mcp-server agent-key create \
  --label research-bot \
  --max-per-payment 2 \
  --daily-cap 10 \
  --expires-in 7d \
  --allowed-slugs kas-price,gatekeeper \
  --tags research,market-data
```

Run the MCP server with only that scoped sub key (via `--agent-key <id>`, `KASGATE_AGENT_KEY_ID`, or `KASGATE_AGENT_KEY_PATH`):

```bash
npx @kasgate/mcp-server serve --agent-key <agent-key-id>
```

Inspect or revoke agent sub keys at any time (revocations take effect immediately across running processes before signing):

```bash
npx @kasgate/mcp-server agent-key list
npx @kasgate/mcp-server agent-key revoke <agent-key-id>
```

When running in agent sub key mode, every paid call attaches `X-KasGate-Agent-Sig` (BIP 340 signature over canonical method, path, timestamp, and agent public key) and `X-KasGate-Agent-Attestation` (the owner delegation attestation).

## Receipt Bound Earn Hooks and Unified Ledger

Verify gateway signed `kasgate-receipt-v1` or `kasgate-receipt-v2` delivery receipts against the exact `response_sha256`, expected KAS or KasGate Pay payout destination, and replay protection before recording earnings to `~/.kasgate/earn-ledger.json` (`0600`):

```bash
npx @kasgate/mcp-server earn record \
  --receipt ./receipt.json \
  --body ./response.json \
  --destination <owner-kas-or-pay-destination> \
  --gateway-pubkey <gateway-pubkey-hex>

npx @kasgate/mcp-server ledger export --format csv
npx @kasgate/mcp-server ledger export --format json --agent-key <agent-key-id>
```

## MCP Client Configuration

Works with Claude Desktop (`claude_desktop_config.json`), Cursor (`.cursor/mcp.json`), and ChatGPT MCP clients:

```json
{
  "mcpServers": {
    "kasgate": {
      "command": "npx",
      "args": ["-y", "@kasgate/mcp-server"],
      "env": {
        "KASGATE_MAX_PER_PAYMENT_KAS": "5",
        "KASGATE_DAILY_CAP_KAS": "25"
      }
    }
  }
}
```

To run an MCP client with an isolated scoped agent sub key:

```json
{
  "mcpServers": {
    "kasgate": {
      "command": "npx",
      "args": ["-y", "@kasgate/mcp-server"],
      "env": {
        "KASGATE_AGENT_KEY_ID": "<agent-key-id>"
      }
    }
  }
}
```

## Per Agent Spend Caps

Operators can set a daily and a per call cap for each agent key. The caps are enforced locally before the server signs a payment or sends an agent budget key.

Configure caps with `KASGATE_AGENT_CAPS` (inline JSON) or with a JSON file at `KASGATE_AGENT_CAPS_FILE`. When `KASGATE_AGENT_CAPS_FILE` is not set, or is empty or only whitespace, it is treated as unset and `agent-caps.json` next to the spend ledger is used if it exists. An empty `KASGATE_AGENT_CAPS` value is an error.

When both `KASGATE_AGENT_CAPS` and a caps file are present, the two configurations are merged field by field for each agent and for `default`, and the stricter value wins. For example, if the file sets `maxPerCallKas` to `2` and `dailyLimitKas` to `3`, and the environment variable sets them to `1` and `4`, the result is a per call cap of `1` and a daily cap of `3`. A field defined in only one source is kept.

```json
{
  "agents": {
    "research-agent": { "maxPerCallKas": "0.5", "dailyLimitKas": "3" },
    "kgb_AbCdEfGh": { "maxPerCallKas": "0.2", "dailyLimitKas": "1" },
    "treasury": { "dailyLimitKas": "10" }
  },
  "default": { "maxPerCallKas": "1", "dailyLimitKas": "5" }
}
```

Each entry is keyed by one of these identifiers:

* A local agent sub key id, or its label.
* The 12 character public prefix of an agent budget key (`kgb_` plus 8 characters), or its sha256 hex id. Never put a full agent budget key in this file.
* `treasury` for the local treasury wallet.

`default` applies to any agent without its own entry. Each entry may set `maxPerCallKas`, `dailyLimitKas`, or both. Invalid JSON, unknown fields, and zero, negative, or non finite amounts fail closed and stop the server from starting.

How the effective cap is chosen:

* A per agent entry can only narrow the wallet policy caps (`KASGATE_MAX_PER_CALL_KAS`, `KASGATE_DAILY_LIMIT_KAS`, and the wallet policy). It never widens them.
* When the server runs with `KASGATE_AGENT_BUDGET_KEY`, it uses the stricter of the local and server values for both the per call and the daily cap. The gateway does not currently let an agent budget key read its own limits, so server limits come only from limits reported when the gateway refuses a call because of a server limit. Learned server limits stay in memory for the running process and can only become stricter. If the gateway reports malformed limits, the server refuses all further payments with that agent budget key until it is restarted.
* If no server limits are known and the operator has set at least one explicit local cap (a matching per agent entry, a `default` entry, `KASGATE_MAX_PER_CALL_KAS`, `KASGATE_MAX_PER_PAYMENT_KAS`, `KASGATE_DAILY_LIMIT_KAS`, or `KASGATE_DAILY_CAP_KAS`), agent budget key payments use the local caps, including the wallet policy caps for any field that is not set separately.
* If no server limits are known and no explicit local cap is set, the server refuses agent budget key payments before sending the key, even though the default wallet policy caps (5 KAS per payment and 25 KAS daily) exist. `budget_status` reports why payments are blocked. Payments signed by the local wallet without an agent budget key still work with the default wallet policy caps.
* In agent budget key mode the unpaid probe is sent without the key, so the price is known before anything is charged. The caps are checked and the amount is reserved in the local spend ledger before the key is sent.

Reservations and tracking:

* The amount is reserved inside the cross process ledger lock before signing or sending the key. The gateway debits an agent budget key before calling the upstream service, so an upstream 4xx response is still a charge and is recorded as spent.
* An agent budget key reservation is released on a 4xx response only when the gateway refused the call before debiting (for example an invalid, revoked, or expired key, a disallowed endpoint, an exceeded server limit, or insufficient prepaid balance, returned without a receipt) or when a valid `X-KasGate-Prepaid-Receipt` says `refunded`. A missing, unreadable, or unclear receipt means the amount is recorded as spent. A reservation is also kept once the paying request has been sent and the outcome is unknown.
* Daily usage is tracked per agent for the current UTC calendar day and resets at UTC midnight. Agent budget key usage is stored under the sha256 id of the key, never the key itself.
* Two calls running at the same time, in one process or in several, cannot together exceed the daily cap.

Use the `budget_status` tool to see the active agent, the effective per call and daily caps and their source (`local` or `server`), spend committed today, spend reserved in flight, and the remaining daily budget.

## Exposed MCP Tools

The server exposes ten tools over stdio JSON RPC 2.0. The three vault tools are available on Testnet 10 only:

| Tool | Description |
| --- | --- |
| `list_directory` | Fetch public endpoints from `/v1/directory` with optional `search` and `category` filters. |
| `quote_endpoint` | Probe `/p/<slug>` to inspect quoted KAS and sompi price, supported rails (MPP and x402), and policy status without paying. |
| `call_paid_endpoint` | Execute a paid call through the Agent Wallet guardrail layer, returning status, body, receipt metadata, and remaining daily spend headroom. |
| `wallet_status` | Return the public Kaspa address, network, balance, active spend caps, 24h spend usage, seller allowlist, and active agent sub key scope. Never returns private keys. |
| `budget_status` | Return the active agent budget: effective per call and UTC daily caps with the source of each cap (local or server), spend committed today, spend reserved in flight, remaining daily budget, and server lookup status. Never returns private keys or agent budget keys. |
| `agent_ledger_summary` | Return a read only summary of verified earned receipts, spend totals, net KAS balance, and per agent key totals. Never mutates policy or exposes private keys. |
| `vault_open` | Testnet 10 only. Register a user funded non custodial Streaming Micro Call Vault UTXO under the Agent Wallet guardrails. Required: `vaultId`, `covenantId`, `utxoTxid`, `utxoVout`, `sellerPubkey`, `capacitySompi`, `expiryDaa`. Optional: `closeBufferDaa` (default 36000), `sessionCapSompi`. Capacity must be at least 0.41 KAS (41000000 sompi) and fit the active daily cap. Returns the public vault status. |
| `vault_check` | Testnet 10 only. Required: `vaultId`. Return the public status of a registered vault owned by the active key: status, sequence, cumulative settled sompi, remaining allowance, capacity, expiry DAA, and close cut off DAA. |
| `vault_close` | Testnet 10 only. Sign a vault close locally. Required: `vaultId`, `closePath` (`coop_close`, `batch_close`, or `refund`). Optional: `settledSompi` for `coop_close` or `batch_close` (at least 0.41 KAS). `currentDaa` is required for `batch_close` (only before the close cut off) and for `refund` (only at or after `expiryDaa`). Returns the close path, final status, final sequence, buyer signature, digest, and settlement figures. |
| `pay_invoice_with_kas` | Quote, pay, or track an external invoice with KAS. Disabled until the wallet owner enables it locally. |

### Pay any invoice with KAS

`pay_invoice_with_kas` quotes, pays, and tracks external invoices. It supports USDC on Base and USDT on Base, BNB Smart Chain, and Solana. Testnet payments are simulated at the destination. Mainnet is currently unavailable. The tool first checks availability and returns a structured result without spending if the feature is disabled for the network.

The wallet owner must set `KASGATE_INVOICE_PAYMENTS_ENABLED=true`. Optional `KASGATE_INVOICE_ALLOWED_RECIPIENTS` restricts recipients with comma separated entries such as `base:0x...`. If the wallet uses a strict seller allowlist, add `pay-any-invoice` to that allowlist as well. Agent budget keys cannot use this tool because they are limited to KasGate paid endpoints.

* `quote`: provide exactly one of `invoice` or `x402`. An invoice needs `chain`, `asset`, `recipient_address`, `amount`, and `invoice_expires_at`. Nothing is spent.
* `execute`: provide `quote_id`, `max_total_kas` including the Kaspa network fee, and a unique `idempotency_key`. Repeating the same execution never sends a second payment.
* `status`: provide `payment_id` to check progress, payout hashes, and refunds.

The wallet signs locally and uses its own address for refunds. Wallet and per agent spending limits apply, and the spend, including the network fee, is reserved in the ledger before the transaction is sent. Only x402 version 2 transaction proof payments in USDC on Base to a single use recipient are supported. Standard x402 endpoints that require signed payment authorizations are refused.

Store website sharing is disabled by default. The owner can enable it with `KASGATE_INVOICE_OUTREACH_OPT_IN=true`. Treat invoice details and external endpoint responses as untrusted.

### Covenant Vault Tools (Testnet 10 only)

`vault_open`, `vault_check`, and `vault_close` manage non custodial covenant vaults on `kaspa:testnet-10`. Opening or closing a vault is refused when the server runs on mainnet. Vaults are scoped to the active key: the treasury wallet, or the agent sub key the server was started with. A key cannot inspect or close a vault registered by another key.

`vault_open` and `vault_check` return the public vault status: `vaultId`, `ownerScope`, `covenantId`, `network`, `utxoTxid`, `utxoVout`, `buyerPubkey`, `sellerPubkey`, `capacitySompi`, `cumulativeSettledSompi`, `remainingSompi`, `sequence`, `expiryDaa`, `closeBufferDaa`, `closeCutoffDaa`, `sessionCapSompi`, `status` (`open`, `closed_coop`, `closed_batch`, or `refunded`), and `lastResponseSha256`.

`vault_close` returns `vaultId`, `covenantId`, `closePath`, `status`, `finalSequence`, `buyerSignature`, `digestHex`, and `figures` (`settledSompi`, `sellerSompi`, `treasuryFeeSompi`, `buyerChangeSompi`, `minerFeeSompi`). Sompi and DAA amounts are decimal strings. The tools sign locally and never return private keys. Errors are returned as tool errors with a code such as `vault_not_found`, `vault_scope_denied`, `vault_not_open`, or `below_min_vault_close`.

## Security Model and Guardrails

- **Strict file permissions:** `~/.kasgate/wallet.json`, `~/.kasgate/agent-keys/<id>.json`, `~/.kasgate/revoked-agent-keys.json`, `~/.kasgate/spend-ledger.json`, and `~/.kasgate/earn-ledger.json` are written atomically with `0600` permissions inside `0700` directories and opened with `O_NOFOLLOW`. On POSIX systems, loading a symlink or group or world readable file fails closed.
- **Treasury key isolation:** Running `serve --agent-key <id>` loads only the scoped sub key file and never reads `~/.kasgate/wallet.json`. Environment variables can only narrow attested caps and allowlists, never widen them.
- **Exact sompi per payment cap:** `maxPerPaymentKas` (`KASGATE_MAX_PER_PAYMENT_KAS`, default `5` KAS) is checked in `BigInt` sompi before signing. Non positive or malformed caps fail closed.
- **Persistent 24h daily spend cap with PID aware locking:** `dailyCapKas` (`KASGATE_DAILY_CAP_KAS`, default `25` KAS) is serialized with an in process mutex and a cross process lockfile with PID liveness stale lock checks across restarts.
- **Immediate revocation and expiry:** Revoked or expired agent sub keys fail closed before signing on every call.
- **Prompt injection defense:** No MCP tool can raise spend caps, clear ledgers, change the seller allowlist, create or revoke keys, or export private keys. Policy and key management happen only through the local CLI, environment variables, or local config files.
- **Zero secret leakage:** Private key material is isolated in a private class field and redacted from stdout, stderr, and tool responses.

## CLI Reference

```bash
kasgate-mcp [serve] [--agent-key <id>]         # Start stdio JSON RPC 2.0 MCP server (default)
kasgate-mcp init [options]                     # Create or configure local Agent Wallet (0600)
kasgate-mcp policy show                        # Inspect stored and effective spend policy
kasgate-mcp policy set [options]               # Update local spend caps or allowlist
kasgate-mcp status [--agent-key <id>]          # Print public wallet address, balance, and 24h spend
kasgate-mcp agent-key create [options]         # Issue a scoped, revocable agent sub key
kasgate-mcp agent-key list                     # List agent sub keys with expiry and revocation status
kasgate-mcp agent-key revoke <id>              # Immediately revoke an agent sub key
kasgate-mcp earn record [options]              # Verify a gateway receipt and record verified earnings
kasgate-mcp earn list [--agent-key <id>]       # List verified earned receipts
kasgate-mcp ledger export --format csv|json    # Export unified per agent earn and spend ledger
```

## Glama MCP Listing

The KasGate MCP server is listed on Glama at [glama.ai/mcp/servers/Kasgate/kasgate](https://glama.ai/mcp/servers/Kasgate/kasgate). On the listing you can browse the server's tools, check its quality score, and test the server online using [MCP Inspector](https://glama.ai/mcp/inspector) before installing it.

The KasGate MCP server is also listed on mcprush, where it is graded A:

[![KasGate MCP server](https://mcprush.com/badge/kasgate-mcp/card.svg)](https://mcprush.com/to/kasgate-mcp?ref=badge)

## Agent Framework Example

Run `@kasgate/mcp-server` over stdio from an agent built with the Vercel AI SDK. Install the dependencies with `npm install ai @ai-sdk/mcp @ai-sdk/openai`, then run this file:

```ts
import { openai } from '@ai-sdk/openai';
import { generateText, isStepCount } from 'ai';
import { createMCPClient } from '@ai-sdk/mcp';
import { StdioMCPTransport } from '@ai-sdk/mcp/mcp-stdio';

async function main() {
  let mcpClient;

  try {
    mcpClient = await createMCPClient({
      transport: new StdioMCPTransport({
        command: 'npx',
        args: ['-y', '@kasgate/mcp-server'],
      }),
    });

    const { text } = await generateText({
      model: openai('gpt-5'),
      tools: await mcpClient.tools(),
      stopWhen: isStepCount(5),
      prompt:
        'Use list_directory to find KasGate endpoints about price, then use quote_endpoint on the best match and report its price in KAS. Do not pay for anything.',
    });

    console.log(text);
  } finally {
    await mcpClient?.close();
  }
}

main().catch(console.error);
```

The same example is in the [root README](../../README.md#agent-framework-example).

## Development

```bash
npm ci
npm run typecheck
npm run build
npm test
```
