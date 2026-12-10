"""40-bit payload: student (16) + exam (8) + keyed check (16)."""
import hashlib
import hmac


def _check(data: bytes, key: str) -> bytes:
    if not key:
        raise ValueError("a secret key is required")
    return hmac.new(key.encode(), data, hashlib.sha256).digest()[:2]


def pack(student: int, exam: int, key: str) -> list[int]:
    if not (0 <= student <= 0xFFFF and 0 <= exam <= 0xFF):
        raise ValueError("student must be 0..65535 and exam 0..255")
    data = student.to_bytes(2, "big") + bytes([exam])
    return [(byte >> i) & 1 for byte in data + _check(data, key) for i in range(7, -1, -1)]


def unpack(bits, key: str) -> tuple[int, int] | None:
    if len(bits) != 40:
        return None
    raw = bytes(int("".join(str(int(b)) for b in bits[i:i + 8]), 2) for i in range(0, 40, 8))
    if not hmac.compare_digest(raw[3:], _check(raw[:3], key)):
        return None
    return int.from_bytes(raw[:2], "big"), raw[2]
