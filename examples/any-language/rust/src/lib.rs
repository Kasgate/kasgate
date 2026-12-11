//! Thin KasGate HTTP 402 helper (testnet-10).
//!
//! 1. GET <gateway><endpoint>                      -> 402 + PAYMENT-REQUIRED (Base64 JSON) / JSON challenge body
//! 2. retry + X-KasGate-Prepaid: <token>           -> 200 + X-KasGate-Prepaid-Receipt (Base64 JSON with debitId)
//! 3. GET /v1/receipts/{txid}   (prepaid:<debitId>) -> signed kasgate-receipt-v1
//!
//! The token is the whole X-KasGate-Prepaid header value, Base64(JSON{nonce, signature}). Its signature covers a
//! single-use per-call debit challenge, so a fresh token is needed for every paid call (the Python SDK in
//! packages/buyer-sdk, KasGateClient.prepaid_request, signs it for you). This crate only sends the token: it never
//! signs, stores or prints it.
//!
//! HTTP: the standard library has no TLS, and the default gateway is https, so this uses the small blocking
//! [ureq](https://crates.io/crates/ureq) client with rustls (no OpenSSL, no async runtime).

use std::collections::HashMap;
use std::fmt;
use std::time::Duration;

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use serde_json::Value;

pub const DEFAULT_GATEWAY_URL: &str = "https://gw-kasgate.dagvault.io";
pub const DEFAULT_ENDPOINT_PATH: &str = "/p/kas-price";
pub const HEADER_PAYMENT_REQUIRED: &str = "PAYMENT-REQUIRED";
pub const HEADER_PREPAID: &str = "X-KasGate-Prepaid";
pub const HEADER_PREPAID_RECEIPT: &str = "X-KasGate-Prepaid-Receipt";
pub const HEADER_RESPONSE_HASH: &str = "X-KasGate-Response-Hash";
/// Private 402: exactly "1".
pub const HEADER_ENCRYPTED: &str = "X-KasGate-Encrypted";
/// Private 402: optional routing hint.
pub const HEADER_REQUEST_TARGET: &str = "X-KasGate-Request-Target";
pub const RECEIPT_SCHEME: &str = "kasgate-receipt-v1";

/// Request/protocol failure (exit code 1) or configuration error (exit code 2).
#[derive(Debug)]
pub enum Error {
    Failure(String),
    Config(String),
}

impl Error {
    pub fn exit_code(&self) -> i32 {
        match self {
            Error::Failure(_) => 1,
            Error::Config(_) => 2,
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Failure(m) | Error::Config(m) => f.write_str(m),
        }
    }
}

impl std::error::Error for Error {}

pub type Result<T> = std::result::Result<T, Error>;

fn failure<T>(message: impl Into<String>) -> Result<T> {
    Err(Error::Failure(message.into()))
}

/// Configuration from the environment. The token is private and left out of `Debug`.
#[derive(Clone)]
pub struct Config {
    pub gateway_url: String,
    pub endpoint_path: String,
    prepaid_token: Option<String>,
    pub encrypted: bool,
    pub request_target: Option<String>,
    pub timeout: Duration,
}

impl fmt::Debug for Config {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "Config({})", self.endpoint_url())
    }
}

fn env_or(name: &str, fallback: &str) -> String {
    match std::env::var(name) {
        Ok(v) if !v.trim().is_empty() => v.trim().to_string(),
        _ => fallback.to_string(),
    }
}

fn is_local_http(base: &str) -> bool {
    ["http://127.0.0.1", "http://localhost", "http://[::1]"]
        .iter()
        .any(|host| match base.strip_prefix(host) {
            Some(rest) => rest.is_empty() || rest.starts_with(':') || rest.starts_with('/'),
            None => false,
        })
}

