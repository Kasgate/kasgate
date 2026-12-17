# KasGate Mainnet Beta cutover runbook

This runbook is the single checklist for moving KasGate from the testnet-10 (TN10) beta to the **Mainnet Beta**.
It prepares the switch; it does not perform it. **Nothing in this document runs until the project owner gives
the explicit cutover go-ahead.** No step here changes DNS, Cloudflare, the Tunnel or the VPS by itself.

Related: [DEPLOY.md section 9](../DEPLOY.md#9-mainnet-beta-deployment-paths-option-1-and-option-2) (deployment paths
and hostname layout), [RUNBOOK.md section 8A](../RUNBOOK.md#8a-mainnet-beta-pre-staging-option-1-external-rpc)
(pre-staging), [`infra/.env.mainnet.example`](../../infra/.env.mainnet.example) (mainnet env template).

## 1. Launch architecture

| Item | Mainnet Beta |
| --- | --- |
| Host | The same VPS that runs the TN10 beta. The mainnet stack is a separate compose project (`kasgate-mainnet`) with its own env file, Postgres and Redis, on separate loopback ports. |
| TN10 | **Stays live until cutover**, unchanged (its own `kaspatest:` treasury, the 150 bps v1 402 fallback and, for channels opened there before the channel-fee upgrade, the 1.5 % channel close; new TN10 channel opens use 1.0 % (100 bps) since that upgrade). **At cutover** the TN10 stack is shut down, the legacy 1.5 % fee path is retired with it, and `testnet.kasgate.app` / `gw-testnet.kasgate.app` redirect (301) to `https://kasgate.app` (section 5.1). Keep the TN10 stack's data, volumes and backups until the rollback window closes (section 8). |
| Hostnames | `kasgate.app` (and `www`) = web app, `gw.kasgate.app` = gateway. Until cutover `kasgate.app/*` is a temporary 302 to the TN10 site. After cutover `testnet.kasgate.app` and `gw-testnet.kasgate.app` are permanent redirects to `https://kasgate.app`. |
| Fee / treasury address | `kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr` (version 1 ECDSA P2PK, 33-byte payload) as `KASGATE_TREASURY_ADDRESS`, the mainnet fee address (section 3). Applied **only at cutover**, on the project owner's go-ahead; TN10 keeps its current treasury. |
| Stablecoin swaps | **Primary swap liquidity partner only at launch.** The fallback swap partner is deferred to after launch: leave its API credentials unset. `SWAP_PROVIDER_MODE=live`. |
| KasGate Pay fee | **"0% under 26.67 KAS, 0.75% from 26.67 KAS"** (`PLATFORM_FEE_BPS=75`; the fee is waived below 26.67 KAS, so no Pay order pays more than 0.75 %). |
| 402 (GateKeeper) | **Fee version 2 only, 1.0 % (100 bps).** Mainnet has no 150 bps v1 fallback. |
| Kaspa nodes | **Five pinned free public wRPC Borsh nodes** (no paid node): primary + 4 fallbacks across four separate clusters, automatic failover with cooldown-limited failback, and 2-node confirmation before any Kaspa L1 payment is marked paid (section 2). |
| `/v1/directory` | `platform_fee_bps: 100` on `kaspa:mainnet` (150 stays on TN10 for the legacy contract). |
| Channels | `CHANNELS_ENABLED=false` on mainnet at launch (`mainnet_strict` refuses to start otherwise). The beta capacity cap `CHANNEL_BETA_MAX_CAPACITY_SOMPI=500000000000` (5,000 KAS; `0` disables) is enforced on `POST /v1/channels` (400 `channel_capacity_exceeds_beta_cap`) and reported in the `X-KasGate-Channel-Max-Capacity-Sompi` response header of `GET /v1/channels/params` (`0` = disabled). |

### 1.1 Channel close fee: 1.0 % on chain (same rate as GateKeeper), shown up front

The on-chain channel close fee is **100 bps (1.0 %) of the settled amount, minimum 0.2 KAS**, the same rate as the
GateKeeper 402 v2 fee. It is compiled into the pinned covenant `apps/gateway/app/channels/channel.sil`
(`pct = (settled * 10 + 999) / 1000`, floor `20000000` sompi), whose source hash is pinned (`SOURCE_SHA256`
`239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338`) and compiled identically by the gateway, the Python
buyer SDK and the JS client. The covenant constructor takes only buyer, seller, treasury script, network, timeout and
max miner fee: the rate is not a parameter, so every new channel opens on the 1.0 % covenant.

**Channels opened earlier on the 1.5 % covenant keep closing at 150 bps.** Their script is fixed on chain, so the
earlier source stays pinned next to the current one (`channel_v1_150bps.sil`, `LEGACY_SOURCE_SHA256`
`16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221`). No migration is needed: the gateway recompiles a
recorded channel's `script_public_key` against both pinned sources and uses the rate of the one that matches (cached).
The SDKs pick the source from the channel's `source_sha256` (buyer) or by matching the snapshot script (merchant
close), so refunds, vouchers and closes on those channels keep working. Both covenants share the same
`MAX_FEE_BASE` voucher bound.

