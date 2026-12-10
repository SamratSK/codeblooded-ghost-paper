"""Four-channel local retrieval with optional BGE token MaxSim and disk caching."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Sequence
import zipfile

from attribution.search import _char_ngrams, _partial_ratio, _tokens
from .intake import extract_typed_tokens


@dataclass(frozen=True)
class Candidate:
    question_id: str
    question: dict
    rrf_score: float
    channel_ranks: dict[str, int | None]
    maxsim: float
    mean_cosine: float
    tfidf_cosine: float


class HybridRetriever:
    """Index a question bank once; every model load is constrained to local files."""

    def __init__(self, bank: Sequence[dict], *, model_name: str | None = "BAAI/bge-small-en-v1.5",
                 cache_dir: str | Path | None = None, top_k: int = 8, use_model: bool = True,
                 rrf_k: int = 60):
        if not bank:
            raise ValueError("question bank must not be empty")
        self.bank = list(bank)
        self.top_k = max(1, top_k)
        self.rrf_k = rrf_k
        self.documents = [self._text(item) for item in self.bank]
        self.tokens = [_tokens(doc) for doc in self.documents]
        self.counts = [Counter(tokens) for tokens in self.tokens]
        self.avg_len = sum(map(len, self.tokens)) / max(1, len(self.tokens))
        self.token_df = Counter(token for row in self.tokens for token in set(row))
        self.postings: dict[str, list[tuple[int, int]]] = {}
        for idx, counts in enumerate(self.counts):
            for token, tf in counts.items():
                self.postings.setdefault(token, []).append((idx, tf))
        n_docs = len(self.bank)
        self.token_idf = {token: math.log(1 + n_docs / df) for token, df in self.token_df.items()}
        self.doc_tfidf_norms = [math.sqrt(sum(((1 + math.log(tf)) * self.token_idf[token]) ** 2
                                             for token, tf in counts.items())) or 1.0
                                for counts in self.counts]
        self.document_ngrams = [_char_ngrams(doc) for doc in self.documents]
        self.numeric_docs = [extract_typed_tokens(doc) for doc in self.documents]
        self.numeric_index: dict[str, set[int]] = {}
        for idx, typed in enumerate(self.numeric_docs):
            for kind, values in typed.items():
                for value in values:
                    self.numeric_index.setdefault(f"{kind}:{value}", set()).add(idx)
        bank_bytes = json.dumps(self.bank, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        self.bank_hash = hashlib.sha256(bank_bytes).hexdigest()
        default_cache = Path(tempfile.gettempdir()) / "ghost-paper-forensics-cache"
        self.cache_dir = Path(cache_dir or os.environ.get("GHOST_FORENSICS_CACHE", default_cache))
        self.model_name = model_name if use_model else None
        self.model = self.tokenizer = None
        self.device = "cpu"
        self.means = None
        self.token_vectors = None
        self.offsets = None
        self.model_status = "disabled" if not use_model else "unavailable"
        self.model_error: str | None = None
        self._rank_cache: dict[str, list[Candidate]] = {}
        if self.model_name:
            self._init_transformer()

    @staticmethod
    def _text(item: dict) -> str:
        options = item.get("options") or []
        return str(item.get("text", "")) + (" " + " ".join(map(str, options)) if options else "")

    def _init_transformer(self) -> None:
        try:
            import numpy as np
            import torch
            from transformers import AutoModel, AutoTokenizer
            self.device = "cuda" if torch.cuda.is_available() else "cpu"
            self.tokenizer = AutoTokenizer.from_pretrained(self.model_name, local_files_only=True)
            self.model = AutoModel.from_pretrained(self.model_name, local_files_only=True).to(self.device).eval()
            if self._read_cache(np):
                self.model_status = "loaded_cache"
                return
            self._encode_bank(torch, np)
            self.model_status = "encoded_local"
            try:
                self._write_cache(np)
            except OSError as exc:
                self.model_error = f"embedding cache write failed: {exc}"
                self.model_status = "encoded_local_cache_failed"
        except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
            self.model = self.tokenizer = None
            self.model_error = str(exc)
            self.model_status = "unavailable"

    def _cache_paths(self) -> tuple[Path, Path]:
        model_tag = re.sub(r"[^A-Za-z0-9_.-]", "_", self.model_name or "disabled")
        stem = f"{model_tag}-{self.bank_hash[:24]}"
        return self.cache_dir / f"{stem}.npz", self.cache_dir / f"{stem}.json"

    def _read_cache(self, np) -> bool:
        archive, manifest = self._cache_paths()
        if not archive.is_file() or not manifest.is_file():
            return False
        try:
            metadata = json.loads(manifest.read_text(encoding="utf-8"))
            if metadata.get("bank_hash") != self.bank_hash or metadata.get("model") != self.model_name:
                return False
            with np.load(archive, allow_pickle=False) as data:
                self.means = data["means"]
                self.token_vectors = data["tokens"]
                self.offsets = data["offsets"]
            return len(self.means) == len(self.bank) and len(self.offsets) == len(self.bank) + 1
        except (OSError, ValueError, KeyError, json.JSONDecodeError, zipfile.BadZipFile):
            self.means = self.token_vectors = self.offsets = None
            return False

    def _encode_batch(self, texts: list[str], torch):
        batch = self.tokenizer(texts, padding=True, truncation=True, max_length=256,
                               return_tensors="pt", return_special_tokens_mask=True)
        special = batch.pop("special_tokens_mask").bool().to(self.device)
        batch = {key: value.to(self.device) for key, value in batch.items()}
        with torch.inference_mode():
            hidden = self.model(**batch).last_hidden_state
            mask = batch["attention_mask"].bool() & ~special
            vectors = torch.nn.functional.normalize(hidden, p=2, dim=-1)
            means = (hidden * mask.unsqueeze(-1)).sum(dim=1) / mask.sum(dim=1, keepdim=True).clamp(min=1)
            means = torch.nn.functional.normalize(means, p=2, dim=-1)
        return vectors.cpu().numpy(), mask.cpu().numpy(), means.cpu().numpy()

    def _encode_bank(self, torch, np) -> None:
        chunks, mean_rows, lengths = [], [], []
        for start in range(0, len(self.documents), 32):
            vectors, masks, means = self._encode_batch(self.documents[start:start + 32], torch)
            mean_rows.extend(means)
            for row, mask in zip(vectors, masks):
                selected = row[mask]
                chunks.append(selected.astype(np.float16))
                lengths.append(len(selected))
        self.means = np.asarray(mean_rows, dtype=np.float32)
        self.offsets = np.concatenate(([0], np.cumsum(lengths))).astype(np.int64)
        self.token_vectors = np.concatenate(chunks, axis=0) if chunks else np.empty((0, self.means.shape[1]), np.float16)

    def _write_cache(self, np) -> None:
        archive, manifest = self._cache_paths()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        temp_archive = archive.with_suffix(".npz.tmp")
        with temp_archive.open("wb") as stream:
            np.savez_compressed(stream, means=self.means, tokens=self.token_vectors, offsets=self.offsets)
        temp_archive.replace(archive)
        temp_manifest = manifest.with_suffix(".json.tmp")
        temp_manifest.write_text(json.dumps({"bank_hash": self.bank_hash, "model": self.model_name,
                                             "count": len(self.bank), "dimension": int(self.means.shape[1])}),
                                 encoding="utf-8")
        temp_manifest.replace(manifest)

    def _bm25(self, query_tokens: list[str]) -> list[float]:
        count, k1, b = len(self.bank), 1.5, 0.75
        scores = [0.0] * count
        for token, qtf in Counter(query_tokens).items():
            df = self.token_df[token]
            if not df:
                continue
            idf = math.log(1 + (count - df + 0.5) / (df + 0.5))
            for idx, tf in self.postings[token]:
                length_norm = tf + k1 * (1 - b + b * len(self.tokens[idx]) / (self.avg_len or 1))
                scores[idx] += idf * tf * (k1 + 1) / length_norm * min(2, qtf)
        return scores

    def _anchors(self, typed: dict[str, list[str]]) -> list[float]:
        scores = [0.0] * len(self.bank)
        for kind, values in typed.items():
            for value in values:
                hits = self.numeric_index.get(f"{kind}:{value}", ())
                if not hits:
                    continue
                idf = math.log(1 + len(self.bank) / len(hits))
                multiplier = 1.5 if kind == "formulas" else 1.25 if kind == "numbers" else 0.55
                weight = idf * multiplier
                for idx in hits:
                    scores[idx] += weight
        return scores

    def _tfidf(self, query_tokens: list[str]) -> list[float]:
        n = len(self.bank)
        query_counts = Counter(query_tokens)
        q = {t: (1 + math.log(f)) * self.token_idf[t]
             for t, f in query_counts.items() if self.token_df[t]}
        qnorm = math.sqrt(sum(v * v for v in q.values())) or 1.0
        dots = [0.0] * n
        for token, qweight in q.items():
            doc_weight_scale = self.token_idf[token]
            for idx, tf in self.postings[token]:
                dots[idx] += qweight * (1 + math.log(tf)) * doc_weight_scale
        return [dots[idx] / (qnorm * self.doc_tfidf_norms[idx]) for idx in range(n)]

    def _substring_scores(self, query: str, pool: list[int]) -> dict[int, float]:
        normalized = re.sub(r"\s+", " ", query.lower()).strip()
        try:
            from rapidfuzz.fuzz import partial_ratio
            return {idx: float(partial_ratio(normalized, self.documents[idx])) / 100.0 for idx in pool}
        except ImportError:
            pass
        grams = _char_ngrams(normalized)
        if len(grams) < 2:
            return {idx: _partial_ratio(query, self.documents[idx]) for idx in pool}
        return {idx: len(grams & self.document_ngrams[idx]) / len(grams) for idx in pool}

    def _encode_query(self, query: str):
        import torch
        vectors, mask, mean = self._encode_batch([query], torch)
        return vectors[0][mask[0]], mean[0]

    def _maxsim(self, qtokens, doc_idx: int) -> float:
        if self.offsets is None or self.token_vectors is None or not len(qtokens):
            return 0.0
        start, end = int(self.offsets[doc_idx]), int(self.offsets[doc_idx + 1])
        if end <= start:
            return 0.0
        import numpy as np
        matrix = self.token_vectors[start:end].astype(np.float32, copy=False)
        return float(np.maximum(qtokens @ matrix.T, 0.0).max(axis=1).mean())

    @staticmethod
    def _rank(scores: Sequence[float]) -> list[int]:
        return sorted(range(len(scores)), key=lambda idx: (-scores[idx], idx))

    def search(self, fragment: str, *, top_k: int | None = None) -> list[Candidate]:
        query = fragment.strip()
        if not query:
            return []
        limit = max(1, top_k or self.top_k)
        cache_key = hashlib.sha256((query + f"|{limit}").encode()).hexdigest()
        if cache_key in self._rank_cache:
            return self._rank_cache[cache_key]
        qt = _tokens(query)
        typed = extract_typed_tokens(query)
        anchor_scores = self._anchors(typed)
        bm25_scores = self._bm25(qt)
        tfidf_scores = self._tfidf(qt)
        # Fast semantic prefilter; candidate union also retains lexical and exact-anchor hits.
        mean_scores = [0.0] * len(self.bank)
        qtokens = None
        if self.model is not None:
            qtokens, qmean = self._encode_query(query)
            mean_scores = [float(value) for value in self.means @ qmean]
        channel_scores: dict[str, list[float]] = {"anchors": anchor_scores, "bm25": bm25_scores}
        if self.model is not None:
            channel_scores["semantic_mean"] = mean_scores
        ranks = {name: {idx: rank + 1 for rank, idx in enumerate(self._rank(scores)) if scores[idx] > 0}
                 for name, scores in channel_scores.items()}
        pool = set(self._rank(mean_scores)[:50]) if self.model is not None else set()
        pool.update(self._rank(bm25_scores)[:max(50, limit * 6)])
        pool.update(self._rank(anchor_scores)[:max(50, limit * 6)])
        pool.update(idx for idx in range(len(self.bank)) if fragment.lower() in self.documents[idx].lower())
        if not pool:
            pool.update(self._rank(tfidf_scores)[:max(50, limit * 6)])
        pool_ids = sorted(pool)
        fuzzy = self._substring_scores(query, pool_ids)
        fuzzy_order = sorted(pool_ids, key=lambda idx: (-fuzzy[idx], idx))
        ranks["substring"] = {idx: rank + 1 for rank, idx in enumerate(fuzzy_order) if fuzzy[idx] > 0}
        maxsim = {idx: self._maxsim(qtokens, idx) for idx in pool_ids} if qtokens is not None else {idx: 0.0 for idx in pool_ids}
        maxsim_order = sorted(pool_ids, key=lambda idx: (-maxsim[idx], idx))
        ranks["late_interaction"] = {idx: rank + 1 for rank, idx in enumerate(maxsim_order) if maxsim[idx] > 0}
        # If token model is absent, lexical MaxSim remains a transparent fallback signal.
        if qtokens is None:
            terms = list(dict.fromkeys(qt))
            for idx in pool_ids:
                doc = set(self.tokens[idx])
                maxsim[idx] = sum(1.0 if t in doc else 0.0 for t in terms) / max(1, len(terms))
            maxsim_order = sorted(pool_ids, key=lambda idx: (-maxsim[idx], idx))
            ranks["late_interaction"] = {idx: rank + 1 for rank, idx in enumerate(maxsim_order) if maxsim[idx] > 0}
        fused: dict[int, float] = {}
        weights = {"anchors": 1.35, "bm25": 1.0, "substring": 1.05,
                   "late_interaction": 1.25, "semantic_mean": 1.2}
        for name, rank_map in ranks.items():
            for idx, rank in rank_map.items():
                fused[idx] = fused.get(idx, 0.0) + weights.get(name, 1.0) / (self.rrf_k + rank)
        selected = sorted(pool_ids, key=lambda idx: (-fused.get(idx, 0.0), idx))[:max(limit * 3, limit)]
        results = [Candidate(str(self.bank[i].get("id", i)), self.bank[i], fused.get(i, 0.0),
                             {name: rank_map.get(i) for name, rank_map in ranks.items()},
                             maxsim.get(i, 0.0), mean_scores[i], tfidf_scores[i]) for i in selected]
        self._rank_cache[cache_key] = results[:limit]
        return self._rank_cache[cache_key]
