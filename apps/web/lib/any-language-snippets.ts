/**
 * "Works in any language via HTTP 402": one plain-HTTP walkthrough per language against the live testnet-10 demo
 * endpoint. Header names match the gateway (apps/gateway/app/schemas.py, receipts.py):
 *   402 terms     PAYMENT-REQUIRED            Base64(JSON) kaspa-exact-v1 terms
 *   paid retry    X-KasGate-Prepaid           Base64(JSON{nonce, signature}) prepaid debit
 *                 X-KasGate-Channel-Voucher   signed cumulative channel voucher
 *                 PAYMENT-SIGNATURE           Base64(JSON{txId, rawTx, payerAddress, nonce, payerProof}) L1 payment
 *   receipt       X-KasGate-Prepaid-Receipt (prepaid), PAYMENT-RESPONSE (L1), X-KasGate-Receipt (channel)
 */

const ANY_LANGUAGE_IS_TESTNET = (process.env.NEXT_PUBLIC_KASPA_NETWORK ?? "kaspa:testnet-10").trim().toLowerCase().includes("testnet");
/** Network aware public gateway: Mainnet gw.kasgate.app, Testnet 10 gw-testnet.kasgate.app. */
export const ANY_LANGUAGE_GATEWAY = ANY_LANGUAGE_IS_TESTNET ? "https://gw-testnet.kasgate.app" : "https://gw.kasgate.app";
export const ANY_LANGUAGE_DEMO_URL = `${ANY_LANGUAGE_GATEWAY}/p/kas-price`;
export const ANY_LANGUAGE_EXAMPLES_URL = "https://github.com/Kasgate/kasgate/tree/main/examples/any-language";

export type LanguageTier = 1 | 2;

export interface LanguageSnippet {
  id: string;
  label: string;
  tier: LanguageTier;
  /** Shown in the code block header. */
  title: string;
  code: string;
}

const URL_ = ANY_LANGUAGE_DEMO_URL;

const CURL = `: "\${KASGATE_PREPAID:?Set KASGATE_PREPAID first (a signed prepaid debit for this call)}"

# 1. Call without payment: HTTP 402 + PAYMENT-REQUIRED (Base64 JSON terms).
curl -s -o /dev/null -D - ${URL_} \\
  | awk 'tolower($1) == "payment-required:" { print $2 }' | tr -d '[:space:]' | base64 -d
# {"x402Version":2,"accepts":[...],"scheme":"kaspa-exact-v1","network":"kaspa:testnet-10",
#  "amount":"60000000","payTo":"kaspatest:...","platformFee":{...},"nonce":"<32 hex>","expiresAt":"..."}

# 2. Retry with exactly ONE payment header:
#    X-KasGate-Prepaid: Base64(JSON{nonce, signature})          prepaid credit
#    X-KasGate-Channel-Voucher: <signed cumulative voucher>     payment channel
#    PAYMENT-SIGNATURE: Base64(JSON{txId, rawTx, payerAddress, nonce, payerProof})   one L1 transaction
curl -si ${URL_} -H "X-KasGate-Prepaid: $KASGATE_PREPAID"
# HTTP/2 200
# x-kasgate-prepaid-receipt: <Base64 JSON, .receipt is the signed kasgate-receipt-v1>
# {"...": "the paid response"}`;

const PYTHON = `import base64
import json
import os
import sys

import requests  # pip install requests

URL = "${URL_}"
RECEIPT_HEADERS = ("X-KasGate-Prepaid-Receipt", "PAYMENT-RESPONSE", "X-KasGate-Receipt")

PREPAID = os.environ.get("KASGATE_PREPAID")
if not PREPAID:
    sys.exit("Set KASGATE_PREPAID first (a signed prepaid debit for this call)")


def b64json(value: str) -> dict:
    return json.loads(base64.b64decode(value))


# 1. No payment yet: the gateway answers 402 with the terms.
first = requests.get(URL, timeout=30)
assert first.status_code == 402, first.status_code
terms = b64json(first.headers["PAYMENT-REQUIRED"])
print("pay", terms["amount"], "sompi to", terms["payTo"], "nonce", terms["nonce"])

# 2. Retry with ONE payment header. Swap in X-KasGate-Channel-Voucher, or
#    PAYMENT-SIGNATURE for an L1 transaction, the same way.
paid = requests.get(URL, headers={"X-KasGate-Prepaid": PREPAID}, timeout=60)
paid.raise_for_status()
print(paid.status_code, paid.text)

# 3. The signed receipt rides on a response header (kasgate-receipt-v1).
for name in RECEIPT_HEADERS:
    if name in paid.headers:
        print(name, b64json(paid.headers[name]))
        break`;

