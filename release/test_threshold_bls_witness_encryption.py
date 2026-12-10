"""Comprehensive normal-case and dry/edge-case test suite for Threshold BLS12-381 + SBWE."""

from __future__ import annotations

import hashlib
import itertools
import os
import struct
import types
from pathlib import Path

import py_ecc.optimized_bls12_381 as bls
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from py_ecc.bls.hash_to_curve import map_to_curve_G1
from reedsolo import RSCodec

from release.threshold_bls_witness_encryption import (
    CORE_PACKET_BYTES,
    MAX_OFFLINE_PAYLOAD_BYTES,
    RS_TOTAL_BYTES,
    CURVE_ORDER,
    CryptoValidationError,
    DKGConfigError,
    DKGDealerRound1,
    DKGDealerRound2,
    DKGQuorumAbortedError,
    DecryptionError,
    DrandQuicknetBeacon,
    DuplicateSignerError,
    GateOneCRCError,
    GateTwoPairingError,
    GateZeroPacketError,
    InsufficientQuorumError,
    InvalidPinError,
    InvalidSignerError,
    OfflineCentreClient,
    OfflinePacketCodec,
    PedersenDKG,
    PinLockoutError,
    PolicyMode,
    WitnessCiphertext,
    WitnessPolicy,
    aggregate_partial_signatures,
    collapse_dual_quorum_signature,
    corrupt_packet_bytes,
    crc16_ccitt,
    decrypt_under_witness,
    derive_hardware_dual_pin_key,
    deserialize_g1,
    deserialize_g2,
    encrypt_under_witness,
    get_hardware_uuid,
    hash_to_g1,
    prestage_centre_bundle,
    serialize_g1,
    serialize_g2,
)


@pytest.fixture(scope="module")
def dkg_3_of_5():
    return PedersenDKG(threshold=3, num_trustees=5).execute_ceremony()


@pytest.fixture(scope="module")
def drand_beacon():
    return DrandQuicknetBeacon()


@pytest.fixture(scope="module")
def dual_policy_and_release(dkg_3_of_5, drand_beacon):
    exam_epoch = 20261210
    drand_round = 14_500_123
    root_assign = hashlib.sha256(b"GHOST_PAPER_ROOT_ASSIGN_V1").digest()
    policy = WitnessPolicy.dual_quorum(
        exam_epoch=exam_epoch,
        drand_round=drand_round,
        root_assign=root_assign,
        pk_drand_g2=drand_beacon.public_key_g2,
        pk_trustees_g2=dkg_3_of_5.joint_public_key_g2,
    )
    sigma_d = drand_beacon.sign_round(drand_round)
    partials = [dkg_3_of_5.trustee_shares[i].sign_epoch_point(policy.msg_trustees_g1) for i in (1, 3, 5)]
    sigma_t, used_ids, rejected = aggregate_partial_signatures(
        partials,
        msg_point_g1=policy.msg_trustees_g1,
        trustee_public_keys=dkg_3_of_5.trustee_public_keys,
        joint_public_key_g2=dkg_3_of_5.joint_public_key_g2,
        threshold=3,
        num_trustees=5,
    )
    assert rejected == ()
    sigma_comb = collapse_dual_quorum_signature(
        policy=policy,
        sigma_drand_g1=sigma_d,
        sigma_trustees_g1=sigma_t,
    )
    packet = OfflinePacketCodec.encode_rs96(
        mode=PolicyMode.DUAL_QUORUM,
        signer_ids=used_ids,
        exam_epoch=exam_epoch,
        drand_round=drand_round,
        threshold=3,
        sigma_g1=sigma_comb,
    )
    return policy, sigma_d, sigma_t, sigma_comb, packet


# ---------------------------------------------------------------------------
# 1. Curve, Point, & Serialization Dry Cases
# ---------------------------------------------------------------------------


