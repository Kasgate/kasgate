# Channel-script fixtures

Shared by `packages/js-client` (vitest) and `apps/gateway` (pytest). Testnet-10 only: network byte 0x02 and `kaspatest:` addresses. Throwaway keys; no network transactions.

Regenerate both files after any `channel.sil` change with `python3 regen_vectors.py` (kaspa==2.1.0; inputs are kept, only the derived
values are recomputed).

- `gateway_vectors.json` — 300 `(buyer, merchant, treasury_address, timeout_daa)` cases with the redeem script, P2SH script public key and `kaspatest:` address produced by the gateway (`silverscript.compile` + `p2sh_address`). Timeouts span every script-num push size class. `network` is 0x02 and `max_miner_fee` is 2_000_000 (the gateway pins).
- `open_vectors.json` — 200 offline channel-open transactions. Python kaspa 2.1.0 derived `expected_covenant_id` (after `populate_genesis_covenants` + `finalize`) and both the stale pre-finalize `expected_txid` and the finalized `expected_finalize`. Timeouts cover OP_N, 1/2/3/4-byte pushes and 0x80 sign-bit edges, up to `2**32-1`.
