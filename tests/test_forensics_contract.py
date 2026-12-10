"""Contracts for evidence custody, fake-class calibration, and service orchestration."""
from __future__ import annotations

import hashlib
import json

from app.forensics.calibrator import FakeCalibrator
from app.forensics.intake import EvidenceIntake, split_fragments
from app.forensics.service import ForensicsService


def test_forensics_contract(tmp_path, monkeypatch):
    raw = b"Q1: A body moves 5 m/s.\n\nQ2: Find x^2 when x is 4."
    log = tmp_path / "custody.jsonl"
    evidence = EvidenceIntake(str(log)).accept(raw, source_type="text")
    assert evidence.original_sha256 == hashlib.sha256(raw).hexdigest()
    assert len(split_fragments(evidence.text)) == 2
    logged = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert logged["original_sha256"] == evidence.original_sha256
    assert logged["prov"]["activity"] == "prov:Activity"

    samples = ([{"logits": [3.0, 1.0], "label": 0} for _ in range(8)] +
               [{"logits": [-2.0, -3.0], "label": None} for _ in range(8)])
    calibrator = FakeCalibrator()
    report = calibrator.calibrate(samples, persist_to=tmp_path / "calibration.json")
    assert report["calibrated"] and FakeCalibrator.from_file(tmp_path / "calibration.json").calibrated
    positive = calibrator.probabilities([3.0, 1.0])
    negative = calibrator.probabilities([-2.0, -3.0])
    assert abs(sum(positive) - 1.0) < 1e-9
    assert negative[-1] > positive[-1]

    bank = [{"id": f"Q{i:04d}", "topic": i // 6, "setter": i % 4,
             "difficulty": 0.0, "text": f"Calculate the velocity with value {i + 1} m/s and x^2.",
             "options": ["1", "2", "3", "4"]} for i in range(60)]
    papers = [{"centre": 0, "round": 1, "variant": 0,
               "questions": [q["id"] for q in bank[:30]],
               "option_order": [[0, 1, 2, 3] for _ in bank[:30]]}]
    monkeypatch.setenv("GHOST_CUSTODY_LOG", str(tmp_path / "service-custody.jsonl"))
    service = ForensicsService(bank, papers, use_models=False, cache_dir=tmp_path / "cache")
    result = service.investigate_text(bank[0]["text"], merkle_verified=False)
    assert result["verified_facts"]["original_sha256"]
    assert result["statistical_inference"]["error"] == "INTEGRITY_CHECK_FAILED"
    match = service.search_fragment(bank[0]["text"])
    probabilities = [row["probability"] for row in match["candidates"]] + [match["p_fake"]]
    assert abs(sum(probabilities) - 1.0) < 1e-8
