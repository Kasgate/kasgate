# ZK receipts testnet trial (Phase 4A PR 8)

Research only. Trial-only trusted setup. Testnet-10 only. Nothing here changes the gateway, the SDKs,
receipts or any payment path, and a missing or failed proof never affects a payment or a receipt.

## What the proof shows, and what it does not

**Shows.** For public inputs `(root, N)`, the prover knows N 32-byte digests (1 <= N <= 8) whose batch
commitment, as defined below, has the low 253 bits `root`. With digest = SHA-256 of a receipt's JCS signed
bytes, this means the root commits to exactly those N receipts, in order.

**Does not show.**
- That any receipt is genuine. Gateway signatures are NOT checked in the circuit. Check each receipt with the existing
  verifier (`verify_receipt` / `verifyReceipt`) before accepting its digest. `zk_receipts.py` does this for
  the fixture receipts.
- Anything about payments: amounts, payers, settlement or timing. The digests commit to receipt fields, including the
  amounts in them. The proof hides nothing beyond what the digests already commit to, and it hides nothing from whoever
  holds the receipts. The circuit puts no conditions on the receipt contents.
- That the digests are distinct, or that a batch is complete.
- Anything on mainnet. No mainnet claim is made. The setup is a single-party trial ceremony (see below), so whoever
  ran it could forge proofs. Do not rely on it outside this trial.

## Statement and encodings

Digest (unchanged kasgate-receipt-v1 rules, reusing `packages/buyer-sdk/kasgate_client/receipt.py`):
`digest = SHA-256(JCS(receipt without gateway_signature))`, the same bytes the gateway's BIP-340 tagged hash signs.
On-chain/prepaid receipts use `CANONICAL_FIELDS`, channel receipts `CHANNEL_CANONICAL_FIELDS`.

Batch commitment. The tree is fixed at depth 3 with 8 slots, in batch order:

| item | definition |
|---|---|
| leaf, slot i < N | `SHA-256(0x00 || digest_i)` (33 bytes in) |
| leaf, slot i >= N | `EMPTY = SHA-256(0x02)` = `dbc1b4c900ffe48d575b5da5c638040125f65db0fe3e24494b76ea986457d986` |
| internal node | `SHA-256(0x01 || left || right)` (65 bytes in) |
| batch root R | `SHA-256("kasgate-zk-receipts-v1" || u8(N) || T)`, where T is the tree root (55 bytes in) |
| public `root` | `int.from_bytes(R, "big") mod 2^253` (the top 3 bits of R are dropped, so it is always < BN254 r) |

Padding and N binding. Slots >= N hold the constant EMPTY. The circuit also forces their private digest bytes to 0,
so the witness is unique. N is hashed into R, so the same leaves with a different N give a different root. The prefixes
0x00/0x01/0x02 give each kind of input a different length and domain, so a leaf can't pass as a node or as padding.
Exposing 253 of the 256 bits leaves about 126-bit collision resistance, which is enough for a trial.

Byte and bit order. SHA-256 is standard FIPS 180-4, with digests as their 32 output bytes in order. Inside the circuit
each byte is 8 boolean signals, least significant bit first. `root` is R read as a big-endian integer.

Groth16 public inputs, in order: `[root, N]`. Each goes on the Kaspa stack as an Fr in 32 bytes, little-endian
canonical (arkworks). Private inputs: `Digests[8][32]` (bytes). Every slot's Merkle path is fixed by its index and
recomputed in the circuit. `zk_receipts.merkle_path` prints the paths for reference, but they are not prover inputs,
so there are no free path or direction signals.

## Circuit (`circuit/`, gnark)

- Groth16 over BN254, gnark v0.16.5 with gnark-crypto v0.22.1-0.20261109214502-1b28c4e97311 (the version gnark pins),
  Go 1.27.3.
- **591,176 R1CS constraints**: 2 public inputs, 256 private (byte) inputs, 23 SHA-256 compressions.
  R1CS sha256 `fce0157a…417d` is pinned in `artifacts/setup.json`.
- The SHA-256 gadget is bit-level and written for this trial (`sha256.go`). It uses no lookup tables, no
  `api.Commit` and no range-check gadget, so the proof is plain Groth16 without gnark's Pedersen-commitment extension,
  which Kaspa's verifier would not accept. `export.go` refuses any key or proof that carries commitments.
- Constraint soundness (no under-constrained signals):
  - Every non-constant bit comes from `api.ToBinary`, which constrains booleanity and the recomposition. That covers
    each input byte, each modular addition with its carry bits, and the decompositions that are each provably < 2^35.
  - XOR, Ch and Maj are polynomial in boolean inputs, so their outputs are boolean.
  - N goes through a one-hot selector, `eq_k = IsZero(N - k)` for k = 1..8 with `sum eq_k == 1`, which forces N into 1..8.
  - The unused-slot digests are constrained to zero.
  - Tests check that invalid witnesses fail both in gnark's test engine and on the compiled R1CS. The cases are a
    tampered root, the root plus 2^253, wrong N, N = 0, 9 and r-1, data in an unused slot, a byte of 256, and an
    altered digest.