impl Config {
    /// Reads KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_PREPAID_TOKEN, KASGATE_ENCRYPTED,
    /// KASGATE_REQUEST_TARGET and KASGATE_TIMEOUT_SECONDS.
    pub fn from_env() -> Result<Config> {
        let gateway_url = env_or("KASGATE_GATEWAY_URL", DEFAULT_GATEWAY_URL)
            .trim_end_matches('/')
            .to_string();
        let mut endpoint_path = env_or("KASGATE_ENDPOINT_PATH", DEFAULT_ENDPOINT_PATH);
        if !endpoint_path.starts_with('/') {
            endpoint_path.insert(0, '/');
        }
        // The token rides in a header: never send it over cleartext HTTP to a remote host.
        if !gateway_url.starts_with("https://") && !is_local_http(&gateway_url) {
            return Err(Error::Config(
                "KASGATE_GATEWAY_URL must be https:// (http:// is only allowed for localhost)".into(),
            ));
        }
        let target = env_or("KASGATE_REQUEST_TARGET", "");
        if target.chars().any(char::is_control) {
            return Err(Error::Config("KASGATE_REQUEST_TARGET contains control characters".into()));
        }
        let seconds: f64 = env_or("KASGATE_TIMEOUT_SECONDS", "20").parse().unwrap_or(-1.0);
        if !(seconds.is_finite() && seconds > 0.0) {
            return Err(Error::Config("KASGATE_TIMEOUT_SECONDS must be a positive number".into()));
        }
        let token = env_or("KASGATE_PREPAID_TOKEN", "");
        let flag = env_or("KASGATE_ENCRYPTED", "").to_lowercase();
        Ok(Config {
            gateway_url,
            endpoint_path,
            prepaid_token: if token.is_empty() { None } else { Some(token) },
            encrypted: matches!(flag.as_str(), "1" | "true" | "yes"),
            request_target: if target.is_empty() { None } else { Some(target) },
            timeout: Duration::from_secs_f64(seconds),
        })
    }

    pub fn endpoint_url(&self) -> String {
        format!("{}{}", self.gateway_url, self.endpoint_path)
    }

    pub fn has_token(&self) -> bool {
        self.prepaid_token.is_some()
    }
}

/// A finished HTTP response; header names are lower-cased.
pub struct Reply {
    pub status: u16,
    pub headers: HashMap<String, String>,
    pub body: String,
}

impl Reply {
    pub fn header(&self, name: &str) -> &str {
        self.headers.get(&name.to_lowercase()).map(|v| v.trim()).unwrap_or("")
    }
}

/// GET with an explicit overall timeout; redirects are never followed (a 3xx must not carry the token elsewhere).
pub fn http_get(cfg: &Config, url: &str, headers: &[(&str, &str)]) -> Result<Reply> {
    let agent = ureq::AgentBuilder::new().timeout(cfg.timeout).redirects(0).build();
    let mut request = agent.get(url);
    for (name, value) in headers {
        request = request.set(name, value);
    }
    let response = match request.call() {
        Ok(r) => r,
        Err(ureq::Error::Status(_, r)) => r, // 4xx/5xx still carry a body we want to read
        Err(ureq::Error::Transport(t)) => return failure(format!("GET {url} failed: {}", t.kind())),
    };
    let status = response.status();
    let mut out = HashMap::new();
    for name in response.headers_names() {
        if let Some(value) = response.header(&name) {
            out.insert(name.to_lowercase(), value.to_string());
        }
    }
    let body = response
        .into_string()
        .or_else(|_| failure(format!("GET {url} failed while reading the body")))?;
    Ok(Reply { status, headers: out, body })
}

/// Optional Private 402 headers; sent on the 402 probe and on the paid retry.
pub fn private_402_headers(cfg: &Config) -> Vec<(&'static str, String)> {
    let mut headers = Vec::new();
    if cfg.encrypted {
        headers.push((HEADER_ENCRYPTED, "1".to_string()));
    }
    if let Some(target) = &cfg.request_target {
        headers.push((HEADER_REQUEST_TARGET, target.clone()));
    }
    headers
}