def test_point_validation_rejects_infinity_wrong_length_and_torsion():
    with pytest.raises(CryptoValidationError, match="infinity"):
        serialize_g1(bls.Z1)
    with pytest.raises(CryptoValidationError, match="infinity"):
        serialize_g2(bls.Z2)

    inf_g1_bytes = bytes.fromhex("c0" + "00" * 47)
    inf_g2_bytes = bytes.fromhex("c0" + "00" * 95)
    with pytest.raises(CryptoValidationError, match="infinity"):
        deserialize_g1(inf_g1_bytes)
    with pytest.raises(CryptoValidationError, match="infinity"):
        deserialize_g2(inf_g2_bytes)

    for bad in (b"", b"\x00" * 47, b"\x00" * 49):
        with pytest.raises(CryptoValidationError):
            deserialize_g1(bad)
    for bad in (b"", b"\x00" * 95, b"\x00" * 97):
        with pytest.raises(CryptoValidationError):
            deserialize_g2(bad)
    with pytest.raises(CryptoValidationError):
        deserialize_g1("not-bytes")  # type: ignore[arg-type]

    torsion_pt = None
    for candidate in range(1, 20):
        u = bls.FQ(candidate)
        p = map_to_curve_G1(u)
        if not bls.is_inf(bls.multiply(p, CURVE_ORDER)):
            torsion_pt = p
            break
    assert torsion_pt is not None
    with pytest.raises(CryptoValidationError, match="subgroup"):
        serialize_g1(torsion_pt)


# ---------------------------------------------------------------------------
# 2. Cross-Platform Hardware UUID & Scrypt Length-Prefixed Sealing
# ---------------------------------------------------------------------------


def test_get_hardware_uuid_cross_platform_and_fallback(monkeypatch):
    get_hardware_uuid.cache_clear()
    host_uuid = get_hardware_uuid()
    assert isinstance(host_uuid, str) and len(host_uuid.strip()) > 0
    assert get_hardware_uuid() == host_uuid

    # Windows CIM branch
    get_hardware_uuid.cache_clear()
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(
        "subprocess.run",
        lambda *a, **kw: types.SimpleNamespace(stdout="WIN-CIM-UUID-1234\r\n"),
    )
    assert get_hardware_uuid() == "WIN-CIM-UUID-1234"

    # Linux /etc/machine-id branch
    get_hardware_uuid.cache_clear()
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(Path, "read_text", lambda self, encoding="utf-8": "linux-machine-id-abcd\n")
    assert get_hardware_uuid() == "linux-machine-id-abcd"

    # macOS ioreg branch
    get_hardware_uuid.cache_clear()
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr(
        "subprocess.run",
        lambda *a, **kw: types.SimpleNamespace(
            stdout='    |   "IOPlatformUUID" = "MAC-IOREG-UUID-5678"\n'
        ),
    )
    assert get_hardware_uuid() == "MAC-IOREG-UUID-5678"

    # Placeholder BIOS UUID falls back deterministically to uuid.getnode()
    get_hardware_uuid.cache_clear()
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(
        "subprocess.run",
        lambda *a, **kw: types.SimpleNamespace(stdout="FFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF\n"),
    )
    monkeypatch.setattr("uuid.getnode", lambda: 0xAABBCCDDEEFF)
    fallback_1 = get_hardware_uuid()
    get_hardware_uuid.cache_clear()
    fallback_2 = get_hardware_uuid()
    assert fallback_1 == fallback_2
    assert "ffffffff" not in fallback_1.lower()

    # Restore clean host cache
    monkeypatch.undo()
    get_hardware_uuid.cache_clear()


