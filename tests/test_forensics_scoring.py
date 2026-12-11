"""Regression cases for numeric normalization, fuzzy matching and score calibration."""
from __future__ import annotations

import json

from app.forensics.calibrator import FakeCalibrator, _mutate_first_number
from app.forensics.intake import extract_typed_tokens
from app.forensics.reranker import numeric_consistency
from app.forensics.service import ForensicsService
from papers import DATA


def test_decimal_units_and_formula_anchors_are_canonical():
    tokens = extract_typed_tokens("4.00 m/s; x^2 = 16.0")
    assert tokens == {"numbers": ["16", "4"], "formulas": ["x^2", "x^2=16"], "units": ["m/s"]}

    bank = json.loads((DATA / "bank.json").read_text(encoding="utf-8"))
    question = next(row for row in bank if row["id"] == "Q0284")
    decimal_variant = question["text"].replace("4 m/s", "4.00 m/s").replace(
        "2 m/s", "2.0 m/s").replace("3 kg", "3.00 kg")
    assert numeric_consistency(decimal_variant, question) == (1.0, 0.0)


def test_nlp_score_handles_paraphrase_decimal_variant_swaps_and_unrelated_text(tmp_path):
    bank = json.loads((DATA / "bank.json").read_text(encoding="utf-8"))
    question = next(row for row in bank if row["id"] == "Q0284")
    exact = question["text"]
    cases = {
        "exact": exact,
        "paraphrase": "A 1 kg particle moving at 4.0 m/s hits a stationary 3 kg particle. It rebounds backward at 2.0 m/s. Find the final velocity of the 3 kg particle.",
        "decimal": exact.replace("4 m/s", "4.00 m/s").replace("2 m/s", "2.0 m/s").replace("3 kg", "3.00 kg"),
        "partial": "A 1 kg particle moving at 4 m/s collides with a 3 kg particle at rest",
        "partial_context": "A 1 kg particle moving at 4 m/s collides with a 3 kg particle at rest. After collision",
        "context": exact + " Use conservation of momentum to find the final speed after the collision.",
        "swapped": exact.replace("backward at 2 m/s", "backward at 7 m/s"),
        "unrelated": "Describe photosynthesis in green plants.",
    }
    service = ForensicsService(use_models=False, cache_dir=tmp_path / "cache")
    service.index(calibrate=True)
    results = {name: service.search_fragment(text) for name, text in cases.items()}

    exact_hit = results["exact"]["candidates"][0]
    paraphrase_hit = results["paraphrase"]["candidates"][0]
    decimal_hit = results["decimal"]["candidates"][0]
    partial_hit = next(row for row in results["partial"]["candidates"] if row["question_id"] == "Q0284")
    partial_context_hit = next(row for row in results["partial_context"]["candidates"] if row["question_id"] == "Q0284")
    context_hit = results["context"]["candidates"][0]
    swapped_hit = next(row for row in results["swapped"]["candidates"] if row["question_id"] == "Q0284")
    unrelated = results["unrelated"]

    assert exact_hit["question_id"] == "Q0284" and exact_hit["triage"] == "verified"
    assert paraphrase_hit["question_id"] == "Q0284" and paraphrase_hit["triage"] == "verified"
    assert decimal_hit["question_id"] == "Q0284" and decimal_hit["triage"] == "verified"
    assert context_hit["question_id"] == "Q0284" and context_hit["triage"] == "verified"
    assert decimal_hit["numeric_consistency"] == 1.0
    assert partial_context_hit["match_score"] >= partial_hit["match_score"] - 0.01
    assert partial_context_hit["probability"] >= partial_hit["probability"] - 0.05
    assert context_hit["reranker_score"] >= exact_hit["reranker_score"] - 0.025
    assert context_hit["probability"] >= exact_hit["probability"] - 0.06
    assert swapped_hit["triage"] != "verified"
    assert results["swapped"]["p_fake"] > results["exact"]["p_fake"]
    assert unrelated["p_fake"] > 0.9
    for result in results.values():
        total = sum(row["probability"] for row in result["candidates"]) + result["p_fake"]
        assert abs(total - 1.0) < 1e-8


def test_fake_probability_does_not_change_when_top_k_adds_weak_candidates():
    calibrator = FakeCalibrator(beta=8.0, tau_fake=0.62)
    short = calibrator.probabilities([0.82, 0.71])
    long = calibrator.probabilities([0.82, 0.71, 0.09, 0.02, 0.0])
    assert abs(short[-1] - long[-1]) < 1e-12
    assert abs(sum(short) - 1.0) < 1e-12
    assert abs(sum(long) - 1.0) < 1e-12


def test_synthetic_decoy_mutates_fractional_and_exponent_values():
    assert _mutate_first_number("mass is 1/2 kg") == "mass is 3/2 kg"
    assert _mutate_first_number("speed is 2.5 m/s") == "speed is 3.5 m/s"
    assert _mutate_first_number("x is 1e-3") == "x is 1.001"
