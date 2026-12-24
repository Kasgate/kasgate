"""Pure KCC-20 covenant script parser, state codec, and BLAKE3 template verifier for Kaspa Testnet 10 kUSDT.

Wire format verified against live Kaspa Testnet 10 KCC-20 kUSDT transactions:

* Redeem script (4,031 bytes): prefix (1B = 0x6b) || state (145B) || suffix (3,885B).
* State (145 bytes):
  0x20 || template_hash(32) || 0x08 || amount(u64 LE) || 0x20 || owner(32) ||
  0x01 || owner_scheme(1) || 0x01 || borrow_scheme(1) ||
  0x20 || borrow_guard(32) || 0x20 || extension_commitment(32).
* Template hash: BLAKE3(LE64(len(prefix)) || prefix || LE64(len(suffix)) || suffix).
* Locking script (P2SH): 0xaa 0x20 || BLAKE2b-256(redeem_script) || 0x87.
* Transfer leader input:
  amounts || owners || owner_schemes || borrow_schemes || borrow_guards || extension_commitments ||
  witness... || 0x79c71c23 || redeem_script.
* Transfer delegator input: witness... || 0xfd3ef14a || redeem_script.

Read-only and strictly fail closed; nothing here signs, broadcasts, or moves funds.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from typing import Final, Literal

KCC20_PREFIX: Final[bytes] = b"\x6b"
KCC20_STATE_LEN: Final = 145
KCC20_SUFFIX_LEN: Final = 3885
KCC20_REDEEM_SCRIPT_LEN: Final = len(KCC20_PREFIX) + KCC20_STATE_LEN + KCC20_SUFFIX_LEN

KUSDT_TEMPLATE_HASH_HEX: Final = "9703112ee6e3555107cd168858992b77d3b74f655205b2b463b1f9ec2ec73cf7"
KUSDT_TEMPLATE_HASH: Final[bytes] = bytes.fromhex(KUSDT_TEMPLATE_HASH_HEX)

KCC20_TRANSFER_LEADER_TAG: Final[bytes] = bytes.fromhex("79c71c23")
KCC20_TRANSFER_DELEGATOR_TAG: Final[bytes] = bytes.fromhex("fd3ef14a")
KCC20_TRANSFER_LEADER_TAG_HEX: Final = "79c71c23"
KCC20_TRANSFER_DELEGATOR_TAG_HEX: Final = "fd3ef14a"

OWNER_SCHEME_P2PK_SCHNORR: Final = 0
OWNER_SCHEME_P2SH: Final = 3
ZERO_BYTES32: Final[bytes] = bytes(32)
MAX_UINT64: Final = (1 << 64) - 1

_KCC20_SUFFIX_HEX: Final = (
    "6c760479c71c238763755779825197009d755d7982765897009d7c755896765e798276012097009d7c750120969d765d7982"
    "765197009d7c759d765c7982765197009d7c759d765b798276012097009d7c750120969d765a798276012097009d7c750120"
    "969d750401000000042d0f0000b9cf7600d1b99c6976d051947600a2697652a169000000000000005779787853799452a169"
    "7652799f63765b7951527993d176bf785279c90111790291009301117993945379c901127902910093011279939401127902"
    "9100930112799393bcaa02000001aa7e01207e7c7e01877e880115795f7958cd52795379c901127902910093011279939454"
    "79c901137902910093011379939401137993bc7e5f7958cd53795479c9011379029100930113799394011379930291009355"
    "79c9011479029100930114799394011479930291009301137993bc7e7ed9887678c960790291009360799394607951939352"
    "79c9011179029100930111799394011179519393012093bc785279c9011179029100930111799394011179012293935379c9"
    "011279029100930112799394011279012293935893bc52795379c9011279029100930112799394011279012b93935479c901"
    "1379029100930113799394011379012b9393012093bc53795479c9011379029100930113799394011379014c93935579c901"
    "1479029100930114799394011479014c93935193bc54795579c9011479029100930114799394011479014e93935679c90115"
    "79029100930115799394011579014e93935193bc55795679c9011579029100930115799394011579015093935779c9011679"
    "02910093011679939401167901509393012093bc56795779c9011679029100930116799394011679017193935879c9011779"
    "02910093011779939401177901719393012093bc011179567958cd7e01117956797e01117956797e01117956797e01117956"
    "797e01117956797e557901187a75557901187a75557901187a75557901187a75557901187a75557901187a75567a75567a75"
    "567a75567a75567a75567a755e795193607a75577a75577a75577a75577a75577a75577a75577a75577a75577a756b567a6b"
    "567a6b6c6c6c687652799f63765b7951527993d176bf785279c90111790291009301117993945379c9011279029100930112"
    "799394011279029100930112799393bcaa02000001aa7e01207e7c7e01877e880115795f7958cd52795379c9011279029100"
    "9301127993945479c901137902910093011379939401137993bc7e5f7958cd53795479c90113790291009301137993940113"
    "7993029100935579c9011479029100930114799394011479930291009301137993bc7e7ed9887678c9607902910093607993"
    "9460795193935279c9011179029100930111799394011179519393012093bc785279c9011179029100930111799394011179"
    "012293935379c9011279029100930112799394011279012293935893bc52795379c901127902910093011279939401127901"
    "2b93935479c9011379029100930113799394011379012b9393012093bc53795479c901137902910093011379939401137901"
    "4c93935579c9011479029100930114799394011479014c93935193bc54795579c9011479029100930114799394011479014e"
    "93935679c9011579029100930115799394011579014e93935193bc55795679c9011579029100930115799394011579015093"
    "935779c901167902910093011679939401167901509393012093bc56795779c9011679029100930116799394011679017193"
    "935879c901177902910093011779939401177901719393012093bc011179567958cd7e01117956797e01117956797e011179"
    "56797e01117956797e01117956797e557901187a75557901187a75557901187a75557901187a75557901187a75557901187a"
    "75567a75567a75567a75567a75567a75567a755e795193607a75577a75577a75577a75577a75577a75577a75577a75577a75"
    "577a756b567a6b567a6b6c6c6c68b9cb7651a2697653a1695b79d2b9cb9c69011b79827c755896789c69011579827c755196"
    "00a069011379005c79787853799452a1697652799f63767660797800a26978789f69785c7978012095760120937f01177987"
    "6953790113797800a26978789f69785a79011579527958957658937f935b7a7557795193597a757b757b757b757b757b757b"
    "757b75727b687652799f63767660797800a26978789f69785c7978012095760120937f011779876953790113797800a26978"
    "789f69785a79011579527958957658937f935b7a7557795193597a757b757b757b757b757b757b757b75727b680000012179"
    "827c755896787853799453a1697652799f63760124797858957658937f00a2690122797851957651937f7601007e01040100"
    "7ea169012279527951957651937f7601007e010301007ea1690121795379012095760120937f011a79876956790127795479"
    "58957658937f93577a7553795193557a757b757b757b75727b687652799f63760124797858957658937f00a2690122797851"
    "957651937f7601007e010401007ea169012279527951957651937f7601007e010301007ea169012179537901209576012093"
    "7f011a7987695679012779547958957658937f93577a7553795193557a757b757b757b75727b687652799f63760124797858"
    "957658937f00a2690122797851957651937f7601007e010401007ea169012279527951957651937f7601007e010301007ea1"
    "690121795379012095760120937f011a7987695679012779547958957658937f93577a7553795193557a757b757b757b7572"
    "7b68537958799c69011d790051957651937f011e7951012079827c7551967f7801008763011c79011c795279780100876376"
    "5379ac6967780101876376827c75519601619c69760001207f78012001617f7876d9765779876952795479ac697575757567"
    "780102876376827c75519601629c69760001217f78012101627f7876d9765779876952795479ab6975757575677801038763"
    "76827c755196519c69760051957651937f01007e76bf547902000001aa7e01207e7c7e01877e87697567780104876376827c"
    "755196009c695279d000a069670069686868686875757567780101876300011a79011c7901008763006967011c7901018763"
    "5279827c755196009c69011b7900587f7b7576009f6300776867011c79010287635279011c79ac6967011c79010387635279"
    "827c7551960281009c6952790001207f775279012001407f537901400281007f527952797ed9011e798769765279ac697575"
    "67006968687c687c6801267900012095760120937f011f7987690125790051957651937f011e798769012479005195765193"
    "7f011d79876901237900012095760120937f7887690127790058957658937f01207994765379a069b900ccc2b9bea2697575"
    "756700696868012579827c7558965b799c69005b79787853799453a1697652799f63760129797858957658937f0129795279"
    "012095760120937f012979537951957651937f012979547951957651937f0129795579012095760120937f01297956790120"
    "95760120937f012879567956795679567956795679012057797e0108577958cd7e012057797e010157797e010157797e0120"
    "57797e012057797e7e7e7e7e7e7eb976c902bf0f94765193bc7c7eb976c976022d8f937cbc7eaa02000001aa7e01207e7c7e"
    "01877eb95f79ccc3885d7951935f7a757777777777777777777777777777687652799f63760129797858957658937f012979"
    "5279012095760120937f012979537951957651937f012979547951957651937f0129795579012095760120937f0129795679"
    "012095760120937f012879567956795679567956795679012057797e0108577958cd7e012057797e010157797e010157797e"
    "012057797e012057797e7e7e7e7e7e7eb976c902bf0f94765193bc7c7eb976c976022d8f937cbc7eaa02000001aa7e01207e"
    "7c7e01877eb95f79ccc3885d7951935f7a757777777777777777777777777777687652799f63760129797858957658937f01"
    "29795279012095760120937f012979537951957651937f012979547951957651937f0129795579012095760120937f012979"
    "5679012095760120937f012879567956795679567956795679012057797e0108577958cd7e012057797e010157797e010157"
    "797e012057797e012057797e7e7e7e7e7e7eb976c902bf0f94765193bc7c7eb976c976022d8f937cbc7eaa02000001aa7e01"
    "207e7c7e01877eb95f79ccc3885d7951935f7a75777777777777777777777777777768757575757575757575757575757575"
    "757575757575757575757575757575757575757575757575757551677604fd3ef14a8763755779825197009d750401000000"
    "042d0f0000b9cf76d052a2697600d1b99e697600d176bf785279c9567902910093567993945379c957790291009357799394"
    "57790291009357799393bcaa02000001aa7e01207e7c7e01877e885a79547958cd52795379c9577902910093577993945479"
    "c958790291009358799394587993bc7e547958cd53795479c958790291009358799394587993029100935579c95979029100"
    "935979939459799302910093587993bc7e7ed9887678c95579029100935579939455795193935279c9567902910093567993"
    "945679519393012093bc785279c9567902910093567993945679012293935379c95779029100935779939457790122939358"
    "93bc52795379c9577902910093577993945779012b93935479c9587902910093587993945879012b9393012093bc53795479"
    "c9587902910093587993945879014c93935579c9597902910093597993945979014c93935193bc54795579c9597902910093"
    "597993945979014e93935679c95a79029100935a7993945a79014e93935193bc55795679c95a79029100935a7993945a7901"
    "5093935779c95b79029100935b7993945b7901509393012093bc56795779c95b79029100935b7993945b79017193935879c9"
    "5c79029100935c7993945c7901719393012093bcb9cb009c695f795f790114797801008763765379ac696778010187637682"
    "7c75519601619c69760001207f78012001617f7876d9765779876952795479ac697575757567780102876376827c75519601"
    "629c69760001217f78012101627f7876d9765779876952795479ab697575757567780103876376827c755196519c69760051"
    "957651937f01007e76bf547902000001aa7e01207e7c7e01877e87697567780104876376827c755196009c695279d000a069"
    "67006968686868687575757575757575757575757575757575757575757551676a6868"
)
KCC20_SUFFIX: Final[bytes] = bytes.fromhex(_KCC20_SUFFIX_HEX)

# ---------------------------------------------------------------------------------------------- Pure-Python BLAKE3

_BLAKE3_IV: Final[tuple[int, ...]] = (
    0x6A09E667,
    0xBB67AE85,
    0x3C6EF372,
    0xA54FF53A,
    0x510E527F,
    0x9B05688C,
    0x1F83D9AB,
    0x5BE0CD19,
)
_BLAKE3_MSG_PERM: Final[tuple[int, ...]] = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)
_BLAKE3_CHUNK_START: Final = 1 << 0
_BLAKE3_CHUNK_END: Final = 1 << 1
_BLAKE3_PARENT: Final = 1 << 2
_BLAKE3_ROOT: Final = 1 << 3
_BLAKE3_CHUNK_LEN: Final = 1024
_BLAKE3_BLOCK_LEN: Final = 64
_U32_MASK: Final = 0xFFFFFFFF


def _rotr32(value: int, shift: int) -> int:
    return ((value >> shift) | (value << (32 - shift))) & _U32_MASK


def _blake3_g(state: list[int], a: int, b: int, c: int, d: int, mx: int, my: int) -> None:
    state[a] = (state[a] + state[b] + mx) & _U32_MASK
    state[d] = _rotr32(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & _U32_MASK
    state[b] = _rotr32(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b] + my) & _U32_MASK
    state[d] = _rotr32(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & _U32_MASK
    state[b] = _rotr32(state[b] ^ state[c], 7)


def _blake3_compress(cv: list[int], block: bytes, counter: int, block_len: int, flags: int) -> list[int]:
    msg = list(struct.unpack("<16I", block))
    state = [
        *cv,
        _BLAKE3_IV[0],
        _BLAKE3_IV[1],
        _BLAKE3_IV[2],
        _BLAKE3_IV[3],
        counter & _U32_MASK,
        (counter >> 32) & _U32_MASK,
        block_len,
        flags,
    ]
    for round_idx in range(7):
        _blake3_g(state, 0, 4, 8, 12, msg[0], msg[1])
        _blake3_g(state, 1, 5, 9, 13, msg[2], msg[3])
        _blake3_g(state, 2, 6, 10, 14, msg[4], msg[5])
        _blake3_g(state, 3, 7, 11, 15, msg[6], msg[7])
        _blake3_g(state, 0, 5, 10, 15, msg[8], msg[9])
        _blake3_g(state, 1, 6, 11, 12, msg[10], msg[11])
        _blake3_g(state, 2, 7, 8, 13, msg[12], msg[13])
        _blake3_g(state, 3, 4, 9, 14, msg[14], msg[15])
        if round_idx < 6:
            msg = [msg[i] for i in _BLAKE3_MSG_PERM]
    for i in range(8):
        state[i] ^= state[i + 8]
        state[i + 8] ^= cv[i]
    return state


def _blake3_chunk_cv(chunk: bytes, chunk_counter: int, *, is_root: bool) -> list[int]:
    cv = list(_BLAKE3_IV)
    if not chunk:
        flags = _BLAKE3_CHUNK_START | _BLAKE3_CHUNK_END | (_BLAKE3_ROOT if is_root else 0)
        return _blake3_compress(cv, bytes(_BLAKE3_BLOCK_LEN), chunk_counter, 0, flags)[:8]
    n_blocks = (len(chunk) + _BLAKE3_BLOCK_LEN - 1) // _BLAKE3_BLOCK_LEN
    for block_idx in range(n_blocks):
        block = chunk[block_idx * _BLAKE3_BLOCK_LEN : (block_idx + 1) * _BLAKE3_BLOCK_LEN]
        flags = _BLAKE3_CHUNK_START if block_idx == 0 else 0
        if block_idx == n_blocks - 1:
            flags |= _BLAKE3_CHUNK_END
            if is_root:
                flags |= _BLAKE3_ROOT
        padded = block.ljust(_BLAKE3_BLOCK_LEN, b"\x00")
        cv = _blake3_compress(cv, padded, chunk_counter, len(block), flags)[:8]
    return cv


def _blake3_parent_cv(left: list[int], right: list[int], *, is_root: bool) -> list[int]:
    block = struct.pack("<16I", *left, *right)
    flags = _BLAKE3_PARENT | (_BLAKE3_ROOT if is_root else 0)
    return _blake3_compress(list(_BLAKE3_IV), block, 0, _BLAKE3_BLOCK_LEN, flags)[:8]


def blake3_256(data: bytes) -> bytes:
    """Compute a standard 32-byte BLAKE3 digest in pure Python."""
    if len(data) <= _BLAKE3_CHUNK_LEN:
        return struct.pack("<8I", *_blake3_chunk_cv(data, 0, is_root=True))
    cv_stack: list[list[int]] = []
    pos = 0
    chunk_idx = 0
    while pos < len(data):
        end = min(pos + _BLAKE3_CHUNK_LEN, len(data))
        chunk = data[pos:end]
        pos = end
        is_last = pos == len(data)
        cv = _blake3_chunk_cv(chunk, chunk_idx, is_root=False)
        chunk_idx += 1
        if not is_last:
            total = chunk_idx
            while (total & 1) == 0:
                cv = _blake3_parent_cv(cv_stack.pop(), cv, is_root=False)
                total >>= 1
            cv_stack.append(cv)
        else:
            while len(cv_stack) > 1:
                cv = _blake3_parent_cv(cv_stack.pop(), cv, is_root=False)
            return struct.pack("<8I", *_blake3_parent_cv(cv_stack.pop(), cv, is_root=True))
    raise RuntimeError("unreachable")  # pragma: no cover


def compute_template_hash(prefix: bytes, suffix: bytes) -> bytes:
    """Compute BLAKE3(LE64(len(prefix)) || prefix || LE64(len(suffix)) || suffix)."""
    preimage = struct.pack("<Q", len(prefix)) + prefix + struct.pack("<Q", len(suffix)) + suffix
    return blake3_256(preimage)


# ---------------------------------------------------------------------------------------------- Errors & Types


class Kcc20ParseError(ValueError):
    """Fail-closed parsing or structural error in a KCC-20 script or state."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class ScriptPush:
    """One parsed opcode or data push from a Kaspa script."""

    offset: int
    opcode: int
    data: bytes | None


