# KasGate Covenants v2: SilverScript core (KCOS-17)

> **TESTNET-10 ONLY. KAS-only. No RWA.** Every contract commits network byte `0x02` (`kaspa:testnet-10`) and checks
> `require(network == byte[1](0x02))` on-chain. Every Python helper fails closed (`CovenantError("wrong_network")`) on
> any other network. All defaults below are **TN10 test values**. Mainnet values are reserved for mainnet launch and
> are deliberately not representable in this package.

Package: `apps/gateway/app/covenants/`. Compiler: `kaspa==2.1.0` bundled SilverScript
(`kaspa.experimental.silverscript.compile`, byte-identical to `silverc` v1.0.2). The gateway holds no keys and never
builds, signs or submits a transaction. It only recompiles scripts, derives P2SH addresses, and verifies signatures and
figures.

## Pins (checked at import)

Each module reads its `.sil`, refuses to import unless the SHA-256 matches, then compiles with dummy arguments and
refuses unless the entrypoint dispatch tags match. This is the same pattern as `app/channels/covenant.py`.
`tests/test_covenants_core.py` also pins golden redeem-script SHA-256s and `kaspatest:` P2SH addresses for fixed
constructor arguments, so a compiler upgrade can never silently move an address.

| Contract | File | `source_sha256` | Dispatch tags |
|---|---|---|---|
| `StreamingVault` | `streaming_vault.sil` | `26a1770f8b69b3e5d3d56fc381dde1049f34034263db624f35a0fbdc2ad06c3a` | `batch_close=b7c1c244`, `coop_close=40e42997`, `refund=17a2027b` |
| `NodeStakingVault` | `node_staking_vault.sil` | `50930588abf0d1dc9954075f43a34a3645fd2ac08af303a863e236cd67369f3a` | `complete_unbond=2f89f52f`, `initiate_unbond=a7245ce3`, `slash=1f7136c5` |
| `ComputeVoucher` | `compute_voucher.sil` | `a123d0a5bd1269e37a85d1fc965191708885113c31b0ba49a62cfb1840d2273a` | `redeem=699e356e`, `redeem_delegated=0e3c104e`, `refund=17a2027b` |

## Shared invariants

| Name | Value | Notes |
|---|---|---|
| `NETWORK_ID` / `NETWORK_BYTE` | `kaspa:testnet-10` / `b"\x02"` | Committed as a `byte[1]` constructor arg, checked on-chain, and included in every signed digest. |
| `MIN_OUT` | `20_000_000` sompi (0.2 KAS) | Floor for every payout output, and the treasury fee floor. |
| Fee | `fee = max(ceil(amount * 15 / 1000), MIN_OUT)` | Written as `(amount * 15 + 999) // 1000`. `FEE_PER_MILLE = 15`, which is the same rate as `FEE_BPS = 150` (1.5%, identical to the earlier `channel_v1_150bps.sil` channel covenant; `channel.sil` now closes at 1.0 %). |
| `MAX_FEE_BASE_SOMPI` | `614_891_469_123_651_653` | `(2**63 - 1 - 999) // 15`. `settled` / `amount` above this would overflow int64 in `* 15 + 999`. It is guarded with `require(... <= MAX_FEE_BASE)` in every settling entrypoint and enforced in Python. (`614_891_469_123_651_720` is wrong: `720 * 15 + 999` still overflows.) |
| `MAX_MINER_FEE_SOMPI` | `2_000_000` | Allowance deducted from change, refund, unbond and slash outputs. |
| `MAX_SCRIPT_INT` | `2**63 - 1` | `int as byte[8]` is `OpNum2Bin`, a signed 8-byte number. Below `2**63` it equals u64le. |

**Contract rules enforced on-chain:**
- **Single input:** every entrypoint of every contract requires `tx.inputs.length == 1`. Two vaults with identical
  output requirements can therefore never be spent together so that one set of outputs satisfies both
  (multi-input output aliasing).
- **Covenant binding:** every entrypoint that reads `OpInputCovenantId` requires it to be non-zero.
- **Refunds:** `refund` and `complete_unbond` deliberately skip the network and covenant-id checks, so a refund can
  never be locked.

