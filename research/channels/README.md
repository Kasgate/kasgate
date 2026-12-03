# Covenant payment channel: NO-FUNDS research milestone

Status: research snapshot, harvested from branch `research/covenant-channel` (6aaa22c). The tests, `channel_harness.py`
and the `tn10_*` scripts import the research-era `app.channels` API (`ChannelParams`, `ChannelState`, `Voucher`,
`voucher_digest`, ...), which the shipped gateway package no longer exposes, so they do not collect against current main.
They are kept as a record of the research, not as a maintained suite.

Nothing here locks, spends or broadcasts anything. TN10 steps (open/close/refund on-chain, storage-mass
measurement) are ON HOLD until 00 approves via 01. All keys in tests are throwaway, generated in memory, never printed.

## Pins
- SilverScript: `kaspanet/silverscript` **v1.0.2** (commit `7eb0463`, 2026-11-23) is the reference. The compiler actually run
  here is the one bundled in the `kaspa==2.1.0` Python SDK (`kaspa.experimental.silverscript`; its release notes say it
  compiles SilverScript v1.0.0). Byte-equality with `silverc` v1.0.2 was not checked **[unverified]**.
- Other pins: see `requirements.txt`. Contract pragma: `silverscript ^0.1.0`.

## Run (local, no network, no CI)
```
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q          # from research/channels (35 tests, ~13 s at 6aaa22c)
```
Lint/types: `ruff check . ../../apps/gateway/app/channels` and, from `apps/gateway`, `mypy --config-file pyproject.toml
app/channels ../../research/channels`.

## Contract (`channel.sil`)
Params: `buyer`, `seller` (x-only pubkeys), `treasury_spk` (serialized script public key, version+script), `network`
(1 byte: 0x01 mainnet, 0x02 testnet-10), `timeout_age_daa`, `max_miner_fee`. Covenant id is read on-chain with
`OpInputCovenantId(this.activeInputIndex)` (it cannot be a constructor arg: it derives from the genesis outputs).
- `close(seller_sig, voucher_sig, sequence, settled)`: seller `checkSig`; CSFS (`checkMsgSig`) of the buyer over the
  digest below; `settled <= capacity`; `fee = max(ceil(settled*15/1000), 20_000_000)` exact; out0 = seller P2PK
  `settled - fee`; out1 = treasury_spk `fee` exactly; out2 = buyer P2PK change >= `capacity - settled - max_miner_fee` when
  that is >= 0.2 KAS, else exactly two outputs. Every output must be >= 0.2 KAS (`MIN_OUT`), enforced by script.
- `refund(buyer_sig)`: `this.ageDaa >= timeout_age_daa` (relative age of the channel UTXO, CSV) and buyer `checkSig`.

Voucher digest (identical in `apps/gateway/app/channels/voucher.py`): `SHA256(TH || TH || network(1) || covenant_id(32) ||
u64le(sequence) || u64le(settled))`, `TH = SHA256("KasGate-Channel-Voucher-v1")`. No native tagged hash exists in
SilverScript/Kaspa, so the contract spells out the BIP-340 construction with `sha256`. CSFS verifies a Schnorr signature
directly over that 32-byte digest. `sequence`/`settled` < 2^63 (script numbers are signed 8-byte). `vectors.json` holds
public-only cross-vectors; the on-chain CSFS accepts the signed vector (`test_cross_vector_...`), proving byte-identity.

## What debug_call can and cannot show
- Exercised with real data: CSFS voucher check, fee rule, output values and script keys, output count, MIN_OUT,
  capacity, change floor, relative-age timeout.
- NOT exercised: the two transaction-signature `checkSig` lines (tagged `// TXSIG`). `debug_call` does not expose or let us
  reproduce its synthetic transaction's sighash (a compute_sighash attempt over 32 parameter combinations never matched),
  so the logic tests run a variant with exactly those lines removed. One test runs the full source and confirms a bad
  tx signature is rejected at those lines. Real-sighash coverage needs a TN10 run (on hold).
- debug_call says nothing about mass/fees: storage-mass behaviour of 2/3-output closes is unmeasured **[unverified]**.

## Design deviations / choices
1. Timeout is relative (`this.ageDaa`), not an absolute DAA: the open tx's DAA is unknown when the template is compiled.
2. Covenant id read on-chain, not a constructor arg (see above).
3. Close requires the seller's tx signature: otherwise the buyer could close with an old, lower voucher.
4. Change output omitted when `capacity - settled - max_miner_fee < 0.2 KAS`; the buyer then forgoes up to
   `0.2 KAS + max_miner_fee`. Miner fee policy: the seller picks any fee up to `max_miner_fee` (buyer bears it).
5. Verifier rejects vouchers whose close would be infeasible (`settled - fee < 0.2 KAS`) so the seller can always close.

## TN10 on-chain run (2026-12-03, approved by Kyle via 01) — see `RESULTS.md` and `results/*.json`
Scripts (testnet-10 only; keys and the silverc binary are loaded from env vars, never from a hard-coded path; test keys are derived in-process; nothing secret is printed or stored). Set `KASGATE_CHANNELS_TN10_KEY_FILE` for the wallet used by `tn10_run.py`, `tn10_mass.py`, `tn10_mass_live.py` and `tn10_cleanup.py`; `KASGATE_BUYER_KEY_FILE` or `KASGATE_TEST_PAYER_KEY_FILE` for `tn10_fund.py`; and `KASGATE_SILVERC` for the `silverc` binary used by `tn10_contract.py`:
`tn10_common.py`, `tn10_contract.py` (silverc v1.0.2 + SDK compile, byte-identity), `tn10_fund.py`, `tn10_run.py`
(opens, rejections, accepted close/refund), `tn10_mass.py` (value-only mass grid), `tn10_mass_live.py` (real closes per
mass case), `tn10_cleanup.py` (refund locked channels, sweep to the wallet). The tn10_* scripts are exploratory: ruff-clean
but not under `mypy --strict` (the SDK's bundled stubs disagree with its async runtime); the verifier and harness are.
The earlier TXSIG gap (debug_call cannot reproduce the sighash) is closed by the on-chain rows.