@dataclass(frozen=True, slots=True)
class Kcc20State:
    """Decoded 145-byte KCC-20 covenant state."""

    template_hash: bytes
    amount: int
    owner: bytes
    owner_scheme: int
    borrow_scheme: int
    borrow_guard: bytes
    extension_commitment: bytes

    def is_clean_settlement_state(self) -> bool:
        """True when borrowing and extension hooks are strictly zeroed."""
        return (
            self.borrow_scheme == 0 and self.borrow_guard == ZERO_BYTES32 and self.extension_commitment == ZERO_BYTES32
        )


@dataclass(frozen=True, slots=True)
class ParsedKcc20Input:
    """One parsed KCC-20 transfer input (leader or delegator)."""

    role: Literal["leader", "delegator"]
    spent_state: Kcc20State
    redeem_script: bytes
    redeem_p2sh_script: str
    next_states: tuple[Kcc20State, ...]
    dispatch_tag: str


# ---------------------------------------------------------------------------------------------- Script & State Codec


def parse_script_pushes(script: bytes) -> list[ScriptPush]:
    """Parse a Kaspa script into opcodes and data pushes; fail closed on any truncated push."""
    out: list[ScriptPush] = []
    pos = 0
    total = len(script)
    while pos < total:
        start = pos
        op = script[pos]
        pos += 1
        if 1 <= op <= 75:
            if pos + op > total:
                raise Kcc20ParseError("truncated_script_push", "direct script push exceeds script length")
            data = script[pos : pos + op]
            pos += op
            out.append(ScriptPush(offset=start, opcode=op, data=data))
        elif op == 0x4C:
            if pos + 1 > total:
                raise Kcc20ParseError("truncated_script_push", "OP_PUSHDATA1 length byte is truncated")
            length = script[pos]
            pos += 1
            if pos + length > total:
                raise Kcc20ParseError("truncated_script_push", "OP_PUSHDATA1 payload exceeds script length")
            data = script[pos : pos + length]
            pos += length
            out.append(ScriptPush(offset=start, opcode=op, data=data))
        elif op == 0x4D:
            if pos + 2 > total:
                raise Kcc20ParseError("truncated_script_push", "OP_PUSHDATA2 length bytes are truncated")
            length = int.from_bytes(script[pos : pos + 2], "little")
            pos += 2
            if pos + length > total:
                raise Kcc20ParseError("truncated_script_push", "OP_PUSHDATA2 payload exceeds script length")
            data = script[pos : pos + length]
            pos += length
            out.append(ScriptPush(offset=start, opcode=op, data=data))
        elif op == 0x4E:
            if pos + 4 > total:
                raise Kcc20ParseError("truncated_script_push", "OP_PUSHDATA4 length bytes are truncated")
            length = int.from_bytes(script[pos : pos + 4], "little")
            pos += 4
            if pos + length > total:
                raise Kcc20ParseError("truncated_script_push", "OP_PUSHDATA4 payload exceeds script length")
            data = script[pos : pos + length]
            pos += length
            out.append(ScriptPush(offset=start, opcode=op, data=data))
        else:
            out.append(ScriptPush(offset=start, opcode=op, data=None))
    return out


