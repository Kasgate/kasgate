# KasGate Covenants v2 — SilverScript core (KCOS-17)

> **TESTNET-10 ONLY. KAS-only. No RWA.** Every contract commits network byte `0x02` (`kaspa:testnet-10`), every
> Python helper fails closed (`CovenantError("wrong_network")`) on any other network, and all defaults below are
> **TN10 test values**. Mainnet values are reserved for Kyle and are deliberately not representable in this package.

Package: `apps/gateway/app/covenants/`. Compiler: `kaspa==2.1.0` bundled SilverScript
(`kaspa.experimental.silverscript.compile`, byte-identical to `silverc` v1.0.2). The gateway holds no keys and never
builds, signs or submits a transaction. It only recompiles scripts, derives P2SH addresses, and verifies signatures and
figures.

## Pins (checked at import)

Each module reads its `.sil`, refuses to import unless the SHA-256 matches, then compiles with dummy arguments and
refuses unless the entrypoint dispatch tags match. This is the same pattern as `app/channels/covenant.py`.

| Contract | File | `source_sha256` | Dispatch tags |
|---|---|---|---|
| `StreamingVault` | `streaming_vault.sil` | `5ec27e0d4d441186fe4890b83cb1e09374be662b83d380846895f47ba8cecdfe` | `batch_close=b7c1c244`, `coop_close=40e42997`, `refund=17a2027b` |
| `NodeStakingVault` | `node_staking_vault.sil` | `e1daf5d3932e617635501af24705e800cc5e4c84cf92c509dc910fafdda27b41` | `slash=1f7136c5`, `unbond=cd116663` |
| `ComputeVoucher` | `compute_voucher.sil` | `6b4694f5cb81c4c54d95f160ede31ccfd32f0bf7af4f90ba2434b16c7c07dbb9` | `redeem=699e356e`, `redeem_delegated=0e3c104e`, `refund=17a2027b` |

## Shared invariants

| Name | Value | Notes |
|---|---|---|
| `NETWORK_ID` / `NETWORK_BYTE` | `kaspa:testnet-10` / `b"\x02"` | Committed as a `byte[1]` constructor arg and in every signed digest. |
| `MIN_OUT` | `20_000_000` sompi (0.2 KAS) | Every payout output, and the treasury fee floor. |
| Fee | `fee = max(ceil(amount * 15 / 1000), MIN_OUT)` | Written as `(amount * 15 + 999) // 1000`. `FEE_PER_MILLE = 15`, which is the same rate as `FEE_BPS = 150` (1.5%, identical to `channel.sil`). |
| `MAX_MINER_FEE_SOMPI` | `2_000_000` | Allowance deducted from change, refund and slash outputs. |
| `MAX_SCRIPT_INT` | `2**63 - 1` | `int as byte[8]` is `OpNum2Bin`, a signed 8-byte number. Below `2**63` it equals u64le, so larger values (including anything up to `2**64 - 1`) are rejected. |

Strict input validation (`_common.py`): `bool` is never accepted as an `int`. Negative values and values above
`MAX_SCRIPT_INT` are rejected. Public keys must be 32-byte BIP-340 x-only keys that lift to a secp256k1 point.
`cov_id`, `epoch_hash` and `payload` must be 32 bytes, and signatures 64 bytes. Hex strings are accepted only at the
exact length. Payout outputs below `MIN_OUT` are rejected.

Settlement output layout (streaming `coop_close` / `batch_close` and voucher `redeem` / `redeem_delegated`):

| Index | Pays | Value |
|---|---|---|
| 0 | seller P2PK (`ScriptPubKeyP2PK(seller)`) | `== amount - fee` (must be `>= MIN_OUT`) |
| 1 | `treasury_spk` | `== fee` |
| 2 | buyer/holder P2PK change | Only if `remainder - max_miner_fee >= MIN_OUT`, then `>= remainder - max_miner_fee` and exactly 3 outputs. Otherwise exactly 2 outputs. |

All digests use the BIP-340 tagged-hash construction `SHA256(TH || TH || message)` with `TH = SHA256(tag)`. SilverScript
recomputes them with `sha256` and checks them with CSFS (`checkMsgSig` = `OpCheckSigFromStack`, Schnorr over the
32-byte digest). `cov_id` is always `OpInputCovenantId(this.activeInputIndex)`.

## 1. Streaming micro-call vault — `streaming_vault.sil` / `streaming.py`

Constructor: `StreamingVault(pubkey buyer, pubkey seller, byte[] treasury_spk, byte[1] network, int timeout_age_daa, int max_miner_fee)`.
The seller and buyer payout SPKs are derived on-chain as P2PK of their keys, which matches the `channel.sil` layout.

