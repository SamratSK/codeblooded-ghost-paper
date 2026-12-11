"""Pairwise local cross-encoder reranking with typed-number contradiction checks."""
from __future__ import annotations

import math
import os
from difflib import SequenceMatcher
from typing import Sequence

from attribution.search import _tokens
from .intake import extract_typed_tokens, extract_typed_token_counts
from .retriever import Candidate


def _sigmoid(value: float) -> float:
    value = max(-30.0, min(30.0, value))
    return 1.0 / (1.0 + math.exp(-value))


def numeric_consistency(fragment: str, question: dict) -> tuple[float, float]:
    """Compare canonical number, formula and unit counts; penalize changed anchors."""
    frag = extract_typed_token_counts(fragment)
    doc = extract_typed_token_counts(str(question.get("text", "")))
    weights = {"numbers": 0.60, "formulas": 0.25, "units": 0.15}
    kinds = [key for key in weights if frag[key]]
    if not kinds:
        return 0.5, 0.0
    score_total = weight_total = 0.0
    mismatch_by_kind = {}
    for kind in kinds:
        observed, expected = frag[kind], doc[kind]
        denom = sum(observed.values())
        overlap = sum((observed & expected).values())
        weight = weights[kind]
        score_total += weight * overlap / max(1, denom)
        weight_total += weight
        mismatch_by_kind[kind] = denom - overlap
    consistency = score_total / weight_total
    mismatch_count = sum(mismatch_by_kind.values())
    contradiction = 0.0
    if mismatch_count:
        contradiction = min(0.82, 0.30 + 0.14 * (mismatch_count - 1))
        if mismatch_by_kind.get("units"):
            contradiction = max(contradiction, 0.42)
        if mismatch_by_kind.get("formulas"):
            contradiction = max(contradiction, 0.40)
    return consistency, contradiction


_STOPWORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being", "of", "to", "in",
    "on", "at", "by", "for", "from", "with", "as", "and", "or", "but", "it", "its", "this",
    "that", "these", "those", "what", "which", "who", "whom", "whose", "when", "where", "why",
    "how", "do", "does", "did", "has", "have", "had", "can", "could", "would", "should", "will",
    "after", "before", "then", "than", "into", "about", "through", "per", "each", "any", "all",
})


def _nlp_text_similarity(left: str, right: str) -> float:
    """Stopword-aware similarity that tolerates useful context around a matching passage."""
    left_tokens = [token for token in _tokens(left) if token not in _STOPWORDS]
    right_tokens = [token for token in _tokens(right) if token not in _STOPWORDS]
    if not left_tokens or not right_tokens:
        return 0.0
    left_text, right_text = " ".join(left_tokens), " ".join(right_tokens)
    left_set, right_set = set(left_tokens), set(right_tokens)
    overlap = len(left_set & right_set)
    query_coverage = overlap / max(1, len(left_set))
    passage_coverage = overlap / max(1, len(right_set))
    balanced_coverage = (2 * query_coverage * passage_coverage /
                         max(1e-12, query_coverage + passage_coverage))
    try:
        from rapidfuzz.fuzz import token_set_ratio, token_sort_ratio
        token_set = token_set_ratio(left_text, right_text) / 100.0
        token_sort = token_sort_ratio(left_text, right_text) / 100.0
    except ImportError:
        token_set = SequenceMatcher(None, sorted(left_set), sorted(right_set)).ratio()
        token_sort = SequenceMatcher(None, left_tokens, right_tokens).ratio()
    fuzzy_balance = 0.35 * token_set + 0.25 * token_sort + 0.30 * balanced_coverage
    # Passage coverage is invariant when a query adds surrounding explanation; it also
    # prevents the query-side coverage denominator from punishing useful extra context.
    return max(0.0, min(1.0, max(fuzzy_balance + 0.10 * passage_coverage,
                                  passage_coverage)))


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
        max_retrieval = max((candidate.rrf_score for candidate in candidates), default=0.0) or 1.0
        typed = extract_typed_tokens(fragment)
        has_numeric_anchors = any(typed.values())
        result = []
        for candidate, raw in zip(candidates, raw_scores):
            consistency, contradiction = numeric_consistency(fragment, candidate.question)
            cross_probability = _sigmoid(raw)
            retrieval = max(0.0, min(1.0, candidate.rrf_score / max_retrieval))
            maxsim = max(0.0, min(1.0, candidate.maxsim))
            text_similarity = _nlp_text_similarity(fragment, candidate.question.get("text", ""))
            tfidf = max(0.0, min(1.0, candidate.tfidf_cosine))
            if self.model is not None and self.status != "failed_fallback":
                components = [(0.34, cross_probability), (0.20, maxsim), (0.24, text_similarity),
                              (0.10, tfidf), (0.07, retrieval)]
            else:
                components = [(0.48, text_similarity), (0.22, tfidf), (0.18, maxsim),
                              (0.12, retrieval)]
            if has_numeric_anchors:
                components.append((0.12 if self.model is None else 0.05, consistency))
            weight_total = sum(weight for weight, _ in components)
            match_score = sum(weight * value for weight, value in components) / weight_total
            # Preserve a strong text match when added context reduces averaged embedding
            # scores. Typed contradictions still apply after this floor below.
            match_score = max(match_score, 0.98 * text_similarity + 0.02 * consistency)
            match_score = max(0.0, min(1.0, match_score - contradiction))
            result.append({"question_id": candidate.question_id, "question": candidate.question,
                           "retrieval_score": candidate.rrf_score, "cross_encoder_score": raw,
                           "cross_encoder_probability": cross_probability, "maxsim": maxsim,
                           "mean_cosine": candidate.mean_cosine, "tfidf_cosine": candidate.tfidf_cosine,
                           "numeric_consistency": consistency, "numeric_contradiction": contradiction,
                           "text_similarity": text_similarity, "retrieval_relative": retrieval,
                           "match_score": match_score, "logit": match_score,
                           "channel_ranks": candidate.channel_ranks})
        result.sort(key=lambda row: (-row["logit"], row["question_id"]))
        return result