def test_scrypt_length_prefix_domain_separation_and_empty_pin_rejection():
    salt = b"0123456789abcdef"
    k1 = derive_hardware_dual_pin_key(
        hardware_id="HW-1",
        superintendent_pin="ab",
        observer_pin="c",
        salt=salt,
    )
    k2 = derive_hardware_dual_pin_key(
        hardware_id="HW-1",
        superintendent_pin="a",
        observer_pin="bc",
        salt=salt,
    )
    k3 = derive_hardware_dual_pin_key(
        hardware_id="HW-2",
        superintendent_pin="ab",
        observer_pin="c",
        salt=salt,
    )
    assert len(k1) == 32
    assert k1 != k2
    assert k1 != k3

    for bad_pin in ("", "   ", None):
        with pytest.raises(InvalidPinError):
            derive_hardware_dual_pin_key(
                hardware_id="HW-1",
                superintendent_pin=bad_pin,  # type: ignore[arg-type]
                observer_pin="1234",
                salt=salt,
            )
        with pytest.raises(InvalidPinError):
            derive_hardware_dual_pin_key(
                hardware_id="HW-1",
                superintendent_pin="1234",
                observer_pin=bad_pin,  # type: ignore[arg-type]
                salt=salt,
            )

    with pytest.raises(CryptoValidationError):
        derive_hardware_dual_pin_key(
            hardware_id="   ",
            superintendent_pin="1234",
            observer_pin="5678",
            salt=salt,
        )


# ---------------------------------------------------------------------------
# 3. Pedersen-Feldman DKG Normal & Dry Cases
# ---------------------------------------------------------------------------


def test_dkg_invalid_configurations():
    with pytest.raises(DKGConfigError):
        PedersenDKG(threshold=0, num_trustees=5)
    with pytest.raises(DKGConfigError):
        PedersenDKG(threshold=6, num_trustees=5)
    with pytest.raises(DKGConfigError):
        PedersenDKG(threshold=1, num_trustees=0)
    with pytest.raises(DKGConfigError):
        PedersenDKG(threshold=True, num_trustees=5)  # type: ignore[arg-type]


def test_dkg_edge_thresholds_1_of_1_and_n_of_n():
    dkg1 = PedersenDKG(threshold=1, num_trustees=1).execute_ceremony()
    msg = hash_to_g1(b"edge-1-of-1")
    sig1 = dkg1.trustee_shares[1].sign_epoch_point(msg)
    agg1, used1, _ = aggregate_partial_signatures(
        [sig1],
        msg_point_g1=msg,
        trustee_public_keys=dkg1.trustee_public_keys,
        joint_public_key_g2=dkg1.joint_public_key_g2,
        threshold=1,
        num_trustees=1,
    )
    assert used1 == (1,)
    assert bls.pairing(bls.G2, agg1) == bls.pairing(dkg1.joint_public_key_g2, msg)

    dkg3 = PedersenDKG(threshold=3, num_trustees=3).execute_ceremony()
    partials = [dkg3.trustee_shares[i].sign_epoch_point(msg) for i in (1, 2, 3)]
    agg3, used3, _ = aggregate_partial_signatures(
        partials,
        msg_point_g1=msg,
        trustee_public_keys=dkg3.trustee_public_keys,
        joint_public_key_g2=dkg3.joint_public_key_g2,
        threshold=3,
        num_trustees=3,
    )
    assert used3 == (1, 2, 3)
    assert bls.pairing(bls.G2, agg3) == bls.pairing(dkg3.joint_public_key_g2, msg)


