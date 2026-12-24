# Testnet 10 kUSDT (`KCC-20`) Direct L1 Settlement Specification

## Status and Network Scope

This specification defines direct Kaspa Layer 1 settlement verification for Testnet 10 `kUSDT` (`KCC-20` via Trestly) on rail `kusdt:kaspa`.

* **Experimental Testnet 10 only:** Enabled solely on Kaspa Testnet 10 (`kaspa:testnet-10`).
* **Strict Mainnet fail closed gate:** On Kaspa Mainnet (`kaspa:mainnet`), the `kusdt:kaspa` rail is disabled and returns HTTP `422` with error code `unsupported_rail`. The L1 verifier also rejects Mainnet networks and explicitly rejects the Mainnet `kUSDT` covenant identifier (`50b3477e7368d0c5bfbd64483b4607350ec411377972f33e40b2d4b6d1513fd3`).
* **Pure Layer 1 verification:** Settlement validity is proved directly from Kaspa Testnet 10 Layer 1 transaction data (`api-tn10.kaspa.org` REST or a Kaspa Testnet 10 node) with zero third party token indexer dependency.

## Verified Testnet 10 Parameters

| Parameter | Value |
| :--- | :--- |
| Rail identifier | `kusdt:kaspa` |
| Network | `kaspa:testnet-10` (address prefix `kaspatest:`) |
| Testnet 10 `covenant_id` | `a1d9fd1347128011ad0036b077949d63274d5d3b8ac8351776c30c945ef2c2fb` |
| Mainnet `covenant_id` (rejected on Testnet 10) | `50b3477e7368d0c5bfbd64483b4607350ec411377972f33e40b2d4b6d1513fd3` |
| Decimals | `6` (`1 kUSDT = 1,000,000` base units) |
| Template hash (`BLAKE3`) | `9703112ee6e3555107cd168858992b77d3b74f655205b2b463b1f9ec2ec73cf7` |
| Redeem script size | `4,031` bytes (`1` byte prefix `0x6b` + `145` byte state + `3,885` byte suffix) |
| Transfer leader dispatch tag | `79c71c23` |
| Transfer delegator dispatch tag | `fd3ef14a` |
| Default finality depth (`KUSDT_TN10_MIN_DAA_DEPTH`) | `10` DAA (Trestly bridge finality is `300` DAA) |

## On Chain Wire Format

### Redeem Script and Template Hash

Every `KCC-20` `kUSDT` output is locked by a standard Kaspa P2SH `script_public_key`:

```text
script_public_key = 0xaa 0x20 || BLAKE2b-256(redeem_script) || 0x87
```

The `4,031` byte `redeem_script` consists of a `1` byte prefix (`0x6b`), an inline `145` byte state push block, and a `3,885` byte immutable suffix:

```text
redeem_script = prefix(1B: 0x6b) || state(145B) || suffix(3,885B)
template_hash = BLAKE3(LE64(len(prefix)) || prefix || LE64(len(suffix)) || suffix)
```

The `145` byte inline state layout uses fixed Kaspa script push opcodes:

```text
0x20 || template_hash(32B)
0x08 || amount(u64 LE, 8B)
0x20 || owner(32B)
0x01 || owner_scheme(u8, 1B)
0x01 || borrow_scheme(u8, 1B)
0x20 || borrow_guard(32B)
0x20 || extension_commitment(32B)
```

### Transfer Input Layout

A `KCC-20` transfer transaction spends one transfer leader input and zero or more delegator inputs:

* **Leader input (`79c71c23`):** Pushes six packed state arrays (`amounts`, `owners`, `owner_schemes`, `borrow_schemes`, `borrow_guards`, `extension_commitments`), followed by witness data, the 4 byte dispatch tag `79c71c23`, and the `4,031` byte spent `redeem_script`. Single output transfers may use minimal integer push opcodes (`OP_1` through `OP_16`, for example `OP_3` for P2SH) for 1 byte scheme pushes.
* **Delegator input (`fd3ef14a`):** Pushes witness data, the 4 byte dispatch tag `fd3ef14a`, and its `4,031` byte spent `redeem_script`.
* **Non empty transaction payloads and varying KAS sompi values:** Transactions with non empty `payload` fields (for example DEX merge payloads) and token outputs carrying varying KAS sompi amounts (such as `0.5`, `1.0`, or `1.5` KAS) are valid and accepted.

## L1 Verification Algorithm and Security Invariants

`KusdtL1Verifier.verify` in `apps/gateway/app/settlement_verifier/kusdt_l1.py` is read only, never raises on invalid input or upstream errors, and returns a typed `KusdtTransferProof`. Every check fails closed:

