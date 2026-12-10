"""F2-F4: time-lock, 3-of-5 approval, offline release token.

master secret = AES(trustee secret), then time-locked to T.
Opening it needs BOTH the time (T has passed) and 3 trustee shares.
The centre then also needs its own credential. Token: 130 bytes.

Time lock: DrandLock uses tlock on public Quicknet or our own drand network.
LocalClock is a stand-in for tests, trusted not to open early.
"""
import json
import os
import struct
import subprocess
import time
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from . import shamir

PACKAGE_SIZE = 64 * 1024  # every package is padded to this, so size says nothing
HEADER = struct.Struct(">BHHB")  # version, exam, centre, round(4 bits) variant(4 bits)
TOKEN_SIZE = HEADER.size + 12 + 32 + 16 + 64


def _derive(secret: bytes, *context) -> bytes:
    info = "|".join(map(str, context)).encode()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(secret)


def _encrypt(key, data, aad=b""):
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, data, aad)


def _decrypt(key, blob, aad=b""):
    return AESGCM(key).decrypt(blob[:12], blob[12:], aad)


class TooEarly(PermissionError):
    pass


class LocalClock:
    """Test stand-in: holds a key per time T and refuses to use it before T."""

    def __init__(self, secret: bytes = None, clock=time.time):
        self.secret, self.clock = secret or os.urandom(32), clock

    def _key(self, t):
        return X25519PrivateKey.from_private_bytes(_derive(self.secret, "round", t))

    def lock(self, data: bytes, t: int) -> bytes:
        one_time = X25519PrivateKey.generate()
        shared = one_time.exchange(self._key(t).public_key())
        return one_time.public_key().public_bytes_raw() + _encrypt(_derive(shared, "time", t), data)

    def unlock(self, blob: bytes, t: int) -> bytes:
        if self.clock() < t:
            raise TooEarly("the time key does not exist before T")
        shared = self._key(t).exchange(X25519PublicKey.from_public_bytes(blob[:32]))
        return _decrypt(_derive(shared, "time", t), blob[32:])


class DrandLock:
    """Time-lock data to a round on a pinned drand chain."""

    DRAND = Path(__file__).resolve().parent.parent / "drand"
    QUICKNET_CHAIN = "52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971"
    QUICKNET_RELAYS = ("https://api.drand.sh", "https://api2.drand.sh")

    @classmethod
    def quicknet(cls):
        return cls(nodes=cls.QUICKNET_RELAYS, chain=cls.QUICKNET_CHAIN)

    def __init__(self, nodes=("127.0.0.1:8201", "127.0.0.1:8202", "127.0.0.1:8203"), chain=None):
        # the chain hash is pinned at setup, so an impostor node cannot swap in its own key
        self.nodes, self.chain = nodes, chain or (self.DRAND / "state" / "ready").read_text().strip()

    def _run(self, command, data, *extra):
        error = "no drand node reachable"
        for node in self.nodes:
            done = subprocess.run(
                [self.DRAND / "bin" / "tlockhelper.exe", command, "-node", node, "-chain", self.chain, *extra],
                input=data, capture_output=True, timeout=60)
            if done.returncode == 0:
                return done.stdout
            if done.returncode == 3:
                raise TooEarly("drand has not signed that round yet")
            error = done.stderr.decode(errors="replace").strip()
        raise RuntimeError(error)

    def lock(self, data: bytes, t: int) -> bytes:
        return self._run("lock", data, "-time", str(t))

    def unlock(self, blob: bytes, t: int) -> bytes:
        if time.time() < t:
            raise TooEarly("release time has not arrived")
        return self._run("unlock", blob)    # the round is written inside the locked data


def _signing_key(master):
    return Ed25519PrivateKey.from_private_bytes(_derive(master, "sign"))


def _paper_key(master, exam, centre, round_, variant):
    return _derive(master, "paper", exam, centre, round_, variant)


class Sealer:
    """Runs once at generation time. Throw it away afterwards (assumption T3)."""

    def __init__(self, exam: int, t: int, timelock):
        self.exam, self._master = exam, os.urandom(32)
        trustee_secret = os.urandom(32)
        inner = _encrypt(_derive(trustee_secret, "inner"), self._master)
        # public: safe to publish. shares: one per trustee, never stored together.
        self.public = {"exam": exam, "t": t,
                       "box": timelock.lock(inner, t).hex(),
                       "verify_key": _signing_key(self._master).public_key().public_bytes_raw().hex()}
        self.shares = shamir.split(trustee_secret, n=5, k=3)

    def package(self, paper_content: dict, centre: int, round_: int, variant: int) -> bytes:
        data = json.dumps(paper_content, ensure_ascii=False).encode()
        if len(data) + 4 > PACKAGE_SIZE:
            raise ValueError("paper too large for the fixed package size")
        padded = struct.pack(">I", len(data)) + data
        padded += bytes(PACKAGE_SIZE - len(padded))
        key = _paper_key(self._master, self.exam, centre, round_, variant)
        return _encrypt(key, padded, HEADER.pack(1, self.exam, centre, round_ << 4 | variant))


def open_master(public: dict, timelock, shares: list) -> bytes:
    """At T, with 3 approvals. Raises if either part is missing or wrong."""
    if len({s[0] for s in shares}) < 3:
        raise PermissionError("need 3 different trustee approvals")
    inner = timelock.unlock(bytes.fromhex(public["box"]), public["t"])
    return _decrypt(_derive(shamir.combine(shares), "inner"), inner)


def make_token(master, exam, centre, round_, variant, centre_key: bytes) -> bytes:
    header = HEADER.pack(1, exam, centre, round_ << 4 | variant)
    wrapped = _encrypt(centre_key, _paper_key(master, exam, centre, round_, variant), header)
    token = header + wrapped
    return token + _signing_key(master).sign(token)


def open_paper(token: bytes, packages: dict, centre: int, centre_key: bytes, public: dict) -> dict:
    """At the centre, fully offline. packages: {(round, variant): bytes}."""
    if len(token) != TOKEN_SIZE:
        raise ValueError("bad token length")
    body, signature = token[:-64], token[-64:]
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public["verify_key"])).verify(signature, body)
    except InvalidSignature:
        raise ValueError("token signature is wrong") from None
    header = body[:HEADER.size]
    _, exam, token_centre, pick = HEADER.unpack(header)
    if exam != public["exam"] or token_centre != centre:
        raise ValueError("token is for another exam or centre")
    key = _decrypt(centre_key, body[HEADER.size:], header)
    padded = _decrypt(key, packages[(pick >> 4, pick & 15)], header)
    length = struct.unpack(">I", padded[:4])[0]
    return json.loads(padded[4:4 + length])
