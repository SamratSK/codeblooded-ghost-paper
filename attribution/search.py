"""Local hybrid retrieval for matching leaked text to the question bank.

The optional sentence-transformers model is loaded from the local cache only.
No question text is sent to a service. Without the model, BM25, numeric/formula
anchors, fuzzy substring matching, token late interaction, and RRF remain usable.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
import json
import math
import re
from typing import Iterable, Sequence

from papers import DATA

TOKEN_RE = re.compile(r"[a-z]+(?:'[a-z]+)?|\d+(?:\.\d+)?(?:e[+-]?\d+)?|[a-z]+\^?-?\d*", re.I)
NUMBER_RE = re.compile(r"(?<![a-z])(?:\d+(?:\.\d+)?(?:e[+-]?\d+)?|\d+/\d+)(?![a-z])", re.I)
FORMULA_RE = re.compile(r"(?:[a-z]\s*\^\s*-?\d+|[a-z]\s*[=+*/-]\s*[-+\w.^*/()]+|\b(?:sin|cos|tan|log|ln)\s*\([^)]*\))", re.I)
SYNONYMS = {
    "velocity": "speed", "velocities": "speed", "rapid": "fast", "voltage": "potential",
    "emf": "potential", "potential": "potential", "capacitor": "condenser",
    "capacitors": "condenser", "condenser": "condenser", "eigenvalue": "characteristic_root",
    "eigenvalues": "characteristic_root", "characteristic_root": "characteristic_root",
    "enzyme": "biocatalyst", "enzymes": "biocatalyst", "biocatalyst": "biocatalyst",
    "calculate": "find", "determine": "find", "obtain": "find", "approximately": "approx",
    "collide": "impact", "collides": "impact", "collision": "impact", "hit": "impact",
    "hits": "impact", "rebound": "reverse", "rebounds": "reverse", "backwards": "reverse",
    "backward": "reverse", "stationary": "rest", "resting": "rest",
}


def _tokens(text: str) -> list[str]:
    tokens = []
    for value in TOKEN_RE.findall(text):
        token = value.lower()
        if re.fullmatch(r"\d+(?:\.\d+)?(?:e[+-]?\d+)?", token, re.I):
            try:
                token = format(Decimal(token).normalize(), "f")
            except InvalidOperation:
                pass
        tokens.append(SYNONYMS.get(token, token))
    return tokens


def _anchors(text: str) -> set[str]:
    numbers = {"num:" + n.lower().replace(" ", "") for n in NUMBER_RE.findall(text)}
    formulas = {"formula:" + re.sub(r"\s+", "", f.lower()) for f in FORMULA_RE.findall(text)}
    return numbers | formulas


def _char_ngrams(text: str, n: int = 3) -> set[str]:
    compact = re.sub(r"\s+", " ", text.lower()).strip()
    return {compact[i:i + n] for i in range(max(0, len(compact) - n + 1))}


def _dice(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return 2 * len(a & b) / (len(a) + len(b))


def _partial_ratio(query: str, text: str) -> float:
    """Approximate RapidFuzz partial_ratio without a mandatory dependency."""
    q, d = query.lower().strip(), text.lower().strip()
    if not q or not d:
        return 0.0
    try:
        from rapidfuzz.fuzz import partial_ratio
        return float(partial_ratio(q, d)) / 100.0
    except ImportError:
        short, long = (q, d) if len(q) <= len(d) else (d, q)
        if len(short) > 200:
            return SequenceMatcher(None, q, d, autojunk=False).ratio()
        matcher = SequenceMatcher(None, short, long, autojunk=False)
        best = 0.0
        for block in matcher.get_matching_blocks():
            start = max(0, block[1] - block[0])
            window = long[start:start + len(short)]
            best = max(best, SequenceMatcher(None, short, window, autojunk=False).ratio())
        return best


@dataclass(frozen=True)
class SearchResult:
    question_id: str
    text: str
    score: float
    match_probability: float
    triage: str
    channel_ranks: dict[str, int | None]
    features: dict[str, float]
    option_order: None = None

    def to_match(self, leaked_text: str = "") -> dict:
        """Return the shared attribution JSON shape plus review metadata."""
        return {"leaked_text": leaked_text, "question_id": self.question_id,
                "score": self.match_probability, "option_order": self.option_order,
                "search_score": self.score, "triage": self.triage,
                "channel_ranks": self.channel_ranks, "features": self.features}


class QuestionSearch:
    """Index a bank once, then retrieve/rerank leaked fragments locally."""

    def __init__(self, bank: Sequence[dict], *, model: str | None = "sentence-transformers/all-MiniLM-L6-v2",
                 top_k: int = 10, threshold: float = 0.62, use_embeddings: bool = True,
                 rrf_weights: dict[str, float] | None = None):
        if not bank:
            raise ValueError("question bank must not be empty")
        self.bank = list(bank)
        self.top_k = max(1, top_k)
        self.threshold = min(1.0, max(0.0, threshold))
        self.weights = {"anchors": 1.35, "bm25": 1.0, "substring": 1.05,
                        "late_interaction": 1.25, "semantic": 1.2}
        if rrf_weights:
            self.weights.update(rrf_weights)
        self.documents = [self._document(q) for q in self.bank]
        self.doc_tokens = [_tokens(d) for d in self.documents]
        self.doc_counts = [Counter(t) for t in self.doc_tokens]
        self.doc_anchors = [_anchors(d) for d in self.documents]
        self.doc_lengths = [len(t) for t in self.doc_tokens]
        self.avg_length = sum(self.doc_lengths) / len(self.doc_lengths) or 1.0
        self.token_df: Counter[str] = Counter()
        self.anchor_df: Counter[str] = Counter()
        for tokens, anchors in zip(self.doc_tokens, self.doc_anchors):
            self.token_df.update(set(tokens))
            self.anchor_df.update(anchors)
        self.semantic_model = None
        self.semantic_vectors = None
        self.semantic_unavailable_reason = None
        if use_embeddings and model:
            self._load_local_model(model)

    @staticmethod
    def _document(question: dict) -> str:
        text = str(question.get("text", ""))
        options = question.get("options") or []
        return text + (" " + " ".join(map(str, options)) if options else "")

    def _load_local_model(self, model: str) -> None:
        try:
            from sentence_transformers import SentenceTransformer
            self.semantic_model = SentenceTransformer(model, device="cpu",
                                                       model_kwargs={"local_files_only": True})
            self.semantic_vectors = self.semantic_model.encode(
                self.documents, normalize_embeddings=True, convert_to_numpy=True,
                show_progress_bar=False)
        except (ImportError, OSError, ValueError, RuntimeError, TypeError) as exc:
            self.semantic_model = None
            self.semantic_vectors = None
            self.semantic_unavailable_reason = str(exc)

    def _bm25(self, query_tokens: list[str]) -> list[float]:
        n_docs, k1, b = len(self.documents), 1.5, 0.75
        scores = [0.0] * n_docs
        for token, qtf in Counter(query_tokens).items():
            df = self.token_df[token]
            if not df:
                continue
            idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
            for i, counts in enumerate(self.doc_counts):
                tf = counts[token]
                if tf:
                    norm = tf + k1 * (1 - b + b * self.doc_lengths[i] / self.avg_length)
                    scores[i] += idf * tf * (k1 + 1) / norm * min(2, qtf)
        return scores

    def _anchor_scores(self, query_anchors: set[str]) -> list[float]:
        scores = [0.0] * len(self.bank)
        for anchor in query_anchors:
            df = self.anchor_df[anchor]
            if not df:
                continue
            idf = math.log(1 + len(self.bank) / df)
            weight = 1.5 if anchor.startswith("formula:") else 1.25
            for i, anchors in enumerate(self.doc_anchors):
                if anchor in anchors:
                    scores[i] += idf * weight
        return scores

    def _tfidf_cosine(self, query_tokens: list[str]) -> list[float]:
        """Naive TF-IDF cosine baseline, retained for retrieval-quality audits."""
        query_counts = Counter(query_tokens)
        n_docs = len(self.documents)
        query_weights = {t: (1 + math.log(tf)) * math.log(1 + n_docs / self.token_df[t])
                         for t, tf in query_counts.items() if self.token_df[t]}
        query_norm = math.sqrt(sum(v * v for v in query_weights.values())) or 1.0
        result = []
        for counts in self.doc_counts:
            doc_weights = {t: (1 + math.log(tf)) * math.log(1 + n_docs / self.token_df[t])
                           for t, tf in counts.items()}
            dot = sum(query_weights[t] * doc_weights.get(t, 0.0) for t in query_weights)
            doc_norm = math.sqrt(sum(v * v for v in doc_weights.values())) or 1.0
            result.append(dot / (query_norm * doc_norm))
        return result

    def _late_interaction(self, query_tokens: list[str], query_ngrams: set[str]) -> list[float]:
        if not query_tokens:
            return [0.0] * len(self.bank)
        query_unique = list(dict.fromkeys(query_tokens))
        doc_unique = [list(dict.fromkeys(t)) for t in self.doc_tokens]
        results = []
        for doc_tokens in doc_unique:
            if not doc_tokens:
                results.append(0.0)
                continue
            token_scores = []
            for qt in query_unique:
                if qt in doc_tokens:
                    token_scores.append(1.0)
                    continue
                canonical = SYNONYMS.get(qt, qt)
                if any(SYNONYMS.get(dt, dt) == canonical for dt in doc_tokens):
                    token_scores.append(0.9)
                    continue
                qgrams = _char_ngrams(qt)
                token_scores.append(max((_dice(qgrams, _char_ngrams(dt)) for dt in doc_tokens), default=0.0))
            results.append(sum(token_scores) / len(token_scores))
        return results

    @staticmethod
    def _rank(scores: Sequence[float]) -> list[int]:
        return sorted(range(len(scores)), key=lambda i: (-scores[i], i))

    def search(self, query: str, *, top_k: int | None = None) -> list[SearchResult]:
        query = query.strip()
        if not query:
            return []
        limit = max(1, top_k or self.top_k)
        qt, qa, qgrams = _tokens(query), _anchors(query), _char_ngrams(query)
        channels: dict[str, list[float]] = {
            "anchors": self._anchor_scores(qa),
            "bm25": self._bm25(qt),
            "substring": [_partial_ratio(query, d) for d in self.documents],
            "late_interaction": self._late_interaction(qt, qgrams),
        }
        tfidf_scores = self._tfidf_cosine(qt)
        tfidf_rank = {idx: rank + 1 for rank, idx in enumerate(self._rank(tfidf_scores))}
        if self.semantic_model is not None:
            qv = self.semantic_model.encode([query], normalize_embeddings=True,
                                            convert_to_numpy=True, show_progress_bar=False)[0]
            channels["semantic"] = [float(v) for v in self.semantic_vectors @ qv]

        ranks = {name: {idx: rank + 1 for rank, idx in enumerate(self._rank(scores)) if scores[idx] > 0}
                 for name, scores in channels.items()}
        rrf = [0.0] * len(self.bank)
        for name, rank_map in ranks.items():
            for i, rank in rank_map.items():
                rrf[i] += self.weights.get(name, 1.0) / (60 + rank)
        shortlist = self._rank(rrf)[:max(limit * 4, 30)]
        lexical_scores = self._bm25(qt)
        max_bm25 = max(lexical_scores, default=0.0) or 1.0
        results: list[SearchResult] = []
        for i in shortlist:
            exact_tokens = set(qt) & set(self.doc_tokens[i])
            lexical_recall = len(exact_tokens) / max(1, len(set(qt)))
            anchor_recall = len(qa & self.doc_anchors[i]) / max(1, len(qa)) if qa else lexical_recall
            substring = channels["substring"][i]
            late = channels["late_interaction"][i]
            bm25 = lexical_scores[i] / max_bm25
            semantic = max(0.0, channels["semantic"][i]) if "semantic" in channels else 0.0
            consensus = sum(i in ranks[name] for name in ranks) / max(1, len(ranks))
            if qa:
                base = 0.46 * anchor_recall + 0.24 * late + 0.18 * substring + 0.12 * consensus
            elif len(qt) <= 7 and "semantic" in channels:
                base = 0.40 * semantic + 0.24 * late + 0.18 * substring + 0.11 * bm25 + 0.07 * consensus
            elif len(qt) <= 7:
                base = 0.46 * anchor_recall + 0.24 * late + 0.18 * substring + 0.12 * consensus
            else:
                base = 0.34 * max(late, semantic) + 0.26 * substring + 0.22 * max(lexical_recall, anchor_recall) + 0.11 * bm25 + 0.07 * consensus
            if "semantic" in channels and not qa and len(qt) > 7:
                base = 0.88 * base + 0.12 * semantic
            missing_anchors = len(qa - self.doc_anchors[i])
            conflict_penalty = min(0.34, 0.14 + 0.04 * (missing_anchors - 1)) if qa and missing_anchors else 0.0
            score = max(0.0, min(1.0, base - conflict_penalty))
            # This is a transparent ranking-to-triage transform, not a learned calibration.
            # Replace via a held-out Platt/conformal calibration before forensic use.
            features = {"anchor_recall": anchor_recall, "lexical_recall": lexical_recall,
                        "substring": substring, "late_interaction": late, "bm25": bm25,
                        "semantic": semantic, "tfidf_cosine": tfidf_scores[i],
                        "tfidf_rank": float(tfidf_rank[i]), "channel_consensus": consensus,
                        "numeric_conflict_penalty": conflict_penalty,
                        "top_gap": 0.0}
            results.append(SearchResult(str(self.bank[i].get("id", i)), self.documents[i], score,
                                        score, "review", {name: ranks[name].get(i) for name in channels}, features))
        results.sort(key=lambda item: (-item.score, item.question_id))
        top = results[:limit]
        for pos, result in enumerate(top):
            gap = result.score - top[pos + 1].score if pos + 1 < len(top) else 0.0
            probability = 1 / (1 + math.exp(-12 * (result.score - self.threshold + 0.08 * min(1.0, gap))))
            triage = "verified" if probability >= self.threshold else "review" if probability >= self.threshold - 0.16 else "decoy"
            top[pos] = SearchResult(result.question_id, result.text, result.score, probability, triage,
                                    result.channel_ranks, {**result.features, "top_gap": gap})
        return top

    def match(self, query: str) -> dict:
        """Return one best candidate in the format consumed by attribution.attribute."""
        results = self.search(query, top_k=2)
        if not results or results[0].triage != "verified":
            return {"leaked_text": query, "question_id": None, "score": 0.0,
                    "option_order": None, "triage": results[0].triage if results else "unmatched",
                    "suggested_question_id": results[0].question_id if results else None}
        return results[0].to_match(query)


def search_fragments(fragments: Iterable[str], bank: Sequence[dict] | None = None,
                     *, top_k: int = 10, threshold: float = 0.62,
                     model: str | None = "sentence-transformers/all-MiniLM-L6-v2") -> list[dict]:
    """Search multiple snippets with one reusable in-memory question index."""
    if bank is None:
        bank = json.loads((DATA / "bank.json").read_text(encoding="utf-8"))
    engine = QuestionSearch(bank, model=model, top_k=top_k, threshold=threshold)
    return [{"leaked_text": fragment,
             "candidates": [asdict(result) for result in engine.search(fragment)],
             "match": engine.match(fragment)} for fragment in fragments]


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Search the local question bank for leaked text")
    parser.add_argument("query", help="leaked question text or fragment")
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--lexical-only", action="store_true", help="do not load the local embedding model")
    args = parser.parse_args()
    bank = json.loads((DATA / "bank.json").read_text(encoding="utf-8"))
    engine = QuestionSearch(bank, top_k=args.top, use_embeddings=not args.lexical_only)
    print(json.dumps({"semantic_model_loaded": engine.semantic_model is not None,
                      "candidates": [asdict(r) for r in engine.search(args.query)]}, indent=2))


if __name__ == "__main__":
    main()
