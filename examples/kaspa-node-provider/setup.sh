#!/usr/bin/env bash
# Interactive setup for the KasRelay seller kit (kasrelay-v1).
# Writes .env (mode 600), generates the relay origin secret, and prints the
# values to enter in the KasGate dashboard. Safe to re-run: existing answers
# become the defaults and an existing secret is kept unless you confirm.
# This script never asks for a seed phrase or private key.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
ENV_FILE=".env"
MIN_PRICE_SOMPI=60000000 # 0.6 KAS
SOMPI_PER_KAS=100000000
BECH32_CHARS='qpzry9x8gf2tvdw0s3jn54khce6mua7l'

die() { printf 'Error: %s\n' "$1" >&2; exit 1; }

# Read KEY=VALUE pairs from an existing .env without executing it.
declare -A OLD=()
if [[ -f "$ENV_FILE" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" =~ ^([A-Z0-9_]+)=(.*)$ ]] || continue
    OLD["${BASH_REMATCH[1]}"]="${BASH_REMATCH[2]}"
  done < "$ENV_FILE"
  printf 'Found an existing %s. Its values are the defaults below.\n\n' "$ENV_FILE"
fi
old() { printf '%s' "${OLD[$1]:-}"; }

ask() { # ask <prompt> <default> -> REPLY
  local prompt="$1" default="$2" answer
  if [[ -n "$default" ]]; then
    read -r -p "$prompt [$default]: " answer || die "no input"
    REPLY="${answer:-$default}"
  else
    read -r -p "$prompt: " answer || die "no input"
    REPLY="$answer"
  fi
}

ask_yes_no() { # ask_yes_no <prompt> <y|n> -> returns 0 for yes
  local prompt="$1" default="$2" answer hint
  [[ "$default" == "y" ]] && hint="Y/n" || hint="y/N"
  while true; do
    read -r -p "$prompt [$hint]: " answer || die "no input"
    answer="${answer:-$default}"
    case "${answer,,}" in
      y|yes) return 0 ;;
      n|no) return 1 ;;
      *) printf 'Please answer y or n.\n' ;;
    esac
  done
}

