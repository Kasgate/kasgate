"""X25519 public-key sanity: the low-order (small-subgroup) points a seller key must never be."""

from typing import Final

_P: Final = 2**255 - 19
# u-coordinates of the points of order 1, 2, 4 and 8 on Curve25519 (every encoding of them reduces to one of these).
_LOW_ORDER_U: Final[frozenset[int]] = frozenset(
    {
        0,
        1,
        _P - 1,
        325606250916557431795983626356110631294008115727848805560023387167927233504,
        39382357235489614581723060781553021112529911719440698176882885853963445705823,
    }
)


def is_low_order_x25519(public_key: bytes) -> bool:
    """True for a 32-byte X25519 public key of small order, including all-zero and non-canonical encodings.

    RFC 7748 ignores the top bit and reduces u modulo p, so both are applied before the comparison.
    """
    if len(public_key) != 32:
        raise ValueError("an X25519 public key is 32 bytes")
    u = int.from_bytes(public_key, "little") & ((1 << 255) - 1)
    return u % _P in _LOW_ORDER_U
