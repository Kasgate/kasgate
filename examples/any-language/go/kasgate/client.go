// Package kasgate is a thin KasGate HTTP 402 helper: Go standard library only, testnet-10 only.
//
//  1. GET <gateway><endpoint>                      -> 402 + PAYMENT-REQUIRED (Base64 JSON) / JSON challenge body
//  2. retry + X-KasGate-Prepaid: <token>           -> 200 + X-KasGate-Prepaid-Receipt (Base64 JSON with debitId)
//  3. GET /v1/receipts/{txid}   (prepaid:<debitId>) -> signed kasgate-receipt-v1
//
// The token is the whole X-KasGate-Prepaid header value, Base64(JSON{nonce, signature}). Its signature covers a
// single-use per-call debit challenge, so a fresh token is needed for every paid call (the Python SDK in
// packages/buyer-sdk, KasGateClient.prepaid_request, signs it for you). This package only sends the token: it never
// signs, stores or prints it.
package kasgate

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const (
	DefaultGatewayURL   = "https://gw-kasgate.dagvault.io"
	DefaultEndpointPath = "/p/kas-price"

	HeaderPaymentRequired = "PAYMENT-REQUIRED"
	HeaderPrepaid         = "X-KasGate-Prepaid"
	HeaderPrepaidReceipt  = "X-KasGate-Prepaid-Receipt"
	HeaderResponseHash    = "X-KasGate-Response-Hash"
	HeaderEncrypted       = "X-KasGate-Encrypted"      // Private 402: exactly "1"
	HeaderRequestTarget   = "X-KasGate-Request-Target" // Private 402: optional routing hint
	ReceiptScheme         = "kasgate-receipt-v1"
)

// Exit codes used by the example program.
const (
	ExitFailure = 1 // request or protocol failure
	ExitConfig  = 2 // configuration error, including a missing KASGATE_PREPAID_TOKEN
)

// Error carries the process exit code the example should use.
type Error struct {
	Code    int
	Message string
}

func (e *Error) Error() string { return e.Message }

func failf(code int, format string, args ...any) *Error {
	return &Error{Code: code, Message: fmt.Sprintf(format, args...)}
}

// ExitCode maps any error to an exit code.
func ExitCode(err error) int {
	var e *Error
	if errors.As(err, &e) {
		return e.Code
	}
	return ExitFailure
}

// 64-hex on-chain txid, or prepaid:<uuid>: the only ids spliced into /v1/receipts/{txid}.
var txidRe = regexp.MustCompile(`^(?:[0-9a-f]{64}|prepaid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$`)

// Config is read from the environment; PrepaidToken is never printed.
type Config struct {
	GatewayURL    string
	EndpointPath  string
	PrepaidToken  string
	Encrypted     bool
	RequestTarget string
	Timeout       time.Duration
}

// EndpointURL is the paid resource.
func (c Config) EndpointURL() string { return c.GatewayURL + c.EndpointPath }

// ConfigFromEnv reads KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_PREPAID_TOKEN, KASGATE_ENCRYPTED,
// KASGATE_REQUEST_TARGET and KASGATE_TIMEOUT_SECONDS.
func ConfigFromEnv() (Config, error) {
	base := strings.TrimRight(envOr("KASGATE_GATEWAY_URL", DefaultGatewayURL), "/")
	path := envOr("KASGATE_ENDPOINT_PATH", DefaultEndpointPath)
	if !strings.HasPrefix(path, "/") {
		path = "/" + path
	}
	// The token rides in a header: never send it over cleartext HTTP to a remote host.
	if !strings.HasPrefix(base, "https://") && !isLocalHTTP(base) {
		return Config{}, failf(ExitConfig, "KASGATE_GATEWAY_URL must be https:// (http:// is only allowed for localhost)")
	}
	target := os.Getenv("KASGATE_REQUEST_TARGET")
	for _, r := range target {
		if r < 0x20 || r == 0x7f {
			return Config{}, failf(ExitConfig, "KASGATE_REQUEST_TARGET contains control characters")
		}
	}
	seconds, err := strconv.ParseFloat(envOr("KASGATE_TIMEOUT_SECONDS", "20"), 64)
	if err != nil || seconds <= 0 {
		return Config{}, failf(ExitConfig, "KASGATE_TIMEOUT_SECONDS must be a positive number")
	}
	encrypted := false
	switch strings.ToLower(strings.TrimSpace(os.Getenv("KASGATE_ENCRYPTED"))) {
	case "1", "true", "yes":
		encrypted = true
	}
	return Config{
		GatewayURL:    base,
		EndpointPath:  path,
		PrepaidToken:  strings.TrimSpace(os.Getenv("KASGATE_PREPAID_TOKEN")),
		Encrypted:     encrypted,
		RequestTarget: target,
		Timeout:       time.Duration(seconds * float64(time.Second)),
	}, nil
}