fn as_pairs<'a>(headers: &'a [(&'static str, String)]) -> Vec<(&'a str, &'a str)> {
    headers.iter().map(|(n, v)| (*n, v.as_str())).collect()
}

/// Step 1: unpaid call; a payment-gated endpoint answers 402.
pub fn request_challenge(cfg: &Config) -> Result<Reply> {
    let headers = private_402_headers(cfg);
    http_get(cfg, &cfg.endpoint_url(), &as_pairs(&headers))
}

/// The decoded 402 offer.
pub struct Challenge {
    /// "header" or "body"
    pub source: &'static str,
    pub version: String,
    pub schemes: Vec<String>,
}

/// The PAYMENT-REQUIRED header is Base64 JSON (raw JSON is tolerated); prepaid-only endpoints send no header, so fall
/// back to the JSON body.
pub fn parse_challenge(reply: &Reply) -> Result<Challenge> {
    let header = reply.header(HEADER_PAYMENT_REQUIRED);
    let unreadable = || Error::Failure("402 response carries no readable PAYMENT-REQUIRED header or JSON challenge".into());
    let text = if header.is_empty() {
        reply.body.clone()
    } else if header.starts_with('{') {
        header.to_string()
    } else {
        let bytes = STANDARD.decode(header).map_err(|_| unreadable())?;
        String::from_utf8(bytes).map_err(|_| unreadable())?
    };
    let doc: Value = serde_json::from_str(&text).map_err(|_| unreadable())?;
    if !doc.is_object() {
        return Err(unreadable());
    }
    let entries: Vec<&Value> = match doc.get("accepts").and_then(Value::as_array) {
        Some(list) => list.iter().collect(),
        None => vec![&doc],
    };
    let schemes = entries
        .iter()
        .filter_map(|e| e.get("scheme").and_then(Value::as_str))
        .map(str::to_string)
        .collect();
    let version = match doc.get("x402Version") {
        Some(Value::String(s)) => s.clone(),
        Some(other) => other.to_string(),
        None => "?".to_string(),
    };
    Ok(Challenge { source: if header.is_empty() { "body" } else { "header" }, version, schemes })
}

/// Step 2: retry the same request with the prepaid debit header.
pub fn pay_with_prepaid(cfg: &Config) -> Result<Reply> {
    let token = cfg
        .prepaid_token
        .as_deref()
        .ok_or_else(|| Error::Config("KASGATE_PREPAID_TOKEN is not set".into()))?;
    let mut headers = private_402_headers(cfg);
    headers.push((HEADER_PREPAID, token.to_string()));
    http_get(cfg, &cfg.endpoint_url(), &as_pairs(&headers))
}

fn all_lower_hex(s: &str, len: usize) -> bool {
    s.len() == len && s.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// Reject anything but a 64-hex txid or prepaid:<uuid>: the id is spliced into a URL path.
pub fn validate_txid(txid: &str) -> Result<&str> {
    let uuid_ok = |s: &str| {
        let parts: Vec<&str> = s.split('-').collect();
        parts.len() == 5 && [8, 4, 4, 4, 12].iter().zip(&parts).all(|(n, p)| all_lower_hex(p, *n))
    };
    let ok = all_lower_hex(txid, 64) || txid.strip_prefix("prepaid:").map(uuid_ok).unwrap_or(false);
    if ok {
        Ok(txid)
    } else {
        failure("receipt id from the gateway has an unexpected format; refusing to use it in a URL")
    }
}

/// prepaid:<debitId> from X-KasGate-Prepaid-Receipt.
pub fn receipt_txid(paid: &Reply) -> Result<String> {
    let header = paid.header(HEADER_PREPAID_RECEIPT);
    if header.is_empty() {
        return failure(format!("paid response has no {HEADER_PREPAID_RECEIPT} header"));
    }
    let malformed = || Error::Failure(format!("{HEADER_PREPAID_RECEIPT} header is malformed"));
    let bytes = STANDARD.decode(header).map_err(|_| malformed())?;
    let receipt: Value = serde_json::from_slice(&bytes).map_err(|_| malformed())?;
    let status = receipt.get("status").and_then(Value::as_str).unwrap_or("");
    if status != "debited" {
        return failure(format!("prepaid debit status is \"{status}\", expected \"debited\""));
    }
    let debit_id = receipt.get("debitId").and_then(Value::as_str).unwrap_or("");
    let txid = format!("prepaid:{debit_id}");
    validate_txid(&txid)?;
    Ok(txid)
}

/// gateway + /v1/receipts/ + the validated, URL-encoded txid (the only reserved character allowed is ':').
pub fn receipt_url(cfg: &Config, txid: &str) -> Result<String> {
    let txid = validate_txid(txid)?;
    Ok(format!("{}/v1/receipts/{}", cfg.gateway_url, txid.replace(':', "%3A")))
}

/// Step 3: GET /v1/receipts/{txid} and run the checks that need no key material: scheme, txid and, when the paid
/// response carried X-KasGate-Response-Hash, the response hash. gateway_signature is NOT verified here; use
/// verify_receipt from packages/buyer-sdk (or verifyReceipt from packages/js-client) for that.
pub fn fetch_receipt(cfg: &Config, txid: &str, paid: &Reply) -> Result<(Value, String)> {
    let url = receipt_url(cfg, txid)?;
    let reply = http_get(cfg, &url, &[])?;
    if reply.status != 200 {
        return failure(format!("GET {url} -> {} (receipt not available)", reply.status));
    }
    let receipt: Value = serde_json::from_str(&reply.body)
        .or_else(|_| failure("receipt response is not JSON"))?;
    if receipt.get("scheme").and_then(Value::as_str) != Some(RECEIPT_SCHEME) {
        return failure(format!("receipt scheme is not {RECEIPT_SCHEME}"));
    }
    if receipt.get("txid").and_then(Value::as_str) != Some(txid) {
        return failure("receipt txid does not match the requested txid");
    }
    let expected = paid.header(HEADER_RESPONSE_HASH).to_lowercase();
    if !expected.is_empty() && receipt.get("response_sha256").and_then(Value::as_str) != Some(expected.as_str()) {
        return failure("receipt response_sha256 does not match X-KasGate-Response-Hash");
    }
    Ok((receipt, url))
}
