#!/usr/bin/env bash
# KasGate HTTP 402 in plain bash + curl (3 steps), testnet-10 only.
#
#   KASGATE_PREPAID_TOKEN='<X-KasGate-Prepaid value>' ./kasgate-402.sh
#
# 1. GET <gateway><endpoint>                      -> 402 + PAYMENT-REQUIRED (Base64 JSON) / JSON challenge body
# 2. retry + X-KasGate-Prepaid: <token>           -> 200 + X-KasGate-Prepaid-Receipt (Base64 JSON with debitId)
# 3. GET /v1/receipts/{txid}   (prepaid:<debitId>) -> signed kasgate-receipt-v1
#
# The token is the whole X-KasGate-Prepaid header value, Base64(JSON{nonce, signature}). Its signature covers a
# single-use per-call debit challenge, so a fresh token is needed for every paid call (packages/buyer-sdk,
# KasGateClient.prepaid_request, signs it for you). This script only sends the token; it is written to a private
# temp header file (never to argv or the output). Optional Private 402 headers are sent on steps 1 and 2.
#
# Env: KASGATE_GATEWAY_URL (default https://gw-kasgate.dagvault.io), KASGATE_ENDPOINT_PATH (/p/kas-price),
#      KASGATE_PREPAID_TOKEN, KASGATE_ENCRYPTED=1 (sends X-KasGate-Encrypted: 1), KASGATE_REQUEST_TARGET
#      (sends X-KasGate-Request-Target), KASGATE_TIMEOUT_SECONDS (default 20).
# Needs: bash 3.2+, curl 7.55+, base64, awk. JSON is read with jq, else python3, else a sed fallback.
# Exit codes: 0 ok, 1 request/protocol failure, 2 configuration error (including a missing KASGATE_PREPAID_TOKEN).
set -euo pipefail