**Python input validation (`_common.py`):**
- `bool` is never accepted as an `int`; negative and overflowing values are rejected.
- Public keys must be 32-byte BIP-340 x-only keys that lift to a secp256k1 point. This includes the keys inside the
  voucher digests.
- `cov_id` must be 32 bytes and not all-zero (`zero_covenant_id`). `epoch_hash` and `payload` must be 32 bytes, and
  signatures 64 bytes.

**PR 2 must refuse any UTXO whose `covenant_id` is `None` or all-zero**, because it has no covenant binding and every
signed digest is meaningless for it.

### Settlement output layout

This layout applies to streaming `coop_close` / `batch_close` and voucher `redeem` / `redeem_delegated`:

| Index | Pays | Value |
|---|---|---|
| 0 | seller P2PK (`ScriptPubKeyP2PK(seller)`) | `== amount - fee` (must be `>= MIN_OUT`) |
| 1 | `treasury_spk` | `== fee` |
| 2 | buyer/holder P2PK change | Only if `remainder - max_miner_fee >= MIN_OUT`. Then the value must be `>= remainder - max_miner_fee` and the tx has exactly 3 outputs; otherwise it has exactly 2. |

**Dust burn:** when `remainder - max_miner_fee < MIN_OUT` there is no change output. Everything not paid to the seller
or treasury, at most `MIN_OUT + max_miner_fee - 1` sompi (`21_999_999` with the TN10 defaults), goes to miners as fee.
Buyer SDKs should size vaults and vouchers to avoid this, or accept it knowingly.

All digests use the BIP-340 tagged-hash construction `SHA256(TH || TH || message)` with `TH = SHA256(tag)`. SilverScript
recomputes them with `sha256` and checks them with CSFS (`checkMsgSig` = `OpCheckSigFromStack`, Schnorr over the
32-byte digest). `cov_id` is always `OpInputCovenantId(this.activeInputIndex)`.

## 1. Streaming micro-call vault: `streaming_vault.sil` / `streaming.py`

Constructor: `StreamingVault(pubkey buyer, pubkey seller, byte[] treasury_spk, byte[1] network, int timeout_age_daa, int max_miner_fee)`.

| Entrypoint | Who | Rules |
|---|---|---|
| `coop_close(sig buyer_sig, sig seller_sig, int settled)` | buyer and seller | 1 input; network 0x02; both tx sigs; `0 < settled <= min(capacity, MAX_FEE_BASE)`; settlement layout. |
| `batch_close(sig seller_sig, datasig voucher_sig, int sequence, int batch_calls, int settled)` | seller | 1 input; network 0x02; seller tx sig; `sequence >= 1`; `batch_calls >= 1`; `settled <= MAX_FEE_BASE`; non-zero `cov_id`; buyer CSFS over the batch digest; settlement layout. |
| `refund(sig buyer_sig)` | buyer | 1 input; `this.ageDaa >= timeout_age_daa`; buyer tx sig. |

Batch voucher digest, signed by `buyer`:

```
TH     = SHA256("KasGate-Streaming-Vault-v1")
       = a074b7db41cead3931fe6c12c5b7ef04239828e2e4eb91840f92c8c2c4db15b2
digest = SHA256(TH || TH || network(1) || cov_id(32) || u64le(sequence) || u64le(batch_calls) || u64le(settled))
```

TN10 default: `TIMEOUT_AGE_DAA = 864_000` (about 24 h at 10 BPS).

### Close-vs-refund cutoff

The gateway must stop accepting vouchers once `utxo_age_daa >= timeout_age_daa - CLOSE_CUTOFF_BUFFER_DAA`
(`CLOSE_CUTOFF_BUFFER_DAA = 36_000`, about 1 h). Use `close_cutoff_reached()` / `accepting_until_age()`. The seller
must get `batch_close` confirmed before `refund` opens. The same rule applies to compute-voucher redemptions against
`expiry_age_daa`.

## 2. KasRelay node staking vault: `node_staking_vault.sil` / `staking.py`

The vault is non-custodial with zero admin keys. Unbonding takes two phases and uses SilverScript contract state.