def test_dkg_disqualifies_malicious_dealers_and_aborts_below_threshold():
    dkg = PedersenDKG(threshold=3, num_trustees=5)
    bad_r1_dealer1, _ = dkg.create_dealer_contributions(1)
    tampered_a = dict(bad_r1_dealer1.a_shares)
    tampered_a[2] = (tampered_a[2] + 1) % CURVE_ORDER or 1
    bad_r1 = DKGDealerRound1(
        dealer_id=1,
        pedersen_commitments=bad_r1_dealer1.pedersen_commitments,
        a_shares=tampered_a,
        b_shares=bad_r1_dealer1.b_shares,
    )

    r1_d2, _ = dkg.create_dealer_contributions(2)
    zero_a = dict(r1_d2.a_shares)
    zero_a[3] = 0
    bad_r1_zero = DKGDealerRound1(
        dealer_id=2,
        pedersen_commitments=r1_d2.pedersen_commitments,
        a_shares=zero_a,
        b_shares=r1_d2.b_shares,
    )

    res = dkg.execute_ceremony(custom_round1={1: bad_r1, 2: bad_r1_zero})
    assert res.qualified_dealers == (3, 4, 5)
    assert len(res.complaints) == 2

    r1_d3, r2_d3 = dkg.create_dealer_contributions(3)
    bad_r2_d3 = DKGDealerRound2(
        dealer_id=3,
        feldman_commitments=r2_d3.feldman_commitments,
        pop_signature_g1=bls.multiply(r2_d3.pop_signature_g1, 2),
    )
    with pytest.raises(DKGQuorumAbortedError):
        dkg.execute_ceremony(
            custom_round1={1: bad_r1, 2: bad_r1_zero, 3: r1_d3},
            custom_round2={3: bad_r2_d3},
        )


# ---------------------------------------------------------------------------
# 4. Threshold Signing & Aggregation Normal & Dry Cases
# ---------------------------------------------------------------------------


def test_all_10_3of5_subsets_and_overthreshold_produce_identical_signature(dkg_3_of_5):
    msg = hash_to_g1(b"consistency-across-all-subsets")
    all_partials = {i: dkg_3_of_5.trustee_shares[i].sign_epoch_point(msg) for i in range(1, 6)}

    reference_bytes = None
    for subset in itertools.combinations(range(1, 6), 3):
        agg, used, rejected = aggregate_partial_signatures(
            [all_partials[i] for i in subset],
            msg_point_g1=msg,
            trustee_public_keys=dkg_3_of_5.trustee_public_keys,
            joint_public_key_g2=dkg_3_of_5.joint_public_key_g2,
            threshold=3,
            num_trustees=5,
        )
        assert used == subset
        assert rejected == ()
        sig_bytes = serialize_g1(agg)
        assert len(sig_bytes) == 48
        if reference_bytes is None:
            reference_bytes = sig_bytes
        else:
            assert sig_bytes == reference_bytes

    for k in (4, 5):
        agg_k, used_k, _ = aggregate_partial_signatures(
            [all_partials[i] for i in range(1, k + 1)],
            msg_point_g1=msg,
            trustee_public_keys=dkg_3_of_5.trustee_public_keys,
            joint_public_key_g2=dkg_3_of_5.joint_public_key_g2,
            threshold=3,
            num_trustees=5,
        )
        assert len(used_k) == k
        assert serialize_g1(agg_k) == reference_bytes


