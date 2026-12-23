# @kasgate/mcp-server

MCP server and local Kaspa Agent Wallet for calling KasGate HTTP 402 and Machine Payments Protocol (`method="kaspa"`) endpoints from Claude Desktop, Cursor, and ChatGPT.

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

To restrict calls to an explicit seller allowlist:

```json
{
  "mcpServers": {
    "kasgate": {
      "command": "npx",
      "args": ["-y", "@kasgate/mcp-server"],
      "env": {
        "KASGATE_MAX_PER_PAYMENT_KAS": "5",
        "KASGATE_DAILY_CAP_KAS": "25",
        "KASGATE_ALLOWED_SLUGS": "kas-price,gatekeeper"
      }
    }
  }
}
```

## Exposed MCP Tools

The server exposes exactly four tools over stdio JSON-RPC 2.0:

| Tool | Description |
| --- | --- |
| `list_directory` | Fetch public endpoints from `/v1/directory` with optional `search` and `category` filters. |
| `quote_endpoint` | Probe `/p/<slug>` to inspect quoted KAS and sompi price, supported rails (MPP and x402), and policy status without paying. |
| `call_paid_endpoint` | Execute a paid call through the Agent Wallet guardrail layer, returning status, body, receipt metadata, and remaining daily spend headroom. |
| `wallet_status` | Return the public Kaspa address, network, balance, active spend caps, 24h spend usage, and seller allowlist. Never returns private keys. |

## Security Model and Guardrails

- **Strict file permissions:** `~/.kasgate/wallet.json` and `~/.kasgate/spend-ledger.json` are written atomically with `0600` permissions inside a `0700` directory. On POSIX systems, loading a group or world readable file fails closed until `chmod 600` is applied.
- **Exact sompi per payment cap:** `maxPerPaymentKas` (`KASGATE_MAX_PER_PAYMENT_KAS`, default `5` KAS) is checked in `BigInt` sompi before signing. Non positive or malformed caps fail closed.
- **Persistent 24h daily spend cap:** `dailyCapKas` (`KASGATE_DAILY_CAP_KAS`, default `25` KAS) is tracked in `~/.kasgate/spend-ledger.json` across process restarts. Corrupted ledger files fail closed.
- **Approved seller allowlist:** When `allowedSlugs` (`KASGATE_ALLOWED_SLUGS`) is non empty or `allowlistMode` is `"strict"`, unlisted slugs are refused before making any network request.
- **Prompt injection defense:** No MCP tool can raise spend caps, clear the spend ledger, change the seller allowlist, or export the private key. Policy changes happen only through the local CLI (`kasgate-mcp init`, `kasgate-mcp policy set`), environment variables, or local config files.
- **Zero secret leakage:** Private key material is isolated in a private class field and redacted from stdout, stderr, and tool responses.

## CLI Reference

```bash
kasgate-mcp [serve]               # Start stdio JSON-RPC 2.0 MCP server (default)
kasgate-mcp init [options]        # Create or configure local Agent Wallet (0600)
kasgate-mcp policy show           # Inspect stored and effective spend policy
kasgate-mcp policy set [options]  # Update local spend caps or allowlist
kasgate-mcp status                # Print public wallet address, balance, and 24h spend
```

## Development

```bash
npm ci
npm run typecheck
npm run build
npm test
```
