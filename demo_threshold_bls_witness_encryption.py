"""Runnable demonstration of Threshold BLS12-381 + Signature-Based Witness Encryption.

Showcases hardware UUID binding, dual-custody split PINs (Superintendent + Observer),
<=200B RS(96,64) self-healing, and two-gate anti-lockout verification.
"""

from __future__ import annotations

import hashlib
import time

from release.threshold_bls_witness_encryption import (
    DrandQuicknetBeacon,
    DuplicateSignerError,
    GateTwoPairingError,
    GateZeroPacketError,
    InsufficientQuorumError,
    InvalidPinError,
    OfflineCentreClient,
    OfflinePacketCodec,
    PedersenDKG,
    PinLockoutError,
    PolicyMode,
    WitnessPolicy,
    aggregate_partial_signatures,
    collapse_dual_quorum_signature,
    corrupt_packet_bytes,
    get_hardware_uuid,
    prestage_centre_bundle,
    serialize_g1,
)


def main() -> None:
    print("=== GHOST PAPER: Threshold BLS12-381 + Witness Encryption (HW-Bound Dual-PIN) ===")
    host_hw_uuid = get_hardware_uuid()
    print(f"[0] Detected host hardware UUID: {host_hw_uuid}")

    t0 = time.perf_counter()
    dkg = PedersenDKG(threshold=3, num_trustees=5).execute_ceremony()
    drand = DrandQuicknetBeacon()
    print(f"[1] 3-of-5 Pedersen DKG completed in {time.perf_counter() - t0:.2f}s (QUAL={dkg.qualified_dealers})")

    exam_epoch = 20261210
    drand_round = 14_500_777
    root_assign = hashlib.sha256(b"GHOST_PAPER_MERKLE_ASSIGN_ROOT").digest()

    policy = WitnessPolicy.dual_quorum(
        exam_epoch=exam_epoch,
        drand_round=drand_round,
        root_assign=root_assign,
        pk_drand_g2=drand.public_key_g2,
        pk_trustees_g2=dkg.joint_public_key_g2,
    )

    superintendent_pin = "739204"
    observer_pin = "482915"
    paper = b'{"centre_id": 108, "questions": [14, 92, 405], "opt_watermark": "CABD"}'
    bundle = prestage_centre_bundle(
        centre_id=108,
        superintendent_pin=superintendent_pin,
        observer_pin=observer_pin,
        policy=policy,
        paper_payload=paper,
        hardware_id=host_hw_uuid,
    )
    print("[2] Pre-staged Centre 108 bundle (HW UUID + Dual PIN Scrypt + X25519 + Bilinear Witness Encryption)")

    sigma_d = drand.sign_round(drand_round)
    partials = [dkg.trustee_shares[i].sign_epoch_point(policy.msg_trustees_g1) for i in (2, 4, 5)]
    sigma_t, used_ids, _ = aggregate_partial_signatures(
        partials,
        msg_point_g1=policy.msg_trustees_g1,
        trustee_public_keys=dkg.trustee_public_keys,
        joint_public_key_g2=dkg.joint_public_key_g2,
        threshold=3,
        num_trustees=5,
    )
    sigma_comb = collapse_dual_quorum_signature(
        policy=policy,
        sigma_drand_g1=sigma_d,
        sigma_trustees_g1=sigma_t,
    )
    rs96_packet = OfflinePacketCodec.encode_rs96(
        mode=PolicyMode.DUAL_QUORUM,
        signer_ids=used_ids,
        exam_epoch=exam_epoch,
        drand_round=drand_round,
        threshold=3,
        sigma_g1=sigma_comb,
    )
    print(
        f"[3] Homomorphic collapse sigma_D + sigma_T = {len(serialize_g1(sigma_comb))}B G1 -> "
        f"64B core -> {len(rs96_packet)}B RS(96,64) packet (hex={len(rs96_packet.hex())} chars <= 200B)"
    )

    # Dry case A: Copying bundle + valid 96B packet to a rogue laptop UUID fails even with both real PINs
    rogue_client = OfflineCentreClient(bundle=bundle, policy=policy, hardware_id="ROGUE-LAPTOP-UUID")
    try:
        rogue_client.unlock(
            rs96_packet=rs96_packet,
            superintendent_pin=superintendent_pin,
            observer_pin=observer_pin,
        )
    except InvalidPinError as exc:
        print(f"[DRY-CASE PASS] Rogue laptop copy rejected -> {exc}")

    client = OfflineCentreClient(bundle=bundle, policy=policy, hardware_id=host_hw_uuid, max_pin_attempts=3)

    # Dry case B: Reject < 3 shares and duplicate signer IDs
    for label, fn in (
        (
            "2-of-5 quorum",
            lambda: aggregate_partial_signatures(
                partials[:2],
                msg_point_g1=policy.msg_trustees_g1,
                trustee_public_keys=dkg.trustee_public_keys,
                joint_public_key_g2=dkg.joint_public_key_g2,
                threshold=3,
                num_trustees=5,
            ),
        ),
        (
            "Duplicate ID [2,2,4]",
            lambda: aggregate_partial_signatures(
                [partials[0], partials[0], partials[1]],
                msg_point_g1=policy.msg_trustees_g1,
                trustee_public_keys=dkg.trustee_public_keys,
                joint_public_key_g2=dkg.joint_public_key_g2,
                threshold=3,
                num_trustees=5,
            ),
        ),
    ):
        try:
            fn()
        except (InsufficientQuorumError, DuplicateSignerError) as exc:
            print(f"[DRY-CASE PASS] {label} -> {type(exc).__name__}: {exc}")

    # Dry case C: 17-byte corruption rejected at Gate 0 BEFORE PIN (0 attempts lost)
    try:
        client.unlock(
            rs96_packet=corrupt_packet_bytes(rs96_packet, range(17)),
            superintendent_pin="000000",
            observer_pin="000000",
        )
    except GateZeroPacketError:
        print(f"[DRY-CASE PASS] 17B corruption -> GateZeroPacketError; PIN attempts left={client.remaining_pin_attempts}/3")

    # Dry case D: Drand-only forged signature rejected at Gate 2 BEFORE PIN (0 attempts lost)
    forged_pkt = OfflinePacketCodec.encode_rs96(
        mode=PolicyMode.DUAL_QUORUM,
        signer_ids=(1, 2, 3),
        exam_epoch=exam_epoch,
        drand_round=drand_round,
        threshold=3,
        sigma_g1=sigma_d,
    )
    try:
        client.unlock(
            rs96_packet=forged_pkt,
            superintendent_pin="000000",
            observer_pin="000000",
        )
    except GateTwoPairingError:
        print(f"[DRY-CASE PASS] Drand-only forged packet -> GateTwoPairingError; PIN attempts left={client.remaining_pin_attempts}/3")

    # Normal + Self-Healing case: 16 corrupted bytes auto-repaired by RS(96,64), unlocked with HW UUID + Dual PINs
    damaged_16 = corrupt_packet_bytes(rs96_packet, [0, 4, 9, 15, 22, 31, 40, 48, 55, 61, 63, 66, 72, 81, 89, 95])
    report = client.unlock(
        rs96_packet=damaged_16,
        superintendent_pin=superintendent_pin,
        observer_pin=observer_pin,
    )
    print(
        f"[4] Self-healed {report.errors_corrected}/16 bytes | HW={report.hardware_id} | "
        f"Gate0={report.gate0_rs_ok} Gate1={report.gate1_crc_ok} Gate2={report.gate2_bls_pairing_ok} | Unlocked={report.unlocked}"
    )
    assert report.plaintext == paper
    print(f"[5] Decrypted paper payload: {report.plaintext.decode('utf-8')}")

    # Dry case E: 3 wrong observer PINs trigger lockout
    for _ in range(3):
        try:
            client.unlock(
                rs96_packet=rs96_packet,
                superintendent_pin=superintendent_pin,
                observer_pin="999999",
            )
        except InvalidPinError:
            pass
    try:
        client.unlock(
            rs96_packet=rs96_packet,
            superintendent_pin=superintendent_pin,
            observer_pin=observer_pin,
        )
    except PinLockoutError as exc:
        print(f"[DRY-CASE PASS] Post-exhaustion lockout enforced -> {exc}")


if __name__ == "__main__":
    main()
