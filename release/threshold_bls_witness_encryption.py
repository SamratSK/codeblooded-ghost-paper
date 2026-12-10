"""Threshold BLS12-381 with Signature-Based Witness Encryption & <=200B Offline Protocol.

Implements:
1. Canonical BLS12-381 curve & pairing validation (strict G1/G2 subgroup + non-infinity checks).
2. Pedersen-Feldman Distributed Key Generation (DKG) with verifiable share complaints,
   Proof-of-Possession (PoP), and zero-master-key threshold share issuance.
3. Threshold BLS12-381 partial signing & Lagrange aggregation over arbitrary >= t subsets,
   with duplicate/out-of-range/rogue-share detection and recovery.
4. Drand Quicknet timelock beacon simulation + Dual-Quorum Homomorphic Collapse
   (sigma_D + sigma_T -> single 48-byte compressed G1 point).
5. Signature-Based Witness Encryption (SBWE) over bilinear pairings (supports both
   Dual-Quorum drand+DKG and Threshold-only policies) + Centre X25519 sealed with
   cross-platform Hardware UUID and Dual-Custody Split PINs (Superintendent + Observer).
6. <=200-byte Offline Release Protocol: 64-byte binary core + CRC-16-CCITT +
   RS(96, 64) Reed-Solomon self-healing packet (auto-repairs up to 16 corrupted bytes).
7. Two-Gate Offline Client (Gate 0: RS(96,64), Gate 1: CRC-16, Gate 2: BLS Pairing)
   enforced strictly BEFORE local hardware/dual-PIN unwrapping to prevent lockout DoS.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import json
import os
import platform
import re
import secrets
import struct
import subprocess
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import py_ecc.optimized_bls12_381 as bls
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from py_ecc.bls.g2_primitives import (
    compress_G1,
    compress_G2,
    decompress_G1,
    decompress_G2,
    subgroup_check,
)
from py_ecc.bls.hash_to_curve import hash_to_G1, hash_to_G2
from py_ecc.bls.typing import G1Compressed, G2Compressed
from py_ecc.optimized_bls12_381.optimized_pairing import final_exponentiate, miller_loop
from reedsolo import RSCodec, ReedSolomonError

# Offline protocol & RS(96, 64) packet constraints (strictly <= 200 bytes)
MAX_OFFLINE_PAYLOAD_BYTES = 200
CORE_PACKET_BYTES = 64
RS_TOTAL_BYTES = 96
RS_PARITY_BYTES = 32  # RS(96, 64) -> repairs up to 16 corrupted bytes
RS_MAX_CORRECTABLE_BYTES = RS_PARITY_BYTES // 2  # 16
PACKET_MAGIC = b"GP"
PACKET_VERSION = 1

# ---------------------------------------------------------------------------
# Domain Separation Tags (DSTs) & Protocol Constants
# ---------------------------------------------------------------------------

CURVE_ORDER: int = bls.curve_order
FIELD_MODULUS: int = bls.field_modulus

DST_DRAND_QUICKNET = b"BLS_SIG_BLS12381G1_XMD:SHA-256_SSWU_RO_NUL_"
DST_TRUSTEE_EPOCH = b"GHOST_PAPER_BLS12381G1_XMD:SHA-256_SSWU_RO_EPOCH_V1_"
DST_PEDERSEN_H2 = b"GHOST_PAPER_BLS12381G2_XMD:SHA-256_SSWU_RO_PEDERSEN_H2_V1_"
DST_DKG_POP = b"GHOST_PAPER_BLS12381G1_XMD:SHA-256_SSWU_RO_DKG_POP_V1_"

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
DEFAULT_MAX_PIN_ATTEMPTS = 3

_INVALID_BIOS_UUIDS = frozenset(
    {
        "",
        "00000000-0000-0000-0000-000000000000",
        "ffffffff-ffff-ffff-ffff-ffffffffffff",
        "not specified",
        "to be filled by o.e.m.",
        "default string",
        "none",
    }
)

# Precompute an independent nothing-up-my-sleeve generator H2 in G2 for Pedersen DKG
PEDERSEN_H2 = hash_to_G2(b"GHOST_PAPER_PEDERSEN_GENERATOR_H2_V1", DST_PEDERSEN_H2, hashlib.sha256)


# ---------------------------------------------------------------------------
# Typed Exception Hierarchy
# ---------------------------------------------------------------------------


class GhostCryptoError(Exception):
    """Base exception for Threshold BLS12-381 & Witness Encryption."""


class CryptoValidationError(GhostCryptoError):
    """Raised when a curve point, scalar, key, hardware ID, or wire field fails validation."""


class DKGConfigError(GhostCryptoError):
    """Raised for invalid DKG threshold/participant configurations."""


class DKGQuorumAbortedError(GhostCryptoError):
    """Raised when DKG disqualifications leave fewer than threshold qualified nodes."""


class InsufficientQuorumError(GhostCryptoError):
    """Raised when fewer than threshold valid partial signatures are supplied."""


class DuplicateSignerError(GhostCryptoError):
    """Raised when duplicate trustee IDs are submitted in a threshold aggregation."""


class InvalidSignerError(GhostCryptoError):
    """Raised when a signer ID is non-integer, <= 0, or outside [1, n]."""


class GateZeroPacketError(GhostCryptoError):
    """Raised when RS(96,64) framing, size, or error-correction fails (>16B corrupted)."""


class GateOneCRCError(GhostCryptoError):
    """Raised when the 64-byte core header or CRC-16 check fails."""


class GateTwoPairingError(GhostCryptoError):
    """Raised when the BLS12-381 pairing gate rejects the release signature."""


class InvalidPinError(GhostCryptoError):
    """Raised when the dual PINs or hardware binding fail key unwrapping, or PINs are malformed."""


class PinLockoutError(GhostCryptoError):
    """Raised when a centre client has exhausted allowed local unwrap attempts."""


class DecryptionError(GhostCryptoError):
    """Raised when witness or X25519 AEAD decryption fails."""


# ---------------------------------------------------------------------------
# Cross-Platform Hardware UUID Binding Helper
# ---------------------------------------------------------------------------


def _normalize_hardware_uuid(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in _INVALID_BIOS_UUIDS:
        return None
    return cleaned


@functools.lru_cache(maxsize=1)
def get_hardware_uuid() -> str:
    """Read the host machine's hardware UUID with zero admin privileges.

    - Windows: PowerShell `(Get-CimInstance Win32_ComputerSystemProduct).UUID`
    - Linux: `/etc/machine-id` (with `/var/lib/dbus/machine-id` fallback)
    - macOS: `ioreg -rd1 -c IOPlatformExpertDevice` (`IOPlatformUUID`)
    - Fallback: deterministic UUIDv5 derived from `uuid.getnode()`
    """
    system = platform.system()

    if system == "Windows":
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "(Get-CimInstance Win32_ComputerSystemProduct).UUID",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            normalized = _normalize_hardware_uuid(proc.stdout)
            if normalized is not None:
                return normalized
        except (OSError, subprocess.SubprocessError):
            pass

    elif system == "Linux":
        for path_str in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            try:
                content = Path(path_str).read_text(encoding="utf-8")
                normalized = _normalize_hardware_uuid(content)
                if normalized is not None:
                    return normalized
            except OSError:
                continue

    elif system == "Darwin":
        try:
            proc = subprocess.run(
                ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            match = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', proc.stdout)
            if match:
                normalized = _normalize_hardware_uuid(match.group(1))
                if normalized is not None:
                    return normalized
        except (OSError, subprocess.SubprocessError):
            pass

    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"ghost-paper-hardware-{uuid.getnode()}"))


def _resolve_hardware_id(hardware_id: Optional[str]) -> str:
    if hardware_id is None:
        return get_hardware_uuid()
    if not isinstance(hardware_id, str) or not hardware_id.strip():
        raise CryptoValidationError("hardware_id override must be a non-empty string")
    return hardware_id.strip()


def _validate_dual_pins(superintendent_pin: object, observer_pin: object) -> Tuple[str, str]:
    if not isinstance(superintendent_pin, str) or not superintendent_pin.strip():
        raise InvalidPinError("superintendent_pin must be a non-empty string")
    if not isinstance(observer_pin, str) or not observer_pin.strip():
        raise InvalidPinError("observer_pin must be a non-empty string")
    return superintendent_pin, observer_pin


# ---------------------------------------------------------------------------
# Canonical Validation, Serialization & Curve Arithmetic Helpers
# ---------------------------------------------------------------------------


def _ensure_bytes(value: object, name: str, expected_len: Optional[int] = None) -> bytes:
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise CryptoValidationError(f"{name} must be bytes-like, got {type(value).__name__}")
    raw = bytes(value)
    if expected_len is not None and len(raw) != expected_len:
        raise CryptoValidationError(f"{name} must be {expected_len} bytes, got {len(raw)}")
    return raw


def _random_nonzero_scalar() -> int:
    """Sample uniformly from Z_r^* = {1, ..., CURVE_ORDER - 1}."""
    return 1 + secrets.randbelow(CURVE_ORDER - 1)


def hash_to_g1(message: bytes, dst: bytes = DST_TRUSTEE_EPOCH) -> Tuple:
    """Map arbitrary message bytes to G1 using IETF hash-to-curve."""
    msg = _ensure_bytes(message, "message")
    dst_b = _ensure_bytes(dst, "dst")
    if not dst_b:
        raise CryptoValidationError("DST must be non-empty")
    return hash_to_G1(msg, dst_b, hashlib.sha256)


def hash_to_g2(message: bytes, dst: bytes = DST_PEDERSEN_H2) -> Tuple:
    """Map arbitrary message bytes to G2 using IETF hash-to-curve."""
    msg = _ensure_bytes(message, "message")
    dst_b = _ensure_bytes(dst, "dst")
    if not dst_b:
        raise CryptoValidationError("DST must be non-empty")
    return hash_to_G2(msg, dst_b, hashlib.sha256)


def validate_g1_point(pt: object, *, allow_inf: bool = False) -> Tuple:
    """Strictly verify a G1 point is on-curve, in prime-order subgroup r, and non-infinity."""
    if not isinstance(pt, tuple) or len(pt) != 3:
        raise CryptoValidationError("Invalid G1 point representation")
    try:
        if bls.is_inf(pt):
            if not allow_inf:
                raise CryptoValidationError("Point at infinity is rejected in G1")
            return pt
        if not bls.is_on_curve(pt, bls.b):
            raise CryptoValidationError("G1 point is not on BLS12-381 curve")
        if not subgroup_check(pt):
            raise CryptoValidationError("G1 point failed prime-order subgroup check")
        return pt
    except CryptoValidationError:
        raise
    except Exception as exc:
        raise CryptoValidationError(f"G1 point validation failed: {exc}") from exc


def validate_g2_point(pt: object, *, allow_inf: bool = False) -> Tuple:
    """Strictly verify a G2 point is on-curve, in prime-order subgroup r, and non-infinity."""
    if not isinstance(pt, tuple) or len(pt) != 3:
        raise CryptoValidationError("Invalid G2 point representation")
    try:
        if bls.is_inf(pt):
            if not allow_inf:
                raise CryptoValidationError("Point at infinity is rejected in G2")
            return pt
        if not bls.is_on_curve(pt, bls.b2):
            raise CryptoValidationError("G2 point is not on BLS12-381 twist curve")
        if not subgroup_check(pt):
            raise CryptoValidationError("G2 point failed prime-order subgroup check")
        return pt
    except CryptoValidationError:
        raise
    except Exception as exc:
        raise CryptoValidationError(f"G2 point validation failed: {exc}") from exc


def serialize_g1(pt: Tuple, *, allow_inf: bool = False) -> bytes:
    """Compress a validated G1 point to 48 bytes."""
    valid = validate_g1_point(pt, allow_inf=allow_inf)
    return int(compress_G1(valid)).to_bytes(48, "big")


def deserialize_g1(raw: bytes, *, allow_inf: bool = False) -> Tuple:
    """Decompress 48 bytes into a validated G1 point."""
    buf = _ensure_bytes(raw, "g1_bytes", expected_len=48)
    try:
        pt = decompress_G1(G1Compressed(int.from_bytes(buf, "big")))
    except Exception as exc:
        raise CryptoValidationError(f"Invalid compressed G1 point: {exc}") from exc
    return validate_g1_point(pt, allow_inf=allow_inf)


def serialize_g2(pt: Tuple, *, allow_inf: bool = False, skip_subgroup_check: bool = False) -> bytes:
    """Compress a validated G2 point to 96 bytes."""
    if skip_subgroup_check:
        if not isinstance(pt, tuple) or len(pt) != 3:
            raise CryptoValidationError("Invalid G2 point representation")
        if bls.is_inf(pt) and not allow_inf:
            raise CryptoValidationError("Point at infinity is rejected in G2")
        if not bls.is_inf(pt) and not bls.is_on_curve(pt, bls.b2):
            raise CryptoValidationError("G2 point is not on BLS12-381 twist curve")
        valid = pt
    else:
        valid = validate_g2_point(pt, allow_inf=allow_inf)
    z1, z2 = compress_G2(valid)
    return int(z1).to_bytes(48, "big") + int(z2).to_bytes(48, "big")


def deserialize_g2(raw: bytes, *, allow_inf: bool = False) -> Tuple:
    """Decompress 96 bytes into a validated G2 point."""
    buf = _ensure_bytes(raw, "g2_bytes", expected_len=96)
    try:
        z1 = int.from_bytes(buf[:48], "big")
        z2 = int.from_bytes(buf[48:], "big")
        pt = decompress_G2(G2Compressed((z1, z2)))
    except Exception as exc:
        raise CryptoValidationError(f"Invalid compressed G2 point: {exc}") from exc
    return validate_g2_point(pt, allow_inf=allow_inf)


def serialize_fq12(gt: bls.FQ12) -> bytes:
    """Deterministically serialize an FQ12 element (576 bytes)."""
    if not isinstance(gt, bls.FQ12):
        raise CryptoValidationError("Expected FQ12 element")
    return b"".join(int(c).to_bytes(48, "big") for c in gt.coeffs)


def fast_pairing(q: Tuple, p: Tuple) -> bls.FQ12:
    """Compute BLS12-381 pairing e(p, q) using optimized Frobenius final exponentiation."""
    if bls.is_inf(p) or bls.is_inf(q):
        return bls.FQ12.one()
    return final_exponentiate(miller_loop(q, p, final_exponentiate=False))


def verify_pairing_eq(q1: Tuple, p1: Tuple, q2: Tuple, p2: Tuple) -> bool:
    """Verify e(p1, q1) == e(p2, q2) using a single final exponentiation."""
    ml1 = miller_loop(q1, bls.neg(p1), final_exponentiate=False)
    ml2 = miller_loop(q2, p2, final_exponentiate=False)
    return final_exponentiate(ml1 * ml2) == bls.FQ12.one()


def crc16_ccitt(data: bytes) -> int:
    """Compute CRC-16-CCITT (poly 0x1021, init 0xFFFF)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def _eval_poly(coeffs: Sequence[int], x: int) -> int:
    """Evaluate polynomial sum(c_k * x^k) mod CURVE_ORDER using Horner's rule."""
    acc = 0
    for c in reversed(coeffs):
        acc = (acc * x + c) % CURVE_ORDER
    return acc