Constructor:
`NodeStakingVault(pubkey node_pubkey, byte[] slash_spk, byte[1] network, int min_stake_sompi, int unbond_age_daa, int max_miner_fee, int init_state)`,
with the state field `int state = init_state`: `0 = ACTIVE`, `1 = UNBONDING`. Funding always uses `init_state = 0`.
`staking.vault_address(..., state=STATE_UNBONDING)` gives the exact successor script that `initiate_unbond` must
create. Compiling with `init_state = 1` produces the same bytes `validateOutputState` checks, and a `debug_call` test
verifies this.

| Entrypoint | Who | State | Rules |
|---|---|---|---|
| `initiate_unbond(sig node_sig)` | operator | ACTIVE only | 1 input; network 0x02; `slash_spk != p2pk(node_pubkey)`; non-zero `cov_id`; node tx sig; exactly 1 output, `>= stake - max_miner_fee` **and `>= min_stake_sompi`**; `OpCovOutputCount(cov_id) == 1` and `OpAuthOutputCount == 1` (keeps the covenant id); `validateOutputState(0, State { state: 1 })` (same template, so `node_pubkey` and `slash_spk` are preserved). The new UTXO restarts `this.ageDaa` at 0. |
| `complete_unbond(sig node_sig)` | operator | UNBONDING only | 1 input; `this.ageDaa >= unbond_age_daa`; node tx sig. |
| `slash(datasig sig_a, datasig sig_b, byte[32] epoch_hash, byte[32] payload_a, byte[32] payload_b)` | anyone | ACTIVE **or** UNBONDING | 1 input; network 0x02; `payload_a != payload_b`; `slash_spk != p2pk(node_pubkey)`; non-zero `cov_id`; both CSFS sigs under `node_pubkey`; exactly 1 output to `slash_spk` with value `>= min_stake_sompi - max_miner_fee` and `>= stake - max_miner_fee`. |

The operator can therefore never leave without a full `unbond_age_daa` window during which the stake stays slashable.
In ACTIVE state, `complete_unbond` always fails, however old the UTXO is.

`initiate_unbond` requires the successor to keep at least `min_stake_sompi`, not `min_stake_sompi - max_miner_fee`.
Otherwise an operator funding exactly `min_stake_sompi` could drop the UNBONDING UTXO below the slash floor and make it
unslashable. Fund at least `MIN_STAKE_FUNDING_SOMPI = min_stake + max_miner_fee` so `initiate_unbond` can pay its fee.

Equivocation digest, signed by `node_pubkey` once per epoch:

```
TH              = SHA256("KasGate-Node-Stake-Equivocation-v1")
                = 02e902cf6b37c35c00d79350061660fb4891abfc69fcd95d50ba2e5f1198f708
digest(payload) = SHA256(TH || TH || network(1) || cov_id(32) || epoch_hash(32) || payload(32))
```

**One payload per epoch:** KasRelay node software must sign at most ONE payload per `epoch_hash`, persisting the last
signed epoch before releasing a signature and never re-signing after a restart. Any second, different payload for the
same epoch is a valid slashing proof.

TN10-only test defaults (mainnet values reserved for mainnet launch):
- `MIN_STAKE_SOMPI = 1_000_000_000` (10 KAS)
- `UNBOND_AGE_DAA = 36_000` (about 1 h at 10 BPS)
- `slash_spk` comes from `tn10_slash_script_public_key(address)`, which takes any `kaspatest:` burn or treasury address.

### PR 2 enforcement

- **Slash destination:** the operator chooses `slash_spk` when funding. The contract and `staking.py` both reject
  `slash_spk == p2pk(node_pubkey)` (`self_slash_spk`). An operator could still pick another key it controls, so the
  registry must call `validate_slash_spk(slash_spk, node_pubkey=..., canonical_treasury_spk=<gateway treasury SPK>)`.
  It must also pass `expected_slash_spk` to `verify_equivocation_proof` and only list vaults that pay the canonical
  treasury or a provably unspendable burn SPK.
- **Under-staked vaults:** a vault funded below `min_stake_sompi` can never be slashed. `slash` needs
  `output >= min_stake - max_miner_fee > stake - max_miner_fee`, and the single-input rule forbids a slasher from
  subsidising it with a second input. `verify_equivocation_proof(stake_sompi=...)` and `slash_min_output` raise
  `under_staked`. PR 2 must never list such a vault.