def _push_to_bytes(push: ScriptPush) -> bytes | None:
    """Decode a script push into its pushed byte string, including minimal integer pushes OP_0..OP_16."""
    if push.data is not None:
        return push.data
    if push.opcode == 0x00:
        return b""
    if 0x51 <= push.opcode <= 0x60:
        return bytes([push.opcode - 0x50])
    if push.opcode == 0x4F:
        return b"\x81"
    return None


def encode_kcc20_state(state: Kcc20State) -> bytes:
    """Encode a Kcc20State into its canonical 145-byte inline script state."""
    if len(state.template_hash) != 32:
        raise Kcc20ParseError("invalid_state", "template_hash must be 32 bytes")
    if isinstance(state.amount, bool) or not isinstance(state.amount, int) or not (0 <= state.amount <= MAX_UINT64):
        raise Kcc20ParseError("invalid_state", "amount must be an integer that fits in uint64")
    if len(state.owner) != 32:
        raise Kcc20ParseError("invalid_state", "owner must be 32 bytes")
    if (
        isinstance(state.owner_scheme, bool)
        or not isinstance(state.owner_scheme, int)
        or not (0 <= state.owner_scheme <= 0xFF)
    ):
        raise Kcc20ParseError("invalid_state", "owner_scheme must fit in uint8")
    if (
        isinstance(state.borrow_scheme, bool)
        or not isinstance(state.borrow_scheme, int)
        or not (0 <= state.borrow_scheme <= 0xFF)
    ):
        raise Kcc20ParseError("invalid_state", "borrow_scheme must fit in uint8")
    if len(state.borrow_guard) != 32:
        raise Kcc20ParseError("invalid_state", "borrow_guard must be 32 bytes")
    if len(state.extension_commitment) != 32:
        raise Kcc20ParseError("invalid_state", "extension_commitment must be 32 bytes")
    encoded = (
        b"\x20"
        + state.template_hash
        + b"\x08"
        + state.amount.to_bytes(8, "little")
        + b"\x20"
        + state.owner
        + bytes([0x01, state.owner_scheme, 0x01, state.borrow_scheme])
        + b"\x20"
        + state.borrow_guard
        + b"\x20"
        + state.extension_commitment
    )
    if len(encoded) != KCC20_STATE_LEN:
        raise Kcc20ParseError("invalid_state", "encoded KCC-20 state length mismatch")  # pragma: no cover
    return encoded