| Entrypoint | Who | Rules |
|---|---|---|
| `coop_close(sig buyer_sig, sig seller_sig, int settled)` | buyer + seller | Both tx sigs, `0 < settled <= capacity`, settlement layout above. |
| `batch_close(sig seller_sig, datasig voucher_sig, int sequence, int batch_calls, int settled)` | seller | Seller tx sig, `sequence >= 1`, `batch_calls >= 1`, buyer CSFS over the batch digest, settlement layout. |
| `refund(sig buyer_sig)` | buyer | `this.ageDaa >= timeout_age_daa` and buyer tx sig. |

Batch voucher digest (signed by `buyer`):

```
TH     = SHA256("KasGate-Streaming-Vault-v1")
       = a074b7db41cead3931fe6c12c5b7ef04239828e2e4eb91840f92c8c2c4db15b2
digest = SHA256(TH || TH || network(1) || cov_id(32) || u64le(sequence) || u64le(batch_calls) || u64le(settled))
```

TN10 default: `TIMEOUT_AGE_DAA = 864_000` (about 24 h at 10 BPS).

## 2. KasRelay node staking vault — `node_staking_vault.sil` / `staking.py`

Non-custodial, with zero admin keys. Constructor:
`NodeStakingVault(pubkey node_pubkey, byte[] slash_spk, byte[1] network, int min_stake_sompi, int unbond_age_daa, int max_miner_fee)`.

| Entrypoint | Who | Rules |
|---|---|---|
| `unbond(sig node_sig)` | operator | `this.ageDaa >= unbond_age_daa` and node tx sig. |
| `slash(datasig sig_a, datasig sig_b, byte[32] epoch_hash, byte[32] payload_a, byte[32] payload_b)` | anyone | `payload_a != payload_b`. Both CSFS sigs must verify under `node_pubkey`. `tx.outputs.length == 1`, `outputs[0].scriptPubKey == slash_spk`, `outputs[0].value >= min_stake_sompi - max_miner_fee`, and `outputs[0].value >= stake - max_miner_fee`. |

Equivocation digest (signed by `node_pubkey` once per epoch):

```
TH              = SHA256("KasGate-Node-Stake-Equivocation-v1")
                = 02e902cf6b37c35c00d79350061660fb4891abfc69fcd95d50ba2e5f1198f708
digest(payload) = SHA256(TH || TH || network(1) || cov_id(32) || epoch_hash(32) || payload(32))
```

TN10-only test defaults:
- `MIN_STAKE_SOMPI = 1_000_000_000` (10 KAS)
- `UNBOND_AGE_DAA = 36_000` (about 1 h at 10 BPS)
- `slash_spk` comes from `tn10_slash_script_public_key(address)`, which takes a `kaspatest:` P2PK Schnorr burn/treasury address.

Mainnet values are reserved for Kyle.

The registry (PR 2) must only list a stake whose funding output is `>= min_stake_sompi`, because `slash` requires
`outputs[0].value >= min_stake_sompi - max_miner_fee`. Note the race: an operator can `unbond` once the age has passed,
so slashing is only guaranteed inside the bonding window.

## 3. Compute-credit voucher — `compute_voucher.sil` / `voucher.py`

Covenant-bound KAS compute credit (no KCC-20 indexer or standard is live on TN10). Constructor:
`ComputeVoucher(pubkey holder, pubkey seller, byte[] treasury_spk, byte[1] network, int expiry_age_daa, int max_miner_fee)`.

Design choice: `validateOutputState` does compile in `kaspa==2.1.0`. We still use deterministic **CSFS delegation**,
because it keeps the voucher a single stateless UTXO, binds every authorization to `OpInputCovenantId`, and can be
verified byte for byte in Python without a state-encoding layer.

| Entrypoint | Who | Rules |
|---|---|---|
| `redeem(sig seller_sig, datasig redeem_sig, int sequence, int amount)` | seller | Seller tx sig, `sequence >= 1`, holder CSFS over the redemption digest with `redeemer = holder`, `amount <= value`, settlement layout (change to holder). |
| `redeem_delegated(sig seller_sig, datasig transfer_sig, datasig redeem_sig, pubkey sub_agent, int cap, int sequence, int amount)` | seller | `sub_agent != holder`, `cap > 0`, `amount <= cap`, holder CSFS over the transfer digest, sub-agent CSFS over the redemption digest, settlement layout (change to holder). |
| `refund(sig holder_sig)` | holder | `this.ageDaa >= expiry_age_daa` and holder tx sig. |

Digests:

