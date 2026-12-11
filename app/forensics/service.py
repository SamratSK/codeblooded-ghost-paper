"""Orchestrates evidence intake, local search, reranking, abstention, and attribution."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time
from typing import Sequence

from papers import DATA
from .attributor import SoftAttributor
from .calibrator import FakeCalibrator
from .intake import EvidenceIntake, extract_typed_tokens, split_fragments
from .llm_judge import LocalLLMJudge
from .reranker import LocalReranker
from .retriever import HybridRetriever


class ForensicsService:
    """Reusable local forensics facade; no model or evidence calls leave this host."""

    def __init__(self, bank: Sequence[dict] | None = None, papers: Sequence[dict] | None = None,
                 *, model_name: str = "BAAI/bge-small-en-v1.5", use_models: bool = True,
                 cache_dir: str | Path | None = None):
        self.bank = list(bank) if bank is not None else json.loads((DATA / "bank.json").read_text(encoding="utf-8"))
        self.papers = list(papers or [])
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.intake = EvidenceIntake()
        self.retriever = HybridRetriever(self.bank, model_name=model_name, cache_dir=cache_dir,
                                         use_model=use_models, top_k=8)
        self.reranker = LocalReranker(use_model=use_models)
        self.calibrator = FakeCalibrator()
        self.judge = LocalLLMJudge()
        self.attributor = SoftAttributor(self.papers, self.bank) if self.papers else None
        self.calibration_report: dict | None = None
        self.timings_ms: dict[str, float] = {}
        calibration_path = self.retriever.cache_dir / f"calibration-{self.retriever.bank_hash[:24]}.json"
        if calibration_path.is_file():
            try:
                self.calibrator = FakeCalibrator.from_file(calibration_path)
            except (OSError, ValueError, KeyError, json.JSONDecodeError):
                pass

    @property
    def model_status(self) -> dict:
        return {"retriever": self.retriever.model_status,
                "reranker": self.reranker.status,
                "calibrated": self.calibrator.calibrated,
                "air_gapped": True}

    def index(self, *, calibrate: bool = True) -> dict:
        """Return local index diagnostics and optionally fit/persist fake-class calibration."""
        report = {"questions": len(self.bank), "bank_sha256": self.retriever.bank_hash,
                  "papers": len(self.papers), "models": self.model_status,
                  "cache_dir": str(self.retriever.cache_dir)}
        if calibrate and not self.calibrator.calibrated:
            started = time.perf_counter()
            examples = self.calibrator.synthetic_samples(self.bank, self.retriever, self.reranker)
            path = self.retriever.cache_dir / f"calibration-{self.retriever.bank_hash[:24]}.json"
            self.calibration_report = self.calibrator.calibrate(examples, persist_to=path)
            report["calibration"] = self.calibration_report
            report["calibration"]["seconds"] = round(time.perf_counter() - started, 3)
        report["models"] = self.model_status
        return report

    def search_fragment(self, fragment: str, *, top_k: int = 8,
                        enable_llm_judge: bool = False) -> dict:
        """Retrieve, rerank, and assign candidate/fake probabilities for one snippet."""
        started = time.perf_counter()
        candidates = self.retriever.search(fragment, top_k=top_k)
        retrieved_at = time.perf_counter()
        ranked = self.reranker.score(fragment, candidates)
        logits = [row["logit"] for row in ranked]
        probs = self.calibrator.probabilities(logits)
        effective_tau_fake = self.calibrator.tau_fake
        llm_result = {"status": "disabled", "reason": None, "verdict": None}
        if probs:
            best_probability = probs[0]
            if enable_llm_judge:
                if 0.35 <= best_probability <= 0.75:
                    llm_result = self.judge.judge(fragment, ranked[:2])
                    if llm_result.get("status") == "ok":
                        verdict = llm_result.get("verdict")
                        adjustment = float(llm_result.get("confidence_adjustment", 0.0))
                        if verdict == "PARAPHRASE_MATCH":
                            matched = str(llm_result.get("matched_q_id") or "")
                            if matched in [row["question_id"] for row in ranked[:2]]:
                                target = [row["question_id"] for row in ranked].index(matched)
                                ranked[target]["logit"] += max(0.0, adjustment)
                        elif verdict in {"SWAPPED_NUMBERS_DECOY", "FABRICATED"}:
                            effective_tau_fake += max(0.1, abs(adjustment))
                    ranked.sort(key=lambda row: (-row["logit"], row["question_id"]))
                    logits = [row["logit"] for row in ranked]
                else:
                    llm_result = {"status": "not_triggered_gray_zone", "reason": None, "verdict": None}
            else:
                llm_result = {"status": "disabled", "reason": None, "verdict": None}
            probs = self.calibrator.probabilities(logits, tau_fake=effective_tau_fake)
        p_fake = probs[-1] if probs else 1.0
        reports = []
        for idx, row in enumerate(ranked):
            probability = probs[idx]
            triage = "verified" if probability >= 0.62 and probability > p_fake else "review" if probability >= 0.35 else "decoy"
            reports.append({"question_id": row["question_id"], "probability": probability,
                            "retrieval_score": row["retrieval_score"],
                            "reranker_score": row["logit"],
                            "match_score": row["match_score"],
                            "numeric_consistency": row["numeric_consistency"], "triage": triage,
                            "question_text": row["question"].get("text", ""),
                            "channel_ranks": row["channel_ranks"],
                            "features": {key: row[key] for key in (
                                "cross_encoder_score", "cross_encoder_probability", "maxsim", "mean_cosine",
                                "tfidf_cosine", "text_similarity", "retrieval_relative", "match_score",
                                "numeric_consistency", "numeric_contradiction")}})
        verified = next((row["question_id"] for row in reports if row["triage"] == "verified"), None)
        elapsed = (time.perf_counter() - started) * 1000
        self.timings_ms = {"retrieval": round((retrieved_at - started) * 1000, 3),
                           "reranking_calibration": round((time.perf_counter() - retrieved_at) * 1000, 3),
                           "total": round(elapsed, 3)}
        return {"fragment": fragment, "typed_tokens": extract_typed_tokens(fragment),
                "candidates": reports, "p_fake": p_fake,
                "selected_question_id": verified,
                "llm_judge_status": llm_result.get("status", "disabled"),
                "llm_judge_verdict": llm_result.get("verdict"),
                "llm_judge_reason": llm_result.get("reason"),
                "calibration": "fitted_synthetic" if self.calibrator.calibrated else "heuristic_unfitted",
                "timings_ms": dict(self.timings_ms), "models": self.model_status}

    def investigate_text(self, text: str, *, source_type: str = "text",
                         merkle_verified: bool | None = None,
                         enable_llm_judge: bool = False) -> dict:
        evidence = self.intake.accept(text, source_type=source_type)
        return self._analyze(evidence, evidence.text, merkle_verified=merkle_verified,
                             enable_llm_judge=enable_llm_judge)

    def _analyze(self, evidence, derived_text: str, *, merkle_verified: bool | None,
                 enable_llm_judge: bool, extraction_metadata: dict | None = None) -> dict:
        fragments = split_fragments(derived_text)
        reports = []
        for idx, fragment in enumerate(fragments):
            result = self.search_fragment(fragment, enable_llm_judge=enable_llm_judge)
            reports.append({"fragment_id": f"F{idx + 1:04d}", **result})
        matched = sum(report["selected_question_id"] is not None for report in reports)
        if merkle_verified is False:
            inference = {"error": "INTEGRITY_CHECK_FAILED", "verdict": "INCONCLUSIVE",
                         "integrity": "failed", "epistemic_boundary": SoftAttributor.EPISTEMIC_BOUNDARY}
        elif self.attributor is not None:
            soft_fragments = [{"candidates": report["candidates"], "p_fake": report["p_fake"]}
                              for report in reports]
            inference = self.attributor.attribute(soft_fragments, merkle_verified=merkle_verified)
        else:
            inference = {"verdict": "INCONCLUSIVE", "integrity": "not_provided" if merkle_verified is None else "verified",
                         "reason": "No paper assignment registry was supplied; text matches cannot identify a centre.",
                         "top_hypotheses": [], "tardos_top5": [], "normalized_entropy": 1.0,
                         "credible_set_95": [], "framing_warning": False,
                         "epistemic_boundary": "Search identifies matching bank items, not which centre received them."}
        original_hash = evidence.original_sha256
        custody = dict(evidence.custody)
        custody["derived_text_sha256"] = hashlib.sha256(derived_text.encode("utf-8")).hexdigest()
        custody["fragment_count"] = len(fragments)
        if evidence.source_type in {"image", "handwritten_image", "pdf"}:
            custody = self.intake.record_derivation(custody, derived_text)
            custody["fragment_count"] = len(fragments)
        if extraction_metadata:
            custody["text_extraction"] = extraction_metadata
        return {"artifact_id": custody["artifact_id"],
                "verified_facts": {"original_sha256": original_hash, "custody": custody,
                                   "matched_fragment_count": matched,
                                   "text_extraction": extraction_metadata,
                                   "merkle_verification": "verified" if merkle_verified is True else
                                   "failed" if merkle_verified is False else "not_provided"},
                "statistical_inference": inference, "fragments": reports,
                "model_status": self.model_status}

    def investigate_bytes(self, raw: bytes, *, source_type: str,
                          merkle_verified: bool | None = None,
                          enable_llm_judge: bool = False,
                          ocr_mode: str = "printed") -> dict:
        evidence = self.intake.accept(raw, source_type=source_type)
        extraction = None
        if source_type in {"image", "handwritten_image"}:
            mode = "handwritten" if source_type == "handwritten_image" else ocr_mode
            result = self.intake.recognize_image(raw, mode=mode)
            text, extraction = result.text, {"engine": result.engine, "status": result.status,
                                             "warning": result.warning, "mode": mode}
        elif source_type == "pdf":
            text = self.intake.pdf_to_text(raw)
            extraction = {"engine": "pymupdf+rapidocr", "status": "ok", "mode": "printed"}
        else:
            text = evidence.text
        return self._analyze(evidence, text, merkle_verified=merkle_verified,
                             enable_llm_judge=enable_llm_judge,
                             extraction_metadata=extraction)