def _eval_point_commitments(commitments: Sequence[Tuple], x: int) -> Tuple:
    """Evaluate sum(x^k * C_k) in G2 using Horner's rule."""
    acc = bls.Z2
    for c_k in reversed(commitments):
        acc = bls.add(bls.multiply(acc, x % CURVE_ORDER), c_k)
    return acc


def lagrange_coefficient(signer_id: int, signer_ids: Sequence[int]) -> int:
    """Compute Lagrange interpolation coefficient lambda_i(0) mod CURVE_ORDER."""
    if not isinstance(signer_id, int) or isinstance(signer_id, bool) or signer_id <= 0:
        raise InvalidSignerError(f"Invalid signer_id: {signer_id!r}")
    if len(set(signer_ids)) != len(signer_ids):
        raise DuplicateSignerError("Duplicate signer IDs in Lagrange set")
    if signer_id not in signer_ids:
        raise InvalidSignerError(f"signer_id {signer_id} not in active set {signer_ids}")

    num = 1
    den = 1
    for other_id in signer_ids:
        if other_id == signer_id:
            continue
        num = (num * (-other_id)) % CURVE_ORDER
        den = (den * (signer_id - other_id)) % CURVE_ORDER
    if den == 0:
        raise DuplicateSignerError("Zero denominator in Lagrange interpolation")
    return (num * pow(den, -1, CURVE_ORDER)) % CURVE_ORDER


