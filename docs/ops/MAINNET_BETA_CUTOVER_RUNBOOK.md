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
| TN10 | **Retired at cutover** from the public hostnames: `kasgate.app` and `gw.kasgate.app` serve mainnet. Keep the TN10 stack's data and backups until the rollback window closes (section 8). |
| Hostnames | `kasgate.app` (and `www`) = web app, `gw.kasgate.app` = gateway. Until cutover `kasgate.app/*` is a temporary 302 to the TN10 site. |
| Stablecoin swaps | **ChangeNOW only at launch.** Changelly is deferred to after launch: leave `CHANGELLY_API_KEY` / `CHANGELLY_API_SECRET` unset. `SWAP_PROVIDER_MODE=live`. |
| KasGate Pay fee | **"0% under 26.67 KAS, 0.75% from 26.67 KAS"** (`PLATFORM_FEE_BPS=75`; the fee is waived below 26.67 KAS, so no Pay order pays more than 0.75 %). |
| 402 (GateKeeper) | **Fee version 2 only, 1.0 % (100 bps).** Mainnet has no 150 bps v1 fallback. |
| `/v1/directory` | `platform_fee_bps: 100` on `kaspa:mainnet` (150 stays on TN10 for the legacy contract). |
| Channels | `CHANNELS_ENABLED=false` on mainnet at launch (`mainnet_strict` refuses to start otherwise). The beta capacity cap `CHANNEL_BETA_MAX_CAPACITY_SOMPI=500000000000` (5,000 KAS; `0` disables) is enforced on `POST /v1/channels` (400 `channel_capacity_exceeds_beta_cap`) and reported in the `X-KasGate-Channel-Max-Capacity-Sompi` response header of `GET /v1/channels/params` (`0` = disabled). |

### 1.1 Channel close fee: 1.5 % on chain, shown up front

The on-chain channel close fee is **150 bps (1.5 %) of the settled amount, minimum 0.2 KAS**. It is compiled into the
pinned covenant `apps/gateway/app/channels/channel.sil` (`pct = (settled * 15 + 999) / 1000`), whose source hash is
pinned (`SOURCE_SHA256`) and compiled identically by the gateway, the Python buyer SDK and the JS client. The covenant
constructor takes only buyer, seller, treasury script, network, timeout and max miner fee: the rate is not a parameter.

Changing mainnet channels to 100 bps therefore needs a **new covenant version** (new script, new source hash, new
addresses and new SDK test vectors in three codebases), which cannot be done safely inside the launch change. Instead,
the exact close fee is surfaced before anyone funds a channel, so there is no mismatch with the advertised rate:

- `GET /v1/channels/params` returns the response headers `X-KasGate-Channel-Close-Fee-Bps: 150` and
  `X-KasGate-Channel-Close-Fee-Floor-Sompi: 20000000` (plus `X-KasGate-Channel-Max-Capacity-Sompi`). The JSON body
  stays exactly the strict `ChannelParams` object.
- Merchant channel reads (`GET /v1/merchant/channels...`) return `close_fee_bps: 150` next to `close_fee_sompi`.
- This runbook and the launch notes state 1.5 % (minimum 0.2 KAS) for channel closes.

A 1.0 % channel covenant is a post-launch item and must ship as a new, separately pinned covenant version.

## 2. Pinned mainnet `KASPA_RPC_URL`: recommendation

Mainnet refuses an empty `KASPA_RPC_URL` (no public Resolver), so one mainnet wRPC Borsh endpoint must be pinned. The
node must report `networkId = mainnet`, `isSynced = true` and `hasUtxoIndex = true`.

| | (A) Own `kaspad` mainnet node on the same VPS | (B) Dedicated / pinned external mainnet wRPC endpoint |
| --- | --- | --- |
| RAM | Mainnet node minimum 16 GB, preferred 32 GB ([`infra/node/README.md`](../../infra/node/README.md)). The current VPS is a small host (about 2 vCPU / 4 GB, see DEPLOY.md), shared with the TN10 stack, Postgres, Redis, gateway and web. | None on the VPS. |
| Disk | 640 GB SSD minimum, 1 TB preferred, local NVMe; slow storage causes stalls during pruning. | None on the VPS. |
| Sync time | Hours for initial block download (about 1.4 h to several hours depending on hardware and storage), restarted from scratch if interrupted. | None; the provider's node is already synced. |
| Reliability | Full control, no third-party rate limits; but a node that does not fit in RAM is killed by the OOM killer and takes the gateway's payment verification down with it. | Depends on the provider (outage, rate limits, endpoint changes). Mitigated by the health monitor and by keeping a second vetted endpoint ready to swap in. |
| Cost / effort | Needs a hardware upgrade or a dedicated host before cutover. | Provider account / endpoint only; can be ready before cutover. |

