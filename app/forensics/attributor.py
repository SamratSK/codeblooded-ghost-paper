"""Soft probabilistic centre/setter attribution with coalition and framing checks."""
from __future__ import annotations

from collections import Counter
from itertools import combinations
import math
from typing import Sequence


def _logsumexp(values: Sequence[float]) -> float:
    if not values:
        return float("-inf")
    peak = max(values)
    return peak + math.log(sum(math.exp(value - peak) for value in values))


def _normalize(rows: list[dict]) -> list[dict]:
    peak = max((row["log_score"] for row in rows), default=0.0)
    weights = [math.exp(max(-700.0, row["log_score"] - peak)) for row in rows]
    total = sum(weights) or 1.0
    for row, weight in zip(rows, weights):
        row["posterior"] = weight / total
    return sorted(rows, key=lambda row: (-row["posterior"], row["hypothesis"], str(row.get("sources"))))


class SoftAttributor:
    """Score artifact origins while preserving candidate uncertainty per fragment."""

    EPISTEMIC_BOUNDARY = (
        "This report estimates which paper or setter artifacts are consistent with the leak. "
        "It does not identify or establish culpability of any individual person."
    )

    def __init__(self, papers: Sequence[dict], bank: Sequence[dict], *, decoy_rate: float = 0.2):
        if not papers or not bank:
            raise ValueError("papers and bank are required for attribution")
        self.papers = list(papers)
        self.bank = list(bank)
        self.decoy_rate = min(0.5, max(0.0, decoy_rate))
        self.q_to_setter = {str(q["id"]): q.get("setter") for q in bank}
        self.question_ids = set(self.q_to_setter)
        self.centres = sorted({p["centre"] for p in papers})
        self.setters = sorted({q.get("setter") for q in bank if q.get("setter") is not None})
        self.centre_questions = {c: set() for c in self.centres}
        for paper in papers:
            self.centre_questions[paper["centre"]].update(map(str, paper.get("questions", [])))
        self.set_questions = {s: {qid for qid, owner in self.q_to_setter.items() if owner == s}
                              for s in self.setters}
        self.question_frequency = Counter(q for questions in self.centre_questions.values() for q in questions)
        self.question_prevalence = {q: self.question_frequency[q] / max(1, len(self.centres))
                                    for q in self.question_ids}

    @staticmethod
    def _distribution(fragment: dict) -> tuple[dict[str, float], float]:
        candidates = fragment.get("candidates", [])
        qprob = {str(row["question_id"]): float(row["probability"])
                 for row in candidates if row.get("question_id") is not None}
        fake = float(fragment.get("p_fake", max(0.0, 1 - sum(qprob.values()))))
        total = sum(qprob.values()) + fake
        if total <= 0:
            return {}, 1.0
        return {q: p / total for q, p in qprob.items()}, fake / total

    def _coverage(self, fragment: dict, covered: set[str]) -> float:
        probs, _ = self._distribution(fragment)
        return sum(prob for qid, prob in probs.items() if qid in covered)

    def _source_loglike(self, fragments: Sequence[dict], covered: set[str]) -> float:
        eta = self.decoy_rate
        base = 1 / max(1, len(self.question_ids))
        total = 0.0
        for fragment in fragments:
            qprob, pfake = self._distribution(fragment)
            mass = sum(prob for q, prob in qprob.items() if q in covered)
            likelihood = pfake + (1 - pfake) * (eta * base + (1 - eta) * mass)
            total += math.log(max(1e-12, likelihood))
        return total

    def _fit_mixture(self, fragments: Sequence[dict], source_sets: Sequence[set[str]], floor: float) -> tuple[float, list[float]]:
        k = len(source_sets)
        if k == 1:
            return self._source_loglike(fragments, source_sets[0]), [1.0]
        pi = [1 / k] * k
        eta, base = self.decoy_rate, 1 / max(1, len(self.question_ids))
        for _ in range(40):
            counts = [0.0] * k
            active = 0
            for fragment in fragments:
                qprob, pfake = self._distribution(fragment)
                if not qprob:
                    continue
                active += 1
                likelihoods = [max(1e-12, sum(p for q, p in qprob.items() if q in covered)) for covered in source_sets]
                weighted = [pi[i] * likelihoods[i] for i in range(k)]
                denom = sum(weighted) or 1.0
                for i in range(k):
                    counts[i] += weighted[i] / denom
            new_pi = [max(floor, value / max(1, active)) for value in counts]
            norm = sum(new_pi)
            pi = [value / norm for value in new_pi]
        score = 0.0
        for fragment in fragments:
            qprob, pfake = self._distribution(fragment)
            mixture_mass = sum(pi[i] * sum(p for q, p in qprob.items() if q in covered)
                               for i, covered in enumerate(source_sets))
            score += math.log(max(1e-12, pfake + (1 - pfake) * (eta * base + (1 - eta) * mixture_mass)))
        return score, pi

    def _posterior_rows(self, fragments: Sequence[dict]) -> list[dict]:
        rows: list[dict] = []
        ncentres, nsetters = max(1, len(self.centres)), max(1, len(self.setters))
        probs = [self._distribution(fragment) for fragment in fragments]
        mean_fake = sum(pfake for _, pfake in probs) / max(1, len(probs))
        noise_ll = sum(math.log(max(1e-12, pfake + (1 - pfake) / max(1, len(self.question_ids))))
                       for _, pfake in probs)
        rows.append({"hypothesis": "fabricated", "sources": [], "log_score": noise_ll})

        singles = []
        for centre in self.centres:
            covered = self.centre_questions[centre]
            ll = self._source_loglike(fragments, covered) - math.log(ncentres)
            row = {"hypothesis": "single_centre", "sources": [centre], "log_score": ll,
                   "mixing_shares": [1.0]}
            rows.append(row)
            singles.append((ll, centre))
        for setter in self.setters:
            covered = self.set_questions[setter]
            ll = self._source_loglike(fragments, covered) - math.log(nsetters)
            rows.append({"hypothesis": "setter", "sources": [setter], "log_score": ll,
                         "mixing_shares": [1.0]})

        top20 = [c for _, c in sorted(singles, reverse=True)[:20]]
        pair_prior = math.log(max(1, math.comb(ncentres, 2)))
        for pair in combinations(top20, 2):
            sets = [self.centre_questions[c] for c in pair]
            if any(not (sets[i] - sets[1 - i]) for i in range(2)):
                continue
            ll, pi = self._fit_mixture(fragments, sets, 0.15)
            rows.append({"hypothesis": "collusion_2", "sources": list(pair),
                         "log_score": ll - pair_prior, "mixing_shares": pi})
        top12 = [c for _, c in sorted(singles, reverse=True)[:12]]
        triple_prior = math.log(max(1, math.comb(ncentres, 3))) if ncentres >= 3 else math.log(1)
        for triple in combinations(top12, 3):
            sets = [self.centre_questions[c] for c in triple]
            if any(not (sets[i] - set.union(*(sets[j] for j in range(3) if j != i))) for i in range(3)):
                continue
            ll, pi = self._fit_mixture(fragments, sets, 0.12)
            rows.append({"hypothesis": "collusion_3", "sources": list(triple),
                         "log_score": ll - triple_prior, "mixing_shares": pi})
        normalized = _normalize(rows)
        for row in normalized:
            row["mean_p_fake"] = mean_fake
        return normalized

    def _tardos(self, fragments: Sequence[dict]) -> list[dict]:
        score = {c: 0.0 for c in self.centres}
        for fragment in fragments:
            qprob, pfake = self._distribution(fragment)
            confidence = 1 - pfake
            for qid, probability in qprob.items():
                prevalence = min(0.999, max(0.001, self.question_prevalence.get(qid, 0.001)))
                pos = math.sqrt((1 - prevalence) / prevalence)
                neg = -math.sqrt(prevalence / (1 - prevalence))
                for centre in self.centres:
                    score[centre] += confidence * probability * (pos if qid in self.centre_questions[centre] else neg)
        return [{"centre": centre, "score": value} for centre, value in
                sorted(score.items(), key=lambda pair: (-pair[1], pair[0]))[:5]]

    def attribute(self, fragments: Sequence[dict], *, merkle_verified: bool | None = None) -> dict:
        if merkle_verified is False:
            return {"error": "INTEGRITY_CHECK_FAILED", "verdict": "INCONCLUSIVE",
                    "message": "Pre-exam integrity roots did not verify; attribution was not run."}
        rows = self._posterior_rows(fragments)
        winner = rows[0] if rows else {"hypothesis": "fabricated", "posterior": 1.0}
        entropy = -sum(row["posterior"] * math.log(row["posterior"])
                       for row in rows if row["posterior"] > 0)
        entropy_norm = entropy / math.log(max(2, len(rows)))
        credible, mass = [], 0.0
        for row in rows:
            credible.append(row)
            mass += row["posterior"]
            if mass >= 0.95:
                break
        framing_warning = False
        loo_winner = None
        if len(fragments) >= 5:
            quality = []
            for idx, fragment in enumerate(fragments):
                qprob, pfake = self._distribution(fragment)
                best_centre_mass = max((sum(p for q, p in qprob.items() if q in self.centre_questions[c])
                                        for c in self.centres), default=0.0)
                confidence = (1 - pfake) * (0.5 * max(qprob.values(), default=0.0) + 0.5 * best_centre_mass)
                quality.append((confidence, idx))
            drop_n = max(1, math.ceil(len(quality) * 0.2))
            drop = {idx for _, idx in sorted(quality)[:drop_n]}
            remaining = [fragment for idx, fragment in enumerate(fragments) if idx not in drop]
            loo_rows = self._posterior_rows(remaining)
            loo_winner = loo_rows[0] if loo_rows else None
            framing_warning = bool(loo_winner and (loo_winner["hypothesis"], loo_winner.get("sources")) !=
                                  (winner["hypothesis"], winner.get("sources")))
        fake_mean = sum(self._distribution(fragment)[1] for fragment in fragments) / max(1, len(fragments))
        if fake_mean >= 0.55 or winner["hypothesis"] == "fabricated" and fake_mean >= 0.35:
            verdict = "LIKELY_FABRICATED"
        elif winner.get("posterior", 0) >= 0.8 and not framing_warning:
            verdict = "HIGH_CONFIDENCE"
        elif winner.get("posterior", 0) >= 0.55 and not framing_warning:
            verdict = "MODERATE_CONFIDENCE"
        else:
            verdict = "INCONCLUSIVE"
        return {
            "integrity": "verified" if merkle_verified is True else "not_provided",
            "verdict": verdict,
            "top_hypotheses": rows[:5],
            "tardos_top5": self._tardos(fragments),
            "normalized_entropy": entropy_norm,
            "credible_set_95": credible,
            "framing_warning": framing_warning,
            "leave_20_percent_out_winner": loo_winner,
            "epistemic_boundary": (
                "This report estimates which paper or setter artifacts are consistent with the leak. "
                "It does not identify or establish culpability of any individual person."
            ),
        }
