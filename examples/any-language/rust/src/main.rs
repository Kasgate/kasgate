//! 3-step KasGate HTTP 402 flow:
//!
//!     KASGATE_PREPAID_TOKEN='<X-KasGate-Prepaid value>' cargo run --release
//!
//! Optional: KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_ENCRYPTED=1, KASGATE_REQUEST_TARGET,
//! KASGATE_TIMEOUT_SECONDS. Exit codes: 0 ok, 1 request/protocol failure, 2 configuration error (including a missing
//! KASGATE_PREPAID_TOKEN).

use std::process::ExitCode;

use kasgate_402::{
    fetch_receipt, parse_challenge, pay_with_prepaid, receipt_txid, request_challenge, Config, Error,
};

fn run() -> Result<(), Error> {
    let cfg = Config::from_env()?;
    let url = cfg.endpoint_url();

    // Step 1: unpaid call -> 402 + PAYMENT-REQUIRED
    let first = request_challenge(&cfg)?;
    println!("[1/3] GET {url} -> {}", first.status);
    if first.status != 402 {
        return Err(Error::Failure(format!("expected 402 Payment Required, got HTTP {}", first.status)));
    }
    let challenge = parse_challenge(&first)?;
    println!(
        "      PAYMENT-REQUIRED ({}): x402Version={} schemes={}",
        challenge.source,
        challenge.version,
        challenge.schemes.join(",")
    );
    if !cfg.has_token() {
        return Err(Error::Config(
            "set KASGATE_PREPAID_TOKEN (a signed X-KasGate-Prepaid value) to run steps 2-3".into(),
        ));
    }

    // Step 2: retry with X-KasGate-Prepaid (+ optional Private 402 headers)
    let paid = pay_with_prepaid(&cfg)?;
    println!("[2/3] GET {url} + X-KasGate-Prepaid -> {}", paid.status);
    if !(200..300).contains(&paid.status) {
        return Err(Error::Failure(format!("paid retry failed with HTTP {}", paid.status)));
    }
    println!("      body: {}", paid.body.trim().chars().take(200).collect::<String>());
    let txid = receipt_txid(&paid)?;
    println!("      txid: {txid}");

    // Step 3: fetch + check the signed receipt
    let (receipt, receipt_url) = fetch_receipt(&cfg, &txid, &paid)?;
    println!("[3/3] GET {receipt_url} -> 200");
    println!(
        "      receipt: scheme={} txid={}",
        receipt["scheme"].as_str().unwrap_or(""),
        receipt["txid"].as_str().unwrap_or("")
    );
    println!("      note: gateway_signature not verified here; see packages/buyer-sdk verify_receipt");
    println!("OK");
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("error: {err}");
            ExitCode::from(err.exit_code() as u8)
        }
    }
}