## Trusted setup (trial-only)

`go run ./cmd/zkr setup -keys DIR` runs gnark's single-party `groth16.Setup`. The toxic waste comes from crypto/rand
in memory and is never written. This is **not** a secure ceremony, because the operator could have kept the waste.

- Committed: `artifacts/vk.gnark.bin` (780 B), `artifacts/vk.ark.hex` (the 328-byte arkworks VK used on chain,
  sha256 `ef5c7d0f…8138`), `artifacts/setup.json`, and three proofs in `artifacts/proofs/`.
- Not committed: the proving key (168 MB), pinned by `pk_sha256 = e19d3599…194e`. It lives only on the box that ran
  the setup, at `/workspace/kg-zk-trial-keys/pk.gnark.bin`. The setup is randomized and can't be regenerated
  deterministically (a deterministic one from a public seed would make proofs forgeable). Rerunning it gives a new
  key pair, and then the VK, setup.json and proofs have to be recommitted.

Proving takes about 1.4 s on 8 cores: `go run ./cmd/zkr prove -keys DIR -case n2_fixtures`.

## Vectors

`vectors.json` is generated by `python zk_receipts.py` and checked by `python zk_receipts.py --check`.

| case | N | digests |
|---|---|---|
| `n1_onchain` | 1 | the real fixture receipt `tests/fixtures/kasgate-receipt-v1/receipt.json` |
| `n2_fixtures` | 2 | that receipt plus the real channel receipt in `packages/js-client/tests/channel-receipt.vector.json` |
| `n8_mixed` | 8 | the two real ones plus six synthetic filler digests, which are not receipts |

Both real digests equal the `*_canonical_jcs_sha256` values already pinned in the JS vector file, and both receipts
pass `verify_receipt` first. Only public fixture files are read. The fixture key file is never opened.

## Offline verification and tests

The CI job `ZK Receipts (offline verifier)` runs the Python tests below (including the batch verifier tests)
and the Go circuit tests on every push and pull request. The script engine tests run locally:

```
cd research/zk-receipts && python -m pytest -q          # 114 tests (needs pydantic; imports the buyer SDK from the repo)
cd circuit && go test ./...                             # 7 tests: vectors, circuit accept/reject, R1CS, pins, offline verifier, encoding
cd ../tn10 && cargo test --release                      # 10 tests on the real rusty-kaspa v2.1.0 script engine
```

The offline verifier (`TestOfflineVerifier`) accepts all three committed proofs against the committed VK. It rejects
each of these:
- a tampered root (+1, and a bit flip)
- a wrong N (N-1, N+1)
- N = 0 and N = 9
- a proof moved onto another batch's inputs
- perturbed proof points A, B or C
- byte-tampered serialized proofs

The tn10 tests run the same cases through `kaspa-txscript` `OpZkPrecompile`: a valid proof passes, and a tampered
root, wrong N, N = 0 or 9, another batch's proof and tampered proof bytes all fail. They also show that the wrong
signer and a compute budget one below the minimum fail.

## Batch and receipt signature verifier

`verify_batch.py` checks a batch manifest end to end. It is a read only offline tool for the Testnet 10
research trial. The setup behind the proofs is a trial only single party trusted setup, so a valid proof must
not be relied on outside this trial, and no production or mainnet claim is made.

For each manifest it fails closed (exit code 1) on the first problem, in this order:

1. Manifest structure: required fields present, no unknown fields, `n` a strict integer (not a boolean) with
   1 <= n <= 8, exactly `n` receipt entries, and, when `slots` is given, exactly 8 slots whose unused
   slots (index n and above) are 32 zero bytes.
2. Receipt signatures: every receipt is checked with the existing buyer SDK verifier
   `verify_receipt` (`packages/buyer-sdk/kasgate_client/receipt.py`, BIP-340 over the tagged JCS bytes),
   against the pinned `gateway_pubkey` in the entry and the raw response body. Channel receipts also need
   their channel context. A one byte change in any receipt field, body or signature fails here.
3. Merkle root: the digests of the verified receipts are committed with the reference tree in
   `zk_receipts.py` (the same leaf, node, padding and N binding as the circuit), and the result must equal
   `batch_root`. When `slots` is given, used slots must equal the receipt digests in order.
4. Groth16 proof: `proof_gnark_hex` is verified against the committed trial verifying key
   (`artifacts/vk.gnark.bin`, pinned by `setup.json`) and the public inputs [root_fe, n] through the gnark
   verifier in `circuit/cmd/zkrbatch`. A tampered root, wrong n, a proof from another batch or altered
   proof bytes fail here.

Manifests for every batch size 1 <= N <= 8 are committed in `manifests/batch_n1.json` to
`manifests/batch_n8.json`, with their proofs in `artifacts/proofs/batches/`. They use the two committed
public fixture receipts (the on chain receipt and the channel receipt), alternating in batch order, so every
receipt carries a real BIP-340 signature. No signing key is included. These proofs were made with the same
trial proving key as the earlier proofs (pinned by `pk_sha256` in `setup.json`); the proving key is not
committed.