def decode_kcc20_state(raw: bytes) -> Kcc20State:
    """Strictly decode a 145-byte KCC-20 inline script state."""
    if len(raw) != KCC20_STATE_LEN:
        raise Kcc20ParseError("malformed_kcc20_state", f"expected {KCC20_STATE_LEN} state bytes, got {len(raw)}")
    if (
        raw[0] != 0x20
        or raw[33] != 0x08
        or raw[42] != 0x20
        or raw[75] != 0x01
        or raw[77] != 0x01
        or raw[79] != 0x20
        or raw[112] != 0x20
    ):
        raise Kcc20ParseError("malformed_kcc20_state", "KCC-20 state push opcodes do not match canonical layout")
    return Kcc20State(
        template_hash=raw[1:33],
        amount=int.from_bytes(raw[34:42], "little"),
        owner=raw[43:75],
        owner_scheme=raw[76],
        borrow_scheme=raw[78],
        borrow_guard=raw[80:112],
        extension_commitment=raw[113:145],
    )


def build_kcc20_redeem_script(
    state: Kcc20State,
    *,
    prefix: bytes = KCC20_PREFIX,
    suffix: bytes = KCC20_SUFFIX,
) -> bytes:
    """Build a 4,031-byte KCC-20 redeem script from a state and template prefix/suffix."""
    expected_hash = compute_template_hash(prefix, suffix)
    if state.template_hash != expected_hash:
        raise Kcc20ParseError("wrong_template_hash", "state template_hash does not match template prefix/suffix")
    redeem = prefix + encode_kcc20_state(state) + suffix
    if len(redeem) != KCC20_REDEEM_SCRIPT_LEN:
        raise Kcc20ParseError("malformed_redeem_script", "rebuilt redeem script length is not 4031 bytes")
    return redeem