The exact close fee is surfaced before anyone funds a channel:

- `GET /v1/channels/params` returns the response headers `X-KasGate-Channel-Close-Fee-Bps: 100` and
  `X-KasGate-Channel-Close-Fee-Floor-Sompi: 20000000` (plus `X-KasGate-Channel-Max-Capacity-Sompi`). The JSON body
  stays exactly the strict `ChannelParams` object.
- Merchant channel reads (`GET /v1/merchant/channels...`) return `close_fee_bps` next to `close_fee_sompi` per
  channel: `100` for channels on the current covenant, `150` for channels opened on the 1.5 % covenant.
- This runbook and the launch notes state 1.0 % (minimum 0.2 KAS) for channel closes.

Mainnet stays v2-only at 1.0 %: channels are off at launch (`CHANNELS_ENABLED=false`), and any mainnet channel is
opened on the 1.0 % covenant. The 1.5 % covenant only exists for channels opened on TN10 and retires with the TN10
stack at cutover (section 5.1).

## 2. Pinned mainnet Kaspa nodes: free public primary + 4 fallbacks, automatic failover, 2-node confirmation

Mainnet refuses an empty `KASPA_RPC_URL` (no unpinned public Resolver), so the gateway talks only to wRPC Borsh
endpoints pinned in the env file. Every pinned node must report `networkId = mainnet`, `isSynced = true` and
`hasUtxoIndex = true`. For Mainnet Beta we pin **five free public nodes across four separately hosted clusters** (no
paid node): one primary in `KASPA_RPC_URL` and four fallbacks in `KASPA_RPC_FALLBACK_URLS`, so two more nodes stand
behind the first three. Running our own `kaspad`
(Option 2 in DEPLOY.md section 9) stays the scale-up path once the host meets the node minimums in
[`infra/node/README.md`](../../infra/node/README.md) (16-32 GB RAM, 640 GB+ NVMe, hours of initial sync).

### 2.1 Vetted endpoints (live read-only preflight, 2026-12-17)

All five are Kaspa Public Node Network (PNN) nodes, the community-run network behind the official `Resolver`
(`rpc/wrpc/client/Resolvers.toml` in rusty-kaspa). The first three each sit in a different cluster on its own domain
(`kaspa.blue`, `kaspa.red`, `kaspa.stream`); the two backups added for Mainnet Beta are on a fourth cluster and DNS zone,
`kaspa.green`, so one cluster or DNS zone going down still leaves at least three nodes. They are free, TLS-only and
need no key, so the URLs are not secrets.

