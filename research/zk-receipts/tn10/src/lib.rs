//! kasgate ZK receipts trial (Phase 4A PR 8): the TN10 verification transaction.
//!
//! Two transactions, both version 1 (compute-budget inputs):
//!   commit: dedicated testnet P2PK UTXO -> one P2SH(redeem) output
//!   verify: spends that P2SH output; its sig script carries the proof, so the node runs
//!           OpZkPrecompile tag 0x20 (BN254 Groth16) on it. Output goes back to the same key.
//!
//! Redeem script (the proof is the only free item; VK and both public inputs are fixed in it):
//!   OpSwap <pubkey32> OpCheckSigVerify <N:Fr32> <root:Fr32> Op2 Op3 OpRoll <vk:328> <0x20> OpZkPrecompile
//! Sig script: <sig65> <proof128> <redeem>
//!
//! The CheckSigVerify binds the spend to the dedicated key, so a mempool observer cannot replay
//! the (public) proof and redirect the output. Tag 0x21 (RISC Zero succinct, deprecated) is never
//! emitted; ZK_TAG is a const 0x20 and a test asserts it.
//!
//! This crate has no networking code at all: it cannot broadcast.

use kaspa_addresses::{Address, Prefix, Version};
use kaspa_consensus_core::{
    config::params::TESTNET_PARAMS,
    hashing::{
        sighash::{calc_schnorr_signature_hash, SigHashReusedValuesUnsync},
        sighash_type::SIG_HASH_ALL,
    },
    mass::{Gram, MassCalculator},
    subnets::SUBNETWORK_ID_NATIVE,
    tx::{
        PopulatedTransaction, ScriptPublicKey, Transaction, TransactionInput, TransactionOutpoint,
        TransactionOutput, UtxoEntry, VerifiableTransaction,
    },
};
use kaspa_hashes::Hash;
use kaspa_txscript::{
    caches::Cache,
    covenants::CovenantsContext,
    extract_script_pub_key_address,
    opcodes::codes::{OpCheckSigVerify, OpRoll, OpSwap, OpZkPrecompile},
    pay_to_address_script, pay_to_script_hash_script,
    script_builder::ScriptBuilder,
    EngineCtx, EngineFlags, TxScriptEngine,
};
use secp256k1::{Keypair, Message};
use serde_json::{json, Value};
use std::path::Path;

/// KIP-16 OpZkPrecompile tag for BN254 Groth16. NEVER 0x21.
pub const ZK_TAG: u8 = 0x20;
pub const TX_VERSION: u16 = 1;
/// P2PK input: one Schnorr sigop = Gram(1000) = 100_000 script units = 10 budget units.
pub const P2PK_COMPUTE_BUDGET: u16 = 10;
/// rusty-kaspa mempool DEFAULT_MINIMUM_RELAY_TRANSACTION_FEE = 100_000 sompi/kg = 100 sompi/gram.
pub const DEFAULT_FEE_RATE_SOMPI_PER_GRAM: u64 = 100;

pub struct Artifacts {
    pub case: String,
    pub n: u64,
    pub batch_root: String,
    pub vk: Vec<u8>,
    pub proof: Vec<u8>,
    /// [root, N], each Fr little-endian 32 bytes
    pub inputs: [Vec<u8>; 2],
}

fn hexd(s: &str) -> Result<Vec<u8>, String> {
    hex::decode(s.trim()).map_err(|e| e.to_string())
}

impl Artifacts {
    /// Loads ../artifacts/vk.ark.hex and ../artifacts/proofs/<case>.json (paths relative to tn10/).
    pub fn load(dir: &Path, case: &str) -> Result<Self, String> {
        let vk =
            hexd(&std::fs::read_to_string(dir.join("vk.ark.hex")).map_err(|e| e.to_string())?)?;
        let raw = std::fs::read_to_string(dir.join("proofs").join(format!("{case}.json")))
            .map_err(|e| e.to_string())?;
        let v: Value = serde_json::from_str(&raw).map_err(|e| e.to_string())?;
        let s = |k: &str| {
            v[k].as_str()
                .map(str::to_owned)
                .ok_or(format!("missing {k}"))
        };
        let pubs = v["public_inputs_fr_le"]
            .as_array()
            .ok_or("missing public_inputs_fr_le")?;
        if pubs.len() != 2 {
            return Err("expected 2 public inputs".into());
        }
        let a = Self {
            case: case.to_owned(),
            n: v["n"].as_u64().ok_or("missing n")?,
            batch_root: s("batch_root")?,
            vk,
            proof: hexd(&s("proof_ark_hex")?)?,
            inputs: [
                hexd(pubs[0].as_str().unwrap_or(""))?,
                hexd(pubs[1].as_str().unwrap_or(""))?,
            ],
        };
        if a.vk.len() != 328 || a.proof.len() != 128 || a.inputs.iter().any(|i| i.len() != 32) {
            return Err("unexpected artifact sizes".into());
        }
        Ok(a)
    }
}

