# Deploying the KasGate public testnet

This is the runbook for putting KasGate on the internet on **Kaspa testnet-10**. The website and the payment gateway launch together. Testers use free test KAS only. Switching to mainnet is a separate change and is not done by this document.

Related docs: configuration and local operation live in [RUNBOOK.md](RUNBOOK.md). The wire protocol is in [CONTRACTS.md](CONTRACTS.md). The tester scenarios are in [test plan](beta/TEST_PLAN.md).

## 1. What you are setting up

| Piece | Where it runs | Public hostname |
| --- | --- | --- |
| Web app (Next.js, including `/beta`) | Docker on the VPS, port 3000 on loopback | `https://<KASGATE_DOMAIN>` and `https://www.<KASGATE_DOMAIN>` |
| Gateway (FastAPI) | Docker on the VPS, port 8000 on loopback | `https://api.<KASGATE_DOMAIN>` |
| Postgres 16 and Redis 7 | Docker on the VPS, loopback only | not published |
| DNS and TLS | Free Cloudflare account | the names above |
| Ingress | `cloudflared` on the VPS (Cloudflare Tunnel) | outbound only; no public 80/443 on the VPS |

The web app is a dynamic Next.js standalone server (`output: "standalone"`). In this testnet deployment it runs on the VPS and is published through the Tunnel, so Cloudflare still terminates TLS and holds the DNS on the free plan. Moving the web app onto Cloudflare Workers would need an OpenNext adapter and is a later migration, not a requirement to go live.

The gateway talks to Kaspa through **public nodes** (the wRPC Resolver). Leave `KASPA_RPC_URL` empty. An own `kaspad` is optional and is not part of this testnet deploy.

## 2. What you need first

- A **domain**. Preferred: `kasgate.io`. Fallback if that is taken at checkout: `kasgate.dev`. Buy it in the Cloudflare account that will hold DNS. The domain is one variable, `KASGATE_DOMAIN`. Every public URL is derived from it.
- A **small Ubuntu VPS**, about $5–10 a month (Hetzner CX22 / CAX11 or similar). 2 vCPU and 4 GB RAM is comfortable; 2 GB will be tight. Ubuntu 24.04 is what the bootstrap script is tested against. You need SSH access as root or a sudo user.
- The **Cloudflare** account that owns the domain (free plan is enough for DNS, Universal SSL, and a Tunnel).
- A **testnet treasury address** starting with `kaspatest:`. This receives output 1 (the platform fee) on testnet. Create a throw-away testnet wallet for it. **Do not configure the mainnet `kaspa:` treasury address while the network is testnet-10**. The gateway will refuse to start if the prefix does not match the network.

## 3. Bootstrap the VPS

From this repository, as root on the VPS:

```bash
# After the repo is on the host, or copy bootstrap.sh first and let it clone:
sudo ./infra/deploy/bootstrap.sh \
  --repo-dir /opt/kasgate \
  --repo-url https://github.com/kasgate/kasgate.git \
  --user kasgate \
  --domain kasgate.io
```

The script is safe to re-run. It creates the `kasgate` user (sudo + docker), installs Docker and Compose, turns on unattended security upgrades, opens only the SSH port in `ufw`, installs `cloudflared` without logging in, clones the repo if needed, and writes `infra/.env` from `infra/deploy/env.production.example` if that file does not already exist.

Log out and back in as `kasgate` so the docker group applies.

## 4. Fill in secrets and the testnet treasury

```bash
chmod 600 /opt/kasgate/infra/.env
# generate:
python3 -c "import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"   # ENCRYPTION_KEY
python3 -c "import secrets; print(secrets.token_urlsafe(24))"                             # POSTGRES_PASSWORD and REDIS_PASSWORD
```

Edit `/opt/kasgate/infra/.env`:

- Set `ENCRYPTION_KEY`, `POSTGRES_PASSWORD`, and `REDIS_PASSWORD` to those values (URL-safe characters only in the passwords).
- Set `KASGATE_TREASURY_ADDRESS` to your **kaspatest:** address.
- Leave `KASPA_NETWORK=kaspa:testnet-10` and `KASPA_RPC_URL` empty.
- Leave `GATEWAY_BIND` and `WEB_BIND` at `127.0.0.1`.
- Leave `FORWARDED_ALLOW_IPS=127.0.0.1` so the gateway trusts `X-Forwarded-For` from `cloudflared` on loopback and rate-limits by client IP. Never set it to `*`.