def test_aggregation_rejects_insufficient_duplicate_invalid_and_rogue_shares(dkg_3_of_5):
    msg = hash_to_g1(b"dry-cases-aggregation")
    p1 = dkg_3_of_5.trustee_shares[1].sign_epoch_point(msg)
    p2 = dkg_3_of_5.trustee_shares[2].sign_epoch_point(msg)
    p3 = dkg_3_of_5.trustee_shares[3].sign_epoch_point(msg)
    p4 = dkg_3_of_5.trustee_shares[4].sign_epoch_point(msg)

    for partials in ([], [p1], [p1, p2]):
        with pytest.raises(InsufficientQuorumError):
            aggregate_partial_signatures(
                partials,
                msg_point_g1=msg,
                trustee_public_keys=dkg_3_of_5.trustee_public_keys,
                joint_public_key_g2=dkg_3_of_5.joint_public_key_g2,
                threshold=3,
                num_trustees=5,
            )

    with pytest.raises(DuplicateSignerError):
        aggregate_partial_signatures(
            [p1, p1, p2],
            msg_point_g1=msg,
            trustee_public_keys=dkg_3_of_5.trustee_public_keys,
            joint_public_key_g2=dkg_3_of_5.joint_public_key_g2,
            threshold=3,
            num_trustees=5,
        )

    for bad_id in (0, -1, 6, True, "1"):
        bad_partial = type(p1)(trustee_id=bad_id, signature_g1=p1.signature_g1)  # type: ignore[arg-type]
        with pytest.raises(InvalidSignerError):
            aggregate_partial_signatures(
                [bad_partial, p2, p3],
                msg_point_g1=msg,
                trustee_public_keys=dkg_3_of_5.trustee_public_keys,
                joint_public_key_g2=dkg_3_of_5.joint_public_key_g2,
                threshold=3,
                num_trustees=5,
            )

    rogue_p2 = type(p2)(trustee_id=2, signature_g1=bls.multiply(p2.signature_g1, 7))
    with pytest.raises(GateTwoPairingError):
        aggregate_partial_signatures(
            [p1, rogue_p2, p3, p4],
            msg_point_g1=msg,
            trustee_public_keys=dkg_3_of_5.trustee_public_keys,
            joint_public_key_g2=dkg_3_of_5.joint_public_key_g2,
            threshold=3,
            num_trustees=5,
            recover_from_bad_shares=False,
        )

    agg_rec, used_rec, rejected_rec = aggregate_partial_signatures(
        [p1, rogue_p2, p3, p4],
        msg_point_g1=msg,
        trustee_public_keys=dkg_3_of_5.trustee_public_keys,
        joint_public_key_g2=dkg_3_of_5.joint_public_key_g2,
        threshold=3,
        num_trustees=5,
        recover_from_bad_shares=True,
    )
    assert used_rec == (1, 3, 4)
    assert rejected_rec == (2,)
    assert bls.pairing(bls.G2, agg_rec) == bls.pairing(dkg_3_of_5.joint_public_key_g2, msg)


# ---------------------------------------------------------------------------
# 5. Dual-Quorum Homomorphic Collapse & Drand Timelock Dry Cases
# ---------------------------------------------------------------------------


def test_dual_quorum_collapse_requires_both_drand_and_trustees(dual_policy_and_release, drand_beacon):
    policy, sigma_d, sigma_t, sigma_comb, _ = dual_policy_and_release

    assert len(serialize_g1(sigma_comb)) == 48
    assert policy.verify_witness_signature(sigma_comb) is True
    assert policy.verify_witness_signature(sigma_d) is False
    assert policy.verify_witness_signature(sigma_t) is False

    wrong_sigma_d = drand_beacon.sign_round(policy.drand_round + 1)
    with pytest.raises(GateTwoPairingError):
        collapse_dual_quorum_signature(
            policy=policy,
            sigma_drand_g1=wrong_sigma_d,
            sigma_trustees_g1=sigma_t,
        )

    with pytest.raises(GateTwoPairingError):
        collapse_dual_quorum_signature(
            policy=policy,
            sigma_drand_g1=sigma_d,
            sigma_trustees_g1=bls.neg(sigma_d),
        )

    with pytest.raises(CryptoValidationError):
        drand_beacon.sign_round(0)
    with pytest.raises(CryptoValidationError):
        WitnessPolicy.dual_quorum(
            exam_epoch=1,
            drand_round=100,
            root_assign=b"short",
            pk_drand_g2=drand_beacon.public_key_g2,
            pk_trustees_g2=policy.pk_trustees_g2,
        )


# ---------------------------------------------------------------------------
# 6. Signature-Based Witness Encryption Normal & Dry Cases
# ---------------------------------------------------------------------------