pub fn redeem_script(vk: &[u8], inputs: &[Vec<u8>; 2], xonly_pubkey: &[u8; 32]) -> Vec<u8> {
    let mut b = ScriptBuilder::new();
    b.add_op(OpSwap).unwrap();
    b.add_data(xonly_pubkey).unwrap();
    b.add_op(OpCheckSigVerify).unwrap();
    b.add_data(&inputs[1]).unwrap(); // N (pushed first, popped last)
    b.add_data(&inputs[0]).unwrap(); // root
    b.add_i64(2).unwrap(); // public input count
    b.add_i64(3).unwrap();
    b.add_op(OpRoll).unwrap(); // bring the proof (depth 3) to the top
    b.add_data(vk).unwrap();
    b.add_data(&[ZK_TAG]).unwrap();
    b.add_op(OpZkPrecompile).unwrap(); // pushes true on success, errors otherwise
    b.drain()
}

pub fn p2pk_spk(kp: &Keypair) -> ScriptPublicKey {
    pay_to_address_script(&p2pk_address(kp))
}

pub fn p2pk_address(kp: &Keypair) -> Address {
    Address::new(
        Prefix::Testnet,
        Version::PubKey,
        &kp.x_only_public_key().0.serialize(),
    )
}

pub fn p2sh_address(redeem: &[u8]) -> Address {
    extract_script_pub_key_address(&pay_to_script_hash_script(redeem), Prefix::Testnet)
        .expect("p2sh address")
}

fn schnorr_sig(tx: &PopulatedTransaction, idx: usize, kp: &Keypair) -> Vec<u8> {
    let reused = SigHashReusedValuesUnsync::new();
    let h = calc_schnorr_signature_hash(tx, idx, SIG_HASH_ALL, &reused);
    let msg = Message::from_digest_slice(h.as_bytes().as_slice()).unwrap();
    let sig: [u8; 64] = *kp.sign_schnorr(msg).as_ref();
    let mut out = sig.to_vec();
    out.push(SIG_HASH_ALL.to_u8());
    out
}

/// Runs every input through the consensus script engine exactly as rusty-kaspa v2.1.0
/// check_scripts_sequential does (per-input script-unit limit from the committed compute budget).
pub fn check_scripts(tx: &Transaction, entries: &[UtxoEntry]) -> Result<(), String> {
    let ptx = PopulatedTransaction::new(tx, entries.to_vec());
    let sig_cache = Cache::new(1000);
    let reused = SigHashReusedValuesUnsync::new();
    let cov = CovenantsContext::from_tx(&ptx).map_err(|e| format!("covenants: {e}"))?;
    let flags = EngineFlags {
        sigop_script_units: Gram(TESTNET_PARAMS.mass_per_sig_op).into(),
    };
    for (i, (input, entry)) in ptx.populated_inputs().enumerate() {
        let ctx = EngineCtx::new(&sig_cache)
            .with_covenants_ctx(&cov)
            .with_reused(&reused);
        let limit = input.compute_commit.allowed_script_units();
        let mut vm = TxScriptEngine::from_transaction_input_with_script_units_limit(
            &ptx, input, i, entry, ctx, flags, limit,
        );
        vm.execute().map_err(|e| format!("input {i}: {e}"))?;
    }
    Ok(())
}

#[derive(Clone, Debug)]
pub struct Masses {
    pub compute: u64,
    pub transient: u64,
    pub storage: u64,
    pub fee_mass: u64,
}