- **Unbond window:** use `validate_staking_unbond_age`, with a TN10 floor of `MIN_UNBOND_AGE_DAA = 36_000`.

## 3. Compute-credit voucher: `compute_voucher.sil` / `voucher.py`

Covenant-bound KAS compute credit (no KCC-20 indexer or standard is live on TN10). Constructor:
`ComputeVoucher(pubkey holder, pubkey seller, byte[] treasury_spk, byte[1] network, int expiry_age_daa, int max_miner_fee)`.
The voucher uses deterministic CSFS delegation: every authorisation is a stateless signature bound to
`OpInputCovenantId`, verifiable byte for byte in Python.

| Entrypoint | Who | Rules |
|---|---|---|
| `redeem(sig seller_sig, datasig redeem_sig, int sequence, int amount)` | seller | 1 input; network 0x02; seller tx sig; `sequence >= 1`; `0 < amount <= MAX_FEE_BASE`; non-zero `cov_id`; holder CSFS over the redemption digest with `redeemer = holder`; settlement layout (change to holder). |
| `redeem_delegated(sig seller_sig, datasig transfer_sig, datasig redeem_sig, pubkey sub_agent, int cap, int sequence, int amount)` | seller | Same, plus `sub_agent != holder`, `cap > 0`, `amount <= cap`, holder CSFS over the transfer digest and sub-agent CSFS over the redemption digest. |
| `refund(sig holder_sig)` | holder | 1 input; `this.ageDaa >= expiry_age_daa`; holder tx sig. |

Digests:

```
TT         = SHA256("KasGate-Compute-Voucher-Transfer-v1")
           = 32933e994087bcc6f968095389751655f0b99d3bd79c74f9409c128d7925841f
transfer   = SHA256(TT || TT || network(1) || cov_id(32) || holder(32) || sub_agent(32) || u64le(cap))      # signed by holder

TR         = SHA256("KasGate-Compute-Voucher-v1")
           = 88bf56ef9ad7503fab151c27499027fb78131e342a853d7cdcdd870a661b50d4
redemption = SHA256(TR || TR || network(1) || cov_id(32) || redeemer(32) || u64le(sequence) || u64le(amount)) # signed by redeemer
```

### Single-spend, single active redeemer

The voucher UTXO is spent exactly once. One redemption settles it: the seller gets `amount - fee`, the treasury `fee`,
and the change returns to the holder. After that the voucher is gone. `amount` is what that single settling spend pays.
It is not a running balance across several spends. `sequence` only orders the redeemer's successive off-chain
redemption authorisations, so the seller settles with the highest one it holds.

The gateway must therefore accept redemptions from exactly **one active redeemer per voucher**: the holder directly, or
one delegated sub-agent. Never both, and never two sub-agents concurrently. Otherwise settling one redeemer's calls
would forfeit every other redeemer's unsettled calls. Bind the redeemer when the first redemption is accepted and pass
`active_redeemer_pubkey` to `verify_voucher_redemption`, which raises `redeemer_mismatch` for anyone else.

A delegation cannot be revoked on-chain. The holder bounds it with `cap` and can always `refund` after
`expiry_age_daa`.

TN10 default: `EXPIRY_AGE_DAA = 864_000`, with a policy floor of `MIN_VOUCHER_EXPIRY_AGE_DAA = 72_000`.

## Python API for PR 2 (`from app.covenants import ...`)

All verifiers are keyword-only, pure and synchronous. They raise `CovenantError(code, message)` (a `ValueError`) and
return frozen dataclasses.

- `get_covenant_params() -> CovenantParams`: a frozen pydantic model, and the same instance on every call. It carries
  network, `network_byte`, `MIN_OUT`, fee rule, `max_fee_base_sompi`, TN10 defaults and policy floors,
  `close_cutoff_buffer_daa`, staking state values, and for each contract its `source_sha256`, entrypoint dispatch tags
  and domain tags with tag hashes.