def validate_x25519_shared_secret(shared: bytes) -> bytes:
    """Reject RFC 7748 all-zero low-order shared secrets."""
    raw = _ensure_bytes(shared, "x25519_shared_secret", expected_len=32)
    if hmac.compare_digest(raw, b"\x00" * 32):
        raise CryptoValidationError("Rejected low-order X25519 public key (all-zero shared secret)")
    return raw


# ---------------------------------------------------------------------------
# Canonical Exam / Drand Epoch Messages
# ---------------------------------------------------------------------------


def build_drand_quicknet_message(drand_round: int) -> bytes:
    """Canonical drand quicknet signed message: SHA256(uint64_be(round))."""
    if not isinstance(drand_round, int) or isinstance(drand_round, bool) or drand_round <= 0 or drand_round > 0xFFFFFFFF:
        raise CryptoValidationError(f"drand_round must be in [1, 2^32-1], got {drand_round!r}")
    return hashlib.sha256(drand_round.to_bytes(8, "big")).digest()


def build_trustee_epoch_message(exam_epoch: int, drand_round: int, root_assign: bytes) -> bytes:
    """Canonical trustee release epoch message binding exam, drand round, and Root_assign."""
    if not isinstance(exam_epoch, int) or isinstance(exam_epoch, bool) or exam_epoch <= 0 or exam_epoch > 0xFFFFFFFF:
        raise CryptoValidationError(f"exam_epoch must be in [1, 2^32-1], got {exam_epoch!r}")
    if not isinstance(drand_round, int) or isinstance(drand_round, bool) or drand_round <= 0 or drand_round > 0xFFFFFFFF:
        raise CryptoValidationError(f"drand_round must be in [1, 2^32-1], got {drand_round!r}")
    root = _ensure_bytes(root_assign, "root_assign", expected_len=32)
    return (
        b"GHOST_PAPER_TRUSTEE_EPOCH_V1|"
        + exam_epoch.to_bytes(4, "big")
        + b"|"
        + drand_round.to_bytes(4, "big")
        + b"|"
        + root
    )


# ---------------------------------------------------------------------------
# Pedersen-Feldman Distributed Key Generation (Zero Master Key)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DKGDealerRound1:
    """Public Pedersen polynomial commitments and private peer shares from one dealer."""

    dealer_id: int
    pedersen_commitments: Tuple[Tuple, ...]
    a_shares: Dict[int, int]
    b_shares: Dict[int, int]


@dataclass(frozen=True)
class DKGDealerRound2:
    """Feldman key-extraction commitments + Proof of Possession for qualified dealers."""

    dealer_id: int
    feldman_commitments: Tuple[Tuple, ...]
    pop_signature_g1: Tuple


@dataclass(frozen=True)
class DKGComplaint:
    """Structured verifiable complaint against a misbehaving DKG dealer."""

    accuser_id: int
    dealer_id: int
    phase: str
    reason: str


@dataclass(frozen=True)
class TrusteeShare:
    """One trustee's private threshold signing share and public verification key."""

    trustee_id: int
    secret_share: int
    public_key_g2: Tuple
    threshold: int
    num_trustees: int

    def sign_epoch_point(self, msg_point_g1: Tuple) -> PartialSignature:
        """Compute partial BLS signature sigma_{T,i} = sk_i * M."""
        valid_msg = validate_g1_point(msg_point_g1, allow_inf=False)
        sig_pt = validate_g1_point(bls.multiply(valid_msg, self.secret_share), allow_inf=False)
        return PartialSignature(trustee_id=self.trustee_id, signature_g1=sig_pt)


@dataclass(frozen=True)
class PartialSignature:
    """Partial BLS12-381 signature in G1 from a single trustee."""

    trustee_id: int
    signature_g1: Tuple

    def to_bytes(self) -> bytes:
        return serialize_g1(self.signature_g1)


@dataclass
class DKGResult:
    """Output of a completed Pedersen-Feldman DKG ceremony (no master secret stored)."""

    threshold: int
    num_trustees: int
    qualified_dealers: Tuple[int, ...]
    complaints: Tuple[DKGComplaint, ...]
    joint_public_key_g2: Tuple
    trustee_public_keys: Dict[int, Tuple]
    trustee_shares: Dict[int, TrusteeShare]

    @property
    def joint_public_key_bytes(self) -> bytes:
        return serialize_g2(self.joint_public_key_g2, skip_subgroup_check=True)