| Role | URL | Cluster | Preflight result |
| --- | --- | --- | --- |
| Primary | `wss://luna.kaspa.blue/kaspa/mainnet/wrpc/borsh` | kaspa.blue | PASS: mainnet, synced, UTXO index, v2.1.0, connect ~110 ms, median RPC ~7 ms, clean disconnect |
| Fallback 1 | `wss://isla.kaspa.red/kaspa/mainnet/wrpc/borsh` | kaspa.red | PASS: mainnet, synced, UTXO index, v2.1.0, connect ~105-120 ms, median RPC ~6-9 ms, clean disconnect |
| Fallback 2 | `wss://eric.kaspa.stream/kaspa/mainnet/wrpc/borsh` | kaspa.stream | PASS: mainnet, synced, UTXO index, v2.1.0, connect ~190 ms, median RPC ~45 ms, clean disconnect |
| Fallback 3 | `wss://dina.kaspa.green/kaspa/mainnet/wrpc/borsh` | kaspa.green | PASS: mainnet, synced, UTXO index, v2.1.0, connect ~190-200 ms, median RPC ~50 ms, clean disconnect |
| Fallback 4 | `wss://eva.kaspa.green/kaspa/mainnet/wrpc/borsh` | kaspa.green | PASS: mainnet, synced, UTXO index, v2.3.0 (a second node software version), connect ~600 ms, median RPC ~120-125 ms, clean disconnect |

Why these: the fastest passing node in each of three different clusters for the first three, all within a few DAA scores of each other,
and `eric.kaspa.stream` is one of the canonical node names listed in the rusty-kaspa resolver config, so it is the
least likely to be renamed. Two runs (sampling 16 Resolver picks plus the canonical names) passed 10 of 17 candidates;
the `kaspa-ng.org` hosts used by some wallets did not accept wRPC Borsh connections, and two canonical
`kaspa.green` / `kaspa.blue` names did not connect. Latencies were measured from an outside host; re-run the check from
the VPS at cutover.

Backups 3 and 4 (added 2026-12-17 after two more live runs: 9 of 9 named candidates passed, all within ~25 DAA
scores): no public wRPC Borsh endpoint outside the four PNN DNS zones passed, and Resolver sampling returned only those
zones, so both backups come from the one zone not yet used, `kaspa.green`: `dina.kaspa.green` (fastest there) and
`eva.kaspa.green` (runs v2.3.0, so one node software bug cannot take out every pinned node). Other passing spares, in
case one is retired: `ella.kaspa.red`, `ava.kaspa.stream`, `kate.kaspa.red`, `emma.kaspa.stream`.

Caveat: all five are PNN nodes. They are independently hosted clusters, not independent software operators. Running
our own node later (or adding a provider outside PNN as a fallback) removes that shared dependency.

### 2.2 Re-run the preflight at cutover

```bash
# from the gateway virtualenv or image (needs the kaspa SDK); read-only: get_server_info + get_block_dag_info only
python infra/ops/vet_mainnet_rpc.py --from-env --require 5       # KASPA_RPC_URL + KASPA_RPC_FALLBACK_URLS (5 nodes)
python infra/ops/vet_mainnet_rpc.py --resolver 16 --require 3    # discovery: sample public Resolver picks
```

It passes a node only when it uses `wss://`, reports mainnet, `isSynced` and `hasUtxoIndex` exactly true, lags the best
node by at most 600 DAA scores, connects in under 3 s with a median RPC under 1 s, and disconnects cleanly. It exits 0
only when at least `--require` nodes pass. It prints `scheme://host/path` only, never credentials or query strings.
If a pinned node fails, replace it with the best passing node from another cluster.

### 2.3 Settings

