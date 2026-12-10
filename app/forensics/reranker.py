"""Pairwise local cross-encoder reranking with typed-number contradiction checks."""
from __future__ import annotations

import math
import os
from typing import Sequence

from .intake import extract_typed_tokens
from .retriever import Candidate


def _sigmoid(value: float) -> float:
    value = max(-30.0, min(30.0, value))
    return 1.0 / (1.0 + math.exp(-value))


def numeric_consistency(fragment: str, question: dict) -> tuple[float, float]:
    """Return match consistency and contradiction penalty in [0,1]."""
    frag = extract_typed_tokens(fragment)
    # Distractor options can contain extra numbers and would mask a swapped stem value.
    doc = extract_typed_tokens(str(question.get("text", "")))
    kinds = [key for key in ("numbers", "formulas") if frag[key]]
    if not kinds:
        return 0.5, 0.0
    scores, mismatches, total = [], 0, 0
    for kind in kinds:
        observed, expected = set(frag[kind]), set(doc[kind])
        overlap = len(observed & expected)
        denom = len(observed)
        scores.append(overlap / max(1, denom))
        mismatches += denom - overlap
        total += denom
    consistency = sum(scores) / len(scores)
    contradiction = min(0.85, 0.28 + 0.2 * max(0, mismatches - 1)) if mismatches else 0.0
    return consistency, contradiction


class LocalReranker:
    """Use a locally cached sentence-transformer cross-encoder when installed."""

    def __init__(self, model_name: str | None = "cross-encoder/ms-marco-MiniLM-L-6-v2",
                 *, use_model: bool = True):
        self.model_name = model_name if use_model else None
        self.model = None
        self.device = "cpu"
        self.status = "disabled" if not use_model else "unavailable"
        self.error: str | None = None
        if self.model_name:
            try:
                import torch
                from sentence_transformers import CrossEncoder
                self.device = "cuda" if torch.cuda.is_available() else "cpu"
                self.model = CrossEncoder(self.model_name, device=self.device,
                                          automodel_args={"local_files_only": True})
                self.status = "loaded_local"
            except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
                self.error = str(exc)

    def score(self, fragment: str, candidates: Sequence[Candidate]) -> list[dict]:
        pairs = [(fragment, candidate.question.get("text", "")) for candidate in candidates]
        raw_scores = [0.0] * len(candidates)
        if self.model is not None and pairs:
            try:
                raw = self.model.predict(pairs, show_progress_bar=False, convert_to_numpy=True)
                raw_scores = [float(row.reshape(-1)[0]) if hasattr(row, "reshape") else float(row) for row in raw]
            except (RuntimeError, ValueError, TypeError):
                self.status = "failed_fallback"
        if self.model is None or self.status == "failed_fallback":
            for i, candidate in enumerate(candidates):
                lexical = sum(candidate.channel_ranks.get(k) is not None
                              for k in ("bm25", "substring", "late_interaction")) / 3
                raw_scores[i] = 2.4 * candidate.maxsim + 0.8 * candidate.mean_cosine + lexical
        result = []
        for candidate, raw in zip(candidates, raw_scores):
            consistency, contradiction = numeric_consistency(fragment, candidate.question)
            cross_probability = _sigmoid(raw)
            # The local encoder is one feature; the exact typed-token guard can veto it.
            retrieval = min(1.0, candidate.rrf_score * 12.0)
            maxsim = max(0.0, min(1.0, candidate.maxsim))
            z = 0.50 * (2 * cross_probability - 1) + 0.20 * (2 * maxsim - 1) + 0.20 * (2 * consistency - 1) + 0.10 * (2 * retrieval - 1)
            z -= contradiction
            result.append({"question_id": candidate.question_id, "question": candidate.question,
                           "retrieval_score": candidate.rrf_score, "cross_encoder_score": raw,
                           "cross_encoder_probability": cross_probability, "maxsim": maxsim,
                           "mean_cosine": candidate.mean_cosine, "tfidf_cosine": candidate.tfidf_cosine,
                           "numeric_consistency": consistency, "numeric_contradiction": contradiction,
                           "logit": z, "channel_ranks": candidate.channel_ranks})
        result.sort(key=lambda row: (-row["logit"], row["question_id"]))
        return result