class PedersenDKG:
    """Zero-master-key Pedersen-Feldman DKG over BLS12-381 G2/G1."""

    def __init__(self, threshold: int = 3, num_trustees: int = 5) -> None:
        if not isinstance(num_trustees, int) or isinstance(num_trustees, bool) or num_trustees < 1:
            raise DKGConfigError(f"num_trustees must be >= 1, got {num_trustees!r}")
        if not isinstance(threshold, int) or isinstance(threshold, bool) or threshold < 1 or threshold > num_trustees:
            raise DKGConfigError(
                f"threshold must satisfy 1 <= threshold <= num_trustees ({num_trustees}), got {threshold!r}"
            )
        self.threshold = threshold
        self.num_trustees = num_trustees
        self.trustee_ids = tuple(range(1, num_trustees + 1))

    @staticmethod
    def _pop_message_point(dealer_id: int, a0_g2: Tuple) -> Tuple:
        payload = dealer_id.to_bytes(4, "big") + serialize_g2(a0_g2, skip_subgroup_check=True)
        return hash_to_g1(payload, DST_DKG_POP)

    def create_dealer_contributions(
        self,
        dealer_id: int,
    ) -> Tuple[DKGDealerRound1, DKGDealerRound2]:
        """Generate honest Round 1 (Pedersen) and Round 2 (Feldman + PoP) contributions."""
        if dealer_id not in self.trustee_ids:
            raise InvalidSignerError(f"Invalid dealer_id {dealer_id}")

        a_coeffs = [_random_nonzero_scalar() for _ in range(self.threshold)]
        b_coeffs = [_random_nonzero_scalar() for _ in range(self.threshold)]

        pedersen_commits = tuple(
            bls.add(bls.multiply(bls.G2, a_k), bls.multiply(PEDERSEN_H2, b_k))
            for a_k, b_k in zip(a_coeffs, b_coeffs)
        )
        feldman_commits = tuple(bls.multiply(bls.G2, a_k) for a_k in a_coeffs)

        a_shares = {j: _eval_poly(a_coeffs, j) for j in self.trustee_ids}
        b_shares = {j: _eval_poly(b_coeffs, j) for j in self.trustee_ids}

        pop_msg = self._pop_message_point(dealer_id, feldman_commits[0])
        pop_sig = bls.multiply(pop_msg, a_coeffs[0])

        r1 = DKGDealerRound1(
            dealer_id=dealer_id,
            pedersen_commitments=pedersen_commits,
            a_shares=a_shares,
            b_shares=b_shares,
        )
        r2 = DKGDealerRound2(
            dealer_id=dealer_id,
            feldman_commitments=feldman_commits,
            pop_signature_g1=pop_sig,
        )
        return r1, r2

    def execute_ceremony(
        self,
        custom_round1: Optional[Dict[int, DKGDealerRound1]] = None,
        custom_round2: Optional[Dict[int, DKGDealerRound2]] = None,
    ) -> DKGResult:
        """Run full 3-phase Pedersen-Feldman DKG with complaint & disqualification handling."""
        round1_map: Dict[int, DKGDealerRound1] = {}
        round2_map: Dict[int, DKGDealerRound2] = {}

        for i in self.trustee_ids:
            r1_honest, r2_honest = self.create_dealer_contributions(i)
            round1_map[i] = custom_round1[i] if (custom_round1 and i in custom_round1) else r1_honest
            round2_map[i] = custom_round2[i] if (custom_round2 and i in custom_round2) else r2_honest

        complaints: List[DKGComplaint] = []
        qual_phase1: List[int] = []

        for dealer_id in self.trustee_ids:
            r1 = round1_map.get(dealer_id)
            if r1 is None:
                complaints.append(DKGComplaint(0, dealer_id, "round1", "Missing Round 1 contribution"))
                continue
            if len(r1.pedersen_commitments) != self.threshold:
                complaints.append(
                    DKGComplaint(
                        0,
                        dealer_id,
                        "round1",
                        f"Expected {self.threshold} Pedersen commitments, got {len(r1.pedersen_commitments)}",
                    )
                )
                continue

            try:
                is_custom_r1 = custom_round1 is not None and dealer_id in custom_round1
                validated_ped = []
                for c in r1.pedersen_commitments:
                    if bls.is_inf(c) or not bls.is_on_curve(c, bls.b2):
                        raise CryptoValidationError("Pedersen commitment invalid or infinity")
                    if is_custom_r1 and not subgroup_check(c):
                        raise CryptoValidationError("Custom Pedersen commitment failed subgroup check")
                    validated_ped.append(c)
            except CryptoValidationError as exc:
                complaints.append(DKGComplaint(0, dealer_id, "round1", f"Invalid Pedersen commitment: {exc}"))
                continue

            dealer_ok = True
            for peer_id in self.trustee_ids:
                s_a = r1.a_shares.get(peer_id)
                s_b = r1.b_shares.get(peer_id)
                if (
                    not isinstance(s_a, int)
                    or isinstance(s_a, bool)
                    or not isinstance(s_b, int)
                    or isinstance(s_b, bool)
                    or not (0 < s_a < CURVE_ORDER)
                    or not (0 < s_b < CURVE_ORDER)
                ):
                    complaints.append(
                        DKGComplaint(peer_id, dealer_id, "round1", "Missing, zero, or non-canonical share")
                    )
                    dealer_ok = False
                    break
                lhs = bls.add(
                    bls.multiply(bls.G2, s_a % CURVE_ORDER),
                    bls.multiply(PEDERSEN_H2, s_b % CURVE_ORDER),
                )
                rhs = _eval_point_commitments(validated_ped, peer_id)
                if not bls.eq(lhs, rhs):
                    complaints.append(
                        DKGComplaint(peer_id, dealer_id, "round1", "Pedersen share verification failed")
                    )
                    dealer_ok = False
                    break

            if dealer_ok:
                qual_phase1.append(dealer_id)

        qual_final: List[int] = []
        for dealer_id in qual_phase1:
            r1 = round1_map[dealer_id]
            r2 = round2_map.get(dealer_id)
            if r2 is None or len(r2.feldman_commitments) != self.threshold:
                complaints.append(DKGComplaint(0, dealer_id, "round2", "Missing or wrong-degree Feldman commitments"))
                continue

            try:
                is_custom_r2 = custom_round2 is not None and dealer_id in custom_round2
                validated_feld = []
                for c in r2.feldman_commitments:
                    if bls.is_inf(c) or not bls.is_on_curve(c, bls.b2):
                        raise CryptoValidationError("Feldman commitment invalid or infinity")
                    if is_custom_r2 and not subgroup_check(c):
                        raise CryptoValidationError("Custom Feldman commitment failed subgroup check")
                    validated_feld.append(c)
                pop_sig = validate_g1_point(r2.pop_signature_g1, allow_inf=False)
                pop_msg = self._pop_message_point(dealer_id, validated_feld[0])
                if not verify_pairing_eq(bls.G2, pop_sig, validated_feld[0], pop_msg):
                    complaints.append(DKGComplaint(0, dealer_id, "round2", "Invalid Proof-of-Possession"))
                    continue
            except CryptoValidationError as exc:
                complaints.append(DKGComplaint(0, dealer_id, "round2", f"Invalid Round 2 point: {exc}"))
                continue

            feld_ok = True
            for peer_id in self.trustee_ids:
                s_a = r1.a_shares[peer_id] % CURVE_ORDER
                lhs = bls.multiply(bls.G2, s_a)
                rhs = _eval_point_commitments(validated_feld, peer_id)
                if not bls.eq(lhs, rhs):
                    complaints.append(
                        DKGComplaint(peer_id, dealer_id, "round2", "Feldman share mismatch vs commitment")
                    )
                    feld_ok = False
                    break

            if feld_ok:
                qual_final.append(dealer_id)

        if len(qual_final) < self.threshold:
            raise DKGQuorumAbortedError(
                f"DKG aborted: only {len(qual_final)} qualified dealers (< threshold {self.threshold})"
            )

        joint_pk = bls.Z2
        for dealer_id in qual_final:
            joint_pk = bls.add(joint_pk, round2_map[dealer_id].feldman_commitments[0])
        joint_pk = validate_g2_point(joint_pk, allow_inf=False)

        trustee_pks: Dict[int, Tuple] = {}
        trustee_shares: Dict[int, TrusteeShare] = {}
        for j in self.trustee_ids:
            sk_j = sum(round1_map[d].a_shares[j] for d in qual_final) % CURVE_ORDER
            if sk_j == 0:
                raise DKGQuorumAbortedError(f"Degenerate zero secret share derived for trustee {j}")
            pk_j = bls.Z2
            for d in qual_final:
                pk_j = bls.add(pk_j, _eval_point_commitments(round2_map[d].feldman_commitments, j))
            pk_j = validate_g2_point(pk_j, allow_inf=False)
            trustee_pks[j] = pk_j
            trustee_shares[j] = TrusteeShare(
                trustee_id=j,
                secret_share=sk_j,
                public_key_g2=pk_j,
                threshold=self.threshold,
                num_trustees=self.num_trustees,
            )

        return DKGResult(
            threshold=self.threshold,
            num_trustees=self.num_trustees,
            qualified_dealers=tuple(qual_final),
            complaints=tuple(complaints),
            joint_public_key_g2=joint_pk,
            trustee_public_keys=trustee_pks,
            trustee_shares=trustee_shares,
        )


# ---------------------------------------------------------------------------
# Threshold BLS12-381 Verification & Lagrange Aggregation
# ---------------------------------------------------------------------------


def verify_bls_signature(
    public_key_g2: Tuple,
    msg_point_g1: Tuple,
    signature_g1: Tuple,
    *,
    trust_pk: bool = False,
    trust_msg: bool = False,
) -> bool:
    """Verify e(signature_g1, G2) == e(msg_point_g1, public_key_g2)."""
    try:
        pk = public_key_g2 if trust_pk else validate_g2_point(public_key_g2, allow_inf=False)
        msg = msg_point_g1 if trust_msg else validate_g1_point(msg_point_g1, allow_inf=False)
        sig = validate_g1_point(signature_g1, allow_inf=False)
    except CryptoValidationError:
        return False
    return verify_pairing_eq(bls.G2, sig, pk, msg)


def aggregate_partial_signatures(
    partials: Sequence[PartialSignature],
    *,
    msg_point_g1: Tuple,
    trustee_public_keys: Dict[int, Tuple],
    joint_public_key_g2: Tuple,
    threshold: int,
    num_trustees: int,
    recover_from_bad_shares: bool = False,
) -> Tuple[Tuple, Tuple[int, ...], Tuple[int, ...]]:
    """Verify & Lagrange-aggregate >= t partial BLS12-381 G1 signatures."""
    valid_msg = validate_g1_point(msg_point_g1, allow_inf=False)
    if bls.is_inf(joint_public_key_g2) or not bls.is_on_curve(joint_public_key_g2, bls.b2):
        raise CryptoValidationError("Invalid joint_public_key_g2")
    joint_pk = joint_public_key_g2
    if threshold < 1 or threshold > num_trustees:
        raise DKGConfigError(f"Invalid threshold {threshold}/{num_trustees}")
    if not partials:
        raise InsufficientQuorumError("No partial signatures supplied")

    seen_ids: set[int] = set()
    validated_inputs: List[PartialSignature] = []
    for p in partials:
        if not isinstance(p, PartialSignature):
            raise CryptoValidationError(f"Expected PartialSignature, got {type(p).__name__}")
        tid = p.trustee_id
        if not isinstance(tid, int) or isinstance(tid, bool) or tid < 1 or tid > num_trustees:
            raise InvalidSignerError(f"Trustee ID {tid!r} out of range [1, {num_trustees}]")
        if tid in seen_ids:
            raise DuplicateSignerError(f"Duplicate partial signature from trustee {tid}")
        if tid not in trustee_public_keys:
            raise InvalidSignerError(f"No public key registered for trustee {tid}")
        validate_g1_point(p.signature_g1, allow_inf=False)
        seen_ids.add(tid)
        validated_inputs.append(p)

    if len(validated_inputs) < threshold:
        raise InsufficientQuorumError(
            f"Received {len(validated_inputs)} partial signatures, need >= {threshold}"
        )

    active_ids = [p.trustee_id for p in validated_inputs]
    agg_sig = bls.Z1
    for p in validated_inputs:
        lam = lagrange_coefficient(p.trustee_id, active_ids)
        agg_sig = bls.add(agg_sig, bls.multiply(p.signature_g1, lam))

    if not bls.is_inf(agg_sig) and verify_bls_signature(
        joint_pk, valid_msg, agg_sig, trust_pk=True, trust_msg=True
    ):
        return agg_sig, tuple(active_ids), ()

    valid_partials: List[PartialSignature] = []
    rejected_ids: List[int] = []
    for p in validated_inputs:
        pk_j = trustee_public_keys[p.trustee_id]
        if verify_bls_signature(pk_j, valid_msg, p.signature_g1, trust_pk=True, trust_msg=True):
            valid_partials.append(p)
        else:
            if not recover_from_bad_shares:
                raise GateTwoPairingError(f"Invalid partial signature from trustee {p.trustee_id}")
            rejected_ids.append(p.trustee_id)

    if len(valid_partials) < threshold:
        raise InsufficientQuorumError(
            f"Only {len(valid_partials)} valid partial signatures after filtering rogue shares "
            f"(rejected={rejected_ids}, need >= {threshold})"
        )

    rec_ids = [p.trustee_id for p in valid_partials]
    rec_sig = bls.Z1
    for p in valid_partials:
        lam = lagrange_coefficient(p.trustee_id, rec_ids)
        rec_sig = bls.add(rec_sig, bls.multiply(p.signature_g1, lam))

    rec_sig = validate_g1_point(rec_sig, allow_inf=False)
    if not verify_bls_signature(joint_pk, valid_msg, rec_sig, trust_pk=True, trust_msg=True):
        raise GateTwoPairingError("Aggregated threshold signature failed joint public key pairing")

    return rec_sig, tuple(rec_ids), tuple(rejected_ids)