```bash
KASPA_RPC_URL=wss://luna.kaspa.blue/kaspa/mainnet/wrpc/borsh
KASPA_RPC_FALLBACK_URLS=wss://isla.kaspa.red/kaspa/mainnet/wrpc/borsh,wss://eric.kaspa.stream/kaspa/mainnet/wrpc/borsh,wss://dina.kaspa.green/kaspa/mainnet/wrpc/borsh,wss://eva.kaspa.green/kaspa/mainnet/wrpc/borsh
# On by default on mainnet; shown for clarity.
KASPA_RPC_REQUIRE_QUORUM=true
KASPA_RPC_QUORUM_NODES=2
KASPA_RPC_QUORUM_TIMEOUT_SECONDS=15
KASPA_RPC_FAILBACK_SECONDS=300
CHANNEL_BETA_MAX_CAPACITY_SOMPI=500000000000   # 5,000 KAS beta cap (unchanged)
```

Startup refuses: a fallback list without `KASPA_RPC_URL`; more than 4 fallbacks; duplicate nodes (compared after
normalizing case, a trailing dot on the host, the default `:443` / `:80` port and a trailing slash); a primary or
fallback that is not `ws://` / `wss://`; on mainnet, any pinned URL that looks like a testnet/devnet node or that uses
plaintext `ws://` to a remote public host, including numeric, hex or octal single-label encodings of an IP address
(plaintext stays allowed only for private hosts such as `ws://kaspad:17110`).

**Mainnet never silently runs single-node confirmation.** On mainnet, startup also refuses fewer pinned URLs than
`KASPA_RPC_QUORUM_NODES` (default 2), unless `KASPA_RPC_ALLOW_SINGLE_NODE=true` is set explicitly for a single
self-hosted mainnet node. `KASPA_RPC_REQUIRE_QUORUM=true` with fewer pinned URLs than `KASPA_RPC_QUORUM_NODES` is
refused on any network. The node handshake still refuses any node on the wrong network or without a UTXO index.
testnet-10 is unchanged: `KASPA_RPC_FALLBACK_URLS` is empty by default and quorum is off unless asked for.

### 2.4 Failover and failback

- The gateway uses the primary. When a connect, handshake or RPC call fails (connection error, timeout, `isSynced`
  not true, `hasUtxoIndex` not true, wrong network), it drops that node and moves to the next pinned URL (primary,
  fallback 1, 2, 3, 4, then back to the primary). Concurrent failures of the same connection move it one step only.
  With every pinned node down, payment calls fail closed (503, retryable), as with a single node.
- While on a fallback, the supervisor probes the primary at most once every `KASPA_RPC_FAILBACK_SECONDS` (default
  300 s). It fails back only after the primary passes the full handshake on a separate connection, so a flaky
  primary does not cause flapping. A failback is not counted as a failover.
- `/healthz` reports `rpc_configured_nodes`, `rpc_active_url` (a role label only: `primary` or `fallback1` to `fallback4`; never a URL, hostname, path or credential), `rpc_using_fallback`,
  `rpc_failover_count`, `rpc_last_failover_at` and `rpc_quorum_nodes`. Running on a healthy fallback is still
  `"status": "ok"`. The health monitor alerts on the failover itself (section 7).

### 2.5 2-node confirmation before a payment counts as paid

On mainnet (unless `KASPA_RPC_ALLOW_SINGLE_NODE=true` with a single pinned node), or with
`KASPA_RPC_REQUIRE_QUORUM=true` anywhere, every Kaspa L1 payment is checked on an independent second pinned node
before it is marked paid. The second node is never one of the nodes that served this payment's lookup, input check,
submit or acceptance poll, even if a failover or failback changed the active node in between; if the verifying node
cannot be identified, the payment is not marked paid (503, retryable). That covers 402 `kaspa-exact-v1` /
`kaspa-exact-v2` settlement, prepaid top-ups, k402 `kaspa-utxo`, KasGate Pay L1 settlement checks, and the
stablecoin swap buyer transaction (its treasury fee and deposit outputs). The second node must report the same paying outputs (merchant and fee outputs only, never payer change) in its
UTXO index (or its mempool too when `SETTLEMENT_MODE=mempool`). It polls for up to
`KASPA_RPC_QUORUM_TIMEOUT_SECONDS` to allow for propagation.