**Recommendation: (B).** Pin one dedicated (keyed / private) mainnet wRPC Borsh endpoint in `KASPA_RPC_URL`, verify it
with `infra/deploy/preflight-mainnet-rpc.py`, and keep one pre-vetted backup endpoint documented next to it for a quick
switch. Move to (A) only after a host upgrade that meets the node minimums (Option 2 in DEPLOY.md section 9).
If the chosen provider puts a key in the URL, treat the whole URL as a secret.

## 3. Owner-supplied inputs required at cutover

1. **Mainnet treasury address**: a `kaspa:` address the owner controls (receives fee outputs). Never a `kaspatest:` address.
2. **ChangeNOW live API key**, plus the **Base refund address** and **Kaspa (`kaspa:`) refund address** for the live smoke-test swap of at most $10.
3. **Pinned mainnet `KASPA_RPC_URL`** (section 2), and the backup endpoint.
4. **DNS / Cloudflare cutover go-ahead**: explicit approval to remove the temporary 302 on `kasgate.app` and route `kasgate.app` + `gw.kasgate.app` to the mainnet stack.
5. Fresh mainnet secrets: `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `ENCRYPTION_KEY` (and a mainnet receipt signing key only if one is approved). Generated by the owner, stored only in `infra/.env.mainnet` (mode 600), never committed.
6. An alert destination for `ALERT_WEBHOOK_URL` (section 7).

## 4. Pre-flight checklist

- [ ] The release commit on `main` is the one approved for launch; CI is green.
- [ ] `apps/gateway/tests/test_mainnet_config_dry_run.py` passes (no-real-funds mainnet-config dry run: 402 v2-only 100 bps, `/v1/fees`, `/v1/directory` 100 bps, 5,000 KAS channel cap, `kaspatest:` rejected on mainnet).
- [ ] `cp infra/.env.mainnet.example infra/.env.mainnet && chmod 600 infra/.env.mainnet`; fill section 3 inputs.
- [ ] In `.env.mainnet`: `KASPA_NETWORK=kaspa:mainnet`, `PLATFORM_FEE_BPS=75`, `SWAP_PROVIDER_MODE=live`, `SWAP_ENABLED=true` only when the ChangeNOW key is in place, `CHANNELS_ENABLED=false`, no Changelly keys, no faucet / demo / sandbox flags, no TN10 hostnames.
- [ ] `python3 infra/deploy/preflight-mainnet-rpc.py --env-file infra/.env.mainnet` exits 0 (re-run right before cutover).
- [ ] `cd infra && docker compose -p kasgate-mainnet --env-file .env.mainnet -f docker-compose.yml -f deploy/docker-compose.prod.yml -f deploy/docker-compose.mainnet.yml config --quiet`.
- [ ] A backup of the TN10 stack exists and a restore drill passed (section 7).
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
- [ ] The approved live ChangeNOW swap of at most $10 settles to the merchant, with the itemized fee preview matching the settlement.
- [ ] Take the first mainnet backup and run the restore drill (section 7).

## 7. Monitoring and backup cron activation

Scripts (stdlib / bash only) in [`infra/ops/`](../../infra/ops/):

| File | Purpose |
| --- | --- |
| `health_monitor.py` | Checks `/healthz` (status, database, redis, kaspa_rpc, node_synced, node_network_ok), optional web `/api/health`, `/v1/fees`; posts a JSON alert (`text` + `content`, Slack / Discord compatible) to `ALERT_WEBHOOK_URL`, deduplicated with a cooldown state file; exit 1 when unhealthy. |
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
5. **Verify TN10**: TN10 `/healthz` ok and a TN10 402 challenge is served.
6. In-flight mainnet Pay orders or swaps are reconciled from the kept mainnet database before any restart.
7. Fix forward on a new release commit, repeat sections 4 to 6.