```
TT         = SHA256("KasGate-Compute-Voucher-Transfer-v1")
           = 32933e994087bcc6f968095389751655f0b99d3bd79c74f9409c128d7925841f
transfer   = SHA256(TT || TT || network(1) || cov_id(32) || holder(32) || sub_agent(32) || u64le(cap))      # signed by holder

TR         = SHA256("KasGate-Compute-Voucher-v1")
           = 88bf56ef9ad7503fab151c27499027fb78131e342a853d7cdcdd870a661b50d4
redemption = SHA256(TR || TR || network(1) || cov_id(32) || redeemer(32) || u64le(sequence) || u64le(amount)) # signed by redeemer
```

`amount` is cumulative, and the gateway keeps the highest `sequence`. On-chain, the UTXO is spent exactly once, so
the seller settles with the highest redemption it holds. A delegation cannot be revoked on-chain. The holder bounds it
with `cap` and can always `refund` after `expiry_age_daa`.

TN10 default: `EXPIRY_AGE_DAA = 864_000`.

## Python API for PR 2 (`from app.covenants import ...`)

All verifiers are keyword-only, pure and synchronous. They raise `CovenantError(code, message)` (a `ValueError`) and
return frozen dataclasses.

- `get_covenant_params() -> CovenantParams`: a frozen pydantic model, and the same instance on every call. It carries
  network, `network_byte`, `MIN_OUT`, fee rule, TN10 defaults, and for each contract its `source_sha256`, entrypoint
  dispatch tags and domain tags with tag hashes.
- `verify_streaming_batch_voucher(*, network, covenant_id, buyer_pubkey, sequence, batch_calls, settled_sompi, signature,
  capacity_sompi=None, max_miner_fee=MAX_MINER_FEE_SOMPI, previous_sequence=None, previous_settled_sompi=0) ->
  StreamingBatchVoucher` (with `.figures: SettlementFigures`).
- `verify_equivocation_proof(*, network, covenant_id, node_pubkey, epoch_hash, payload_a, sig_a, payload_b, sig_b,
  stake_sompi=None, min_stake_sompi=MIN_STAKE_SOMPI, max_miner_fee=MAX_MINER_FEE_SOMPI) -> EquivocationProof`.
- `verify_voucher_transfer(*, network, covenant_id, holder_pubkey, sub_agent_pubkey, cap_sompi, signature,
  voucher_value_sompi=None) -> VoucherTransfer`.
- `verify_voucher_redemption(*, network, covenant_id, holder_pubkey, redeemer_pubkey, sequence, amount_sompi, signature,
  transfer=None, voucher_value_sompi=None, max_miner_fee=..., previous_sequence=None, previous_amount_sompi=0) ->
  VoucherRedemption`. When `redeemer != holder`, a `transfer` is required. It is re-verified, so a hand-built
  `VoucherTransfer` cannot bypass the holder signature.
- Address/script helpers: `streaming_vault_address`, `staking_vault_address`, `voucher_address` and their
  `*_script_public_key` counterparts (P2SH, `kaspatest:`), plus `tn10_script_public_key`,
  `tn10_p2pk_script_public_key`, `tn10_slash_script_public_key` and `p2pk_script_public_key`.
- Math and digests: `covenant_fee`, `settlement_figures`, `coop_close_figures`, `refund_min_output`,
  `batch_voucher_digest`, `equivocation_digest`, `transfer_digest`, `redemption_digest`, `unbond_allowed` and
  `refund_allowed`.
- `network` accepts `2`, `b"\x02"`, `"kaspa:testnet-10"` or `"testnet-10"`. Anything else fails closed.

Stable `CovenantError.code` values: `wrong_network`, `bad_type`, `out_of_range`, `bad_length`, `bad_hex`, `bad_pubkey`,
`bad_address`, `same_party`, `below_min_out`, `over_capacity`, `stale_sequence`, `settled_decreased`,
`amount_decreased`, `bad_signature`, `same_payload`, `under_staked`, `self_transfer`, `missing_transfer`,
`transfer_mismatch` and `over_cap`.

## Tests

`apps/gateway/tests/test_covenants_core.py` covers compilation, SHA-256 and dispatch-tag pins, tamper refusal,
`kaspatest:` P2SH derivation (cross-checked with `kaspa.Address.validate`), and valid and forged signatures for every
digest. It also covers same-payload slash rejection, dust, `MIN_OUT` and fee-floor edges, and wrong
network/`cov_id`/epoch rejection.

It also runs **on-chain parity checks** through SilverScript `debug_call` (a local simulation only: no node, no funds,
no broadcast). The Python-built CSFS digests, output rules and DAA-age gates are executed against the real contract
logic. `// TXSIG` transaction-signature lines are dropped because `debug_call` cannot reproduce the sighash, as in the
channel research harness.