- Agreement: the payment proceeds as before.
- A different amount or script for a paying output: refused at once with a non-retryable `quorum_disagreement`
  (HTTP 409 on the 402 paths, 422 on the stablecoin swap path, `quorum_disagreement` on KasGate Pay) and logged.
  Not paid.
- Second node unreachable, unsynced, or not seeing the payment yet: not paid. The buyer gets the usual retryable
  `rpc_unavailable` (503) and retries the same payment; a resubmitted duplicate is idempotent.

## 3. Owner-supplied inputs required at cutover

1. **Mainnet treasury / fee address** (`KASGATE_TREASURY_ADDRESS`, the mainnet fee address that receives every fee
   output): `kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr`. It is a valid mainnet bech32
   address, version 1 ECDSA P2PK with a 33-byte payload (`kaspa:qyp...`), and the gateway's address validation, the
   mainnet config load and the channel covenant compile all accept it (`test_mainnet_config_dry_run.py`). It is set in
   `infra/.env.mainnet` **only at cutover, on the project owner's go-ahead**; the TN10 configuration and its treasury
   stay as they are. Never a `kaspatest:` address.
2. **Live API key for the swap liquidity partner**, plus the **Base refund address** and **Kaspa (`kaspa:`) refund address** for the live smoke-test swap of at most $10.
3. **Pinned mainnet nodes**: `KASPA_RPC_URL` + `KASPA_RPC_FALLBACK_URLS` (section 2; the vetted free public defaults need no account or key).
4. **DNS / Cloudflare cutover go-ahead**: explicit approval to remove the temporary 302 on `kasgate.app` and route `kasgate.app` + `gw.kasgate.app` to the mainnet stack.
5. Fresh mainnet secrets: `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `ENCRYPTION_KEY` (and a mainnet receipt signing key only if one is approved). Generated by the owner, stored only in `infra/.env.mainnet` (mode 600), never committed.
6. An alert destination for `ALERT_WEBHOOK_URL` (section 7).

## 4. Pre-flight checklist

- [ ] The release commit on `main` is the one approved for launch; CI is green.
- [ ] `apps/gateway/tests/test_mainnet_config_dry_run.py` passes (no-real-funds mainnet-config dry run: 402 v2-only 100 bps, `/v1/fees`, `/v1/directory` 100 bps, 5,000 KAS channel cap, `kaspatest:` rejected on mainnet, the version 1 ECDSA mainnet fee address accepted by every validator and the covenant compile).
- [ ] `cp infra/.env.mainnet.example infra/.env.mainnet && chmod 600 infra/.env.mainnet`; fill section 3 inputs.
- [ ] In `.env.mainnet` (written at cutover, after the go-ahead): `KASGATE_TREASURY_ADDRESS=kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr`, `KASPA_NETWORK=kaspa:mainnet`, `PLATFORM_FEE_BPS=75`, `SWAP_PROVIDER_MODE=live`, `SWAP_ENABLED=true` only when the swap liquidity partner key is in place, `CHANNELS_ENABLED=false`, no fallback swap partner keys, no faucet / demo / sandbox flags, no TN10 hostnames.
- [ ] `python3 infra/deploy/preflight-mainnet-rpc.py --env-file infra/.env.mainnet` exits 0 (re-run right before cutover).
- [ ] `python infra/ops/vet_mainnet_rpc.py --from-env --require 5` (with `.env.mainnet` loaded) passes all five pinned nodes, run from the VPS (section 2.2).
- [ ] `cd infra && docker compose -p kasgate-mainnet --env-file .env.mainnet -f docker-compose.yml -f deploy/docker-compose.prod.yml -f deploy/docker-compose.mainnet.yml config --quiet`.
- [ ] A backup of the TN10 stack exists and a restore drill passed (section 7).
- [ ] **Publish the updated Python Buyer SDK (`kasgate-client`) and JS SDK (`@kasgate/client`) packages containing the 1.0 % (100 bps) channel close covenant BEFORE Mainnet Beta goes live**, so merchants and integrators never install a 1.5 % SDK version.
- [ ] Owner go-ahead recorded.

## 5. Cutover steps (only after the go-ahead)

```bash
cd /opt/kasgate && git fetch origin && git checkout <approved-release-commit>
python3 infra/deploy/preflight-mainnet-rpc.py --env-file infra/.env.mainnet      # exit 0 required
cd infra
docker compose -p kasgate-mainnet --env-file .env.mainnet \
  -f docker-compose.yml -f deploy/docker-compose.prod.yml -f deploy/docker-compose.mainnet.yml up -d --build