def p2sh_script_public_key(redeem_script: bytes) -> str:
    """Compute Kaspa P2SH locking script aa20 || BLAKE2b-256(redeem_script) || 87."""
    digest = hashlib.blake2b(redeem_script, digest_size=32).hexdigest()
    return f"aa20{digest}87"


def kcc20_output_script_public_key(
    state: Kcc20State,
    *,
    prefix: bytes = KCC20_PREFIX,
    suffix: bytes = KCC20_SUFFIX,
) -> str:
    """Compute the expected P2SH locking script for a KCC-20 output state."""
    return p2sh_script_public_key(build_kcc20_redeem_script(state, prefix=prefix, suffix=suffix))


def parse_next_states_from_leader_pushes(
    pre_tag_pushes: list[ScriptPush],
    *,
    template_hash: bytes = KUSDT_TEMPLATE_HASH,
) -> tuple[Kcc20State, ...]:
    """Extract and validate next_states from the pushes preceding the leader dispatch tag."""
    if len(pre_tag_pushes) < 6:
        raise Kcc20ParseError("malformed_next_states", "leader input has fewer than 6 state array pushes")
    raw_fields: list[bytes] = []
    for idx in range(6):
        decoded = _push_to_bytes(pre_tag_pushes[idx])
        if decoded is None:
            raise Kcc20ParseError("malformed_next_states", f"leader push {idx} is not a data push")
        raw_fields.append(decoded)
    amounts_raw, owners_raw, owner_schemes_raw, borrow_schemes_raw, borrow_guards_raw, ext_raw = raw_fields
    if not amounts_raw or len(amounts_raw) % 8 != 0:
        raise Kcc20ParseError("malformed_next_states", "amounts push must be a non-empty multiple of 8 bytes")
    count = len(amounts_raw) // 8
    if (
        len(owners_raw) != count * 32
        or len(owner_schemes_raw) != count
        or len(borrow_schemes_raw) != count
        or len(borrow_guards_raw) != count * 32
        or len(ext_raw) != count * 32
    ):
        raise Kcc20ParseError("malformed_next_states", "next_states array lengths do not match output count")
    states: list[Kcc20State] = []
    for k in range(count):
        states.append(
            Kcc20State(
                template_hash=template_hash,
                amount=int.from_bytes(amounts_raw[k * 8 : (k + 1) * 8], "little"),
                owner=owners_raw[k * 32 : (k + 1) * 32],
                owner_scheme=owner_schemes_raw[k],
                borrow_scheme=borrow_schemes_raw[k],
                borrow_guard=borrow_guards_raw[k * 32 : (k + 1) * 32],
                extension_commitment=ext_raw[k * 32 : (k + 1) * 32],
            )
        )
    return tuple(states)


