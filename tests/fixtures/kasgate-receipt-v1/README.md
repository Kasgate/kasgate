# kasgate-receipt-v1 fixtures

Offline test vectors for `verify_receipt` in the buyer SDKs. The keypair is a committed fixture only and is not a live testnet or mainnet receipt-signing key.

- `keypair.json` — 32-byte secret and x-only pubkey (lowercase hex). `key_id` equals the pubkey.
- `body` — raw response body bytes the receipt attests to (`{"ok":true}`).
- `receipt.json` — a valid signed receipt, including `gateway_signature`.
- `meta.json` — method, target and request body used to build `request_sha256`.
