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

## Private 402 (optional, testnet-10 only)

Private 402 lets buyers send encrypted request bodies and get encrypted responses back. KasGate relays them without being able to read them. The relay decrypts each request with its own X25519 key, passes the plaintext request to the kaspad routes as usual, and encrypts the whole response back to the buyer. The key never leaves your server and is never sent to KasGate.

1. After `docker compose up -d --build` with this version of the kit, create the key inside the relay's `relay-keys` volume. The command prints only the public values:

   ```bash
   docker compose run --rm --no-deps relay python -m app.private402 generate /srv/keys/private402.key
   ```

   It writes a new file with mode 600, owned by the relay user, and refuses to overwrite an existing key. `... python -m app.private402 show /srv/keys/private402.key` prints the same public values again.
2. Add `RELAY_PRIVATE402_KEY_FILE=/srv/keys/private402.key` to `.env`, then run `docker compose up -d`. Re-running `./setup.sh` keeps this line on testnet-10. The relay refuses to start if the file is readable by group or others, or if `RELAY_NETWORK` is mainnet.
3. On your KasGate endpoint, set `private_402_enabled`, `private_pubkey` (the printed `private_pubkey`) and `private_hd_xpub` (a watch-only testnet account xpub, `kpub`/`ktub` at `m/44'/111111'/0'`). Until per-session payment addresses ship, the gateway allows Private 402 only on `prepaid_only` endpoints.

What is and isn't private:

- Only bodies are encrypted. The method, the URL path and the query string stay visible to KasGate, so for `/v1/utxos/{address}` and `/v1/blocks/{hash}` the address or hash in the path is not hidden. The responses, and the transaction body of `POST /v1/tx/submit`, are encrypted.
- The relay never logs request or response bodies, envelopes, plaintext or keys.
- Plaintext calls keep working exactly as before, including KasGate's free `/v1/info` health checks.
- `docker compose down -v` deletes the `relay-keys` volume and the key with it. With a new key, update `private_pubkey` on the endpoint.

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
- Stop: `docker compose down`. Node data stays in the `kaspad-data` volume (and a Private 402 key in `relay-keys`), and `docker compose down -v` deletes them.
- Turn transaction submit on or off: re-run `./setup.sh`, then `docker compose up -d`. When you turn it on, add POST to the endpoint's methods in the dashboard.
- Rate limits and timeouts: `RELAY_RATE_PER_SECOND`, `RELAY_RATE_BURST`, `RELAY_TX_SUBMIT_RATE_PER_SECOND`, `RELAY_TX_SUBMIT_BURST` and `RELAY_UPSTREAM_TIMEOUT_SECONDS` in `.env`. Re-running setup keeps your values.
- `docker compose ps` shows the relay as healthy once it answers `/v1/info`. It stays healthy while kaspad is still syncing.