# ---------------------------------------------------------------------------
# Drand Quicknet Beacon Simulator (Timelock Component)
# ---------------------------------------------------------------------------


class DrandQuicknetBeacon:
    """Verifiable BLS12-381 drand quicknet beacon (G1 signatures, G2 master PK)."""

    def __init__(self, secret_scalar: Optional[int] = None) -> None:
        self._sk = secret_scalar if secret_scalar is not None else _random_nonzero_scalar()
        if not (1 <= self._sk < CURVE_ORDER):
            raise CryptoValidationError("Drand secret scalar must be in [1, r-1]")
        self.public_key_g2 = validate_g2_point(bls.multiply(bls.G2, self._sk), allow_inf=False)

    @property
    def public_key_bytes(self) -> bytes:
        return serialize_g2(self.public_key_g2, skip_subgroup_check=True)

    @staticmethod
    def round_message_point(drand_round: int) -> Tuple:
        return hash_to_g1(build_drand_quicknet_message(drand_round), DST_DRAND_QUICKNET)

    def sign_round(self, drand_round: int) -> Tuple:
        msg_pt = self.round_message_point(drand_round)
        return validate_g1_point(bls.multiply(msg_pt, self._sk), allow_inf=False)

    def verify_round_signature(self, drand_round: int, sig_g1: Tuple) -> bool:
        return verify_bls_signature(self.public_key_g2, self.round_message_point(drand_round), sig_g1)


# ---------------------------------------------------------------------------
# Signature-Based Witness Encryption (Dual-Quorum & Threshold-Only)
# ---------------------------------------------------------------------------


class PolicyMode(str, Enum):
    THRESHOLD_ONLY = "threshold_only"
    DUAL_QUORUM = "dual_quorum"


@dataclass(frozen=True)
class WitnessPolicy:
    """Public verification & witness encryption policy."""

    mode: PolicyMode
    exam_epoch: int
    drand_round: int
    pk_trustees_g2: Tuple
    msg_trustees_g1: Tuple
    pk_drand_g2: Optional[Tuple] = None
    msg_drand_g1: Optional[Tuple] = None
    root_assign: Optional[bytes] = None
    _cached_target_base: Optional[bls.FQ12] = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        validate_g2_point(self.pk_trustees_g2, allow_inf=False)
        validate_g1_point(self.msg_trustees_g1, allow_inf=False)
        if (
            not isinstance(self.exam_epoch, int)
            or isinstance(self.exam_epoch, bool)
            or self.exam_epoch <= 0
            or self.exam_epoch > 0xFFFFFFFF
        ):
            raise CryptoValidationError("Invalid exam_epoch")
        if isinstance(self.drand_round, bool) or not isinstance(self.drand_round, int):
            raise CryptoValidationError("Invalid drand_round")
        if self.mode == PolicyMode.DUAL_QUORUM:
            if self.pk_drand_g2 is None or self.msg_drand_g1 is None:
                raise CryptoValidationError("DUAL_QUORUM policy requires pk_drand_g2 and msg_drand_g1")
            validate_g2_point(self.pk_drand_g2, allow_inf=False)
            validate_g1_point(self.msg_drand_g1, allow_inf=False)
            if self.drand_round <= 0 or self.drand_round > 0xFFFFFFFF:
                raise CryptoValidationError("Invalid drand_round for DUAL_QUORUM")
        elif self.mode == PolicyMode.THRESHOLD_ONLY:
            if self.drand_round < 0 or self.drand_round > 0xFFFFFFFF:
                raise CryptoValidationError("Invalid drand_round")

    @classmethod
    def dual_quorum(
        cls,
        *,
        exam_epoch: int,
        drand_round: int,
        root_assign: bytes,
        pk_drand_g2: Tuple,
        pk_trustees_g2: Tuple,
    ) -> WitnessPolicy:
        msg_d = DrandQuicknetBeacon.round_message_point(drand_round)
        msg_t = hash_to_g1(
            build_trustee_epoch_message(exam_epoch, drand_round, root_assign),
            DST_TRUSTEE_EPOCH,
        )
        return cls(
            mode=PolicyMode.DUAL_QUORUM,
            exam_epoch=exam_epoch,
            drand_round=drand_round,
            pk_trustees_g2=pk_trustees_g2,
            msg_trustees_g1=msg_t,
            pk_drand_g2=pk_drand_g2,
            msg_drand_g1=msg_d,
            root_assign=bytes(root_assign),
        )

    @classmethod
    def threshold_only(
        cls,
        *,
        exam_epoch: int,
        message: bytes,
        pk_trustees_g2: Tuple,
        drand_round: int = 0,
    ) -> WitnessPolicy:
        msg_t = hash_to_g1(message, DST_TRUSTEE_EPOCH)
        return cls(
            mode=PolicyMode.THRESHOLD_ONLY,
            exam_epoch=exam_epoch,
            drand_round=drand_round,
            pk_trustees_g2=pk_trustees_g2,
            msg_trustees_g1=msg_t,
        )

    def pairing_target_base(self) -> bls.FQ12:
        """Compute W_base = e(M_T, PK_T) [* e(M_D, PK_D)] in GT (cached)."""
        if self._cached_target_base is not None:
            return self._cached_target_base
        ml = miller_loop(self.pk_trustees_g2, self.msg_trustees_g1, final_exponentiate=False)
        if self.mode == PolicyMode.DUAL_QUORUM:
            ml = ml * miller_loop(self.pk_drand_g2, self.msg_drand_g1, final_exponentiate=False)
        base = final_exponentiate(ml)
        object.__setattr__(self, "_cached_target_base", base)
        return base

    def verify_witness_signature(self, sigma_g1: Tuple) -> bool:
        """Verify collapsed or threshold signature against the policy pairing target."""
        try:
            sig = validate_g1_point(sigma_g1, allow_inf=False)
        except CryptoValidationError:
            return False
        lhs = fast_pairing(bls.G2, sig)
        rhs = self.pairing_target_base()
        return lhs == rhs

    def context_aad(self, extra_aad: bytes = b"") -> bytes:
        """Canonical authenticated data binding ciphertext to this exact witness policy."""
        parts = [
            b"GHOST_SBWE_V1",
            self.mode.value.encode("ascii"),
            self.exam_epoch.to_bytes(4, "big"),
            self.drand_round.to_bytes(4, "big"),
            serialize_g2(self.pk_trustees_g2, skip_subgroup_check=True),
            serialize_g1(self.msg_trustees_g1),
        ]
        if self.mode == PolicyMode.DUAL_QUORUM:
            assert self.pk_drand_g2 is not None and self.msg_drand_g1 is not None
            parts.append(serialize_g2(self.pk_drand_g2, skip_subgroup_check=True))
            parts.append(serialize_g1(self.msg_drand_g1))
        if extra_aad:
            parts.append(hashlib.sha256(extra_aad).digest())
        return hashlib.sha256(b"|".join(parts)).digest()