valid_port() { [[ "$1" =~ ^[0-9]{1,5}$ ]] && (( 10#$1 >= 1 && 10#$1 <= 65535 )); }

# KAS decimal (up to 8 places) -> sompi integer on stdout; fails on bad input.
kas_to_sompi() {
  local kas="$1" whole frac
  [[ "$kas" =~ ^([0-9]{1,10})(\.([0-9]{1,8}))?$ ]] || return 1
  whole="${BASH_REMATCH[1]}"
  frac="${BASH_REMATCH[3]:-}"
  frac="${frac}00000000"
  frac="${frac:0:8}"
  printf '%d' "$(( 10#$whole * SOMPI_PER_KAS + 10#$frac ))"
}

sompi_to_kas() {
  local s="$1" frac
  frac=$(printf '%08d' "$(( s % SOMPI_PER_KAS ))")
  frac="${frac%"${frac##*[!0]}"}"
  if [[ -n "$frac" ]]; then printf '%d.%s' "$(( s / SOMPI_PER_KAS ))" "$frac"; else printf '%d' "$(( s / SOMPI_PER_KAS ))"; fi
}

generate_secret() { # 32 random bytes, urlsafe base64 without padding
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 32
  else
    head -c 32 /dev/urandom | base64
  fi | tr -d '\n=' | tr '+/' '-_'
}

printf 'KasRelay node provider setup\n'
printf 'You will need a Kaspa payout address. Never enter a seed phrase or private key here.\n\n'

# Network
default_network="$(old RELAY_NETWORK)"; default_network="${default_network:-testnet-10}"
[[ "$default_network" == "testnet-10" ]] && default_network="testnet"
while true; do
  ask "Network (testnet or mainnet)" "$default_network"
  case "${REPLY,,}" in
    testnet|testnet-10) NETWORK="testnet-10"; PREFIX="kaspatest"; NETWORK_ARG="--testnet"; DEFAULT_WRPC=18210; break ;;
    mainnet) NETWORK="mainnet"; PREFIX="kaspa"; NETWORK_ARG=""; DEFAULT_WRPC=18110; break ;;
    *) printf 'Enter testnet or mainnet.\n' ;;
  esac
done

# Payout address (public address only)
default_addr="$(old KASGATE_PAYOUT_ADDRESS)"
[[ "$default_addr" == "$PREFIX:"* ]] || default_addr=""
while true; do
  ask "Payout address (starts with $PREFIX:)" "$default_addr"
  ADDRESS="${REPLY,,}"
  if [[ "$ADDRESS" =~ ^${PREFIX}:[${BECH32_CHARS}]{61,63}$ ]]; then break; fi
  if [[ "$ADDRESS" =~ ^kaspa(test)?: ]]; then
    printf 'That address is not a %s address for %s. Use one starting with %s:.\n' "$PREFIX" "$NETWORK" "$PREFIX"
  elif [[ "$ADDRESS" =~ [[:space:]] ]] || (( ${#ADDRESS} > 80 )); then
    printf 'That does not look like an address. Never paste a seed phrase or private key; enter only a %s: address.\n' "$PREFIX"
  else
    printf 'Enter a valid %s: address.\n' "$PREFIX"
  fi
done

# kaspad wRPC port (internal network only)
default_wrpc="$(old KASPAD_WRPC_PORT)"; default_wrpc="${default_wrpc:-$DEFAULT_WRPC}"
while true; do
  ask "kaspad wRPC JSON port (internal only, never published)" "$default_wrpc"
  valid_port "$REPLY" && { WRPC_PORT=$((10#$REPLY)); break; }
  printf 'Enter a port from 1 to 65535.\n'
done

# Public relay port
default_relay="$(old RELAY_PUBLIC_PORT)"; default_relay="${default_relay:-8080}"
while true; do
  ask "Public relay port" "$default_relay"
  if valid_port "$REPLY"; then RELAY_PORT=$((10#$REPLY)); break; fi
  printf 'Enter a port from 1 to 65535.\n'
done

# Public host for the origin URL
default_host="$(old RELAY_PUBLIC_HOST)"
while true; do
  ask "Public hostname or IP the KasGate gateway will reach this relay on" "$default_host"
  HOST="${REPLY,,}"
  if [[ "$HOST" =~ ^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$ ]] || [[ "$HOST" =~ ^\[[0-9a-f:]+\]$ ]]; then break; fi
  printf 'Enter a hostname like node.example.com, an IPv4 address, or an IPv6 address in brackets.\n'
done

# Price per call
default_price=""
if [[ -n "$(old KASGATE_PRICE_SOMPI)" && "$(old KASGATE_PRICE_SOMPI)" =~ ^[0-9]+$ ]]; then
  default_price="$(sompi_to_kas "$(old KASGATE_PRICE_SOMPI)")"
fi
default_price="${default_price:-0.6}"
while true; do
  ask "Price per call in KAS (minimum 0.6)" "$default_price"
  if PRICE_SOMPI="$(kas_to_sompi "$REPLY")"; then
    (( PRICE_SOMPI >= MIN_PRICE_SOMPI )) && break
    printf 'The minimum price is 0.6 KAS per call.\n'
  else
    printf 'Enter a number of KAS with up to 8 decimal places, for example 0.6.\n'
  fi
done

# Transaction submit (off unless you opt in)
default_tx="n"; [[ "$(old RELAY_ENABLE_TX_SUBMIT)" == "true" ]] && default_tx="y"
if ask_yes_no "Allow POST /v1/tx/submit (relays buyers' signed transactions)?" "$default_tx"; then TX_SUBMIT=true; else TX_SUBMIT=false; fi

# Origin secret: keep an existing one unless you confirm a new one.
SECRET="$(old RELAY_ORIGIN_SECRET)"
if [[ "$SECRET" =~ ^[A-Za-z0-9_-]{43,}$ ]]; then
  if ask_yes_no "Generate a NEW origin secret? Your dashboard endpoint stops working until you paste the new one" "n"; then
    SECRET="$(generate_secret)"
  fi
else
  SECRET="$(generate_secret)"
fi
[[ "$SECRET" =~ ^[A-Za-z0-9_-]{43,}$ ]] || die "could not generate a secret"

# Write .env atomically with mode 600.
umask 077
tmp="$(mktemp "${ENV_FILE}.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
{
  printf '# Written by setup.sh. Contains the relay origin secret: keep it private.\n'
  printf 'RELAY_NETWORK=%s\n' "$NETWORK"
  printf 'KASPAD_NETWORK_ARG=%s\n' "$NETWORK_ARG"
  printf 'KASPAD_WRPC_PORT=%s\n' "$WRPC_PORT"
  printf 'RELAY_PUBLIC_PORT=%s\n' "$RELAY_PORT"
  printf 'RELAY_PUBLIC_HOST=%s\n' "$HOST"
  printf 'RELAY_ORIGIN_SECRET=%s\n' "$SECRET"
  printf 'RELAY_ENABLE_TX_SUBMIT=%s\n' "$TX_SUBMIT"
  printf 'RELAY_RATE_PER_SECOND=%s\n' "$(old RELAY_RATE_PER_SECOND | grep -E '^[0-9]+$' || echo 10)"
  printf 'RELAY_RATE_BURST=%s\n' "$(old RELAY_RATE_BURST | grep -E '^[0-9]+$' || echo 20)"
  printf 'RELAY_TX_SUBMIT_RATE_PER_SECOND=%s\n' "$(old RELAY_TX_SUBMIT_RATE_PER_SECOND | grep -E '^[0-9]+$' || echo 1)"
  printf 'RELAY_TX_SUBMIT_BURST=%s\n' "$(old RELAY_TX_SUBMIT_BURST | grep -E '^[0-9]+$' || echo 2)"
  printf 'RELAY_UPSTREAM_TIMEOUT_SECONDS=%s\n' "$(old RELAY_UPSTREAM_TIMEOUT_SECONDS | grep -E '^[0-9]+$' || echo 10)"
  if [[ "$NETWORK" == "testnet-10" && "$(old RELAY_PRIVATE402_KEY_FILE)" =~ ^/[A-Za-z0-9._/-]+$ ]]; then
    printf 'RELAY_PRIVATE402_KEY_FILE=%s\n' "$(old RELAY_PRIVATE402_KEY_FILE)"
  fi
  if [[ -n "$(old KASPAD_IMAGE)" ]]; then printf 'KASPAD_IMAGE=%s\n' "$(old KASPAD_IMAGE)"; fi
  if [[ -n "$(old KASRELAY_BACKEND_SUBNET)" ]]; then printf 'KASRELAY_BACKEND_SUBNET=%s\n' "$(old KASRELAY_BACKEND_SUBNET)"; fi
  if [[ -n "$(old KASPAD_BACKEND_IP)" ]]; then printf 'KASPAD_BACKEND_IP=%s\n' "$(old KASPAD_BACKEND_IP)"; fi
  printf 'KASGATE_PAYOUT_ADDRESS=%s\n' "$ADDRESS"
  printf 'KASGATE_PRICE_SOMPI=%s\n' "$PRICE_SOMPI"
} > "$tmp"
chmod 600 "$tmp"
mv -f "$tmp" "$ENV_FILE"
trap - EXIT
chmod 600 "$ENV_FILE"

if [[ "$NETWORK" == "testnet-10" ]]; then NET_SLUG="tn10"; else NET_SLUG="mainnet"; fi
ADDR_BODY="${ADDRESS#*:}"
SLUG="kaspa-node-${NET_SLUG}-${ADDR_BODY: -6}"
if [[ "$TX_SUBMIT" == "true" ]]; then METHODS="GET, POST"; else METHODS="GET"; fi

cat <<OUT

Saved $ENV_FILE (mode 600).

Start the node and relay:
  docker compose up -d --build

Then add an endpoint in the KasGate dashboard with these values:
  Name                 Kaspa Node / RPC ($NETWORK)
  Slug                 $SLUG
  Upstream URL         http://$HOST:$RELAY_PORT
  Upstream header      X-KasGate-Origin-Secret
  Header value         $SECRET
  Price per call       $(sompi_to_kas "$PRICE_SOMPI") KAS ($PRICE_SOMPI sompi)
  Role                 kaspa-node
  Methods              $METHODS
  Payout address       $ADDRESS (your merchant payout address)

Keep the header value private. Anyone holding it can call your relay without paying.
Plain http:// sends that secret in cleartext: use it for testnet trials only. For real use, put TLS in
front (Caddy or a Cloudflare Tunnel, see README) and use an https:// upstream URL.
OUT