def test_sbwe_threshold_only_and_dual_quorum_edge_payloads(dkg_3_of_5, dual_policy_and_release):
    t_policy = WitnessPolicy.threshold_only(
        exam_epoch=42,
        message=b"THRESHOLD_ONLY_EXAM_42",
        pk_trustees_g2=dkg_3_of_5.joint_public_key_g2,
    )
    partials = [dkg_3_of_5.trustee_shares[i].sign_epoch_point(t_policy.msg_trustees_g1) for i in (2, 4, 5)]
    sigma_t, _, _ = aggregate_partial_signatures(
        partials,
        msg_point_g1=t_policy.msg_trustees_g1,
        trustee_public_keys=dkg_3_of_5.trustee_public_keys,
        joint_public_key_g2=dkg_3_of_5.joint_public_key_g2,
        threshold=3,
        num_trustees=5,
    )

    for payload in (b"", b"GHOST_PAPER_Q" * 4000):
        ct = encrypt_under_witness(policy=t_policy, plaintext=payload)
        pt = decrypt_under_witness(policy=t_policy, witness_ct=ct, sigma_g1=sigma_t)
        assert pt == payload

    policy, _, _, sigma_comb, _ = dual_policy_and_release
    base = policy.pairing_target_base()
    ct_fast = encrypt_under_witness(
        policy=policy,
        plaintext=b"fast-prestage-check",
        precomputed_target_base=base,
    )
    assert decrypt_under_witness(policy=policy, witness_ct=ct_fast, sigma_g1=sigma_comb) == b"fast-prestage-check"


def test_sbwe_rejects_tampered_ciphertext_aad_u_and_low_order_x25519(dual_policy_and_release):
    policy, _, _, sigma_comb, _ = dual_policy_and_release
    centre_sk = x25519.X25519PrivateKey.generate()
    centre_pk_bytes = centre_sk.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )

    ct = encrypt_under_witness(
        policy=policy,
        plaintext=b"top-secret-exam-paper",
        centre_x25519_pk_bytes=centre_pk_bytes,
        extra_aad=b"CENTRE=101",
    )

    with pytest.raises(DecryptionError, match="AAD"):
        decrypt_under_witness(
            policy=policy,
            witness_ct=ct,
            sigma_g1=sigma_comb,
            centre_x25519_sk=centre_sk,
            extra_aad=b"CENTRE=102",
        )

    with pytest.raises(DecryptionError):
        decrypt_under_witness(
            policy=policy,
            witness_ct=ct,
            sigma_g1=sigma_comb,
            centre_x25519_sk=None,
            extra_aad=b"CENTRE=101",
        )

    bad_ct_bytes = bytearray(ct.ciphertext)
    bad_ct_bytes[0] ^= 0x01
    with pytest.raises(DecryptionError):
        decrypt_under_witness(
            policy=policy,
            witness_ct=WitnessCiphertext(
                u_g2_bytes=ct.u_g2_bytes,
                nonce=ct.nonce,
                ciphertext=bytes(bad_ct_bytes),
                aad_hash=ct.aad_hash,
                ephemeral_x25519_pk=ct.ephemeral_x25519_pk,
            ),
            sigma_g1=sigma_comb,
            centre_x25519_sk=centre_sk,
            extra_aad=b"CENTRE=101",
        )

    with pytest.raises(CryptoValidationError):
        decrypt_under_witness(
            policy=policy,
            witness_ct=WitnessCiphertext(
                u_g2_bytes=bytes.fromhex("c0" + "00" * 95),
                nonce=ct.nonce,
                ciphertext=ct.ciphertext,
                aad_hash=ct.aad_hash,
                ephemeral_x25519_pk=ct.ephemeral_x25519_pk,
            ),
            sigma_g1=sigma_comb,
            centre_x25519_sk=centre_sk,
            extra_aad=b"CENTRE=101",
        )

    with pytest.raises(CryptoValidationError, match="X25519"):
        encrypt_under_witness(
            policy=policy,
            plaintext=b"x",
            centre_x25519_pk_bytes=b"\x00" * 32,
        )
    with pytest.raises(CryptoValidationError, match="X25519"):
        decrypt_under_witness(
            policy=policy,
            witness_ct=WitnessCiphertext(
                u_g2_bytes=ct.u_g2_bytes,
                nonce=ct.nonce,
                ciphertext=ct.ciphertext,
                aad_hash=ct.aad_hash,
                ephemeral_x25519_pk=b"\x00" * 32,
            ),
            sigma_g1=sigma_comb,
            centre_x25519_sk=centre_sk,
            extra_aad=b"CENTRE=101",
        )


