"""Generate demo-seller key material. Prints ONLY public values; secrets go to new 0600 files (never overwritten).

    python gen_keys.py seller-key /path/to/seller_private402.key   -> prints private_pubkey and kid
    python gen_keys.py hd-account /path/to/hd.seed                 -> prints the account kpub/ktub (private_hd_xpub)

`seller-key` runs on the VPS (the seller needs the X25519 private key there).
`hd-account` should run on a machine you control, NOT the VPS: the seed spends the derived receive addresses, and the
gateway only ever needs the account-level watch-only xpub. Needs the kaspa 2.1.0 package (it is in the gateway image).
"""

import os
import sys


def seller_key(path: str) -> None:
    from kasgate_client.private_seller import SellerKey

    key = SellerKey.generate_file(path)  # 0600, O_EXCL: refuses to overwrite
    print("private_pubkey:", key.pubkey)
    print("kid:", key.kid)


def hd_account(path: str) -> None:
    import kaspa

    mnemonic = kaspa.Mnemonic.random(24)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(mnemonic.phrase + "\n")
    account = kaspa.XPrv(mnemonic.to_seed()).derive_path("m/44'/111111'/0'").to_xpub()
    print("private_hd_xpub:", account.xpub)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] in {"seller-key", "hd-account"}:
    {"seller-key": seller_key, "hd-account": hd_account}[sys.argv[1]](sys.argv[2])
elif __name__ == "__main__":
    raise SystemExit(__doc__)