If you did not pass `--domain` to bootstrap, set `KASGATE_DOMAIN` and run:

```bash
/opt/kasgate/infra/deploy/apply-domain.sh --repo-dir /opt/kasgate
```

That writes `PUBLIC_BASE_URL=https://api.<domain>` and `CORS_ORIGINS` for `https://<domain>` and `https://www.<domain>`. Re-run it whenever the domain changes, then rebuild the web image (`deploy-web.sh`): `NEXT_PUBLIC_GATEWAY_URL` is baked in at build time and must equal `PUBLIC_BASE_URL` exactly, or KasWare login challenges fail the Domain check.

## 5. Cloudflare Tunnel and DNS

On your laptop (Cloudflare account logged in) or on the VPS after `cloudflared tunnel login`:

```bash
cloudflared tunnel login
cloudflared tunnel create kasgate
# Note the tunnel UUID and the credentials file path printed by that command,
# usually /home/<user>/.cloudflared/<UUID>.json or /root/.cloudflared/<UUID>.json.
sudo install -d -m 700 /etc/cloudflared
sudo install -m 600 /home/kasgate/.cloudflared/<UUID>.json /etc/cloudflared/<UUID>.json

sudo /opt/kasgate/infra/deploy/render-tunnel-config.sh \
  --repo-dir /opt/kasgate \
  --tunnel-id <UUID> \
  --credentials-file /etc/cloudflared/<UUID>.json \
  --output /etc/cloudflared/config.yml
```

Point the hostnames at the tunnel (Cloudflare will create proxied CNAMEs to `<UUID>.cfargotunnel.com`):

```bash
cloudflared tunnel route dns kasgate kasgate.io
cloudflared tunnel route dns kasgate www.kasgate.io
cloudflared tunnel route dns kasgate api.kasgate.io
```

Install and start the service once the config is in place:

```bash
sudo cloudflared service install
sudo systemctl enable --now cloudflared
sudo systemctl status cloudflared --no-pager
```

In the Cloudflare dashboard, optionally add a redirect from `www.<domain>` to `https://<domain>` so session cookies stay on one host. Both names still need DNS records.

The credentials JSON and a logged-in `cert.pem` never go in git.

## 6. Start the stack and publish the web app

```bash
/opt/kasgate/infra/deploy/deploy-stack.sh --repo-dir /opt/kasgate
```

This builds and starts Postgres, Redis, the gateway, and the web app with `infra/deploy/docker-compose.prod.yml` (log rotation and memory limits). It refuses to start if secrets or the treasury address are still empty, or if `PUBLIC_BASE_URL` does not match `KASGATE_DOMAIN`.

To rebuild only the web image later (after a domain change or a frontend deploy):

```bash
/opt/kasgate/infra/deploy/deploy-web.sh --repo-dir /opt/kasgate
```

On the VPS, before you trust public DNS:

```bash
curl -sS http://127.0.0.1:8000/healthz
curl -sS http://127.0.0.1:3000/api/health
```

`/healthz` must report `network` as `kaspa:testnet-10`. Through the Tunnel:

- `https://<domain>/` shows the **Testnet** banner and a link to `/beta`. Live today, the banner reads "Testnet beta" with the message that payments use free testnet KAS; "beta" will be removed from the banner when the web update ships.
- `https://<domain>/beta` is the getting-started guide (KasWare, official TN-10 faucet, register, SDK, bug reports).
- `https://api.<domain>/healthz` is the gateway.
- An unpaid `curl -i https://api.<domain>/p/<slug>` returns HTTP 402 (once you have created an endpoint).

Wallet challenges use `Domain: api.<domain>`. A paid call through the Tunnel must return 200, not 400 or 431: Cloudflare and `cloudflared` have to accept the large `PAYMENT-SIGNATURE` header (at least 64 KiB, same rule as in the runbook).

## 7. After the public testnet (not now)