def collapse_dual_quorum_signature(
    *,
    policy: WitnessPolicy,
    sigma_drand_g1: Tuple,
    sigma_trustees_g1: Tuple,
) -> Tuple:
    """Homomorphically add sigma_D + sigma_T into one 48-byte G1 point and verify both."""
    if policy.mode != PolicyMode.DUAL_QUORUM:
        raise CryptoValidationError("Homomorphic collapse requires DUAL_QUORUM policy")

    sig_d = validate_g1_point(sigma_drand_g1, allow_inf=False)
    sig_t = validate_g1_point(sigma_trustees_g1, allow_inf=False)

    assert policy.pk_drand_g2 is not None and policy.msg_drand_g1 is not None
    if not verify_bls_signature(policy.pk_drand_g2, policy.msg_drand_g1, sig_d, trust_pk=True, trust_msg=True):
        raise GateTwoPairingError("Drand quicknet signature failed verification")
    if not verify_bls_signature(policy.pk_trustees_g2, policy.msg_trustees_g1, sig_t, trust_pk=True, trust_msg=True):
        raise GateTwoPairingError("Trustee threshold signature failed verification")

    sigma_comb = validate_g1_point(bls.add(sig_d, sig_t), allow_inf=False)
    if not policy.verify_witness_signature(sigma_comb):
        raise GateTwoPairingError("Collapsed signature failed dual-quorum pairing invariant")
    return sigma_comb


@dataclass(frozen=True)
class WitnessCiphertext:
    """Signature-Based Witness Encryption ciphertext (zero secrets required to create)."""

    u_g2_bytes: bytes
    nonce: bytes
    ciphertext: bytes
    aad_hash: bytes
    ephemeral_x25519_pk: Optional[bytes] = None


@dataclass(frozen=True)
class CentrePrestagedBundle:
    """Pre-staged offline bundle stored on an exam centre PC before exam day."""

    centre_id: int
    exam_epoch: int
    drand_round: int
    centre_x25519_pk: bytes
    pin_salt: bytes
    pin_nonce: bytes
    encrypted_x25519_sk: bytes
    witness_ct: WitnessCiphertext

    def to_json(self) -> str:
        payload = {
            "centre_id": self.centre_id,
            "exam_epoch": self.exam_epoch,
            "drand_round": self.drand_round,
            "centre_x25519_pk": self.centre_x25519_pk.hex(),
            "pin_salt": self.pin_salt.hex(),
            "pin_nonce": self.pin_nonce.hex(),
            "encrypted_x25519_sk": self.encrypted_x25519_sk.hex(),
            "witness_ct": {
                "u_g2_bytes": self.witness_ct.u_g2_bytes.hex(),
                "nonce": self.witness_ct.nonce.hex(),
                "ciphertext": self.witness_ct.ciphertext.hex(),
                "aad_hash": self.witness_ct.aad_hash.hex(),
                "ephemeral_x25519_pk": (
                    self.witness_ct.ephemeral_x25519_pk.hex()
                    if self.witness_ct.ephemeral_x25519_pk is not None
                    else None
                ),
            },
        }
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _derive_witness_key(fq12_elem: bls.FQ12, aad: bytes) -> bytes:
    ikm = serialize_fq12(fq12_elem)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"GHOST_PAPER_SBWE_SALT_V1",
        info=b"GHOST_PAPER_WITNESS_KEY|" + aad,
    ).derive(ikm)


def _derive_hybrid_key(witness_key: bytes, x25519_shared: Optional[bytes], aad: bytes) -> bytes:
    if x25519_shared is None:
        return witness_key
    valid_shared = validate_x25519_shared_secret(x25519_shared)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"GHOST_PAPER_HYBRID_SALT_V1",
        info=b"GHOST_PAPER_HYBRID_KEY|" + aad,
    ).derive(witness_key + valid_shared)


def derive_hardware_dual_pin_key(
    *,
    hardware_id: str,
    superintendent_pin: str,
    observer_pin: str,
    salt: bytes,
) -> bytes:
    """Derive 32B Scrypt key using length-prefixed domain separation over hardware + dual PINs."""
    hw = _resolve_hardware_id(hardware_id)
    p1, p2 = _validate_dual_pins(superintendent_pin, observer_pin)
    salt_bytes = _ensure_bytes(salt, "pin_salt", expected_len=16)

    hw_b = hw.encode("utf-8")
    p1_b = p1.encode("utf-8")
    p2_b = p2.encode("utf-8")
    domain_material = (
        b"GHOST_PAPER_HW_DUAL_PIN_V2|"
        + f"{len(hw_b)}:".encode("ascii")
        + hw_b
        + b"|"
        + f"{len(p1_b)}:".encode("ascii")
        + p1_b
        + b"|"
        + f"{len(p2_b)}:".encode("ascii")
        + p2_b
    )
    kdf = Scrypt(
        salt=salt_bytes,
        length=32,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
    )
    return kdf.derive(domain_material)


def _build_centre_key_aad(centre_id: int, centre_x25519_pk: bytes, hardware_id: str) -> bytes:
    hw_b = hardware_id.encode("utf-8")
    return (
        b"GHOST_CENTRE_KEY_V2|"
        + centre_id.to_bytes(4, "big")
        + b"|"
        + centre_x25519_pk
        + b"|"
        + f"{len(hw_b)}:".encode("ascii")
        + hw_b
    )


def encrypt_under_witness(
    *,
    policy: WitnessPolicy,
    plaintext: bytes,
    centre_x25519_pk_bytes: Optional[bytes] = None,
    extra_aad: bytes = b"",
    precomputed_target_base: Optional[bls.FQ12] = None,
) -> WitnessCiphertext:
    """Encrypt plaintext under a BLS12-381 witness policy (+ optional X25519 centre PK)."""
    pt = _ensure_bytes(plaintext, "plaintext")
    aad = policy.context_aad(extra_aad)
    target_base = precomputed_target_base if precomputed_target_base is not None else policy.pairing_target_base()

    r = _random_nonzero_scalar()
    u_g2 = bls.multiply(bls.G2, r)
    u_g2_bytes = serialize_g2(u_g2, allow_inf=False, skip_subgroup_check=True)
    w_gt = target_base ** r
    witness_key = _derive_witness_key(w_gt, aad)

    eph_pk_bytes: Optional[bytes] = None
    x25519_shared: Optional[bytes] = None
    if centre_x25519_pk_bytes is not None:
        pk_raw = _ensure_bytes(centre_x25519_pk_bytes, "centre_x25519_pk", expected_len=32)
        try:
            centre_pk = x25519.X25519PublicKey.from_public_bytes(pk_raw)
            eph_sk = x25519.X25519PrivateKey.generate()
            eph_pk_bytes = eph_sk.public_key().public_bytes(
                serialization.Encoding.Raw,
                serialization.PublicFormat.Raw,
            )
            x25519_shared = validate_x25519_shared_secret(eph_sk.exchange(centre_pk))
        except CryptoValidationError:
            raise
        except Exception as exc:
            raise CryptoValidationError(f"Invalid centre X25519 public key: {exc}") from exc

    aes_key = _derive_hybrid_key(witness_key, x25519_shared, aad)
    nonce = os.urandom(12)
    ct = AESGCM(aes_key).encrypt(nonce, pt, aad)
    return WitnessCiphertext(
        u_g2_bytes=u_g2_bytes,
        nonce=nonce,
        ciphertext=ct,
        aad_hash=aad,
        ephemeral_x25519_pk=eph_pk_bytes,
    )