BASE="${KASGATE_GATEWAY_URL:-https://gw-kasgate.dagvault.io}"
BASE="${BASE%/}"
EPATH="${KASGATE_ENDPOINT_PATH:-/p/kas-price}"
[[ "$EPATH" == /* ]] || EPATH="/$EPATH"
TOKEN="${KASGATE_PREPAID_TOKEN:-}"
TIMEOUT="${KASGATE_TIMEOUT_SECONDS:-20}"
URL="$BASE$EPATH"

die() { local code="$1"; shift; echo "error: $*" >&2; exit "$code"; }

# The token rides in a header: never send it over cleartext HTTP to a remote host.
case "$BASE" in
  https://* | http://127.0.0.1 | http://127.0.0.1:* | http://127.0.0.1/* | http://localhost | http://localhost:* | http://localhost/* | "http://[::1]"*) ;;
  *) die 2 "KASGATE_GATEWAY_URL must be https:// (http:// is only allowed for localhost)" ;;
esac
[[ "$TIMEOUT" =~ ^[0-9]+$ ]] && [[ "$TIMEOUT" -gt 0 ]] || die 2 "KASGATE_TIMEOUT_SECONDS must be a positive integer"
if [[ -n "${KASGATE_REQUEST_TARGET:-}" && "$KASGATE_REQUEST_TARGET" =~ [[:cntrl:]] ]]; then
  die 2 "KASGATE_REQUEST_TARGET contains control characters"
fi
command -v curl >/dev/null 2>&1 || die 2 "curl is required"

umask 077
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# ---- helpers ---------------------------------------------------------------------------------------------------

b64decode() { # b64decode <string>: standard Base64 -> stdout
  { printf '%s' "$1" | base64 -d 2>/dev/null; } \
    || { printf '%s' "$1" | base64 -D 2>/dev/null; } \
    || { command -v python3 >/dev/null 2>&1 && python3 -c 'import base64,sys;sys.stdout.write(base64.b64decode(sys.argv[1],validate=True).decode())' "$1" 2>/dev/null; } \
    || return 1
}

json_get() { # json_get <key>: top-level string/number value from the JSON on stdin ("" when absent)
  if command -v jq >/dev/null 2>&1; then
    jq -r --arg k "$1" 'if type=="object" then (.[$k] | if type=="string" or type=="number" then tostring else empty end) else empty end' 2>/dev/null || true
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import json,sys
d=json.load(sys.stdin)
v=d.get(sys.argv[1]) if isinstance(d,dict) else None
print(v if isinstance(v,(str,int,float)) and not isinstance(v,bool) else "")' "$1" 2>/dev/null || true
  else
    sed -n 's/.*"'"$1"'"[[:space:]]*:[[:space:]]*"\{0,1\}\([^",}]*\)"\{0,1\}.*/\1/p' | head -n1
  fi
}

json_schemes() { # comma list of accepts[].scheme (or the flat top-level scheme) from the JSON on stdin
  if command -v jq >/dev/null 2>&1; then
    jq -r '(if (.accepts|type)=="array" then [.accepts[] | .scheme?] else [.scheme?] end) | map(select(type=="string")) | join(",")' 2>/dev/null || true
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import json,sys
d=json.load(sys.stdin)
e=d.get("accepts") if isinstance(d.get("accepts"),list) else [d]
print(",".join(str(x["scheme"]) for x in e if isinstance(x,dict) and isinstance(x.get("scheme"),str)))' 2>/dev/null || true
  else
    grep -o '"scheme"[[:space:]]*:[[:space:]]*"[^"]*"' | sed 's/.*:[[:space:]]*"\(.*\)"/\1/' | paste -sd, -
  fi
}

is_json_object() { # is_json_object <string>
  if command -v jq >/dev/null 2>&1; then printf '%s' "$1" | jq -e 'type=="object"' >/dev/null 2>&1
  elif command -v python3 >/dev/null 2>&1; then printf '%s' "$1" | python3 -c 'import json,sys;sys.exit(0 if isinstance(json.load(sys.stdin),dict) else 1)' 2>/dev/null
  else [[ "$1" == "{"* ]]; fi
}

header_value() { # header_value <file> <name>: value of a response header (case-insensitive)
  awk -v n="$(printf '%s' "$2" | tr 'A-Z' 'a-z')" '{ sub(/\r$/, "") } index($0, ":") && tolower(substr($0, 1, index($0, ":") - 1)) == n { sub(/^[^:]*:[ \t]*/, ""); print; exit }' "$1"
}

# get <label> <url> <header-file or "">: GET without following redirects; sets STATUS, BODY_FILE and HEAD_FILE.
get() {
  local label="$1" url="$2" hdrs="$3"
  BODY_FILE="$WORK/$label.body"
  HEAD_FILE="$WORK/$label.head"
  local args=(-sS --proto '=http,https' --max-time "$TIMEOUT" -o "$BODY_FILE" -D "$HEAD_FILE" -w '%{http_code}')
  [[ -n "$hdrs" ]] && args+=(-H "@$hdrs")
  STATUS="$(curl "${args[@]}" "$url")" || die 1 "GET $url failed (curl exit $?)"
}

# Private 402 headers (steps 1 and 2); the token is appended for step 2 only.
: >"$WORK/h1"
[[ "${KASGATE_ENCRYPTED:-}" =~ ^([1]|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss])$ ]] && printf 'X-KasGate-Encrypted: 1\n' >>"$WORK/h1"
[[ -n "${KASGATE_REQUEST_TARGET:-}" ]] && printf 'X-KasGate-Request-Target: %s\n' "$KASGATE_REQUEST_TARGET" >>"$WORK/h1"
cp "$WORK/h1" "$WORK/h2"
[[ -n "$TOKEN" ]] && printf 'X-KasGate-Prepaid: %s\n' "$TOKEN" >>"$WORK/h2"

# ---- Step 1: unpaid call -> 402 + PAYMENT-REQUIRED -------------------------------------------------------------
get step1 "$URL" "$WORK/h1"
echo "[1/3] GET $URL -> $STATUS"
[[ "$STATUS" == "402" ]] || die 1 "expected 402 Payment Required, got HTTP $STATUS"
PR="$(header_value "$HEAD_FILE" PAYMENT-REQUIRED)"
if [[ -n "$PR" ]]; then
  SRC=header
  if [[ "$PR" == "{"* ]]; then CHALLENGE="$PR"; else CHALLENGE="$(b64decode "$PR")" || die 1 "PAYMENT-REQUIRED header is not Base64"; fi