docker compose -p kasgate-mainnet --env-file .env.mainnet \
  -f docker-compose.yml -f deploy/docker-compose.prod.yml -f deploy/docker-compose.mainnet.yml ps
curl -fsS http://127.0.0.1:18000/healthz
curl -fsS http://127.0.0.1:13000/api/health
```

The gateway runs migrations on its own database at start and refuses to start (`mainnet_strict`, chain markers) on any
testnet leftover. Then the owner makes the Cloudflare change: remove the temporary 302 on `kasgate.app`, and point
`kasgate.app` (and `www`) and `gw.kasgate.app` at the mainnet stack's web and gateway ports.

**Network pill and homepage fee tier switch only at cutover.** The site header and homepage pill read
`NEXT_PUBLIC_KASPA_NETWORK` at build time: the TN10 web build shows `testnet beta · Kaspa testnet-10` (and the
`0% TN10 launch tier` tag in the homepage fee strip); the mainnet web build (`NEXT_PUBLIC_KASPA_NETWORK: kaspa:mainnet`
in `infra/deploy/docker-compose.mainnet.yml`) shows `mainnet beta · Kaspa mainnet` and drops the TN10
tag. No code change is needed; do not set the mainnet value on the TN10 stack before the go-ahead. After the
mainnet stack is up, check `curl -fsS http://127.0.0.1:13000/ | grep -o 'mainnet beta · Kaspa mainnet'`.

### 5.1 Retire TN10 and the legacy 1.5 % fee path (at cutover, not Dec 31)

TN10 stays live, unchanged, until this step. Run it as part of the cutover, right after the mainnet smoke tests in
section 6 pass, not on the earlier Dec 31 retirement date:

1. **Shut down the TN10 stack and retire the legacy 1.5 % fee path.** Stop the TN10 compose project without deleting
   volumes (`docker compose -p <tn10-project> ... stop`; take a final `infra/ops/pg_backup.sh` backup first). This
   retires the v1 402 fallback (150 bps) and the 1.5 % channel close with it. Mainnet stays v2-only at 1.0 %: its 402
   challenges are fee version 2 at 100 bps and any channel opens on the 1.0 % covenant.
2. **Redirect the old testnet hostnames.** The owner adds a Cloudflare Redirect Rule (301, permanent) sending
   `testnet.kasgate.app/*` and `gw-testnet.kasgate.app/*` to `https://kasgate.app`, so old links still resolve. Check
   with `curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' https://testnet.kasgate.app/` (and the same for
   `gw-testnet`): `301 https://kasgate.app/`.

## 6. Post-cutover smoke tests (no funds except the approved <= $10 swap)

```bash
curl -fsS https://gw.kasgate.app/healthz          # status ok, network kaspa:mainnet, database/redis/kaspa_rpc/node_synced true
curl -fsS https://gw.kasgate.app/v1/fees          # pay.fee_bps 75, gatekeeper_402.v2_fee_bps 100, v1_fallback_fee_bps null
curl -fsS https://gw.kasgate.app/v1/directory     # network kaspa:mainnet, platform_fee_bps 100
curl -fsS https://kasgate.app/api/health          # {"status":"ok"}
curl -sS -o /dev/null -w '%{http_code}\n' https://gw.kasgate.app/p/<a-listed-slug>   # 402; extra.feeVersion 2, extra.feeBps 100
```