def decrypt_under_witness(
    *,
    policy: WitnessPolicy,
    witness_ct: WitnessCiphertext,
    sigma_g1: Tuple,
    centre_x25519_sk: Optional[x25519.X25519PrivateKey] = None,
    extra_aad: bytes = b"",
) -> bytes:
    """Decrypt a WitnessCiphertext using a valid witness signature (+ optional X25519 SK)."""
    if not policy.verify_witness_signature(sigma_g1):
        raise GateTwoPairingError("Witness signature failed pairing verification against policy")

    expected_aad = policy.context_aad(extra_aad)
    if not hmac.compare_digest(witness_ct.aad_hash, expected_aad):
        raise DecryptionError("Ciphertext policy/context AAD mismatch (possible replay or wrong exam)")

    u_g2 = deserialize_g2(witness_ct.u_g2_bytes, allow_inf=False)
    nonce = _ensure_bytes(witness_ct.nonce, "nonce", expected_len=12)
    ct = _ensure_bytes(witness_ct.ciphertext, "ciphertext")
    if len(ct) < 16:
        raise DecryptionError("Ciphertext shorter than 16-byte GCM tag")

    w_gt = fast_pairing(u_g2, validate_g1_point(sigma_g1, allow_inf=False))
    witness_key = _derive_witness_key(w_gt, expected_aad)

    x25519_shared: Optional[bytes] = None
    if witness_ct.ephemeral_x25519_pk is not None:
        if centre_x25519_sk is None:
            raise DecryptionError("Centre X25519 private key is required to decrypt hybrid bundle")
        eph_raw = _ensure_bytes(witness_ct.ephemeral_x25519_pk, "ephemeral_x25519_pk", expected_len=32)
        try:
            eph_pk = x25519.X25519PublicKey.from_public_bytes(eph_raw)
            x25519_shared = validate_x25519_shared_secret(centre_x25519_sk.exchange(eph_pk))
        except CryptoValidationError:
            raise
        except Exception as exc:
            raise CryptoValidationError(f"Invalid or low-order X25519 ephemeral key: {exc}") from exc
    elif centre_x25519_sk is not None:
        raise DecryptionError("Unexpected centre X25519 key provided for witness-only ciphertext")

    aes_key = _derive_hybrid_key(witness_key, x25519_shared, expected_aad)
    try:
        return AESGCM(aes_key).decrypt(nonce, ct, expected_aad)
    except InvalidTag as exc:
        raise DecryptionError("AEAD tag verification failed (tampered ciphertext or wrong key)") from exc


def prestage_centre_bundle(
    *,
    centre_id: int,
    superintendent_pin: str,
    observer_pin: str,
    policy: WitnessPolicy,
    paper_payload: bytes,
    hardware_id: Optional[str] = None,
    precomputed_target_base: Optional[bls.FQ12] = None,
) -> CentrePrestagedBundle:
    """Create a pre-staged centre bundle bound to hardware UUID + dual PINs + Witness Encryption."""
    if not isinstance(centre_id, int) or isinstance(centre_id, bool) or centre_id < 1:
        raise CryptoValidationError(f"centre_id must be positive int, got {centre_id!r}")
    p1, p2 = _validate_dual_pins(superintendent_pin, observer_pin)
    resolved_hw = _resolve_hardware_id(hardware_id)

    sk = x25519.X25519PrivateKey.generate()
    sk_raw = sk.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    pk_raw = sk.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )

    pin_salt = os.urandom(16)
    pin_nonce = os.urandom(12)
    wrap_key = derive_hardware_dual_pin_key(
        hardware_id=resolved_hw,
        superintendent_pin=p1,
        observer_pin=p2,
        salt=pin_salt,
    )
    pin_aad = _build_centre_key_aad(centre_id, pk_raw, resolved_hw)
    enc_sk = AESGCM(wrap_key).encrypt(pin_nonce, sk_raw, pin_aad)

    centre_aad = b"CENTRE_ID=" + centre_id.to_bytes(4, "big")
    witness_ct = encrypt_under_witness(
        policy=policy,
        plaintext=paper_payload,
        centre_x25519_pk_bytes=pk_raw,
        extra_aad=centre_aad,
        precomputed_target_base=precomputed_target_base,
    )

    return CentrePrestagedBundle(
        centre_id=centre_id,
        exam_epoch=policy.exam_epoch,
        drand_round=policy.drand_round,
        centre_x25519_pk=pk_raw,
        pin_salt=pin_salt,
        pin_nonce=pin_nonce,
        encrypted_x25519_sk=enc_sk,
        witness_ct=witness_ct,
    )


# ---------------------------------------------------------------------------
# <=200-Byte Offline Protocol: 64B Binary Core + RS(96, 64) Self-Healing
# ---------------------------------------------------------------------------

_RS_CODEC = RSCodec(RS_PARITY_BYTES)


@dataclass(frozen=True)
class DecodedCorePacket:
    """Parsed 64-byte binary core release packet."""

    version: int
    mode: PolicyMode
    signer_bitmap: int
    exam_epoch: int
    drand_round: int
    threshold: int
    signer_count: int
    sigma_bytes: bytes
    sigma_g1: Tuple
    crc16: int
    errors_corrected: int = 0
    corrected_positions: Tuple[int, ...] = ()

    @property
    def signer_ids(self) -> Tuple[int, ...]:
        return tuple(i + 1 for i in range(5) if (self.signer_bitmap >> i) & 1)


