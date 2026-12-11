# Private 402 demo seller (testnet-10)

A small echo API behind the Python `Private402Seller` helper from `packages/buyer-sdk`. It is meant to sit behind a
public testnet endpoint with Private 402 enabled, so buyers can try private (encrypted) calls and see a normal paid
response when they do not use private mode.

**Status: not deployed.** This folder only holds the seller, its compose file and its tests. Nothing here creates or
lists an endpoint, and nothing here changes nginx, Cloudflare or any deployment. Deployment happens later and
separately, after review and confirmation.

## What it serves

| Route | Behaviour |
| --- | --- |
| `ANY /echo` | JSON echo of the method, path, query, selected headers and body (bodies over 64 KiB get 413). |
| `GET /healthz` | `{"status": "ok", ...}` plus the seller's **public** Private 402 key and kid. Never the private key. |

`Private402Seller` only handles requests that carry exactly one `X-KasGate-Encrypted: 1`: it decrypts the request,
passes the plaintext to the echo app, and encrypts the response. Every other request passes through untouched, so a
buyer who does not use private mode gets a normal JSON response.

## Files

- `seller_app.py`: the ASGI app (`seller_app:create_app`, factory mode).
- `compose.yml`: runs the seller inside the already-built gateway image, published on `127.0.0.1:8402` only.
- `gen_keys.py`: creates a new seller X25519 key or HD account seed in a new 0600 file and prints only public values.
- `test_seller_app.py`, `pytest.ini`: local tests (throwaway keys only).
- `smoke_local.py`: starts the seller on a free loopback port and checks health, plaintext and private calls.
- `check_ssrf_guard.py`: read-only check that the proposed origin upstream passes the gateway SSRF guard while
  loopback, private and link-local upstreams stay blocked.

## Run locally

Needs Python 3.12 with fastapi, uvicorn, httpx, pytest, pytest-asyncio and cryptography (the buyer SDK's test
dependencies), plus `packages/buyer-sdk` from this repository. `gen_keys.py hd-account` also needs kaspa 2.1.0.

```bash
cd examples/private402-demo-seller
python -m venv .venv && . .venv/bin/activate
pip install ../../packages/buyer-sdk fastapi httpx pytest pytest-asyncio uvicorn

# tests and smoke (BUYER_SDK_DIR defaults to ../../packages/buyer-sdk)
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider
PYTHONDONTWRITEBYTECODE=1 python smoke_local.py

# run the seller with a throwaway key
python gen_keys.py seller-key /tmp/demo-seller.key
PYTHONPATH=../../packages/buyer-sdk SELLER_KEY_PATH=/tmp/demo-seller.key \
  uvicorn seller_app:create_app --factory --host 127.0.0.1 --port 8402 --no-access-log
curl -s http://127.0.0.1:8402/healthz
curl -s -X POST 'http://127.0.0.1:8402/echo?a=1' -H 'content-type: application/json' -d '{"hello":"plain"}'
```

## Keys

The demo uses a fresh X25519 seller key and a new HD account. No key material is in this repository.

- `gen_keys.py seller-key <path>` writes a new 0600 key file (never overwrites) and prints `private_pubkey` and `kid`.
- `gen_keys.py hd-account <path>` writes a new 0600 seed file and prints the account `private_hd_xpub`. Run it on a
  machine you control, not the server: the seed spends the derived receive addresses, and the gateway only needs the
  watch-only xpub.

The seller reads its key from the file named by `SELLER_KEY_PATH`. `compose.yml` bind-mounts that file read-only
from the host path in `SELLER_KEY_FILE`; the key is never inlined and never put in an environment variable.

## Compose (for the later deployment)

`compose.yml` is written for review and is not applied anywhere. It needs these variables, in a 0600 `.env` next to
it or exported:

| Variable | Meaning |
| --- | --- |
| `GATEWAY_IMAGE` | The gateway image tag. |
| `SELLER_UID`, `SELLER_GID` | The host user that owns the key file; the key file must be 0600. |
| `SELLER_KEY_FILE` | Absolute host path of the seller X25519 key file. |
| `BUYER_SDK_DIR` | Absolute host path of the directory that contains `kasgate_client/` (`packages/buyer-sdk`). |

The container runs read-only, drops all capabilities, and publishes port 8402 on loopback only.

## How the gateway reaches it (planned)

The gateway cannot reach sellers on our own Cloudflare zone through the public hostname, because non-browser
requests from the server's IP get a Cloudflare managed challenge. The planned setup, not applied yet, is an origin
HTTP path on the server's public IP that the host's nginx forwards to the loopback port. That path is protected by an
nginx source allow-list and a shared-secret header, both configured outside this repository. The gateway's SSRF guard
stays unchanged: the origin's public IP is a public address, and private, loopback and link-local upstreams remain
blocked (`check_ssrf_guard.py`).