Switching to mainnet is a separate, deliberate change: new `kaspa:` treasury address, `KASPA_NETWORK=kaspa:mainnet`, rebuild the web image, and the production checklist in [RUNBOOK.md](RUNBOOK.md#7-production-checklist). Do not put the mainnet treasury into `infra/.env` while this deployment is still on testnet-10. The prepared Mainnet paths, and what must be true before the switch, are in [section 9](#9-mainnet-beta-deployment-paths-option-1-and-option-2).

## 8. Go-live checklist

Complete every item before inviting testers.

**Domain and Cloudflare**

- [ ] Domain purchased (preferred `kasgate.io`, otherwise `kasgate.dev`) and nameservers are at Cloudflare.
- [ ] `KASGATE_DOMAIN` in `infra/.env` is that domain, and `apply-domain.sh` has been run.
- [ ] Tunnel `kasgate` exists; credentials file is mode 600 under `/etc/cloudflared/` and is not in git.
- [ ] DNS routes exist for the apex, `www`, and `api` hostnames, proxied through the tunnel.
- [ ] `cloudflared` is enabled and running (`systemctl status cloudflared`).
- [ ] Optional: `www` redirects to the apex.

**VPS**

- [ ] Ubuntu host bootstrapped with `infra/deploy/bootstrap.sh`.
- [ ] Non-root user can run `docker compose`.
- [ ] `ufw` denies incoming except SSH. Ports 3000, 8000, 5432, and 6379 are not reachable from the internet (`GATEWAY_BIND` / `WEB_BIND` are `127.0.0.1`).
- [ ] Unattended upgrades are on. The host has 2 vCPU / 4 GB RAM or you have watched memory with the compose limits.
- [ ] You can still log in over SSH after bootstrap (authorized keys were copied or already present).

**Secrets and network**

- [ ] `infra/.env` is mode 600, not in git, and is backed up encrypted off the host.
- [ ] `ENCRYPTION_KEY`, `POSTGRES_PASSWORD`, and `REDIS_PASSWORD` are unique random values, not the blanks in the example file.
- [ ] `KASGATE_TREASURY_ADDRESS` is a real **kaspatest:** address you control. The mainnet treasury address is not set.
- [ ] `KASPA_NETWORK=kaspa:testnet-10` and `KASPA_RPC_URL` is empty (public Resolver).
- [ ] `KASGATE_COOKIE_SECURE=true`, `RATE_LIMIT_ENABLED=true`, `RATE_LIMIT_FAIL_CLOSED=true`, `SETTLEMENT_MODE=accepted`, `FORWARDED_ALLOW_IPS=127.0.0.1`.

**Application**

- [ ] `deploy-stack.sh` completed and `docker compose … ps` shows postgres, redis, gateway, and web healthy.
- [ ] `http://127.0.0.1:8000/healthz` and `http://127.0.0.1:3000/api/health` succeed on the VPS.
- [ ] `https://<domain>/` shows the Testnet banner. Live today, the banner reads "Testnet beta" with the message that payments use free testnet KAS; "beta" will be removed from the banner when the web update ships.
- [ ] `https://<domain>/beta` loads the getting-started page and the faucet link `https://faucet-tn10.kaspanet.io/` is correct.
- [ ] `https://api.<domain>/healthz` reports `kaspa:testnet-10`.
- [ ] You can register a merchant with KasWare on testnet-10, create an endpoint priced at 0.6 KAS, and complete one paid call. The explorer shows output 0 to the merchant and output 1 to the testnet treasury.
- [ ] A paid call through the Tunnel returns 200, not 400/431 (header size).
- [ ] Bug report, testing feedback, and private vulnerability links from `/beta` open the right GitHub forms.

**Testers**

- [ ] The site is clearly marked as a public testnet. The invite posts in the operator's notes are ready to send (they were drafted, not published, during prep).
- [ ] You are ready to point testers at `/beta`, the official faucet, and [test plan](beta/TEST_PLAN.md).

<a id="9-mainnet-beta-deployment-paths-option-1-and-option-2"></a>

## 9. Mainnet deployment paths (Option 1 and Option 2)

**Status: pre-staged only.** Nothing in this section runs on the live VPS. The public testnet-10 deployment described in sections 1 to 8 stays exactly as it is until the project owner (Kyle) gives the explicit mainnet cutover go-ahead, which comes only after Waves 4B and 4C are merged, the swap liquidity partner keys are in hand, and the live test swap of at most $10 has passed. The mainnet stack uses its own compose project, env file, Postgres and Redis ([`infra/.env.mainnet.example`](../infra/.env.mainnet.example), [`infra/deploy/docker-compose.mainnet.yml`](../infra/deploy/docker-compose.mainnet.yml)), so preparing it never touches the testnet-10 stack.

| | **Option 1 (primary): VPS + external RPC/REST** | **Option 2 (scale-up): own `kaspad`** |
| --- | --- | --- |
| Host | the current OVHcloud VPS (no hardware upgrade up front) | a dedicated host sized for mainnet (8+ cores, 16+ GB, 640+ GB SSD; [`infra/node/README.md`](../infra/node/README.md)) |
| Kaspa wRPC | `KASPA_RPC_URL=wss://<external mainnet Borsh node>` | `KASPA_RPC_URL=ws://kaspad:17110` (compose `node` profile) |
| Local `kaspad` container | none; the `node` profile is never enabled | yes (`--profile node`) |
| Kaspa REST, Base, Tron | external (below) | external (below): a node does not replace these |
| Cost and risk | lowest; depends on third-party uptime and rate limits | highest control; node ops, disk and sync time |
| Pre-flight | `preflight-mainnet-rpc.py` (all four checks) | the same script for REST/Base/Tron, plus `infra/node/check-sync.py` for the node |

`infra/node/` (self-hosted `kaspad`, provisioning, `check-sync.py`) is unchanged and remains the Option 2 path. Moving from Option 1 to Option 2 later is one variable (`KASPA_RPC_URL`) plus starting the node profile.

### 9.1 External endpoints (Option 1)

| Variable | Default / example | What the gateway needs from it |
| --- | --- | --- |
| `KASPA_RPC_URL` | `wss://<host>/kaspa/mainnet/wrpc/borsh` | wRPC **Borsh**. **Required and non-empty on mainnet**: `mainnet_strict` refuses an empty value, so unlike the testnet-10 deployment, the gateway cannot use the public Resolver on mainnet; pin one node. It must report network `mainnet`, `isSynced=true` and `hasUtxoIndex=true` (the same handshake `kaspa_engine.py` runs on every connect). A testnet marker or port in the URL stops the gateway at startup. |
| `KASPA_REST_URL` | `https://api.kaspa.org` | Kaspa REST indexer for L1 transaction lookups. Must be the mainnet indexer (`/info/network` reports `kaspa-mainnet`). |
| `BASE_RPC_URL` | `https://mainnet.base.org` | Base mainnet JSON-RPC, `eth_chainId` = `0x2105` (8453). The default is a public, rate-limited endpoint: use a keyed provider for real traffic and treat the URL as a secret. |
| `TRON_SOLIDITY_URL` | `https://api.trongrid.io` | Tron **solidity** node base URL (no path). Only `/walletsolidity/...` (irreversible blocks) is used, never `/wallet/...`. Block 0 must be the Tron mainnet genesis `00000000000000001ebf88508a03865c71d452e25f4d51194196a1d22b6653dc`. |
| `TRON_API_KEY` | empty | Optional TronGrid key, sent only as the `TRON-PRO-API-KEY` header over https. |

Wave 4B notes: the gateway settings model ignores unknown variables, so the last four names are safe in `.env.mainnet` today; the settlement verifiers take those URLs as constructor arguments and the gateway wiring that reads these names lands with the 4C feature PRs. The existing KAS/USD oracle variables (`ORACLE_MIN_SOURCES`, `ORACLE_MAX_STALENESS_SECONDS`, `ORACLE_TIMEOUT_SECONDS`, `ORACLE_OUTLIER_MAX_DEVIATION`, `ORACLE_CACHE_TTL_SECONDS`, `ORACLE_SOURCE_*`) are listed, commented out at their code defaults, in the env template. The swap partner keys have no variable names in the codebase yet; they are added by the PR that wires them and never committed.

### 9.2 Pre-flight (read-only)

```bash
cp infra/.env.mainnet.example infra/.env.mainnet     # git-ignored; fill in KASPA_RPC_URL etc.
python3 infra/deploy/preflight-mainnet-rpc.py --env-file infra/.env.mainnet          # human summary
python3 infra/deploy/preflight-mainnet-rpc.py --env-file infra/.env.mainnet --json   # machine-readable
```

It probes the four endpoints and exits 0 only when all pass; it needs Python 3 plus the `kaspa` SDK (`kaspa==2.1.0`, as in `apps/gateway/requirements.txt`) for the wRPC check, and nothing else.

| Check | Passes when |
| --- | --- |
| `kaspa_wrpc` | `get_server_info`: network is `mainnet` (`kaspa:` prefix accepted, as in `kaspa_engine.py`), `isSynced` and `hasUtxoIndex` are exactly `true`, `virtualDaaScore` is a valid integer. Prints the DAA score and latency. With `KASPA_RPC_URL` unset it uses the public Resolver (pre-flight only). |
| `kaspa_rest` | `/info/network` is `kaspa-mainnet`, `/info/virtual-chain-blue-score` has an integer `blueScore`, `/info/kaspad` has `isSynced: true`. |
| `base_evm_rpc` | `eth_chainId` returns canonical hex `0x2105`, with a valid JSON-RPC 2.0 envelope and the integer id that was sent. |
| `tron_solidity_rest` | `POST /walletsolidity/getblockbynum {"num": 0}` returns the mainnet genesis `blockID`. |

It fails closed (exit 1) on any mismatch, unsynced node, missing UTXO index, malformed or oversized reply (256 KiB cap), non-200 status (redirects are never followed), timeout or unreachable endpoint; exit 2 is a usage error. Settings come from the flags, the process environment or `--env-file` (in that order); only the five variables above are read from the file. It never writes anywhere and never prints a secret: endpoints appear as `scheme://host[:port]` only, exceptions are reduced to fixed messages, and the Tron key is only ever a request header. It accepts `https://` and `wss://`, and plain `http://` / `ws://` for loopback hosts only.

### 9.3 Order of work for the cutover (not started)

1. Waves 4B and 4C merged; swap liquidity partner keys received; the Base and Tron providers chosen.
2. Fill `infra/.env.mainnet` and keep the pre-flight green (re-run it right before the cutover: public endpoints change).
3. Live test swap of at most $10 passes.
4. Kyle gives the explicit mainnet cutover approval. Only then follow [RUNBOOK.md section 8A](RUNBOOK.md#8a-mainnet-beta-pre-staging-option-1-external-rpc) to start the mainnet stack next to the testnet-10 one (distinct ports and project name) and cut over the hostnames ([section 9.4](#94-hostname-layout-kasgateapp)): remove the temporary 302 on `kasgate.app` and point `kasgate.app` + `gw.kasgate.app` at the mainnet stack.

### 9.4 Hostname layout (`kasgate.app`)

`kasgate.app` is registered on Cloudflare (DNS, TLS and the Tunnel share one account). Approved layout:

| Network | Web | Gateway | Notes |
| --- | --- | --- | --- |
| **TN10 testnet** (live, rolling out) | `testnet.kasgate.app` | `gw-testnet.kasgate.app` | `gw-kasgate.dagvault.io` stays a live API alias; `kasgate.dagvault.io/*` 301-redirects to `testnet.kasgate.app/*` |
| **Mainnet** (reserved for cutover) | `kasgate.app` (and `www`) | `gw.kasgate.app` | until cutover `kasgate.app/*` is a **temporary 302** to `testnet.kasgate.app/*` |

The mainnet side matches [`infra/.env.mainnet.example`](../infra/.env.mainnet.example) and [`infra/deploy/nginx-mainnet.conf.example`](../infra/deploy/nginx-mainnet.conf.example):

| Setting | Value |
| --- | --- |
| `PUBLIC_BASE_URL` | `https://gw.kasgate.app` (must equal the web build's `NEXT_PUBLIC_GATEWAY_URL` exactly, so rebuild the web image after any change) |
| `CORS_ORIGINS` | `["https://kasgate.app","https://www.kasgate.app"]` |
| `KASGATE_PUBLIC_ORIGIN` | `https://kasgate.app` |
| `GATEWAY_PUBLIC_HOSTNAMES` | `["gw.kasgate.app","kasgate.app"]` (feeds the gateway's self-SSRF guard) |

`mainnet_strict` rejects placeholder and `dagvault.io` testnet-10 hostnames; do not put any testnet hostname (`testnet.kasgate.app`, `gw-testnet.kasgate.app`, `dagvault.io`) into `.env.mainnet`.

**Cutover (not started; needs Kyle's explicit approval).** Remove the temporary 302 on `kasgate.app`, then point `kasgate.app` (and `www`) and `gw.kasgate.app` at the mainnet stack. No new redirect from `kasgate.dagvault.io` is needed: it already 301s to `testnet.kasgate.app`, which keeps serving TN10. Cloudflare changes (Tunnel routes, Redirect Rules, DNS) are made by the operator in the Cloudflare dashboard; nothing in this PR changes DNS, the Tunnel, Cloudflare or the VPS.
