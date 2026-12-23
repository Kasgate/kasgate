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

## Exposed MCP Tools

The server exposes exactly five tools over stdio JSON RPC 2.0:

| Tool | Description |
| --- | --- |
| `list_directory` | Fetch public endpoints from `/v1/directory` with optional `search` and `category` filters. |
| `quote_endpoint` | Probe `/p/<slug>` to inspect quoted KAS and sompi price, supported rails (MPP and x402), and policy status without paying. |
| `call_paid_endpoint` | Execute a paid call through the Agent Wallet guardrail layer, returning status, body, receipt metadata, and remaining daily spend headroom. |
| `wallet_status` | Return the public Kaspa address, network, balance, active spend caps, 24h spend usage, seller allowlist, and active agent sub key scope. Never returns private keys. |
| `agent_ledger_summary` | Return a read only summary of verified earned receipts, spend totals, net KAS balance, and per agent key totals. Never mutates policy or exposes private keys. |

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

## Development

```bash
npm ci
npm run typecheck
npm run build
npm test
```