const JS = `// Node 18+ (uses fetch, Buffer and process.env). Save as pay.mjs and run: node pay.mjs
const URL = "${URL_}";
const RECEIPT_HEADERS = ["x-kasgate-prepaid-receipt", "payment-response", "x-kasgate-receipt"];
const PREPAID = process.env.KASGATE_PREPAID;
if (!PREPAID) {
  console.error("Set KASGATE_PREPAID first (a signed prepaid debit for this call)");
  process.exit(1);
}
const b64json = (value) => JSON.parse(Buffer.from(value, "base64").toString("utf8"));

// 1. No payment yet: the gateway answers 402 with the terms.
const first = await fetch(URL);
if (first.status !== 402) throw new Error("expected 402, got " + first.status);
const terms = b64json(first.headers.get("payment-required"));
console.log("pay", terms.amount, "sompi to", terms.payTo, "nonce", terms.nonce);

// 2. Retry with ONE payment header. Swap in X-KasGate-Channel-Voucher, or
//    PAYMENT-SIGNATURE for an L1 transaction, the same way.
const paid = await fetch(URL, { headers: { "X-KasGate-Prepaid": PREPAID } });
if (!paid.ok) throw new Error("payment refused: " + paid.status);
console.log(paid.status, await paid.text());

// 3. The signed receipt rides on a response header (kasgate-receipt-v1).
const name = RECEIPT_HEADERS.find((h) => paid.headers.has(h));
if (name) console.log(name, b64json(paid.headers.get(name)));`;

const GO = `package main

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
)

const url = "${URL_}"

func b64json(value string) map[string]any {
	raw, err := base64.StdEncoding.DecodeString(value)
	if err != nil {
		panic(err)
	}
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil {
		panic(err)
	}
	return out
}

func main() {
	prepaid := os.Getenv("KASGATE_PREPAID")
	if prepaid == "" {
		fmt.Fprintln(os.Stderr, "Set KASGATE_PREPAID first (a signed prepaid debit for this call)")
		os.Exit(1)
	}

	// 1. No payment yet: the gateway answers 402 with the terms.
	first, err := http.Get(url)
	if err != nil {
		panic(err)
	}
	first.Body.Close()
	if first.StatusCode != http.StatusPaymentRequired {
		panic(fmt.Sprint("expected 402, got ", first.StatusCode))
	}
	terms := b64json(first.Header.Get("PAYMENT-REQUIRED"))
	fmt.Println("pay", terms["amount"], "sompi to", terms["payTo"], "nonce", terms["nonce"])

	// 2. Retry with ONE payment header. Swap in X-KasGate-Channel-Voucher, or
	//    PAYMENT-SIGNATURE for an L1 transaction, the same way.
	req, _ := http.NewRequest(http.MethodGet, url, nil)
	req.Header.Set("X-KasGate-Prepaid", prepaid)
	paid, err := http.DefaultClient.Do(req)
	if err != nil {
		panic(err)
	}
	defer paid.Body.Close()
	body, _ := io.ReadAll(paid.Body)
	fmt.Println(paid.StatusCode, string(body))

	// 3. The signed receipt rides on a response header (kasgate-receipt-v1).
	for _, name := range []string{"X-KasGate-Prepaid-Receipt", "PAYMENT-RESPONSE", "X-KasGate-Receipt"} {
		if value := paid.Header.Get(name); value != "" {
			fmt.Println(name, b64json(value))
			break
		}
	}
}`;

const RUST = `// Cargo.toml:
//   reqwest = { version = "0.12", default-features = false, features = ["blocking", "rustls-tls"] }  # rustls: no OpenSSL headers needed
//   base64 = "0.22"
//   serde_json = "1"
use base64::{engine::general_purpose::STANDARD, Engine};
use reqwest::{blocking::Client, StatusCode};
use serde_json::Value;

const URL: &str = "${URL_}";

fn b64json(value: &str) -> Value {
    serde_json::from_slice(&STANDARD.decode(value).expect("base64")).expect("json")
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let prepaid = std::env::var("KASGATE_PREPAID")
        .ok()
        .filter(|v| !v.is_empty())
        .ok_or("Set KASGATE_PREPAID first (a signed prepaid debit for this call)")?;
    let client = Client::new();

    // 1. No payment yet: the gateway answers 402 with the terms.
    let first = client.get(URL).send()?;
    assert_eq!(first.status(), StatusCode::PAYMENT_REQUIRED);
    let terms = b64json(first.headers()["payment-required"].to_str()?);
    println!(
        "pay {} sompi to {} nonce {}",
        terms["amount"].as_str().unwrap_or("?"),
        terms["payTo"].as_str().unwrap_or("?"),
        terms["nonce"].as_str().unwrap_or("?")
    );

    // 2. Retry with ONE payment header. Swap in X-KasGate-Channel-Voucher, or
    //    PAYMENT-SIGNATURE for an L1 transaction, the same way.
    let paid = client
        .get(URL)
        .header("X-KasGate-Prepaid", prepaid)
        .send()?
        .error_for_status()?;

    // 3. The signed receipt rides on a response header (kasgate-receipt-v1).
    //    Read headers first: paid.text() consumes the response.
    let status = paid.status();
    let receipt = ["x-kasgate-prepaid-receipt", "payment-response", "x-kasgate-receipt"]
        .into_iter()
        .find_map(|name| {
            let value = paid.headers().get(name)?.to_str().ok()?;
            Some((name, b64json(value)))
        });
    println!("{} {}", status, paid.text()?);
    if let Some((name, value)) = receipt {
        println!("{name} {value}");
    }
    Ok(())
}`;