- `verify_streaming_batch_voucher(*, network, covenant_id, buyer_pubkey, sequence, batch_calls, settled_sompi, signature,
  capacity_sompi=None, max_miner_fee=..., previous_sequence=None, previous_settled_sompi=0) -> StreamingBatchVoucher`.
- `verify_equivocation_proof(*, network, covenant_id, node_pubkey, epoch_hash, payload_a, sig_a, payload_b, sig_b,
  stake_sompi=None, min_stake_sompi=..., max_miner_fee=..., slash_spk=None, expected_slash_spk=None) -> EquivocationProof`.
- `verify_voucher_transfer(*, network, covenant_id, holder_pubkey, sub_agent_pubkey, cap_sompi, signature,
  voucher_value_sompi=None) -> VoucherTransfer`.
- `verify_voucher_redemption(*, network, covenant_id, holder_pubkey, redeemer_pubkey, sequence, amount_sompi, signature,
  transfer=None, voucher_value_sompi=None, max_miner_fee=..., previous_sequence=None, previous_amount_sompi=0,
  active_redeemer_pubkey=None) -> VoucherRedemption`. A delegated `transfer` is always re-verified.
- **Staking:** `validate_slash_spk`, `slash_min_output`, `initiate_unbond_min_output`, `complete_unbond_allowed`,
  `STATE_ACTIVE` / `STATE_UNBONDING` and `MIN_STAKE_FUNDING_SOMPI`.
- **Policy:** `validate_vault_ages`, `validate_streaming_timeout`, `validate_voucher_expiry`,
  `validate_staking_unbond_age` (TN10 floors, ceiling `MAX_AGE_DAA = 25_920_000`; raise `bad_vault_age`),
  `close_cutoff_reached` and `accepting_until_age`.
- **Address/script helpers:** `streaming_vault_address`, `staking_vault_address` (with `state=`), `voucher_address`
  and their `*_script_public_key` counterparts, plus `tn10_script_public_key`, `tn10_p2pk_script_public_key`,
  `tn10_slash_script_public_key`, `p2pk_script_public_key` and `require_covenant_id`.
- **Math and digests:** `covenant_fee`, `settlement_figures`, `coop_close_figures`, `refund_min_output`,
  `batch_voucher_digest`, `equivocation_digest`, `transfer_digest`, `redemption_digest` and `refund_allowed`.
- `network` accepts `2`, `b"\x02"`, `"kaspa:testnet-10"` or `"testnet-10"`. Anything else fails closed.

Stable `CovenantError.code` values: `wrong_network`, `bad_type`, `out_of_range`, `bad_length`, `bad_hex`, `bad_pubkey`,
`bad_address`, `zero_covenant_id`, `same_party`, `below_min_out`, `over_capacity`, `stale_sequence`,
`settled_decreased`, `amount_decreased`, `bad_signature`, `same_payload`, `under_staked`, `self_slash_spk`,
`invalid_slash_spk`, `self_transfer`, `missing_transfer`, `transfer_mismatch`, `over_cap`, `redeemer_mismatch` and
`bad_vault_age`.

## Tests

`apps/gateway/tests/test_covenants_core.py` covers:
- compilation, SHA-256 and dispatch-tag pins, tamper refusal, and golden redeem-script and P2SH address pins
- `kaspatest:` P2SH derivation
- valid and forged signatures for every digest
- zero covenant id, fee-base overflow boundaries, dust, `MIN_OUT` and fee floor
- single active redeemer, slash-SPK policy and age policy helpers

It also runs **on-chain parity checks** through SilverScript `debug_call` (a local simulation only: no node, no funds,
no broadcast). These execute the real contract logic for:
- every entrypoint rejecting 2-input spends
- zero or missing covenant id and network `0x00` / `0x01`
- the full two-phase staking state machine (ACTIVE: no `complete_unbond`, `slash` OK; `initiate_unbond` 0→1 only,
  keeping the covenant id; UNBONDING: `complete_unbond` only after `unbond_age_daa`, `slash` OK throughout)
- on-chain `slash_spk != p2pk(node_pubkey)`
- the `MAX_FEE_BASE` guard

`// TXSIG` transaction-signature lines are dropped because `debug_call` cannot reproduce the sighash, as in the channel
research harness.