pub fn masses(tx: &Transaction, entries: &[UtxoEntry]) -> Result<Masses, String> {
    let mc = MassCalculator::new_with_consensus_params(&TESTNET_PARAMS);
    let nc = mc.calc_non_contextual_masses(tx);
    let ptx = PopulatedTransaction::new(tx, entries.to_vec());
    let storage = mc
        .calc_contextual_masses(&ptx)
        .ok_or("storage mass incomputable")?
        .storage_mass;
    let cof = TESTNET_PARAMS.block_mass_limits.cofactors();
    let fee_mass = nc.compute_mass.max(nc.normalized_transient(&cof));
    Ok(Masses {
        compute: nc.compute_mass,
        transient: nc.transient_mass,
        storage,
        fee_mass,
    })
}

pub struct Built {
    pub commit: Transaction,
    pub commit_entries: Vec<UtxoEntry>,
    pub commit_masses: Masses,
    pub commit_fee: u64,
    pub verify: Transaction,
    pub verify_entries: Vec<UtxoEntry>,
    pub verify_masses: Masses,
    pub verify_fee: u64,
    pub verify_budget: u16,
    pub redeem: Vec<u8>,
    pub sig_script_len: usize,
}

/// Signed commit tx: funding P2PK -> P2SH(redeem). Fee = fee_rate * fee_mass, storage mass committed.
fn build_commit(
    kp: &Keypair,
    funding: (TransactionOutpoint, UtxoEntry),
    redeem: &[u8],
    fee_rate: u64,
) -> Result<(Transaction, Vec<UtxoEntry>, Masses, u64), String> {
    let mut fee = 0u64;
    for _ in 0..4 {
        let value = funding
            .1
            .amount
            .checked_sub(fee)
            .ok_or("funding too small")?;
        let input =
            TransactionInput::new_with_compute_budget(funding.0, vec![], 0, P2PK_COMPUTE_BUDGET);
        let out = TransactionOutput::new(value, pay_to_script_hash_script(redeem));
        let mut tx = Transaction::new(
            TX_VERSION,
            vec![input],
            vec![out],
            0,
            SUBNETWORK_ID_NATIVE,
            0,
            vec![],
        );
        let entries = vec![funding.1.clone()];
        let sig = schnorr_sig(&PopulatedTransaction::new(&tx, entries.clone()), 0, kp);
        let mut sb = ScriptBuilder::new();
        sb.add_data(&sig).unwrap();
        tx.inputs[0].signature_script = sb.drain();
        tx.finalize();
        let m = masses(&tx, &entries)?;
        tx.set_storage_mass(m.storage);
        let need = m.fee_mass * fee_rate;
        if need == fee {
            check_scripts(&tx, &entries)?;
            return Ok((tx, entries, m, fee));
        }
        fee = need;
    }
    Err("commit fee did not converge".into())
}

pub fn build_verify(
    kp: &Keypair,
    p2sh: (TransactionOutpoint, UtxoEntry),
    redeem: &[u8],
    proof: &[u8],
    budget: u16,
    fee: u64,
) -> Result<(Transaction, Vec<UtxoEntry>), String> {
    let value = p2sh
        .1
        .amount
        .checked_sub(fee)
        .ok_or("p2sh value too small for fee")?;
    let input = TransactionInput::new_with_compute_budget(p2sh.0, vec![], 0, budget);
    let out = TransactionOutput::new(value, p2pk_spk(kp));
    let mut tx = Transaction::new(
        TX_VERSION,
        vec![input],
        vec![out],
        0,
        SUBNETWORK_ID_NATIVE,
        0,
        vec![],
    );
    let entries = vec![p2sh.1.clone()];
    let sig = schnorr_sig(&PopulatedTransaction::new(&tx, entries.clone()), 0, kp);
    let mut sb = ScriptBuilder::new();
    sb.add_data(&sig).unwrap();
    sb.add_data(proof).unwrap();
    sb.add_data(redeem).unwrap();
    tx.inputs[0].signature_script = sb.drain();
    tx.finalize();
    Ok((tx, entries))
}