const CSHARP = `// .NET 8: dotnet new console, paste into Program.cs, dotnet run
using System.Net;
using System.Text;
using System.Text.Json;

const string Url = "${URL_}";
using var http = new HttpClient();

var prepaid = Environment.GetEnvironmentVariable("KASGATE_PREPAID");
if (string.IsNullOrEmpty(prepaid))
{
    Console.Error.WriteLine("Set KASGATE_PREPAID first (a signed prepaid debit for this call)");
    return 1;
}

static JsonElement B64Json(string value) =>
    JsonDocument.Parse(Encoding.UTF8.GetString(Convert.FromBase64String(value))).RootElement;

// 1. No payment yet: the gateway answers 402 with the terms.
var first = await http.GetAsync(Url);
if (first.StatusCode != HttpStatusCode.PaymentRequired)
    throw new Exception("expected 402, got " + (int)first.StatusCode);
var terms = B64Json(first.Headers.GetValues("PAYMENT-REQUIRED").First());
Console.WriteLine("pay " + terms.GetProperty("amount") + " sompi to " + terms.GetProperty("payTo"));

// 2. Retry with ONE payment header. Swap in X-KasGate-Channel-Voucher, or
//    PAYMENT-SIGNATURE for an L1 transaction, the same way.
var request = new HttpRequestMessage(HttpMethod.Get, Url);
request.Headers.Add("X-KasGate-Prepaid", prepaid);
var paid = await http.SendAsync(request);
paid.EnsureSuccessStatusCode();
Console.WriteLine((int)paid.StatusCode + " " + await paid.Content.ReadAsStringAsync());

// 3. The signed receipt rides on a response header (kasgate-receipt-v1).
foreach (var name in new[] { "X-KasGate-Prepaid-Receipt", "PAYMENT-RESPONSE", "X-KasGate-Receipt" })
{
    if (paid.Headers.TryGetValues(name, out var values))
    {
        Console.WriteLine(name + " " + B64Json(values.First()));
        break;
    }
}`;

const JAVA = `// Java 11+: java Pay.java
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.util.Base64;

public class Pay {
    static final String URL = "${URL_}";

    static String b64json(String value) {
        return new String(Base64.getDecoder().decode(value), StandardCharsets.UTF_8);
    }

    public static void main(String[] args) throws Exception {
        String prepaid = System.getenv("KASGATE_PREPAID");
        if (prepaid == null || prepaid.isEmpty()) {
            System.err.println("Set KASGATE_PREPAID first (a signed prepaid debit for this call)");
            System.exit(1);
        }
        HttpClient http = HttpClient.newHttpClient();

        // 1. No payment yet: the gateway answers 402 with the terms.
        HttpResponse<String> first = http.send(
            HttpRequest.newBuilder(URI.create(URL)).GET().build(), HttpResponse.BodyHandlers.ofString());
        if (first.statusCode() != 402) throw new IllegalStateException("expected 402, got " + first.statusCode());
        String terms = b64json(first.headers().firstValue("PAYMENT-REQUIRED").orElseThrow());
        System.out.println("terms " + terms); // amount, payTo, platformFee, nonce, expiresAt

        // 2. Retry with ONE payment header. Swap in X-KasGate-Channel-Voucher, or
        //    PAYMENT-SIGNATURE for an L1 transaction, the same way.
        HttpRequest retry = HttpRequest.newBuilder(URI.create(URL))
            .header("X-KasGate-Prepaid", prepaid)
            .GET()
            .build();
        HttpResponse<String> paid = http.send(retry, HttpResponse.BodyHandlers.ofString());
        System.out.println(paid.statusCode() + " " + paid.body());

        // 3. The signed receipt rides on a response header (kasgate-receipt-v1).
        for (String name : new String[] {"X-KasGate-Prepaid-Receipt", "PAYMENT-RESPONSE", "X-KasGate-Receipt"}) {
            var value = paid.headers().firstValue(name);
            if (value.isPresent()) {
                System.out.println(name + " " + b64json(value.get()));
                break;
            }
        }
    }
}`;