def parse_kcc20_signature_script(
    signature_script_hex: str,
    *,
    expected_template_hash: bytes = KUSDT_TEMPLATE_HASH,
    require_kcc20: bool = False,
) -> ParsedKcc20Input | None:
    """Parse one transaction input signature_script hex as a KCC-20 leader or delegator input.

    Returns None for non-KCC-20 inputs (such as plain KAS P2PK fee inputs) unless require_kcc20=True.
    Raises Kcc20ParseError on malformed scripts, wrong template hashes, or malformed next_states.
    """
    try:
        raw = bytes.fromhex(signature_script_hex)
    except ValueError as exc:
        raise Kcc20ParseError("malformed_signature_script", "signature_script is not valid hex") from exc
    if not raw:
        if require_kcc20:
            raise Kcc20ParseError("malformed_kcc20_input", "expected KCC-20 input has empty signature_script")
        return None
    pushes = parse_script_pushes(raw)
    if not pushes:
        if require_kcc20:
            raise Kcc20ParseError("malformed_kcc20_input", "expected KCC-20 input has no script pushes")
        return None
    redeem = pushes[-1].data
    tag = pushes[-2].data if len(pushes) >= 2 else None
    has_transfer_tag = tag in (KCC20_TRANSFER_LEADER_TAG, KCC20_TRANSFER_DELEGATOR_TAG)
    looks_like_kcc20 = (
        redeem is not None
        and len(redeem) == KCC20_REDEEM_SCRIPT_LEN
        and ((redeem[:1] == KCC20_PREFIX and redeem[1 + KCC20_STATE_LEN :] == KCC20_SUFFIX) or has_transfer_tag)
    )
    if not looks_like_kcc20:
        if require_kcc20 or has_transfer_tag:
            raise Kcc20ParseError("wrong_template_hash", "KCC-20 redeem script does not match standard template")
        return None
    if redeem is None or len(redeem) != KCC20_REDEEM_SCRIPT_LEN:
        raise Kcc20ParseError("malformed_redeem_script", "KCC-20 redeem script must be 4031 bytes")
    prefix = redeem[:1]
    state_bytes = redeem[1 : 1 + KCC20_STATE_LEN]
    suffix = redeem[1 + KCC20_STATE_LEN :]
    if prefix != KCC20_PREFIX or suffix != KCC20_SUFFIX:
        raise Kcc20ParseError("wrong_template_hash", "KCC-20 redeem script prefix or suffix does not match template")
    computed_hash = compute_template_hash(prefix, suffix)
    if computed_hash != expected_template_hash:
        raise Kcc20ParseError("wrong_template_hash", "KCC-20 template hash does not match expected kUSDT template")
    spent_state = decode_kcc20_state(state_bytes)
    if spent_state.template_hash != expected_template_hash:
        raise Kcc20ParseError("wrong_template_hash", "KCC-20 embedded state template_hash does not match kUSDT")
    if tag == KCC20_TRANSFER_LEADER_TAG:
        next_states = parse_next_states_from_leader_pushes(pushes[:-2], template_hash=expected_template_hash)
        return ParsedKcc20Input(
            role="leader",
            spent_state=spent_state,
            redeem_script=redeem,
            redeem_p2sh_script=p2sh_script_public_key(redeem),
            next_states=next_states,
            dispatch_tag=KCC20_TRANSFER_LEADER_TAG_HEX,
        )
    if tag == KCC20_TRANSFER_DELEGATOR_TAG:
        return ParsedKcc20Input(
            role="delegator",
            spent_state=spent_state,
            redeem_script=redeem,
            redeem_p2sh_script=p2sh_script_public_key(redeem),
            next_states=(),
            dispatch_tag=KCC20_TRANSFER_DELEGATOR_TAG_HEX,
        )
    if require_kcc20:
        raise Kcc20ParseError("unsupported_kcc20_dispatch_tag", "KCC-20 input dispatch tag is not a transfer tag")
    return None