1. **Network gate:** Require `kaspa:testnet-10` on both the request and the lookup adapter; reject `kaspa:mainnet` and any other network with `unsupported_network`.
2. **Covenant gate:** Reject `MAINNET_KUSDT_COVENANT_ID` with `mainnet_covenant_rejected` and any other mismatch with `invalid_covenant_id`.
3. **Merchant address scheme binding:** Decode the `kaspatest:` merchant address strictly by Bech32 version byte:
   * P2PK Schnorr (`version 0x00`, 32 byte x only public key) requires `owner_scheme == 0` and `owner == merchant_xonly_pubkey`.
   * P2SH (`version 0x08`, 32 byte script hash) requires `owner_scheme == 3` and `owner == merchant_script_hash`.
   * Any other address version (such as ECDSA `0x01`) or scheme mismatch (for example `owner_scheme == 3` for a P2PK merchant address) fails closed.
4. **Acceptance and finality depth:** Require `is_accepted == True`, a verified accepting block header, and `current_daa_score - accepting_block_daa_score >= min_daa_depth`. The threshold is configured via `KUSDT_TN10_MIN_DAA_DEPTH` (default `10` for interactive Testnet 10 checkout; operators may set `300` to match Trestly bridge finality).
5. **Leader uniqueness and template integrity:** Parse all transaction inputs with strict push bounds checking. Verify every spent `KCC-20` redeem script matches the canonical `4,031` byte template and `BLAKE3` template hash. Require exactly one leader input (`79c71c23`). Verify spent input P2SH and previous outpoint covenant bindings when supplied.
6. **Output reconstruction and conservation:** Filter outputs where `covenant_id == TN10_KUSDT_COVENANT_ID`, require every such output to have `covenant_authorizing_input == leader_input.index`, require `len(covenant_outputs) == len(next_states)`, verify `sum(next_states.amount) == sum(spent_kcc20.amount)`, rebuild each output P2SH locking script with `BLAKE2b-256`, and require byte for byte equality with `output.script_public_key`.
7. **Zero borrowing and zero extensions:** Every matched merchant settlement output must satisfy `borrow_scheme == 0`, `borrow_guard == 0x00 * 32`, and `extension_commitment == 0x00 * 32`. Any non zero value fails closed.
8. **Amount check:** Sum verified merchant outputs and accept `matched_amount_units >= expected_amount_units` (supporting exact payment and overpayment). `KusdtTransferProof` returns the exact verified `matched_amount_units`, `output_index`, and `matched_output_indices`.
9. **Optional wRPC UTXO check:** When configured with `WrpcKusdtUtxoChecker`, also confirm via `get_utxos_by_addresses` that each matched merchant output is currently unspent with `utxoEntry.covenantId == TN10_KUSDT_COVENANT_ID`.

## Gateway Integration Contracts

### Signed v2 Receipt Block (`kusdt_settlement`)

When a Testnet 10 `kusdt:kaspa` payment settles, v2 receipts carry an optional JCS signed `kusdt_settlement` object produced by `KusdtTransferProof.to_receipt_settlement_block()`:

```json
{
  "covenant_id": "a1d9fd1347128011ad0036b077949d63274d5d3b8ac8351776c30c945ef2c2fb",
  "amount_units": 1999550,
  "decimals": 6,
  "output_index": 0,
  "txid": "021cc1bc5bbf94404a736e308c674426eb4e0db8ccc3baa9cbdc2f103552ef04",
  "network": "kaspa:testnet-10"
}
```

This block is verified end to end across the gateway (`apps/gateway/app/receipts.py`), Python buyer SDK (`packages/buyer-sdk`), and JS client (`packages/js-client`), with tamper tests covering every field.

### Ledger Entries and Agent Keys Spend Caps

Multi asset `kUSDT` ledger entries record settled base units at `6` decimals (`1 kUSDT = 1,000,000` units). Agent Keys enforce `dailyCapKusdtUnits` in 6 decimal base units during gateway integration.

### Checkout Confirmation and Wallet Support

Settlement confirmation uses the existing Pay order `txid` confirmation endpoint (the same pattern used for Base and Tron rails):

* **Native browser wallet:** `kUSDT Wallet` exposes `window.kusdt` with `kusdt_send`, which auto submits the returned `{txid}` to the order confirmation endpoint.
* **Honest manual fallback:** Wallets without native `KCC-20` covenant send support (or payers sending externally) can paste the Testnet 10 `txid` directly into the confirmation form with zero third party indexer dependency.
