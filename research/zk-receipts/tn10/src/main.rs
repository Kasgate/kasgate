//! zkr-tn10: offline builder for the kasgate ZK receipts TN10 verification transaction.
//!
//!   cargo run --release -- dry-run [--case n2_fixtures] [--fee-rate 100] [--funding-sompi 100000000]
//!       Ephemeral in-memory key (never written or printed), synthetic funding outpoint.
//!       Builds and signs commit + verify, runs both through the rusty-kaspa v2.1.0 consensus
//!       script engine, prints masses, fees and the txs. Nothing can be submitted from it.
//!
//!   cargo run --release -- build --key-file PATH --utxo TXID:INDEX:SOMPI [--case ..] [--fee-rate ..]
//!       Same, but signs with the dedicated TN10 trial key (32-byte hex secret in PATH) and the
//!       real funding UTXO. Prints the signed txs. Does NOT broadcast (no networking code).
//!       Broadcasting needs Kyle's own-word approval and is done outside this tool.
//!
//!   cargo run --release -- address --key-file PATH [--case ..]
//!       Prints the funding address (public data only) for a dedicated key file.

use kaspa_consensus_core::tx::{TransactionOutpoint, UtxoEntry};
use kaspa_hashes::Hash;
use secp256k1::{Keypair, SecretKey, SECP256K1};
use serde_json::json;
use std::path::PathBuf;
use std::str::FromStr;
use zkr_tn10::*;

fn arg(args: &[String], name: &str) -> Option<String> {
    args.iter()
        .position(|a| a == name)
        .and_then(|i| args.get(i + 1).cloned())
}

fn die(msg: impl std::fmt::Display) -> ! {
    eprintln!("error: {msg}");
    std::process::exit(1)
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let mode = args.get(1).cloned().unwrap_or_default();
    let case = arg(&args, "--case").unwrap_or_else(|| "n2_fixtures".into());
    let fee_rate: u64 = arg(&args, "--fee-rate")
        .map(|v| v.parse().unwrap_or_else(|_| die("bad --fee-rate")))
        .unwrap_or(DEFAULT_FEE_RATE_SOMPI_PER_GRAM);
    let art_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../artifacts");
    let art = Artifacts::load(&art_dir, &case).unwrap_or_else(|e| die(e));

    let (kp, funding, dry) = match mode.as_str() {
        "dry-run" => {
            let kp = Keypair::new(SECP256K1, &mut secp256k1::rand::thread_rng());
            let amount: u64 = arg(&args, "--funding-sompi")
                .map(|v| v.parse().unwrap_or_else(|_| die("bad --funding-sompi")))
                .unwrap_or(100_000_000);
            let f = synthetic_funding(&kp, amount);
            (kp, f, true)
        }
        "build" => {
            let path = arg(&args, "--key-file").unwrap_or_else(|| die("--key-file required"));
            if path.contains("kg-secrets") {
                die(
                    "refusing to read under kg-secrets: use the dedicated TN10 trial key file only",
                );
            }
            let hexkey = std::fs::read_to_string(&path).unwrap_or_else(|e| die(e));
            let sk = SecretKey::from_slice(
                &hex::decode(hexkey.trim())
                    .unwrap_or_else(|_| die("key file must hold 32-byte hex")),
            )
            .unwrap_or_else(|e| die(e));
            let kp = Keypair::from_secret_key(SECP256K1, &sk);
            let utxo =
                arg(&args, "--utxo").unwrap_or_else(|| die("--utxo TXID:INDEX:SOMPI required"));
            let parts: Vec<&str> = utxo.split(':').collect();
            if parts.len() != 3 {
                die("--utxo TXID:INDEX:SOMPI");
            }
            let txid = Hash::from_str(parts[0]).unwrap_or_else(|_| die("bad txid"));
            let idx: u32 = parts[1].parse().unwrap_or_else(|_| die("bad index"));
            let amt: u64 = parts[2].parse().unwrap_or_else(|_| die("bad amount"));
            // daa score / coinbase flag do not enter the sighash or the script; 0/false for a normal UTXO
            let f = (
                TransactionOutpoint::new(txid, idx),
                UtxoEntry::new(amt, p2pk_spk(&kp), 0, false, None),
            );
            (kp, f, false)
        }
        "address" => {
            // Prints only public data for a dedicated key file: the funding address to request TKAS for.
            let path = arg(&args, "--key-file").unwrap_or_else(|| die("--key-file required"));
            if path.contains("kg-secrets") {
                die(
                    "refusing to read under kg-secrets: use the dedicated TN10 trial key file only",
                );
            }
            let hexkey = std::fs::read_to_string(&path).unwrap_or_else(|e| die(e));
            let sk = SecretKey::from_slice(
                &hex::decode(hexkey.trim())
                    .unwrap_or_else(|_| die("key file must hold 32-byte hex")),
            )
            .unwrap_or_else(|e| die(e));
            let kp = Keypair::from_secret_key(SECP256K1, &sk);
            let redeem = redeem_script(&art.vk, &art.inputs, &kp.x_only_public_key().0.serialize());
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({
                    "funding_address": p2pk_address(&kp).to_string(),
                    "xonly_pubkey": hex::encode(kp.x_only_public_key().0.serialize()),
                    "case": art.case,
                    "p2sh_address": p2sh_address(&redeem).to_string(),
                }))
                .unwrap()
            );
            return;
        }
        _ => die(
            "usage: zkr-tn10 dry-run|build|address [--case NAME] [--fee-rate SOMPI_PER_GRAM] ...",
        ),
    };

    let funding_sompi = funding.1.amount;
    let b = build_all(&kp, &art, funding, fee_rate).unwrap_or_else(|e| die(e));
    let out = json!({
        "mode": mode,
        "broadcast": false,
        "note": if dry { "DRY RUN: ephemeral key, synthetic funding outpoint; these txs are not spendable on TN10" } else { "SIGNED, NOT BROADCAST. Submitting needs Kyle's own-word approval." },
        "network": "testnet-10",
        "case": art.case,
        "n": art.n,
        "batch_root": art.batch_root,
        "zk_tag": format!("0x{:02x}", ZK_TAG),
        "funding_address": p2pk_address(&kp).to_string(),
        "funding_sompi": funding_sompi,
        "p2sh_address": p2sh_address(&b.redeem).to_string(),
        "redeem_script_bytes": b.redeem.len(),
        "redeem_script_hex": hex::encode(&b.redeem),
        "verify_sig_script_bytes": b.sig_script_len,
        "fee_rate_sompi_per_gram": fee_rate,
        "commit": {
            "compute_budget": P2PK_COMPUTE_BUDGET,
            "masses": {"compute": b.commit_masses.compute, "transient": b.commit_masses.transient, "storage": b.commit_masses.storage, "fee_mass": b.commit_masses.fee_mass},
            "fee_sompi": b.commit_fee,
            "consensus_script_check": "ok",
            "tx": tx_json(&b.commit),
        },
        "verify": {
            "compute_budget": b.verify_budget,
            "masses": {"compute": b.verify_masses.compute, "transient": b.verify_masses.transient, "storage": b.verify_masses.storage, "fee_mass": b.verify_masses.fee_mass},
            "fee_sompi": b.verify_fee,
            "consensus_script_check": "ok (OpZkPrecompile 0x20 Groth16 verified by kaspa-txscript 2.1.0)",
            "returned_to_funding_address_sompi": b.verify.outputs[0].value,
            "tx": tx_json(&b.verify),
        },
    });
    println!("{}", serde_json::to_string_pretty(&out).unwrap());
}
