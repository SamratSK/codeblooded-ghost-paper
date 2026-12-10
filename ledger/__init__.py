"""F5: Merkle roots, and a small permissioned blockchain signed by 3 of 5 trustees.

Only 32-byte roots go on the chain; the records stay off it.
"""
import hashlib
import json
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

QUORUM = 3
GENESIS = "0" * 64


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def _h(prefix: bytes, data: bytes) -> bytes:
    return hashlib.sha256(prefix + data).digest()  # prefix: a node can't pass as a leaf


def _levels(records):
    level = [_h(b"\x00", canonical(r)) for r in records] or [_h(b"\x00", b"")]
    levels = [level]
    while len(level) > 1:
        level = [_h(b"\x01", level[i] + level[i + 1]) if i + 1 < len(level) else level[i]
                 for i in range(0, len(level), 2)]
        levels.append(level)
    return levels


def merkle_root(records) -> str:
    return _levels(records)[-1][0].hex()


def merkle_proof(records, i):
    proof = []
    for level in _levels(records)[:-1]:
        j = i ^ 1
        if j < len(level):
            proof.append(("left" if j < i else "right", level[j].hex()))
        i //= 2
    return proof


def verify_proof(record, proof, root: str) -> bool:
    node = _h(b"\x00", canonical(record))
    for side, other in proof:
        other = bytes.fromhex(other)
        node = _h(b"\x01", other + node if side == "left" else node + other)
    return node.hex() == root


def new_trustee():
    private = Ed25519PrivateKey.generate()
    return private, private.public_key().public_bytes_raw().hex()


def block_hash(block) -> str:
    return hashlib.sha256(canonical({k: block[k] for k in ("index", "prev", "time", "kind", "root")})).hexdigest()


def make_block(chain, kind: str, root: str, time: int):
    return {"index": len(chain), "prev": block_hash(chain[-1]) if chain else GENESIS,
            "time": time, "kind": kind, "root": root, "signatures": {}}


def sign(block, trustee: int, private):
    block["signatures"][str(trustee)] = private.sign(bytes.fromhex(block_hash(block))).hex()


def check_block(chain, block, public_keys):
    """None if `block` may follow `chain`, else why not."""
    if block["index"] != len(chain):
        return "index already used or out of order"
    if block["prev"] != (block_hash(chain[-1]) if chain else GENESIS):
        return "does not follow our previous block"
    if chain and block["time"] < chain[-1]["time"]:
        return "time goes backwards"
    good = 0
    for trustee, signature in block["signatures"].items():
        if trustee in map(str, range(len(public_keys))):
            try:
                key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_keys[int(trustee)]))
                key.verify(bytes.fromhex(signature), bytes.fromhex(block_hash(block)))
                good += 1
            except (InvalidSignature, ValueError):
                pass
    return None if good >= QUORUM else f"only {good} of {QUORUM} trustee signatures"


class Node:
    """One witness's copy. Append-only: it never replaces a block it has."""

    def __init__(self, public_keys, path=None):
        self.public_keys, self.path, self.chain = list(public_keys), path and Path(path), []
        if self.path and self.path.exists():
            for line in self.path.read_text().splitlines():
                self._check_and_add(json.loads(line))

    def _check_and_add(self, block):
        problem = check_block(self.chain, block, self.public_keys)
        if problem:
            raise ValueError(problem)
        self.chain.append(block)

    def append(self, block):
        self._check_and_add(block)
        if self.path:
            with self.path.open("a") as f:
                f.write(json.dumps(block) + "\n")

    def has_root(self, kind: str, root: str):
        """The block index that anchored this root, or None."""
        return next((b["index"] for b in self.chain if b["kind"] == kind and b["root"] == root), None)


def agree(nodes) -> bool:
    return len({tuple(block_hash(b) for b in n.chain) for n in nodes}) == 1
