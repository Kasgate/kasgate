// Runs the 3-step KasGate HTTP 402 flow with the Go standard library only:
//
//	KASGATE_PREPAID_TOKEN='<X-KasGate-Prepaid value>' go run .
//
// Optional: KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_ENCRYPTED=1, KASGATE_REQUEST_TARGET,
// KASGATE_TIMEOUT_SECONDS. Exit codes: 0 ok, 1 request/protocol failure, 2 configuration error (including a missing
// KASGATE_PREPAID_TOKEN).
package main

import (
	"fmt"
	"os"
	"strings"

	"kasgate402/kasgate"
)

func main() {
	if err := run(); err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		os.Exit(kasgate.ExitCode(err))
	}
}

func run() error {
	cfg, err := kasgate.ConfigFromEnv()
	if err != nil {
		return err
	}
	client := kasgate.NewClient(cfg)
	endpoint := cfg.EndpointURL()

	// Step 1: unpaid call -> 402 + PAYMENT-REQUIRED
	first, err := client.RequestChallenge()
	if err != nil {
		return err
	}
	fmt.Printf("[1/3] GET %s -> %d\n", endpoint, first.Status)
	if first.Status != 402 {
		return fmt.Errorf("expected 402 Payment Required, got HTTP %d", first.Status)
	}
	challenge, err := kasgate.ParseChallenge(first)
	if err != nil {
		return err
	}
	fmt.Printf("      PAYMENT-REQUIRED (%s): x402Version=%s schemes=%s\n", challenge.Source, challenge.Version, strings.Join(challenge.Schemes, ","))
	if cfg.PrepaidToken == "" {
		return &kasgate.Error{Code: kasgate.ExitConfig, Message: "set KASGATE_PREPAID_TOKEN (a signed X-KasGate-Prepaid value) to run steps 2-3"}
	}

	// Step 2: retry with X-KasGate-Prepaid (+ optional Private 402 headers)
	paid, err := client.PayWithPrepaid()
	if err != nil {
		return err
	}
	fmt.Printf("[2/3] GET %s + X-KasGate-Prepaid -> %d\n", endpoint, paid.Status)
	if paid.Status < 200 || paid.Status > 299 {
		return fmt.Errorf("paid retry failed with HTTP %d", paid.Status)
	}
	body := strings.TrimSpace(string(paid.Body))
	if len(body) > 200 {
		body = body[:200]
	}
	fmt.Printf("      body: %s\n", body)
	txid, err := kasgate.ReceiptTxid(paid)
	if err != nil {
		return err
	}
	fmt.Printf("      txid: %s\n", txid)

	// Step 3: fetch + check the signed receipt
	receipt, receiptURL, err := client.FetchReceipt(txid, paid)
	if err != nil {
		return err
	}
	fmt.Printf("[3/3] GET %s -> 200\n", receiptURL)
	fmt.Printf("      receipt: scheme=%s txid=%s\n", receipt.Scheme, receipt.Txid)
	fmt.Println("      note: gateway_signature not verified here; see packages/buyer-sdk verify_receipt")
	fmt.Println("OK")
	return nil
}