class OfflinePacketCodec:
    """Encodes/decodes 64B core + 96B RS(96,64) release packets (<= 200 bytes)."""

    CORE_STRUCT = struct.Struct(">2sBBIIBB48sH")

    @classmethod
    def encode_core(
        cls,
        *,
        mode: PolicyMode,
        signer_ids: Sequence[int],
        exam_epoch: int,
        drand_round: int,
        threshold: int,
        sigma_g1: Tuple,
    ) -> bytes:
        if cls.CORE_STRUCT.size != CORE_PACKET_BYTES:
            raise AssertionError(f"CORE_STRUCT must be {CORE_PACKET_BYTES}B, got {cls.CORE_STRUCT.size}B")

        if not signer_ids:
            raise InsufficientQuorumError("signer_ids cannot be empty")
        if len(set(signer_ids)) != len(signer_ids):
            raise DuplicateSignerError("Duplicate signer_ids in packet encoding")

        bitmap = 0
        for sid in signer_ids:
            if not isinstance(sid, int) or isinstance(sid, bool) or sid < 1 or sid > 5:
                raise InvalidSignerError(f"Offline 5-bit signer bitmap supports IDs 1..5, got {sid!r}")
            bitmap |= 1 << (sid - 1)

        if len(signer_ids) < threshold:
            raise InsufficientQuorumError("signer_ids count below threshold")

        mode_bit = 1 if mode == PolicyMode.DUAL_QUORUM else 0
        flags = mode_bit | ((bitmap & 0x1F) << 1)
        sigma_bytes = serialize_g1(sigma_g1, allow_inf=False)

        header_body = struct.pack(
            ">2sBBIIBB48s",
            PACKET_MAGIC,
            PACKET_VERSION,
            flags,
            exam_epoch,
            drand_round,
            threshold,
            len(signer_ids),
            sigma_bytes,
        )
        crc = crc16_ccitt(header_body)
        core = header_body + struct.pack(">H", crc)
        assert len(core) == CORE_PACKET_BYTES
        return core

    @classmethod
    def encode_rs96(
        cls,
        *,
        mode: PolicyMode,
        signer_ids: Sequence[int],
        exam_epoch: int,
        drand_round: int,
        threshold: int,
        sigma_g1: Tuple,
    ) -> bytes:
        """Encode 64B core into a 96-byte RS(96,64) packet (strictly <= 200 bytes)."""
        core = cls.encode_core(
            mode=mode,
            signer_ids=signer_ids,
            exam_epoch=exam_epoch,
            drand_round=drand_round,
            threshold=threshold,
            sigma_g1=sigma_g1,
        )
        packet = bytes(_RS_CODEC.encode(core))
        if len(packet) != RS_TOTAL_BYTES or len(packet) > MAX_OFFLINE_PAYLOAD_BYTES:
            raise AssertionError(f"Packet length violation: {len(packet)}")
        return packet

    @classmethod
    def decode_rs96_two_gate(
        cls,
        packet: bytes,
        *,
        policy: WitnessPolicy,
    ) -> DecodedCorePacket:
        """Run Gate 0 (RS(96,64)), Gate 1 (CRC-16 + Header), and Gate 2 (BLS Pairing)."""
        if not isinstance(packet, (bytes, bytearray, memoryview)):
            raise GateZeroPacketError("Offline packet must be bytes-like")
        raw = bytes(packet)
        if len(raw) > MAX_OFFLINE_PAYLOAD_BYTES:
            raise GateZeroPacketError(
                f"Packet exceeds {MAX_OFFLINE_PAYLOAD_BYTES}-byte offline ceiling ({len(raw)}B)"
            )
        if len(raw) != RS_TOTAL_BYTES:
            raise GateZeroPacketError(
                f"Expected {RS_TOTAL_BYTES}-byte RS(96,64) packet, got {len(raw)} bytes"
            )

        try:
            decoded_msg, _decoded_full, err_pos = _RS_CODEC.decode(raw)
        except ReedSolomonError as exc:
            raise GateZeroPacketError(
                f"Reed-Solomon RS(96,64) uncorrectable (> {RS_MAX_CORRECTABLE_BYTES} corrupted bytes): {exc}"
            ) from exc

        core = bytes(decoded_msg)
        if len(core) != CORE_PACKET_BYTES:
            raise GateZeroPacketError(f"Decoded core must be {CORE_PACKET_BYTES}B, got {len(core)}B")

        magic, version, flags, exam_epoch, drand_round, threshold, signer_count, sigma_bytes, rx_crc = (
            cls.CORE_STRUCT.unpack(core)
        )
        if magic != PACKET_MAGIC:
            raise GateOneCRCError(f"Invalid packet magic {magic!r}")
        if version != PACKET_VERSION:
            raise GateOneCRCError(f"Unsupported packet version {version}")
        if flags & 0xC0:
            raise GateOneCRCError("Non-zero reserved flag bits in packet header")

        computed_crc = crc16_ccitt(core[:-2])
        if not hmac.compare_digest(rx_crc.to_bytes(2, "big"), computed_crc.to_bytes(2, "big")):
            raise GateOneCRCError(f"CRC-16 mismatch: expected 0x{computed_crc:04x}, got 0x{rx_crc:04x}")

        mode = PolicyMode.DUAL_QUORUM if (flags & 0x01) else PolicyMode.THRESHOLD_ONLY
        if mode != policy.mode:
            raise GateOneCRCError(f"Packet mode {mode.value} does not match policy {policy.mode.value}")
        if exam_epoch != policy.exam_epoch or drand_round != policy.drand_round:
            raise GateOneCRCError(
                f"Epoch/round mismatch: packet=({exam_epoch},{drand_round}) vs policy=({policy.exam_epoch},{policy.drand_round})"
            )

        signer_bitmap = (flags >> 1) & 0x1F
        active_count = bin(signer_bitmap).count("1")
        if threshold < 1 or signer_count != active_count or active_count < threshold:
            raise GateOneCRCError("Invalid quorum bitmap/count metadata in packet")

        try:
            sigma_g1 = deserialize_g1(sigma_bytes, allow_inf=False)
        except CryptoValidationError as exc:
            raise GateTwoPairingError(f"Invalid G1 signature point in packet: {exc}") from exc

        if not policy.verify_witness_signature(sigma_g1):
            raise GateTwoPairingError("BLS12-381 pairing verification failed (forged or mismatched release)")

        return DecodedCorePacket(
            version=version,
            mode=mode,
            signer_bitmap=signer_bitmap,
            exam_epoch=exam_epoch,
            drand_round=drand_round,
            threshold=threshold,
            signer_count=signer_count,
            sigma_bytes=sigma_bytes,
            sigma_g1=sigma_g1,
            crc16=rx_crc,
            errors_corrected=len(err_pos),
            corrected_positions=tuple(int(i) for i in err_pos),
        )


def corrupt_packet_bytes(packet: bytes, positions: Iterable[int], *, seed: int = 42) -> bytes:
    """Deterministically flip bytes at given indices for RS(96,64) resilience testing."""
    buf = bytearray(_ensure_bytes(packet, "packet"))
    for idx, pos in enumerate(positions):
        if pos < 0 or pos >= len(buf):
            raise ValueError(f"Corruption index {pos} out of bounds [0, {len(buf)-1}]")
        delta = ((seed + idx * 73 + 17) % 255) + 1
        buf[pos] ^= delta
    return bytes(buf)


# ---------------------------------------------------------------------------
# Offline / Airplane-Mode Client (Two-Gate Pre-PIN Verification)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OfflineUnlockReport:
    """Detailed audit report from an offline centre unlock attempt."""

    centre_id: int
    hardware_id: str
    gate0_rs_ok: bool
    gate1_crc_ok: bool
    gate2_bls_pairing_ok: bool
    errors_corrected: int
    dual_pin_checked: bool
    unlocked: bool
    remaining_pin_attempts: int
    plaintext: bytes


class OfflineCentreClient:
    """Simulates an air-gapped / airplane-mode exam centre unlock terminal."""

    def __init__(
        self,
        *,
        bundle: CentrePrestagedBundle,
        policy: WitnessPolicy,
        hardware_id: Optional[str] = None,
        max_pin_attempts: int = DEFAULT_MAX_PIN_ATTEMPTS,
    ) -> None:
        if bundle.exam_epoch != policy.exam_epoch or bundle.drand_round != policy.drand_round:
            raise CryptoValidationError("Pre-staged bundle does not match active WitnessPolicy")
        if max_pin_attempts < 1:
            raise ValueError("max_pin_attempts must be >= 1")
        self.bundle = bundle
        self.policy = policy
        self.hardware_id = _resolve_hardware_id(hardware_id)
        self.max_pin_attempts = max_pin_attempts
        self.failed_pin_attempts = 0
        self.locked = False

    @property
    def remaining_pin_attempts(self) -> int:
        return max(0, self.max_pin_attempts - self.failed_pin_attempts)

    def verify_release_packet(self, rs96_packet: bytes) -> DecodedCorePacket:
        """Execute Gate 0 + Gate 1 + Gate 2 strictly BEFORE touching PIN attempts."""
        return OfflinePacketCodec.decode_rs96_two_gate(rs96_packet, policy=self.policy)

    def unlock(
        self,
        *,
        rs96_packet: bytes,
        superintendent_pin: str,
        observer_pin: str,
    ) -> OfflineUnlockReport:
        """Two-Gate Verify -> Dual-PIN + Hardware Unwrap -> Witness + X25519 Decrypt."""
        # Gates 0-2 MUST execute BEFORE checking lockout or touching local unwrap attempts!
        decoded = self.verify_release_packet(rs96_packet)

        if self.locked:
            raise PinLockoutError(
                f"Centre {self.bundle.centre_id} is locked out after {self.max_pin_attempts} failed unwrap attempts"
            )

        p1, p2 = _validate_dual_pins(superintendent_pin, observer_pin)

        try:
            wrap_key = derive_hardware_dual_pin_key(
                hardware_id=self.hardware_id,
                superintendent_pin=p1,
                observer_pin=p2,
                salt=self.bundle.pin_salt,
            )
            pin_aad = _build_centre_key_aad(
                self.bundle.centre_id,
                self.bundle.centre_x25519_pk,
                self.hardware_id,
            )
            sk_raw = AESGCM(wrap_key).decrypt(self.bundle.pin_nonce, self.bundle.encrypted_x25519_sk, pin_aad)
            centre_sk = x25519.X25519PrivateKey.from_private_bytes(sk_raw)
        except InvalidTag as exc:
            self.failed_pin_attempts += 1
            if self.failed_pin_attempts >= self.max_pin_attempts:
                self.locked = True
            raise InvalidPinError(
                f"Local key unwrap failed for centre {self.bundle.centre_id} "
                f"(wrong dual PIN or mismatched hardware UUID; {self.remaining_pin_attempts} attempts remaining)"
            ) from exc

        centre_aad = b"CENTRE_ID=" + self.bundle.centre_id.to_bytes(4, "big")
        plaintext = decrypt_under_witness(
            policy=self.policy,
            witness_ct=self.bundle.witness_ct,
            sigma_g1=decoded.sigma_g1,
            centre_x25519_sk=centre_sk,
            extra_aad=centre_aad,
        )
        self.failed_pin_attempts = 0
        return OfflineUnlockReport(
            centre_id=self.bundle.centre_id,
            hardware_id=self.hardware_id,
            gate0_rs_ok=True,
            gate1_crc_ok=True,
            gate2_bls_pairing_ok=True,
            errors_corrected=decoded.errors_corrected,
            dual_pin_checked=True,
            unlocked=True,
            remaining_pin_attempts=self.remaining_pin_attempts,
            plaintext=plaintext,
        )
