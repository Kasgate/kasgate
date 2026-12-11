#!/usr/bin/env python3
"""Run the 3-step KasGate HTTP 402 flow with the standard library only.

    KASGATE_PREPAID_TOKEN=<X-KasGate-Prepaid value> python3 example.py

Optional: KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_ENCRYPTED=1, KASGATE_REQUEST_TARGET, KASGATE_TIMEOUT_SECONDS.
Exit codes: 0 ok, 1 request/protocol failure, 2 configuration error (including a missing KASGATE_PREPAID_TOKEN).
"""

from __future__ import annotations

import sys

from kasgate_402 import (
    ConfigError,
    KasGateError,
    Config,
    challenge_schemes,
    fetch_receipt,
    parse_challenge,
    pay_with_prepaid,
    receipt_txid,
    request_challenge,
)


def main() -> int:
    try:
        cfg = Config.from_env()
        url = cfg.endpoint_url

        # Step 1: unpaid call -> 402 + PAYMENT-REQUIRED
        challenge, source = _step1(cfg, url)
        if not cfg.prepaid_token:
            print("error: set KASGATE_PREPAID_TOKEN (a signed X-KasGate-Prepaid value) to run steps 2-3", file=sys.stderr)
            return 2

        # Step 2: retry with X-KasGate-Prepaid (+ optional Private 402 headers)
        paid = pay_with_prepaid(cfg)
        print(f"[2/3] GET {url} + X-KasGate-Prepaid -> {paid.status}")
        if not 200 <= paid.status < 300:
            raise KasGateError(f"paid retry failed with HTTP {paid.status}")
        print(f"      body: {paid.text()[:200].strip()}")
        txid = receipt_txid(paid)
        print(f"      txid: {txid}")

        # Step 3: fetch + check the signed receipt
        receipt, receipt_url = fetch_receipt(cfg, txid, paid)
        print(f"[3/3] GET {receipt_url} -> 200")
        print(f"      receipt: scheme={receipt['scheme']} txid={receipt['txid']}")
        print("      note: gateway_signature not verified here; see packages/buyer-sdk verify_receipt")
        print("OK")
        return 0
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KasGateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _step1(cfg: Config, url: str):
    first = request_challenge(cfg)
    print(f"[1/3] GET {url} -> {first.status}")
    if first.status != 402:
        raise KasGateError(f"expected 402 Payment Required, got HTTP {first.status}")
    challenge, source = parse_challenge(first)
    print(f"      PAYMENT-REQUIRED ({source}): x402Version={challenge.get('x402Version', '?')} schemes={','.join(challenge_schemes(challenge))}")
    return challenge, source


if __name__ == "__main__":
    sys.exit(main())
