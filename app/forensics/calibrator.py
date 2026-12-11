"""Temperature-style multiclass match calibration with an explicit fake class."""
from __future__ import annotations

import json
import math
import random
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Sequence

from .intake import NUMBER_RE, extract_typed_tokens


def _mutate_first_number(text: str) -> str | None:
    """Change one numeric anchor by one, including decimal and fractional forms."""
    match = NUMBER_RE.search(text)
    if match is None:
        return None
    raw = match.group()
    try:
        if "/" in raw:
            value = Fraction(raw) + 1
            replacement = (str(value.numerator) if value.denominator == 1 else
                           f"{value.numerator}/{value.denominator}")
        else:
            value = Decimal(raw) + Decimal(1)
            replacement = format(value.normalize(), "f") if value else "0"
    except (ValueError, ZeroDivisionError, InvalidOperation):
        return None
    return text[:match.start()] + replacement + text[match.end():]


def _softmax(values: Sequence[float]) -> list[float]:
    if not values:
        return []
    peak = max(values)
    exps = [math.exp(max(-60, min(60, value - peak))) for value in values]
    total = sum(exps) or 1.0
    return [value / total for value in exps]


class FakeCalibrator:
    """Bounded score-to-confidence mapping with an explicit fake class.

    Candidate scores are normalized to [0, 1]. The fake probability depends on the
    strongest candidate's absolute score; it does not shrink merely because top_k grows.
    """

    VERSION = 2

    def __init__(self, *, beta: float = 8.0, tau_fake: float = 0.62,
                 calibrated: bool = False):
        self.beta = beta
        self.tau_fake = tau_fake
        self.calibrated = calibrated
        self.samples = 0

    def probabilities(self, logits: Sequence[float], *, tau_fake: float | None = None) -> list[float]:
        if not logits:
            return []
        scores = [max(0.0, min(1.0, float(value))) for value in logits]
        threshold = self.tau_fake if tau_fake is None else tau_fake
        candidate_shares = _softmax([self.beta * value for value in scores])
        peak = max(scores)
        p_match = 1.0 / (1.0 + math.exp(max(-60.0, min(60.0, -self.beta * (peak - threshold)))))
        return [p_match * share for share in candidate_shares] + [1.0 - p_match]

    def calibrate(self, samples: Sequence[dict], *, persist_to: str | Path | None = None) -> dict:
        """Fit beta/tau_fake by minimizing multiclass log loss; labels are candidate index or None."""
        if len(samples) < 10:
            raise ValueError("calibration needs at least 10 labeled synthetic or review samples")
        labels = [sample.get("label") is None for sample in samples]
        if sum(labels) < 5 or len(labels) - sum(labels) < 5:
            raise ValueError("calibration needs at least five positive matches and five fake/decoy examples")
        # A deterministic grid plus coordinate refinement avoids a hard SciPy dependency.
        best = (float("inf"), self.beta, self.tau_fake)
        for beta in (3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0):
            for tau in (0.30, 0.40, 0.50, 0.58, 0.62, 0.68, 0.74, 0.80):
                loss = self._loss(samples, beta, tau)
                if loss < best[0]:
                    best = (loss, beta, tau)
        loss, beta, tau = best
        step_beta, step_tau = 0.5, 0.5
        for _ in range(40):
            improved = False
            for b, t in ((max(2.0, beta - step_beta), tau), (min(16.0, beta + step_beta), tau),
                         (beta, max(0.2, tau - step_tau)), (beta, min(0.9, tau + step_tau))):
                candidate_loss = self._loss(samples, b, t)
                if candidate_loss + 1e-10 < loss:
                    loss, beta, tau, improved = candidate_loss, b, t, True
            if not improved:
                step_beta *= 0.5
                step_tau *= 0.5
                if max(step_beta, step_tau) < 1e-4:
                    break
        self.beta, self.tau_fake, self.calibrated, self.samples = beta, tau, True, len(samples)
        report = {"version": self.VERSION, "beta": beta, "tau_fake": tau, "log_loss": loss,
                  "samples": len(samples), "calibrated": True, "method": "bounded_synthetic"}
        if persist_to:
            path = Path(persist_to)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report

    @staticmethod
    def _loss(samples: Sequence[dict], beta: float, tau: float) -> float:
        total = 0.0
        for sample in samples:
            scores = [max(0.0, min(1.0, float(value))) for value in sample["logits"]]
            if not scores:
                scores = [0.0]
            shares = _softmax([beta * value for value in scores])
            peak = max(scores)
            p_match = 1.0 / (1.0 + math.exp(max(-60.0, min(60.0, -beta * (peak - tau)))))
            probs = [p_match * share for share in shares] + [1.0 - p_match]
            label = sample.get("label")
            index = len(probs) - 1 if label is None else int(label)
            if not 0 <= index < len(probs):
                raise ValueError("calibration label is outside candidate/fake classes")
            total -= math.log(max(1e-12, probs[index]))
        return total / len(samples)

    @classmethod
    def from_file(cls, path: str | Path) -> "FakeCalibrator":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data.get("version") != cls.VERSION:
            raise ValueError("cached calibration uses an obsolete score scale")
        return cls(beta=float(data["beta"]), tau_fake=float(data["tau_fake"]),
                   calibrated=bool(data.get("calibrated", True)))

    def synthetic_samples(self, bank: Sequence[dict], retriever, reranker, *, seed: int = 42,
                         count: int = 30) -> list[dict]:
        """Generate cropped/paraphrased positives and mutated/random hard decoys locally."""
        rng = random.Random(seed)
        if len(bank) < count * 2:
            raise ValueError("bank is too small for requested synthetic calibration sample")
        samples = []
        selected = rng.sample(list(bank), count * 2)
        for item in selected[:count]:
            text = str(item.get("text", ""))
            words = text.split()
            if len(words) > 7:
                start = rng.randrange(max(1, len(words) - 5))
                fragment = " ".join(words[start:start + min(8, len(words) - start)])
            else:
                fragment = text
            for old, new in (("find", "determine"), ("incline", "ramp"), ("speed", "velocity")):
                fragment = fragment.replace(old, new)
            candidates = retriever.search(fragment, top_k=8)
            ranked = reranker.score(fragment, candidates)
            ids = [row["question_id"] for row in ranked]
            if str(item["id"]) in ids:
                label = ids.index(str(item["id"]))
                samples.append({"logits": [row["logit"] for row in ranked], "label": label})
        for item in selected[count:]:
            text = str(item.get("text", ""))
            tokens = extract_typed_tokens(text)
            if tokens["numbers"]:
                fragment = _mutate_first_number(text) or text
            else:
                fragment = f"fabricated {text[:100]} altered condition {rng.randrange(100, 999)}"
            candidates = retriever.search(fragment, top_k=8)
            ranked = reranker.score(fragment, candidates)
            samples.append({"logits": [row["logit"] for row in ranked], "label": None})
        return samples