const PHP = `<?php
// PHP 8+: php pay.php
const URL = "${URL_}";

$prepaid = getenv("KASGATE_PREPAID");
if ($prepaid === false || $prepaid === "") {
    fwrite(STDERR, "Set KASGATE_PREPAID first (a signed prepaid debit for this call)\\n");
    exit(1);
}

function call(array $headers = []): array {
    $context = stream_context_create(["http" => [
        "method" => "GET",
        "header" => implode("\\r\\n", $headers),
        "ignore_errors" => true, // keep the body and headers of a 402
        "timeout" => 60,
    ]]);
    $body = file_get_contents(URL, false, $context);
    $status = (int) explode(" ", $http_response_header[0])[1];
    $parsed = [];
    foreach (array_slice($http_response_header, 1) as $line) {
        [$name, $value] = array_map("trim", explode(":", $line, 2) + [1 => ""]);
        $parsed[strtolower($name)] = $value;
    }
    return [$status, $parsed, $body];
}

function b64json(string $value): array {
    return json_decode(base64_decode($value, true), true, 512, JSON_THROW_ON_ERROR);
}

// 1. No payment yet: the gateway answers 402 with the terms.
[$status, $headers] = call();
if ($status !== 402) throw new RuntimeException("expected 402, got $status");
$terms = b64json($headers["payment-required"]);
echo "pay {$terms["amount"]} sompi to {$terms["payTo"]} nonce {$terms["nonce"]}", PHP_EOL;

// 2. Retry with ONE payment header. Swap in X-KasGate-Channel-Voucher, or
//    PAYMENT-SIGNATURE for an L1 transaction, the same way.
[$status, $headers, $body] = call(["X-KasGate-Prepaid: " . $prepaid]);
echo $status, " ", $body, PHP_EOL;

// 3. The signed receipt rides on a response header (kasgate-receipt-v1).
foreach (["x-kasgate-prepaid-receipt", "payment-response", "x-kasgate-receipt"] as $name) {
    if (isset($headers[$name])) {
        echo $name, " ", json_encode(b64json($headers[$name])), PHP_EOL;
        break;
    }
}`;

const RUBY = `# Ruby 3+: ruby pay.rb
require "base64"
require "json"
require "net/http"

URL = URI("${URL_}")

PREPAID = ENV["KASGATE_PREPAID"].to_s
abort "Set KASGATE_PREPAID first (a signed prepaid debit for this call)" if PREPAID.empty?

def b64json(value) = JSON.parse(Base64.strict_decode64(value))

Net::HTTP.start(URL.host, URL.port, use_ssl: true) do |http|
  # 1. No payment yet: the gateway answers 402 with the terms.
  first = http.get(URL.request_uri)
  raise "expected 402, got #{first.code}" unless first.code == "402"
  terms = b64json(first["PAYMENT-REQUIRED"])
  puts "pay #{terms["amount"]} sompi to #{terms["payTo"]} nonce #{terms["nonce"]}"

  # 2. Retry with ONE payment header. Swap in X-KasGate-Channel-Voucher, or
  #    PAYMENT-SIGNATURE for an L1 transaction, the same way.
  paid = http.get(URL.request_uri, "X-KasGate-Prepaid" => PREPAID)
  puts "#{paid.code} #{paid.body}"

  # 3. The signed receipt rides on a response header (kasgate-receipt-v1).
  name = %w[X-KasGate-Prepaid-Receipt PAYMENT-RESPONSE X-KasGate-Receipt].find { |h| paid[h] }
  puts "#{name} #{b64json(paid[name])}" if name
end`;

/** The tab shown first. */
export const DEFAULT_LANGUAGE_SNIPPET: LanguageSnippet = { id: "curl", label: "cURL", tier: 1, title: "shell · curl", code: CURL };

export const ANY_LANGUAGE_SNIPPETS: readonly LanguageSnippet[] = [
  DEFAULT_LANGUAGE_SNIPPET,
  { id: "python", label: "Python", tier: 1, title: "python · requests", code: PYTHON },
  { id: "js", label: "JS/TS", tier: 1, title: "javascript · Node 18+ (.mjs)", code: JS },
  { id: "go", label: "Go", tier: 1, title: "go · net/http", code: GO },
  { id: "rust", label: "Rust", tier: 1, title: "rust · reqwest", code: RUST },
  { id: "csharp", label: "C#", tier: 2, title: "c# · HttpClient", code: CSHARP },
  { id: "java", label: "Java", tier: 2, title: "java · java.net.http", code: JAVA },
  { id: "php", label: "PHP", tier: 2, title: "php · streams", code: PHP },
  { id: "ruby", label: "Ruby", tier: 2, title: "ruby · net/http", code: RUBY },
];
