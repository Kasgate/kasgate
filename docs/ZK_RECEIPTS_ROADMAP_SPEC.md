# ZK Receipts — From Research Trial to Verifiable Receipt Batches (Post-Mainnet Roadmap)

- **Status:** Post-Mainnet Roadmap Specification *(research trial on testnet-10 today; not a production feature)*
- **Base Commit:** `4781d4e` (`main`)
- **Author:** KasGate Engineering
- **Scope:** Next steps for the ZK receipts research trial, which commits a batch of KasGate receipts to one Merkle root and proves that commitment with a zero-knowledge proof verifiable by Kaspa's on-chain ZK verifier
- **Related:** `/docs/zk-receipts` on the site, `research/zk-receipts/README.md`

---

## 1. Overview & Roadmap Positioning

ZK receipts is a research trial on Kaspa testnet-10. It takes a batch of up to 8 KasGate receipts, commits them to a single value called a Merkle root, and produces a zero-knowledge proof of that commitment that can be checked on testnet-10. Anyone can then check that the root commits to a batch of that size.

This roadmap describes how the trial could progress toward a dependable, verifiable receipt-batch feature, without changing how payments or receipts work.

> **Status Notice:** Features described in this specification are **Post-Mainnet Roadmap** items. The trial is testnet-10 only, no mainnet claim is made, and Mainnet Beta ships first without depending on ZK receipts.

### What the proof shows (as published today)
- The Merkle root commits to exactly the receipts in the batch, in order, and to how many there are.
- A changed root, or a different number of receipts, fails the check.

### What the proof does not show (as published today)
- That the receipts are genuine. Receipt signatures are still checked off-chain with the existing receipt verifier before a receipt is included.
- Anything about the payments themselves, such as amounts, payers or timing.
- That a batch is complete, or that its receipts are all different.

### Guardrails
- **Payments are unaffected:** payments and receipts work exactly the same without ZK receipts. A missing or failed proof never affects a payment or a receipt.
- **No gateway, SDK, receipt or payment-path change** is implied by the trial.
- **Honest claims only:** public material keeps stating clearly what a proof does and does not show.

---

## 2. Status Today

| Area | Today |
| --- | --- |
| Trial code | `research/zk-receipts/`: a Groth16 (BN254) circuit proving that a public root commits to N receipt digests (1 ≤ N ≤ 8), with test vectors built from committed fixture receipts. |
| Setup | Trial-only, single-party trusted setup. Whoever ran it could forge proofs, so it should not be relied on outside this trial. |
| Offline verification | Offline verifier tests accept the committed proofs and reject tampered roots, wrong batch sizes, proofs moved to another batch, and altered proof bytes. |
| Script engine | The same cases pass through the rusty-kaspa script engine's ZK verifier (`OpZkPrecompile`) in tests. |
| Testnet-10 transaction | The verification transaction is prepared and dry-run offline; the repository records it as **not broadcast**. |
| Product integration | None. The repository CI runs the research trial tests in the job ZK Receipts (offline verifier). |

---

## 3. Phased Rollout Plan

### Phase 1 — Complete the Testnet-10 Trial

| Item | Specification |
| --- | --- |
| **On-chain trial verification** | Broadcast the prepared testnet-10 verification transaction, with the project owner's approval, and publish the verification transaction id so anyone can check the proof on the testnet-10 explorer. |
| **Reproducible checks** | Document how to rerun the offline verifier and script-engine tests from a clean checkout. |
| **CI coverage** | Add the research trial's tests to CI so later changes cannot silently break them. |

### Phase 2 — Trustworthy Setup & Review

| Item | Specification |
| --- | --- |
| **Multi-party setup** | Replace the single-party trial setup with a multi-party trusted-setup ceremony, or evaluate a proof system that needs no trusted setup, before any proof is relied on. |
| **Independent review** | External review of the circuit and its constraint soundness before any production claim. |

### Phase 3 — Larger Batches & Clearer Guarantees

| Item | Specification |
| --- | --- |
| **Batch size** | Evaluate batches larger than 8 receipts, measuring proving time and on-chain verification cost. |
| **Stated limits** | Decide whether and how to address current limits (completeness of a batch, duplicate receipts), and document any new guarantee precisely. |
| **Verifier tooling** | A simple public tool or page that lets anyone check a published root and proof together with the underlying receipts, using the existing receipt verifier for signatures. |

### Phase 4 — Optional Product Integration

| Item | Specification |
| --- | --- |
| **Opt-in batch anchoring** | Optionally publish receipt-batch roots for merchants or auditors who want compact, on-chain-checkable batch commitments, always opt-in and never required for payment. |
| **Mainnet assessment** | Assess mainnet support only after Phases 1–3 pass review; no mainnet claim before then. |

---

## 4. Scope & Non-Goals

**In scope:** completing the trial on testnet-10, a trustworthy setup, review, larger batches, verifier tooling, and optional opt-in anchoring.

**Non-goals:**
- ZK receipts never gate, delay or change a payment or receipt.
- No claim that a proof shows receipt genuineness, payment details, batch completeness or distinctness, unless a later design explicitly adds and documents it.
- No shielded pools, mixers or custody.
- No mainnet claim during the trial.

---

## 5. Rollout Sequence & Dependencies

1. **Prerequisite:** Mainnet Beta launched.
2. **Milestone ZK-1 (Phase 1):** on-chain testnet-10 verification published, reproducible checks and CI coverage.
3. **Milestone ZK-2 (Phase 2):** trustworthy setup and independent review.
4. **Milestone ZK-3 (Phase 3):** larger batches, stated limits and verifier tooling.
5. **Milestone ZK-4 (Phase 4):** optional opt-in anchoring and mainnet assessment.

Dependencies: the existing signed receipt format and SDK receipt verifiers, Kaspa's on-chain ZK verifier support, and the research trial in `research/zk-receipts/`.

---

## 6. Testing & Verification

- **Positive cases:** committed proofs for batches of 1 to 8 receipts verify offline and in the Kaspa script engine.
- **Negative cases:** a tampered root, a wrong batch size, batch sizes outside 1–8, a proof moved to another batch, altered proof bytes, and data in unused slots are all rejected.
- **Receipt genuineness:** every receipt in a batch passes the existing receipt verifier before its digest is included; a one-byte receipt change fails verification.
- **On-chain check:** the published testnet-10 verification transaction is accepted and visible on the explorer.
- **Isolation:** payments and receipts behave identically with ZK receipts absent, failing or disabled.
- **Setup integrity:** ceremony transcripts or proof-system parameters are published and independently checkable before any reliance on proofs.

### Reproducible checks (clean checkout)

These commands rerun the checks for the Testnet 10 research trial. The proofs come from a trial only single
party trusted setup, and nothing here is a production or mainnet claim. Details are in
`research/zk-receipts/README.md`.

```
pip install -e packages/buyer-sdk pytest ruff
cd research/zk-receipts/circuit && go test ./... && cd ..     # offline Groth16 verification
python verify_batch.py --all                                  # batch and BIP-340 signature verification, N = 1 to 8
python -m pytest -q                                           # reference vectors and batch verifier tests
cd tn10 && cargo test --release                               # script engine tests
```

The batch verifier checks every receipt with the existing buyer SDK receipt verifier before recomputing the
Merkle root, then verifies the Groth16 proof against the recomputed root and batch size. It fails closed on a
one byte receipt or signature change, a tampered root, a wrong batch size, a batch size outside 1 to 8, a
proof moved to another batch, altered proof bytes, nonzero data in unused slots, and malformed manifests.