# ---------------------------------------------------------------------------
# 7. <=200B Offline RS(96,64), Hardware Binding, Dual-PIN & Anti-DoS Client
# ---------------------------------------------------------------------------


def test_offline_packet_size_and_rs96_self_healing_boundary(dual_policy_and_release):
    policy, _, _, _, packet = dual_policy_and_release

    assert len(packet) == RS_TOTAL_BYTES == 96
    assert len(packet) <= MAX_OFFLINE_PAYLOAD_BYTES
    assert len(packet.hex()) == 192 <= MAX_OFFLINE_PAYLOAD_BYTES

    clean = OfflinePacketCodec.decode_rs96_two_gate(packet, policy=policy)
    assert clean.errors_corrected == 0
    assert clean.signer_ids == (1, 3, 5)
    assert len(clean.sigma_bytes) == 48

    positions_16 = [0, 3, 7, 14, 21, 28, 35, 42, 49, 56, 62, 63, 64, 75, 88, 95]
    corrupted_16 = corrupt_packet_bytes(packet, positions_16)
    healed = OfflinePacketCodec.decode_rs96_two_gate(corrupted_16, policy=policy)
    assert healed.errors_corrected == 16
    assert healed.sigma_bytes == clean.sigma_bytes

    corrupted_17 = corrupt_packet_bytes(packet, positions_16 + [10])
    with pytest.raises(GateZeroPacketError):
        OfflinePacketCodec.decode_rs96_two_gate(corrupted_17, policy=policy)


def test_hardware_uuid_binding_blocks_rogue_laptop_clone(dual_policy_and_release):
    policy, _, _, _, packet = dual_policy_and_release
    paper_bytes = b'{"centre_id": 108, "questions": [14, 92, 405], "watermark": "CABD"}'
    exam_hall_uuid = "EXAM-HALL-PC-34444335-UUID"
    rogue_laptop_uuid = "ROGUE-LAPTOP-UUID"

    bundle = prestage_centre_bundle(
        centre_id=108,
        superintendent_pin="847291",
        observer_pin="519304",
        policy=policy,
        paper_payload=paper_bytes,
        hardware_id=exam_hall_uuid,
    )

    # Copying the valid bundle + valid 96-byte token onto a rogue laptop fails unwrap even with right PINs
    rogue_client = OfflineCentreClient(
        bundle=bundle,
        policy=policy,
        hardware_id=rogue_laptop_uuid,
        max_pin_attempts=3,
    )
    for _ in range(3):
        with pytest.raises(InvalidPinError, match="mismatched hardware UUID"):
            rogue_client.unlock(
                rs96_packet=packet,
                superintendent_pin="847291",
                observer_pin="519304",
            )
    assert rogue_client.locked is True
    with pytest.raises(PinLockoutError):
        rogue_client.unlock(
            rs96_packet=packet,
            superintendent_pin="847291",
            observer_pin="519304",
        )

    # Exact same bundle + packet succeeds on the enrolled Exam Hall PC UUID
    hall_client = OfflineCentreClient(
        bundle=bundle,
        policy=policy,
        hardware_id=exam_hall_uuid,
        max_pin_attempts=3,
    )
    report = hall_client.unlock(
        rs96_packet=packet,
        superintendent_pin="847291",
        observer_pin="519304",
    )
    assert report.unlocked is True
    assert report.hardware_id == exam_hall_uuid
    assert report.dual_pin_checked is True
    assert report.plaintext == paper_bytes