func envOr(name, fallback string) string {
	if v := strings.TrimSpace(os.Getenv(name)); v != "" {
		return v
	}
	return fallback
}

func isLocalHTTP(base string) bool {
	for _, host := range []string{"http://127.0.0.1", "http://localhost", "http://[::1]"} {
		if base == host || strings.HasPrefix(base, host+":") || strings.HasPrefix(base, host+"/") {
			return true
		}
	}
	return false
}

// Reply is a finished HTTP response.
type Reply struct {
	Status int
	Header http.Header
	Body   []byte
}

// Client sends the requests; redirects are never followed (a 3xx must not carry the token elsewhere).
type Client struct {
	Cfg  Config
	HTTP *http.Client
}

// NewClient builds a client with an explicit timeout and no redirect following.
func NewClient(cfg Config) *Client {
	return &Client{Cfg: cfg, HTTP: &http.Client{
		Timeout:       cfg.Timeout,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
}

func (c *Client) get(rawURL string, headers map[string]string) (*Reply, error) {
	req, err := http.NewRequest(http.MethodGet, rawURL, nil)
	if err != nil {
		return nil, failf(ExitFailure, "invalid URL")
	}
	for name, value := range headers {
		req.Header.Set(name, value)
	}
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return nil, failf(ExitFailure, "GET %s failed: %s", rawURL, shortErr(err))
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return nil, failf(ExitFailure, "GET %s failed while reading the body: %s", rawURL, shortErr(err))
	}
	return &Reply{Status: resp.StatusCode, Header: resp.Header, Body: body}, nil
}

func shortErr(err error) string {
	var ue *url.Error
	if errors.As(err, &ue) {
		if ue.Timeout() {
			return "timeout"
		}
		return "connection error"
	}
	return "error"
}

// Private402Headers are the optional Private 402 headers, sent on the 402 probe and on the paid retry.
func (c *Client) Private402Headers() map[string]string {
	h := map[string]string{}
	if c.Cfg.Encrypted {
		h[HeaderEncrypted] = "1"
	}
	if c.Cfg.RequestTarget != "" {
		h[HeaderRequestTarget] = c.Cfg.RequestTarget
	}
	return h
}

// RequestChallenge is step 1: an unpaid call; a payment-gated endpoint answers 402.
func (c *Client) RequestChallenge() (*Reply, error) {
	return c.get(c.Cfg.EndpointURL(), c.Private402Headers())
}

// Challenge is the decoded 402 offer.
type Challenge struct {
	Source  string // "header" or "body"
	Version string
	Schemes []string
}

// ParseChallenge reads PAYMENT-REQUIRED (Base64 JSON, raw JSON tolerated); prepaid-only endpoints send no header, so it
// falls back to the JSON body.
func ParseChallenge(r *Reply) (*Challenge, error) {
	raw, source := r.Body, "body"
	if header := strings.TrimSpace(r.Header.Get(HeaderPaymentRequired)); header != "" {
		source = "header"
		if strings.HasPrefix(header, "{") {
			raw = []byte(header)
		} else {
			decoded, err := base64.StdEncoding.DecodeString(header)
			if err != nil {
				return nil, failf(ExitFailure, "402 response carries no readable PAYMENT-REQUIRED header or JSON challenge")
			}
			raw = decoded
		}
	}
	var doc struct {
		Version json.RawMessage `json:"x402Version"`
		Scheme  string          `json:"scheme"`
		Accepts []struct {
			Scheme string `json:"scheme"`
		} `json:"accepts"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return nil, failf(ExitFailure, "402 response carries no readable PAYMENT-REQUIRED header or JSON challenge")
	}
	ch := &Challenge{Source: source, Version: strings.Trim(string(doc.Version), `"`)}
	if ch.Version == "" {
		ch.Version = "?"
	}
	if doc.Accepts != nil {
		for _, a := range doc.Accepts {
			if a.Scheme != "" {
				ch.Schemes = append(ch.Schemes, a.Scheme)
			}
		}
	} else if doc.Scheme != "" {
		ch.Schemes = []string{doc.Scheme}
	}
	return ch, nil
}

// PayWithPrepaid is step 2: retry the same request with the prepaid debit header.
func (c *Client) PayWithPrepaid() (*Reply, error) {
	if c.Cfg.PrepaidToken == "" {
		return nil, failf(ExitConfig, "KASGATE_PREPAID_TOKEN is not set")
	}
	headers := c.Private402Headers()
	headers[HeaderPrepaid] = c.Cfg.PrepaidToken
	return c.get(c.Cfg.EndpointURL(), headers)
}

// ValidateTxid rejects anything but a 64-hex txid or prepaid:<uuid>: the id is spliced into a URL path.
func ValidateTxid(txid string) (string, error) {
	if !txidRe.MatchString(txid) {
		return "", failf(ExitFailure, "receipt id from the gateway has an unexpected format; refusing to use it in a URL")
	}
	return txid, nil
}

// ReceiptTxid returns prepaid:<debitId> from X-KasGate-Prepaid-Receipt.
func ReceiptTxid(paid *Reply) (string, error) {
	header := strings.TrimSpace(paid.Header.Get(HeaderPrepaidReceipt))
	if header == "" {
		return "", failf(ExitFailure, "paid response has no %s header", HeaderPrepaidReceipt)
	}
	raw, err := base64.StdEncoding.DecodeString(header)
	var receipt struct {
		DebitID string `json:"debitId"`
		Status  string `json:"status"`
	}
	if err != nil || json.Unmarshal(raw, &receipt) != nil {
		return "", failf(ExitFailure, "%s header is malformed", HeaderPrepaidReceipt)
	}
	if receipt.Status != "debited" {
		return "", failf(ExitFailure, "prepaid debit status is %q, expected \"debited\"", receipt.Status)
	}
	return ValidateTxid("prepaid:" + receipt.DebitID)
}

// ReceiptURL is gateway + /v1/receipts/ + the URL-encoded, validated txid.
func (c *Client) ReceiptURL(txid string) (string, error) {
	if _, err := ValidateTxid(txid); err != nil {
		return "", err
	}
	return c.Cfg.GatewayURL + "/v1/receipts/" + url.QueryEscape(txid), nil
}

// Receipt is the part of kasgate-receipt-v1 checked here.
type Receipt struct {
	Scheme         string `json:"scheme"`
	Txid           string `json:"txid"`
	ResponseSHA256 string `json:"response_sha256"`
}

// FetchReceipt is step 3: GET /v1/receipts/{txid} and run the checks that need no key material: scheme, txid and, when
// the paid response carried X-KasGate-Response-Hash, the response hash. gateway_signature is NOT verified here; use
// verify_receipt from packages/buyer-sdk (or verifyReceipt from packages/js-client) for that.
func (c *Client) FetchReceipt(txid string, paid *Reply) (*Receipt, string, error) {
	receiptURL, err := c.ReceiptURL(txid)
	if err != nil {
		return nil, "", err
	}
	reply, err := c.get(receiptURL, nil)
	if err != nil {
		return nil, "", err
	}
	if reply.Status != 200 {
		return nil, "", failf(ExitFailure, "GET %s -> %d (receipt not available)", receiptURL, reply.Status)
	}
	var receipt Receipt
	if err := json.Unmarshal(reply.Body, &receipt); err != nil {
		return nil, "", failf(ExitFailure, "receipt response is not JSON")
	}
	if receipt.Scheme != ReceiptScheme {
		return nil, "", failf(ExitFailure, "receipt scheme is not %s", ReceiptScheme)
	}
	if receipt.Txid != txid {
		return nil, "", failf(ExitFailure, "receipt txid does not match the requested txid")
	}
	if want := strings.ToLower(paid.Header.Get(HeaderResponseHash)); want != "" && receipt.ResponseSHA256 != want {
		return nil, "", failf(ExitFailure, "receipt response_sha256 does not match X-KasGate-Response-Hash")
	}
	return &receipt, receiptURL, nil
}
