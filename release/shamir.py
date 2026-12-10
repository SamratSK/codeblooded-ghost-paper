"""STAND-IN for the friend's Shamir module: same interface, replace this file.

split(secret, n=5, k=3) -> list[bytes];  combine(shares) -> bytes
"""
import secrets

P = 2**521 - 1


def split(secret: bytes, n=5, k=3) -> list:
    assert len(secret) == 32
    coefficients = [int.from_bytes(secret, "big")] + [secrets.randbelow(P) for _ in range(k - 1)]
    return [bytes([x]) + (sum(c * x**i for i, c in enumerate(coefficients)) % P).to_bytes(66, "big")
            for x in range(1, n + 1)]


def combine(shares: list) -> bytes:
    points = [(s[0], int.from_bytes(s[1:], "big")) for s in shares]
    total = 0
    for x, y in points:
        term = y
        for other, _ in points:
            if other != x:
                term = term * other * pow(other - x, -1, P) % P
        total = (total + term) % P
    # too few shares give a random number; callers detect that when decryption fails
    return (total % 2**256).to_bytes(32, "big")