`circuit/cmd/zkrbatch prove -keys DIR -digests FILE -out FILE` can make a proof for a new list of 1 to 8
digests, but only where the uncommitted trial proving key is available. Verification never needs it.

## Reproducible checks from a clean checkout

Prerequisites: Python 3.12 or newer with the buyer SDK installed, and Go 1.27.3 for the Groth16 verifier and
circuit tests. Rust 1.94.0 is needed only for the script engine tests. Nothing below uses a network after
the dependencies are installed, and nothing broadcasts a transaction.

```
git clone https://github.com/Kasgate/kasgate && cd kasgate
pip install -e packages/buyer-sdk pytest ruff

# 1. Offline Groth16 verification (committed proofs, tampered root, wrong N, moved proof, altered proof bytes)
cd research/zk-receipts/circuit && go test ./... && cd ..

# 2. Batch and BIP-340 signature verification CLI, all committed manifests for batches 1 to 8
python verify_batch.py --all
python verify_batch.py --manifest manifests/batch_n3.json

# Batch verifier tests and reference vector tests (114 tests)
python -m pytest -q
python zk_receipts.py --check

# 3. Script engine tests (rusty-kaspa v2.1.0 OpZkPrecompile, 10 tests)
cd tn10 && cargo test --release
```

## TN10 verification transaction (`tn10/`): prepared, NOT broadcast

The ZK script format follows rusty-kaspa v2.1.0 `crypto/txscript/src/zk_precompiles` (identical on master).
`OpZkPrecompile` (0xa6) pops the tag, then the VK (arkworks compressed: alpha G1 | beta, gamma, delta G2 | u64 LE count |
gamma_abc G1s), the proof (A G1 | B G2 | C G1, 128 B), an i32 input count, and the inputs, each an Fr in 32 B LE. It
pushes true on success. The Groth16 cost is 140,000 grams for tag 0x20 plus 250,000 script units per gamma_abc point.
It always uses tag **0x20**, never 0x21. `ZK_TAG` is a constant and a test checks the script bytes.

- commit tx (v1): the dedicated key's P2PK UTXO goes to one output, `P2SH(redeem)`.
- verify tx (v1): spends the P2SH output with the sig script `<sig65> <proof128> <redeem>` and sends the rest back to the
  same key.
- redeem script (438 B): `OpSwap <xonly pk> OpCheckSigVerify <N> <root> Op2 Op3 OpRoll <vk 328 B> <0x20> OpZkPrecompile`.
  The VK and both public inputs are fixed by the P2SH hash, so the spender only supplies the proof. The signature
  stops anyone who sees the public proof in the mempool from redirecting the output.

Dry run: `cargo run --release -- dry-run --case n2_fixtures`. It uses an ephemeral in-memory key (never written or
printed) and a synthetic outpoint. It builds and signs both txs, runs them through the consensus script engine (same
per-input script-unit limit as `check_scripts_sequential`), and prints them. Results at 100 sompi/gram, the rusty-kaspa
default minimum relay fee:

| tx | sig script | compute budget | compute mass | storage mass | fee |
|---|---|---|---|---|---|
| commit | 66 B | 10 | 1,637 | 16 | 163,700 sompi (0.0016 TKAS) |
| verify | 637 B | 1,485 (minimum the engine accepts) | 149,697 | 1,767 | 14,969,700 sompi (0.1497 TKAS) |

The verify tx is about 30% of the 500,000 block compute limit. The total cost is about 0.151 TKAS, and the rest of the
1 TKAS dry-run input comes back to the key. `build --key-file PATH --utxo TXID:IDX:SOMPI` makes the real pair offline,
and `address --key-file PATH` prints only the funding address. The crate has no network code and cannot broadcast.

### What the broadcast needs (not done; needs Kyle's own-word approval)

1. A dedicated TN10 trial key, created by Kyle (or by 00 on his instruction) on his own machine. It is a fresh secp256k1
   secret in a file outside the repo and outside `kg-secrets`. It must not be the treasury, fee, faucet, merchant or
   receipt key. `address --key-file` gives its `kaspatest:` P2PK address.
2. Fund that address with **1 TKAS** in a single UTXO. 0.16 TKAS is the minimum, and 1 TKAS leaves room for a higher
   feerate or a retry.
3. `build --key-file … --utxo …` makes the signed commit and verify txs.
4. With Kyle's approval, submit the commit tx, wait for it to be accepted, and then submit the verify tx, using a TN10
   node's `submitTransaction`, for example the Python SDK `RpcClient`. The verify txid is the deliverable.

Pins: Rust 1.94.0. `kaspa-txscript`, `kaspa-consensus-core`, `kaspa-addresses` and `kaspa-hashes` are pinned
to git tag `v2.1.0` (01b532e). The crates.io `kaspa-txscript 2.1.0` and `risc0-circuit-recursion 4.0.4`
releases are yanked, so `Cargo.lock` is seeded from rusty-kaspa v2.1.0's own lockfile.