def test_two_gate_prevents_lockout_dos_and_enforces_dual_pin_lockout(dual_policy_and_release):
    policy, sigma_d, _, _, packet = dual_policy_and_release
    paper_bytes = b'{"centre_id": 77, "questions": [1, 2, 3], "watermark": "BCDA"}'
    bundle = prestage_centre_bundle(
        centre_id=77,
        superintendent_pin="847291",
        observer_pin="304912",
        policy=policy,
        paper_payload=paper_bytes,
    )
    client = OfflineCentreClient(bundle=bundle, policy=policy, max_pin_attempts=3)

    bad_gate0_len = packet[:90]
    bad_gate0_17 = corrupt_packet_bytes(packet, range(17))

    rs = RSCodec(32)
    core = bytearray(rs.decode(packet)[0])
    assert len(core) == CORE_PACKET_BYTES
    core_bad_crc = bytearray(core)
    core_bad_crc[-1] ^= 0xFF
    bad_gate1_crc = bytes(rs.encode(bytes(core_bad_crc)))

    forged_core_body = core[:14] + serialize_g1(sigma_d)
    forged_crc = crc16_ccitt(forged_core_body)
    bad_gate2_pairing = bytes(rs.encode(forged_core_body + struct.pack(">H", forged_crc)))

    # Spoofed/corrupted packets fail at Gates 0-2 BEFORE PIN attempts are consumed
    for _ in range(5):
        with pytest.raises(GateZeroPacketError):
            client.unlock(rs96_packet=bad_gate0_len, superintendent_pin="000000", observer_pin="000000")
        with pytest.raises(GateZeroPacketError):
            client.unlock(rs96_packet=bad_gate0_17, superintendent_pin="000000", observer_pin="000000")
        with pytest.raises(GateOneCRCError):
            client.unlock(rs96_packet=bad_gate1_crc, superintendent_pin="000000", observer_pin="000000")
        with pytest.raises(GateTwoPairingError):
            client.unlock(rs96_packet=bad_gate2_pairing, superintendent_pin="000000", observer_pin="000000")

    assert client.failed_pin_attempts == 0
    assert client.remaining_pin_attempts == 3
    assert client.locked is False

    # Missing or empty superintendent/observer PIN rejected immediately without consuming attempts
    for empty_val in ("", "   ", None):
        with pytest.raises(InvalidPinError):
            client.unlock(
                rs96_packet=packet,
                superintendent_pin=empty_val,  # type: ignore[arg-type]
                observer_pin="304912",
            )
        with pytest.raises(InvalidPinError):
            client.unlock(
                rs96_packet=packet,
                superintendent_pin="847291",
                observer_pin=empty_val,  # type: ignore[arg-type]
            )
    assert client.failed_pin_attempts == 0

    # Wrong observer_pin (1st fail) and wrong superintendent_pin (2nd fail), then right dual PINs heal & unlock
    with pytest.raises(InvalidPinError):
        client.unlock(rs96_packet=packet, superintendent_pin="847291", observer_pin="111111")
    with pytest.raises(InvalidPinError):
        client.unlock(rs96_packet=packet, superintendent_pin="222222", observer_pin="304912")
    assert client.remaining_pin_attempts == 1

    noisy_packet = corrupt_packet_bytes(packet, [1, 5, 19, 25, 33, 44, 55, 61, 70, 80, 90, 94])
    report = client.unlock(
        rs96_packet=noisy_packet,
        superintendent_pin="847291",
        observer_pin="304912",
    )
    assert report.unlocked is True
    assert report.gate0_rs_ok and report.gate1_crc_ok and report.gate2_bls_pairing_ok
    assert report.errors_corrected == 12
    assert report.plaintext == paper_bytes
    assert client.failed_pin_attempts == 0

    # Exhaust 3 wrong observer_pin attempts -> locked permanently even for valid dual PINs
    for _ in range(3):
        with pytest.raises(InvalidPinError):
            client.unlock(rs96_packet=packet, superintendent_pin="847291", observer_pin="999999")
    assert client.locked is True
    with pytest.raises(PinLockoutError):
        client.unlock(rs96_packet=packet, superintendent_pin="847291", observer_pin="304912")
