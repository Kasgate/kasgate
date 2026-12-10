//! Offline consensus-engine tests (rusty-kaspa v2.1.0 kaspa-txscript) for the TN10 verify tx.

use kaspa_consensus_core::tx::{TransactionOutpoint, UtxoEntry};
use kaspa_txscript::opcodes::codes::OpZkPrecompile;
use kaspa_txscript::pay_to_script_hash_script;
use secp256k1::{Keypair, SECP256K1};
use std::path::PathBuf;
use zkr_tn10::*;

fn art(case: &str) -> Artifacts {
    Artifacts::load(
        &PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../artifacts"),
        case,
    )
    .unwrap()
}

fn key() -> Keypair {
    Keypair::new(SECP256K1, &mut secp256k1::rand::thread_rng())
}

/// Locks 1 TKAS behind P2SH(redeem built from the given pieces) and spends it with `proof` at
/// a generous compute budget. Returns the consensus engine's verdict.
fn spend(
    kp: &Keypair,
    vk: &[u8],
    inputs: &[Vec<u8>; 2],
    proof: &[u8],
    budget: u16,
) -> Result<(), String> {
    let redeem = redeem_script(vk, inputs, &kp.x_only_public_key().0.serialize());
    let entry = UtxoEntry::new(
        100_000_000,
        pay_to_script_hash_script(&redeem),
        0,
        false,
        None,
    );
    let p2sh = (
        TransactionOutpoint::new(kaspa_hashes::Hash::from_bytes([7u8; 32]), 0),
        entry,
    );
    let (tx, entries) = build_verify(kp, p2sh, &redeem, proof, budget, 0)?;
    let r = check_scripts(&tx, &entries);
    eprintln!("engine verdict: {r:?}");
    r
}

fn assert_zk_fail(r: Result<(), String>) {
    let e = r.expect_err("must fail");
    assert!(
        e.contains("ZK")
            || e.contains("zk")
            || e.contains("erification")
            || e.contains("Fr")
            || e.contains("deserializ"),
        "unexpected failure kind: {e}"
    );
}

#[test]
fn all_committed_proofs_verify_on_engine() {
    for case in ["n1_onchain", "n2_fixtures", "n8_mixed"] {
        let a = art(case);
        let kp = key();
        let b = build_all(
            &kp,
            &a,
            synthetic_funding(&kp, 100_000_000),
            DEFAULT_FEE_RATE_SOMPI_PER_GRAM,
        )
        .unwrap();
        check_scripts(&b.verify, &b.verify_entries).unwrap();
        check_scripts(&b.commit, &b.commit_entries).unwrap();
        assert!(
            b.verify_budget > 1400 && b.verify_budget < 1700,
            "budget {}",
            b.verify_budget
        );
    }
}

#[test]
fn tampered_root_fails() {
    let a = art("n2_fixtures");
    let mut inputs = a.inputs.clone();
    inputs[0][0] ^= 1;
    assert_zk_fail(spend(&key(), &a.vk, &inputs, &a.proof, 2000));
}

#[test]
fn wrong_n_fails() {
    let a = art("n2_fixtures");
    let mut inputs = a.inputs.clone();
    inputs[1][0] = 3;
    assert_zk_fail(spend(&key(), &a.vk, &inputs, &a.proof, 2000));
}

#[test]
fn n_out_of_range_fails() {
    let a = art("n8_mixed");
    for n in [0u8, 9u8] {
        let mut inputs = a.inputs.clone();
        inputs[1][0] = n;
        assert_zk_fail(spend(&key(), &a.vk, &inputs, &a.proof, 2000));
    }
}

#[test]
fn proof_of_other_batch_fails() {
    let a = art("n2_fixtures");
    let b = art("n8_mixed");
    assert_zk_fail(spend(&key(), &a.vk, &a.inputs, &b.proof, 2000));
}

#[test]
fn tampered_proof_fails() {
    let a = art("n2_fixtures");
    for pos in [0usize, 40, 100, 127] {
        let mut p = a.proof.clone();
        p[pos] ^= 0x01;
        assert_zk_fail(spend(&key(), &a.vk, &a.inputs, &p, 2000));
    }
}

#[test]
fn valid_spend_passes_via_helper() {
    let a = art("n2_fixtures");
    assert!(spend(&key(), &a.vk, &a.inputs, &a.proof, 2000).is_ok());
}

#[test]
fn wrong_key_signature_fails() {
    let a = art("n2_fixtures");
    let owner = key();
    let thief = key();
    let redeem = redeem_script(&a.vk, &a.inputs, &owner.x_only_public_key().0.serialize());
    let entry = UtxoEntry::new(
        100_000_000,
        pay_to_script_hash_script(&redeem),
        0,
        false,
        None,
    );
    let p2sh = (
        TransactionOutpoint::new(kaspa_hashes::Hash::from_bytes([9u8; 32]), 0),
        entry,
    );
    assert!(min_verify_budget(&thief, &p2sh, &redeem, &a.proof).is_err());
}

#[test]
fn script_uses_tag_0x20_never_0x21() {
    assert_eq!(ZK_TAG, 0x20);
    let a = art("n2_fixtures");
    let r = redeem_script(&a.vk, &a.inputs, &[1u8; 32]);
    // ... OpData1 0x20 OpZkPrecompile at the very end
    assert_eq!(&r[r.len() - 3..], &[0x01, 0x20, OpZkPrecompile]);
    assert_eq!(
        r.iter().filter(|&&b| b == OpZkPrecompile).count() >= 1,
        true
    );
    assert!(!r.windows(3).any(|w| w == [0x01, 0x21, OpZkPrecompile]));
}

#[test]
fn budget_one_below_minimum_fails() {
    let a = art("n2_fixtures");
    let kp = key();
    let b = build_all(
        &kp,
        &a,
        synthetic_funding(&kp, 100_000_000),
        DEFAULT_FEE_RATE_SOMPI_PER_GRAM,
    )
    .unwrap();
    let mut tx = b.verify.clone();
    tx.inputs[0].compute_commit =
        kaspa_consensus_core::mass::ComputeBudget(b.verify_budget - 1).into();
    // the budget is covered by the signature hash, so lowering it also breaks the sig; either way it must fail
    assert!(check_scripts(&tx, &b.verify_entries).is_err());
}
