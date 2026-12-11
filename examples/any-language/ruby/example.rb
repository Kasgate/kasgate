#!/usr/bin/env ruby
# frozen_string_literal: true

# 3-step KasGate HTTP 402 flow, Ruby standard library only:
#   KASGATE_PREPAID_TOKEN='<X-KasGate-Prepaid value>' ruby example.rb
# Optional: KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_ENCRYPTED=1, KASGATE_REQUEST_TARGET,
# KASGATE_TIMEOUT_SECONDS. Exit codes: 0 ok, 1 request/protocol failure, 2 configuration error (including a missing
# KASGATE_PREPAID_TOKEN).
require_relative "kasgate402"

include KasGate402 # rubocop:disable Style/MixinUsage

def main
  cfg = Config.from_env
  url = cfg.endpoint_url

  # Step 1: unpaid call -> 402 + PAYMENT-REQUIRED
  first = request_challenge(cfg)
  puts "[1/3] GET #{url} -> #{first.status}"
  raise Error, "expected 402 Payment Required, got HTTP #{first.status}" unless first.status == 402

  challenge, source = parse_challenge(first)
  puts "      PAYMENT-REQUIRED (#{source}): x402Version=#{challenge.fetch('x402Version', '?')} " \
       "schemes=#{challenge_schemes(challenge).join(',')}"
  raise Error.new("set KASGATE_PREPAID_TOKEN (a signed X-KasGate-Prepaid value) to run steps 2-3", 2) unless cfg.prepaid_token

  # Step 2: retry with X-KasGate-Prepaid (+ optional Private 402 headers)
  paid = pay_with_prepaid(cfg)
  puts "[2/3] GET #{url} + X-KasGate-Prepaid -> #{paid.status}"
  raise Error, "paid retry failed with HTTP #{paid.status}" unless (200..299).cover?(paid.status)

  puts "      body: #{paid.body[0, 200].strip}"
  txid = receipt_txid(paid)
  puts "      txid: #{txid}"

  # Step 3: fetch + check the signed receipt
  receipt, receipt_url = fetch_receipt(cfg, txid, paid)
  puts "[3/3] GET #{receipt_url} -> 200"
  puts "      receipt: scheme=#{receipt['scheme']} txid=#{receipt['txid']}"
  puts "      note: gateway_signature not verified here; see packages/buyer-sdk verify_receipt"
  puts "OK"
rescue KasGate402::Error => e
  warn "error: #{e.message}"
  exit e.exit_code
end

main
