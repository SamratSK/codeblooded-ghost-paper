"""Temperature-style multiclass match calibration with an explicit fake class."""
from __future__ import annotations

import json
import math
import random
from pathlib import Path
from typing import Sequence

from .intake import extract_typed_tokens


def _softmax(values: Sequence[float]) -> list[float]:
    if not values:
        return []
    peak = max(values)
    exps = [math.exp(max(-60, min(60, value - peak))) for value in values]
    total = sum(exps) or 1.0
    return [value / total for value in exps]


class FakeCalibrator:
    """Fits a scale and fake logit on synthetic/local labeled validation pairs."""

    def __init__(self, *, beta: float = 2.0, tau_fake: float = 0.25,
                 calibrated: bool = False):
        self.beta = beta
        self.tau_fake = tau_fake
        self.calibrated = calibrated
        self.samples = 0

    def probabilities(self, logits: Sequence[float], *, tau_fake: float | None = None) -> list[float]:
        return _softmax([self.beta * float(value) for value in logits] +
                        [self.tau_fake if tau_fake is None else tau_fake])

    def calibrate(self, samples: Sequence[dict], *, persist_to: str | Path | None = None) -> dict:
        """Fit beta/tau_fake by minimizing multiclass log loss; labels are candidate index or None."""
        if len(samples) < 10:
            raise ValueError("calibration needs at least 10 labeled synthetic or review samples")
        labels = [sample.get("label") is None for sample in samples]
        if sum(labels) < 5 or len(labels) - sum(labels) < 5:
            raise ValueError("calibration needs at least five positive matches and five fake/decoy examples")
        # A deterministic grid plus coordinate refinement avoids a hard SciPy dependency.
        best = (float("inf"), self.beta, self.tau_fake)
        for beta in (0.25, 0.4, 0.6, 0.8, 1.0, 1.25, 1.6, 2.0, 2.5, 3.2, 4.0, 5.0, 6.0, 8.0):
            for tau in (-3.0, -2.0, -1.0, -0.5, 0.0, 0.25, 0.5, 1.0, 1.5, 2.0):
                loss = self._loss(samples, beta, tau)
                if loss < best[0]:
                    best = (loss, beta, tau)
        loss, beta, tau = best
        step_beta, step_tau = 0.5, 0.5
        for _ in range(40):
            improved = False
            for b, t in ((max(0.05, beta - step_beta), tau), (beta + step_beta, tau),
                         (beta, tau - step_tau), (beta, tau + step_tau)):
                candidate_loss = self._loss(samples, b, t)
                if candidate_loss + 1e-10 < loss:
                    loss, beta, tau, improved = candidate_loss, b, t, True
            if not improved:
                step_beta *= 0.5
                step_tau *= 0.5
                if max(step_beta, step_tau) < 1e-4:
                    break
        self.beta, self.tau_fake, self.calibrated, self.samples = beta, tau, True, len(samples)
        report = {"beta": beta, "tau_fake": tau, "log_loss": loss,
                  "samples": len(samples), "calibrated": True}
        if persist_to:
            path = Path(persist_to)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report

    @staticmethod
    def _loss(samples: Sequence[dict], beta: float, tau: float) -> float:
        total = 0.0
        for sample in samples:
            logits = [beta * float(value) for value in sample["logits"]] + [tau]
            probs = _softmax(logits)
            label = sample.get("label")
            index = len(probs) - 1 if label is None else int(label)
            if not 0 <= index < len(probs):
                raise ValueError("calibration label is outside candidate/fake classes")
            total -= math.log(max(1e-12, probs[index]))
        return total / len(samples)

    @classmethod
    def from_file(cls, path: str | Path) -> "FakeCalibrator":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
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
                number = tokens["numbers"][0]
                replacement = str(float(number) + 1) if "." in number else str(int(number) + 1)
                fragment = text.replace(number, replacement, 1)
            else:
                fragment = f"fabricated {text[:100]} altered condition {rng.randrange(100, 999)}"
            candidates = retriever.search(fragment, top_k=8)
            ranked = reranker.score(fragment, candidates)
            samples.append({"logits": [row["logit"] for row in ranked], "label": None})
        return samples
