# frozen_string_literal: true

# Thin KasGate HTTP 402 helper: Ruby 3.0+, standard library only (net/http, json, base64, uri). Testnet-10 only.
#
# 1. GET <gateway><endpoint>                      -> 402 + PAYMENT-REQUIRED (Base64 JSON) / JSON challenge body
# 2. retry + X-KasGate-Prepaid: <token>           -> 200 + X-KasGate-Prepaid-Receipt (Base64 JSON with debitId)
# 3. GET /v1/receipts/{txid}   (prepaid:<debitId>) -> signed kasgate-receipt-v1
#
# The token is the whole X-KasGate-Prepaid header value, Base64(JSON{nonce, signature}). Its signature covers a
# single-use per-call debit challenge, so a fresh token is needed for every paid call (the Python SDK in
# packages/buyer-sdk, KasGateClient.prepaid_request, signs it for you). This helper only sends the token: it never
# signs, stores or prints it.

require "base64"
require "json"
require "net/http"
require "uri"

module KasGate402
  DEFAULT_GATEWAY_URL = "https://gw-kasgate.dagvault.io"
  DEFAULT_ENDPOINT_PATH = "/p/kas-price"
  HEADER_PAYMENT_REQUIRED = "PAYMENT-REQUIRED"
  HEADER_PREPAID = "X-KasGate-Prepaid"
  HEADER_PREPAID_RECEIPT = "X-KasGate-Prepaid-Receipt"
  HEADER_RESPONSE_HASH = "X-KasGate-Response-Hash"
  HEADER_ENCRYPTED = "X-KasGate-Encrypted" # Private 402: exactly "1"
  HEADER_REQUEST_TARGET = "X-KasGate-Request-Target" # Private 402: optional routing hint
  RECEIPT_SCHEME = "kasgate-receipt-v1"

  # 64-hex on-chain txid, or prepaid:<uuid>: the only ids spliced into /v1/receipts/{txid}.
  TXID_RE = /\A(?:[0-9a-f]{64}|prepaid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\z/

  # Failure with a process exit code: 1 = request/protocol failure, 2 = configuration error.
  class Error < StandardError
    attr_reader :exit_code

    def initialize(message, exit_code = 1)
      super(message)
      @exit_code = exit_code
    end
  end

  Config = Struct.new(:gateway_url, :endpoint_path, :prepaid_token, :encrypted, :request_target, :timeout, keyword_init: true) do
    def endpoint_url = gateway_url + endpoint_path

    # Never print the token, even via inspect.
    def inspect = "#<KasGate402::Config #{gateway_url}#{endpoint_path}>"
    alias_method :to_s, :inspect

    def self.from_env(env = ENV)
      base = (env["KASGATE_GATEWAY_URL"].to_s.strip.empty? ? DEFAULT_GATEWAY_URL : env["KASGATE_GATEWAY_URL"].strip).sub(%r{/+\z}, "")
      path = (env["KASGATE_ENDPOINT_PATH"].to_s.strip.empty? ? DEFAULT_ENDPOINT_PATH : env["KASGATE_ENDPOINT_PATH"].strip)
      path = "/#{path}" unless path.start_with?("/")
      # The token rides in a header: never send it over cleartext HTTP to a remote host.
      unless base.start_with?("https://") || base.match?(%r{\Ahttp://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(/|\z)})
        raise Error.new("KASGATE_GATEWAY_URL must be https:// (http:// is only allowed for localhost)", 2)
      end

      target = env["KASGATE_REQUEST_TARGET"].to_s
      raise Error.new("KASGATE_REQUEST_TARGET contains control characters", 2) if target.match?(/[[:cntrl:]]/)

      timeout = Float(env["KASGATE_TIMEOUT_SECONDS"].to_s.strip.empty? ? "20" : env["KASGATE_TIMEOUT_SECONDS"], exception: false)
      raise Error.new("KASGATE_TIMEOUT_SECONDS must be a positive number", 2) if timeout.nil? || timeout <= 0

      token = env["KASGATE_PREPAID_TOKEN"].to_s.strip
      new(
        gateway_url: base,
        endpoint_path: path,
        prepaid_token: token.empty? ? nil : token,
        encrypted: %w[1 true yes].include?(env["KASGATE_ENCRYPTED"].to_s.strip.downcase),
        request_target: target.empty? ? nil : target,
        timeout: timeout
      )
    end
  end

  Reply = Struct.new(:status, :headers, :body, keyword_init: true) do
    def header(name) = headers[name.downcase]
  end

  module_function

  # GET with explicit timeouts. Net::HTTP never follows redirects, so a 3xx cannot carry the token elsewhere.
  def http_get(url, headers, timeout)
    uri = URI.parse(url)
    http = Net::HTTP.new(uri.host, uri.port)
    http.use_ssl = uri.scheme == "https"
    http.open_timeout = timeout
    http.read_timeout = timeout
    http.write_timeout = timeout
    request = Net::HTTP::Get.new(uri.request_uri)
    headers.each { |name, value| request[name] = value }
    response = http.start { |conn| conn.request(request) }
    Reply.new(
      status: response.code.to_i,
      headers: response.each_header.to_h { |k, v| [k.downcase, v] },
      body: response.body.to_s
    )
  rescue Timeout::Error, SystemCallError, IOError, SocketError, OpenSSL::SSL::SSLError => e
    raise Error, "GET #{url} failed: #{e.class}"
  end

  # Optional Private 402 headers; sent on the 402 probe and on the paid retry.
  def private_402_headers(cfg)
    headers = {}
    headers[HEADER_ENCRYPTED] = "1" if cfg.encrypted
    headers[HEADER_REQUEST_TARGET] = cfg.request_target if cfg.request_target
    headers
  end

  # Step 1: unpaid call; a payment-gated endpoint answers 402.
  def request_challenge(cfg)
    http_get(cfg.endpoint_url, private_402_headers(cfg), cfg.timeout)
  end

  # Returns [challenge_hash, "header" | "body"]. The PAYMENT-REQUIRED header is Base64 JSON (raw JSON is tolerated);
  # prepaid-only endpoints send no header, so fall back to the JSON body.
  def parse_challenge(reply)
    header = reply.header(HEADER_PAYMENT_REQUIRED).to_s.strip
    json = if header.empty?
             reply.body
           elsif header.start_with?("{")
             header
           else
             Base64.strict_decode64(header)
           end
    challenge = JSON.parse(json)
    raise ArgumentError, "not an object" unless challenge.is_a?(Hash)

    [challenge, header.empty? ? "body" : "header"]
  rescue ArgumentError, JSON::ParserError
    raise Error, "402 response carries no readable PAYMENT-REQUIRED header or JSON challenge"
  end

  def challenge_schemes(challenge)
    entries = challenge["accepts"].is_a?(Array) ? challenge["accepts"] : [challenge]
    entries.select { |e| e.is_a?(Hash) && e["scheme"].is_a?(String) }.map { |e| e["scheme"] }
  end

  # Step 2: retry the same request with the prepaid debit header.
  def pay_with_prepaid(cfg)
    raise Error.new("KASGATE_PREPAID_TOKEN is not set", 2) unless cfg.prepaid_token

    http_get(cfg.endpoint_url, private_402_headers(cfg).merge(HEADER_PREPAID => cfg.prepaid_token), cfg.timeout)
  end

  # Reject anything but a 64-hex txid or prepaid:<uuid>: the id is spliced into a URL path.
  def validate_txid(txid)
    unless txid.is_a?(String) && TXID_RE.match?(txid)
      raise Error, "receipt id from the gateway has an unexpected format; refusing to use it in a URL"
    end

    txid
  end

  # prepaid:<debitId> from X-KasGate-Prepaid-Receipt.
  def receipt_txid(paid)
    header = paid.header(HEADER_PREPAID_RECEIPT).to_s.strip
    raise Error, "paid response has no #{HEADER_PREPAID_RECEIPT} header" if header.empty?

    receipt = begin
      JSON.parse(Base64.strict_decode64(header))
    rescue ArgumentError, JSON::ParserError
      raise Error, "#{HEADER_PREPAID_RECEIPT} header is malformed"
    end
    raise Error, "#{HEADER_PREPAID_RECEIPT} header is malformed" unless receipt.is_a?(Hash)
    raise Error, "prepaid debit status is #{receipt['status'].inspect}, expected \"debited\"" unless receipt["status"] == "debited"

    validate_txid("prepaid:#{receipt['debitId']}")
  end

  def receipt_url(cfg, txid)
    "#{cfg.gateway_url}/v1/receipts/#{URI.encode_www_form_component(validate_txid(txid))}"
  end

  # Step 3: GET /v1/receipts/{txid} and run the checks that need no key material: scheme, txid and, when the paid
  # response carried X-KasGate-Response-Hash, the response hash. gateway_signature is NOT verified here; use
  # verify_receipt from packages/buyer-sdk (or verifyReceipt from packages/js-client) for that.
  def fetch_receipt(cfg, txid, paid = nil)
    url = receipt_url(cfg, txid)
    reply = http_get(url, {}, cfg.timeout)
    raise Error, "GET #{url} -> #{reply.status} (receipt not available)" unless reply.status == 200

    receipt = begin
      JSON.parse(reply.body)
    rescue JSON::ParserError
      raise Error, "receipt response is not JSON"
    end
    raise Error, "receipt scheme is not #{RECEIPT_SCHEME}" unless receipt.is_a?(Hash) && receipt["scheme"] == RECEIPT_SCHEME
    raise Error, "receipt txid does not match the requested txid" unless receipt["txid"] == txid

    expected = paid&.header(HEADER_RESPONSE_HASH)&.downcase
    if expected && !expected.empty? && receipt["response_sha256"] != expected
      raise Error, "receipt response_sha256 does not match X-KasGate-Response-Hash"
    end

    [receipt, url]
  end
end