- [ ] Home page, `/pay` checkout and the fee preview render at mobile and desktop widths; fee strip reads "0% under 26.67 KAS, 0.75% from 26.67 KAS".
- [ ] A Pay quote under 26.67 KAS shows a 0 KAS KasGate fee; one at or above 26.67 KAS shows exactly 0.75 %.
- [ ] Register one merchant with a `kaspa:` address; a `kaspatest:` address is refused.
- [ ] The approved live swap of at most $10 through the swap liquidity partner settles to the merchant, with the itemized fee preview matching the settlement.
- [ ] Take the first mainnet backup and run the restore drill (section 7).

## 7. Monitoring and backup cron activation

Scripts (stdlib / bash only) in [`infra/ops/`](../../infra/ops/):

| File | Purpose |
| --- | --- |
| `health_monitor.py` | Checks `/healthz` (status, database, redis, kaspa_rpc, node_synced, node_network_ok), optional web `/api/health`, `/v1/fees`; posts a JSON alert (`text` + `content`, Slack / Discord compatible) to `ALERT_WEBHOOK_URL`, deduplicated with a cooldown state file; exit 1 when unhealthy. **Kaspa node failover:** compares `rpc_failover_count`, `rpc_active_url` and `rpc_using_fallback` with the state file and sends a `failover` alert at once, with no cooldown, whenever the count goes up, the active node switches to a fallback (or fails back to the primary), or the first run finds the gateway already on a fallback, even when `/healthz` is `ok` on the fallback. A failed delivery is retried on the next run. |
| `kasgate-monitor.cron.example` | Monitor every 2 minutes. |
| `pg_backup.sh` | `pg_dump` custom format (compressed), sha256 checksum, non-empty / readable archive check, retention pruning. |
| `pg_restore_drill.sh` | Verifies the newest backup's checksum, restores it into a throwaway `kasgate_restore_drill_*` database, compares every table's row count and `alembic_version`, then drops the throwaway database. The source database is only read. |
| `kasgate-backup.cron.example` | Daily backup (03:17) and weekly restore drill (Sunday 04:17). |

```bash
install -d -m 700 /etc/kasgate /var/lib/kasgate /var/log/kasgate /var/backups/kasgate-mainnet
# write /etc/kasgate/monitor.env (mode 600) as shown in kasgate-monitor.cron.example
python3 /opt/kasgate/infra/ops/health_monitor.py --gateway-url http://127.0.0.1:18000 --expect-network kaspa:mainnet
crontab -e   # add the lines from kasgate-monitor.cron.example and kasgate-backup.cron.example
```

## 8. Rollback plan

1. **Trigger**: `/healthz` degraded and not recovering within 15 minutes, payments failing verification, wrong fee shown, or the owner decides to roll back.
2. **Stop new traffic to mainnet**: the owner restores the temporary 302 from `kasgate.app/*` to the TN10 site and points `gw.kasgate.app` away from the mainnet gateway in Cloudflare.
3. **Keep evidence**: `docker compose -p kasgate-mainnet ... logs --since 1h > /var/log/kasgate/mainnet-rollback.log`; run `infra/ops/pg_backup.sh` for the mainnet database before touching anything.
4. **Stop the mainnet stack** without deleting volumes: `docker compose -p kasgate-mainnet ... stop`. Never restore a mainnet dump into the TN10 database or the reverse (chain markers refuse it).
5. **Restore TN10** if it was already retired (section 5.1): remove the testnet 301 redirects, start the stopped TN10
   compose project again (its volumes were kept), then verify TN10 `/healthz` ok and a TN10 402 challenge is served.
6. In-flight mainnet Pay orders or swaps are reconciled from the kept mainnet database before any restart.
7. Fix forward on a new release commit, repeat sections 4 to 6.