/// Smallest compute budget the consensus engine accepts for the verify input.
pub fn min_verify_budget(
    kp: &Keypair,
    p2sh: &(TransactionOutpoint, UtxoEntry),
    redeem: &[u8],
    proof: &[u8],
) -> Result<u16, String> {
    let ok = |b: u16| -> Result<bool, String> {
        let (tx, e) = build_verify(kp, p2sh.clone(), redeem, proof, b, 0)?;
        Ok(check_scripts(&tx, &e).is_ok())
    };
    let (mut lo, mut hi) = (1u16, 4000u16);
    if !ok(hi)? {
        let (tx, e) = build_verify(kp, p2sh.clone(), redeem, proof, hi, 0)?;
        return Err(format!(
            "verify input fails even with budget {hi}: {:?}",
            check_scripts(&tx, &e).err()
        ));
    }
    while lo < hi {
        let mid = lo + (hi - lo) / 2;
        if ok(mid)? {
            hi = mid
        } else {
            lo = mid + 1
        }
    }
    Ok(lo)
}

pub fn build_all(
    kp: &Keypair,
    art: &Artifacts,
    funding: (TransactionOutpoint, UtxoEntry),
    fee_rate: u64,
) -> Result<Built, String> {
    let xonly = kp.x_only_public_key().0.serialize();
    let redeem = redeem_script(&art.vk, &art.inputs, &xonly);
    let (commit, commit_entries, commit_masses, commit_fee) =
        build_commit(kp, funding, &redeem, fee_rate)?;
    let p2sh_entry = UtxoEntry::new(
        commit.outputs[0].value,
        commit.outputs[0].script_public_key.clone(),
        0,
        false,
        None,
    );
    let p2sh = (TransactionOutpoint::new(commit.id(), 0), p2sh_entry);
    let budget = min_verify_budget(kp, &p2sh, &redeem, &art.proof)?;
    let mut fee = 0u64;
    for _ in 0..4 {
        let (tx, entries) = build_verify(kp, p2sh.clone(), &redeem, &art.proof, budget, fee)?;
        let m = masses(&tx, &entries)?;
        tx.set_storage_mass(m.storage);
        let need = m.fee_mass * fee_rate;
        if need == fee {
            check_scripts(&tx, &entries)?;
            let sig_script_len = tx.inputs[0].signature_script.len();
            return Ok(Built {
                commit,
                commit_entries,
                commit_masses,
                commit_fee,
                verify: tx,
                verify_entries: entries,
                verify_masses: m,
                verify_fee: fee,
                verify_budget: budget,
                redeem,
                sig_script_len,
            });
        }
        fee = need;
    }
    Err("verify fee did not converge".into())
}

/// RPC-style JSON (camelCase, as submitTransaction / the Python SDK Transaction.to_dict use).
pub fn tx_json(tx: &Transaction) -> Value {
    json!({
        "transactionId": tx.id().to_string(),
        "version": tx.version,
        "inputs": tx.inputs.iter().map(|i| json!({
            "previousOutpoint": {"transactionId": i.previous_outpoint.transaction_id.to_string(), "index": i.previous_outpoint.index},
            "signatureScript": hex::encode(&i.signature_script),
            "sequence": i.sequence,
            "computeBudget": i.compute_commit.compute_budget().unwrap_or_default(),
        })).collect::<Vec<_>>(),
        "outputs": tx.outputs.iter().map(|o| json!({
            "value": o.value,
            "scriptPublicKey": {"version": o.script_public_key.version(), "script": hex::encode(o.script_public_key.script())},
        })).collect::<Vec<_>>(),
        "lockTime": tx.lock_time,
        "subnetworkId": tx.subnetwork_id.to_string(),
        "gas": tx.gas,
        "payload": hex::encode(&tx.payload),
        "mass": tx.storage_mass(),
    })
}

pub fn synthetic_funding(kp: &Keypair, amount: u64) -> (TransactionOutpoint, UtxoEntry) {
    use sha2::{Digest, Sha256};
    let h: [u8; 32] = Sha256::digest(
        b"kasgate-zk-receipts dry-run synthetic funding outpoint (does not exist on chain)",
    )
    .into();
    (
        TransactionOutpoint::new(Hash::from_bytes(h), 0),
        UtxoEntry::new(amount, p2pk_spk(kp), 0, false, None),
    )
}