else
  SRC=body
  CHALLENGE="$(cat "$BODY_FILE")"
fi
is_json_object "$CHALLENGE" || die 1 "402 response carries no readable PAYMENT-REQUIRED header or JSON challenge"
echo "      PAYMENT-REQUIRED ($SRC): x402Version=$(printf '%s' "$CHALLENGE" | json_get x402Version) schemes=$(printf '%s' "$CHALLENGE" | json_schemes)"
[[ -n "$TOKEN" ]] || die 2 "set KASGATE_PREPAID_TOKEN (a signed X-KasGate-Prepaid value) to run steps 2-3"

# ---- Step 2: retry with X-KasGate-Prepaid (+ optional Private 402 headers) -------------------------------------
get step2 "$URL" "$WORK/h2"
echo "[2/3] GET $URL + X-KasGate-Prepaid -> $STATUS"
[[ "$STATUS" =~ ^2[0-9][0-9]$ ]] || die 1 "paid retry failed with HTTP $STATUS"
echo "      body: $(head -c 200 "$BODY_FILE" | tr '\r\n' '  ')"
PAID_HEAD="$HEAD_FILE"
RECEIPT_HDR="$(header_value "$PAID_HEAD" X-KasGate-Prepaid-Receipt)"
[[ -n "$RECEIPT_HDR" ]] || die 1 "paid response has no X-KasGate-Prepaid-Receipt header"
RECEIPT_JSON="$(b64decode "$RECEIPT_HDR")" || die 1 "X-KasGate-Prepaid-Receipt header is malformed"
DEBIT_STATUS="$(printf '%s' "$RECEIPT_JSON" | json_get status)"
[[ "$DEBIT_STATUS" == "debited" ]] || die 1 "prepaid debit status is '$DEBIT_STATUS', expected 'debited'"
TXID="prepaid:$(printf '%s' "$RECEIPT_JSON" | json_get debitId)"
# The id is spliced into a URL path: accept only a 64-hex txid or prepaid:<uuid>.
HEX='[0-9a-f]'
[[ "$TXID" =~ ^(${HEX}{64}|prepaid:${HEX}{8}-${HEX}{4}-${HEX}{4}-${HEX}{4}-${HEX}{12})$ ]] \
  || die 1 "receipt id from the gateway has an unexpected format; refusing to use it in a URL"
echo "      txid: $TXID"

# ---- Step 3: fetch + check the signed receipt -------------------------------------------------------------------
RECEIPT_URL="$BASE/v1/receipts/${TXID//:/%3A}"
get step3 "$RECEIPT_URL" ""
echo "[3/3] GET $RECEIPT_URL -> $STATUS"
[[ "$STATUS" == "200" ]] || die 1 "receipt not available (HTTP $STATUS)"
RECEIPT="$(cat "$BODY_FILE")"
is_json_object "$RECEIPT" || die 1 "receipt response is not a JSON object"
[[ "$(printf '%s' "$RECEIPT" | json_get scheme)" == "kasgate-receipt-v1" ]] || die 1 "receipt scheme is not kasgate-receipt-v1"
[[ "$(printf '%s' "$RECEIPT" | json_get txid)" == "$TXID" ]] || die 1 "receipt txid does not match the requested txid"
EXPECTED_HASH="$(header_value "$PAID_HEAD" X-KasGate-Response-Hash | tr 'A-F' 'a-f')"
if [[ -n "$EXPECTED_HASH" && "$(printf '%s' "$RECEIPT" | json_get response_sha256)" != "$EXPECTED_HASH" ]]; then
  die 1 "receipt response_sha256 does not match X-KasGate-Response-Hash"
fi
echo "      receipt: scheme=kasgate-receipt-v1 txid=$TXID"
echo "      note: gateway_signature not verified here; see packages/buyer-sdk verify_receipt"
echo "OK"
