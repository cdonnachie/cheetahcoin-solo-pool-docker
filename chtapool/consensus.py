"""Cheetahcoin block and coinbase building: SHA256d proof of work, txids and merkle tree,
Bitcoin-style headers and transactions. SegWit is not active on Cheetahcoin, so there is no
witness commitment."""
import hashlib

# Difficulty 1 target, the unit of stratum share difficulty and of the node's difficulty
DIFF1 = 0x00000000FFFF0000000000000000000000000000000000000000000000000000

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

# Base58 version bytes: P2PKH and P2SH (src/chainparams.cpp)
ADDRESS_VERSIONS = {
    "main": {28: "p2pkh", 5: "p2sh"},
    "test": {88: "p2pkh", 196: "p2sh"},
    "regtest": {88: "p2pkh", 196: "p2sh"},
}


def dsha256(b: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def pow_hash(header80: bytes) -> bytes:
    """SHA256d of the header, little-endian as hashed. Also the block hash."""
    return dsha256(header80)


def bits_to_target(bits_hex: str) -> int:
    bits = int(bits_hex, 16)
    exp, mant = bits >> 24, bits & 0xFFFFFF
    return mant >> (8 * (3 - exp)) if exp <= 3 else mant << (8 * (exp - 3))


def target_to_diff(target: int) -> float:
    return DIFF1 / target if target else float("inf")


def var_int(n: int) -> bytes:
    if n < 0xFD:
        return n.to_bytes(1, "little")
    if n <= 0xFFFF:
        return b"\xfd" + n.to_bytes(2, "little")
    if n <= 0xFFFFFFFF:
        return b"\xfe" + n.to_bytes(4, "little")
    return b"\xff" + n.to_bytes(8, "little")


def push_data(data: bytes) -> bytes:
    n = len(data)
    if n < 0x4C:
        return bytes([n]) + data
    if n <= 0xFF:
        return b"\x4c" + bytes([n]) + data
    return b"\x4d" + n.to_bytes(2, "little") + data


def script_height(height: int) -> bytes:
    """The height as the coinbase script starts it (BIP34): OP_0 or OP_1..OP_16 for small
    heights, otherwise a minimal script number push, as the node's CScript() << height does."""
    if height == 0:
        return b"\x00"
    if 1 <= height <= 16:
        return bytes([0x50 + height])
    num = bytearray()
    v = height
    while v:
        num.append(v & 0xFF)
        v >>= 8
    if num[-1] & 0x80:
        num.append(0)
    return push_data(bytes(num))


def b58decode_check(s: str) -> bytes:
    n = 0
    for ch in s:
        i = B58.find(ch)
        if i < 0:
            raise ValueError("not base58")
        n = n * 58 + i
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    raw = b"\x00" * (len(s) - len(s.lstrip("1"))) + raw
    if len(raw) < 5 or dsha256(raw[:-4])[:4] != raw[-4:]:
        raise ValueError("bad checksum")
    return raw[:-4]


def address_script(address: str, network: str) -> bytes:
    """Output script paying a Cheetahcoin address: P2PKH or P2SH. Raises ValueError otherwise."""
    raw = b58decode_check(address)
    if len(raw) != 21:
        raise ValueError("wrong length")
    kind = ADDRESS_VERSIONS[network].get(raw[0])
    if kind == "p2pkh":
        return b"\x76\xa9\x14" + raw[1:] + b"\x88\xac"
    if kind == "p2sh":
        return b"\xa9\x14" + raw[1:] + b"\x87"
    raise ValueError(f"not a {network} address")


EXTRANONCE1_SIZE = 4
EXTRANONCE2_SIZE = 4


def coinbase_parts(height: int, tag: bytes, value: int, script: bytes, extra_outputs=()):
    """The coinbase split around the extranonces: coinbase1 + extranonce1 + extranonce2 + coinbase2."""
    sig_start = script_height(height) + push_data(tag)
    sig_len = len(sig_start) + EXTRANONCE1_SIZE + EXTRANONCE2_SIZE
    if sig_len > 100:
        raise ValueError("coinbase script longer than 100 bytes")
    coinbase1 = (
        (1).to_bytes(4, "little")  # version
        + b"\x01"  # one input
        + bytes(32) + b"\xff\xff\xff\xff"  # null prevout
        + var_int(sig_len)
        + sig_start
    )
    outputs = [(value, script), *extra_outputs]
    coinbase2 = (
        b"\xff\xff\xff\xff"  # sequence
        + var_int(len(outputs))
        + b"".join(v.to_bytes(8, "little") + var_int(len(s)) + s for v, s in outputs)
        + bytes(4)  # locktime
    )
    return coinbase1, coinbase2


def merkle_branch(txids_le: list) -> list:
    """Sibling hashes from the coinbase (index 0) to the root, given the other txids in order.
    The coinbase's own hash never enters the branch, so one branch serves every coinbase."""
    branch = []
    level = [None] + list(txids_le)
    while len(level) > 1:
        if len(level) & 1:
            level.append(level[-1])
        branch.append(level[1])
        level = [None] + [dsha256(level[i] + level[i + 1]) for i in range(2, len(level), 2)]
    return branch


def merkle_root(coinbase_txid_le: bytes, branch: list) -> bytes:
    h = coinbase_txid_le
    for sib in branch:
        h = dsha256(h + sib)
    return h


def header80(version: int, prev_le: bytes, merkle_le: bytes, ntime: int, bits_hex: str, nonce_le: bytes) -> bytes:
    return (
        version.to_bytes(4, "little")
        + prev_le
        + merkle_le
        + ntime.to_bytes(4, "little")
        + bytes.fromhex(bits_hex)[::-1]
        + nonce_le
    )
