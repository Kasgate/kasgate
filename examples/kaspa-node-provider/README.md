# Kaspa node provider kit (KasRelay)

Run a Kaspa full node and sell read access to it, one paid call at a time, through KasGate. This kit has two parts:

- **kaspad** is the official rusty-kaspa node, started with `--utxoindex`. It defaults to testnet-10. Its wRPC JSON listener exists only on an internal Docker network and is never published.
- **relay** is a small REST proxy (in `relay/`) that turns a fixed list of GET/POST routes into kaspad wRPC calls. It checks the `X-KasGate-Origin-Secret` header on every request and rate-limits callers. Only its port is published.

| Route | Method | What it returns | Default |
|---|---|---|---|
| `/v1/info` | GET | Sync state, virtual DAA score, network id, node version | on |
| `/v1/blocks/{hash}` | GET | A block with its transactions | on |
| `/v1/utxos/{address}` | GET | UTXOs for one address on the node's network (at most 1000) | on |
| `/v1/fee-estimate` | GET | The node's fee estimate | on |
| `/v1/tx/submit` | POST | Submits a signed transaction (body up to 100 KB) | off |

Every other path returns 404. There is no raw RPC passthrough and no websocket.

## Requirements

- Linux with Docker Engine 24+ and the Docker Compose plugin (`docker compose version`).
- Hardware that meets the current [rusty-kaspa](https://github.com/kaspanet/rusty-kaspa) recommendations, on SSD storage. The UTXO index adds disk and memory use on top of a plain node.
- A public IP or hostname, with the relay port reachable from the internet. Peer-to-peer traffic for kaspad is outbound only, so you don't need to open any other port.
- A Kaspa payout address: `kaspatest:` for testnet, `kaspa:` for mainnet. This kit never needs your seed phrase or private keys, and setup never asks for them.

## Set up

```bash
cd examples/kaspa-node-provider
./setup.sh
```

The script asks for the network (testnet by default), your payout address, the internal kaspad wRPC port, the public relay port, the hostname or IP the gateway will use, the price per call (at least 0.6 KAS), and whether to turn on transaction submit (off by default). It then:

- writes `.env` with mode 600 (git ignores it),
- generates a random origin secret (32 bytes, URL-safe base64),
- prints the exact values to enter in the KasGate dashboard.

Running it again is safe. Your earlier answers become the defaults, and the existing secret is kept unless you confirm that you want a new one.

## Run

```bash
docker compose up -d --build
docker compose logs -f kaspad   # watch the initial sync
```

Check the relay from the server itself:

```bash
curl -s -H "X-KasGate-Origin-Secret: $(grep '^RELAY_ORIGIN_SECRET=' .env | cut -d= -f2-)" \
  http://127.0.0.1:"$(grep '^RELAY_PUBLIC_PORT=' .env | cut -d= -f2-)"/v1/info
```

A request without the header gets a 401.

### Sync time

A new node first downloads the pruned history from its peers and then builds the UTXO index. How long that takes depends on your disk, bandwidth and peers, and mainnet takes longer than testnet-10. While the node is behind, `/v1/info` reports that it is not synced and KasGate shows the endpoint as **Syncing**. Once the node catches up, it shows **Synced**.

## Onboard on KasGate

1. Sign in to the KasGate dashboard and add a new endpoint.
2. Enter the values `setup.sh` printed: name, slug, upstream URL, the `X-KasGate-Origin-Secret` upstream header and its value, price, methods, and the `kaspa-node` role.
3. Keep the endpoint listed. KasGate then checks `/v1/info` on your relay every 60 seconds, directly and free of charge, and shows Synced, Syncing or Down with latency and 24-hour uptime in the directory.
4. Buyers call your endpoint through KasGate and pay per call. Payments settle to your merchant payout address.

The secret only proves that a request came from KasGate. Anyone who has it can skip payment, so keep `.env` private. If it leaks, re-run `./setup.sh`, confirm a new secret, `docker compose up -d`, and paste the new value into the dashboard.

## Use TLS for anything beyond a testnet trial

The gateway sends `X-KasGate-Origin-Secret` on every call. Over a plain `http://` upstream URL, that secret crosses the internet in cleartext, and anyone who sees it can call your relay without paying. Plain http is fine only for a short testnet trial.

For real use, put TLS in front of the relay and give the dashboard an `https://` upstream URL:

- **Caddy**: run Caddy on the server with a DNS name pointing at it. A minimal `Caddyfile` with `node.example.com { reverse_proxy 127.0.0.1:8080 }` gets and renews a certificate automatically. Use your own hostname and `RELAY_PUBLIC_PORT`. You can then bind the relay port to localhost only, or firewall it, so only Caddy can reach it.
- **Cloudflare Tunnel**: run `cloudflared` and route a hostname in your Cloudflare zone to `http://localhost:8080`. No inbound port has to be open at all.

Then update the endpoint's upstream URL in the dashboard to `https://<your hostname>`.

## Operate

- Update: kaspad is pinned to rusty-kaspa v2.1.0 by digest. To upgrade, set `KASPAD_IMAGE` in `.env` to a newer `kaspanet/rusty-kaspad:<tag>@sha256:<digest>`, then `docker compose pull && docker compose up -d --build`.
- Network: kaspad's wRPC listens only on its address on the internal backend network (`172.31.250.10` in `172.31.250.0/24` by default). If that subnet clashes with yours, set `KASRELAY_BACKEND_SUBNET` and `KASPAD_BACKEND_IP` in `.env` to a free subnet and an address inside it.
- Host trust: kaspad's wRPC listener is not published, but processes on the Docker host itself can still reach it at its backend address. Don't run untrusted software on the server that hosts this kit.
- Relay base image: `relay/Dockerfile` pins `python:3.12-slim` by digest. Update the digest on purpose when you want newer security patches.
- Stop: `docker compose down`. Node data stays in the `kaspad-data` volume, and `docker compose down -v` deletes it.
- Turn transaction submit on or off: re-run `./setup.sh`, then `docker compose up -d`. When you turn it on, add POST to the endpoint's methods in the dashboard.
- Rate limits and timeouts: `RELAY_RATE_PER_SECOND`, `RELAY_RATE_BURST`, `RELAY_TX_SUBMIT_RATE_PER_SECOND`, `RELAY_TX_SUBMIT_BURST` and `RELAY_UPSTREAM_TIMEOUT_SECONDS` in `.env`. Re-running setup keeps your values.
- `docker compose ps` shows the relay as healthy once it answers `/v1/info`. It stays healthy while kaspad is still syncing.
