"""F1: fair, traceable papers."""
import hashlib
import json
import random
from pathlib import Path

import numpy as np

DATA = Path(__file__).parent / "data"
ABILITIES = np.array([-1.0, 0.0, 1.0])
PER_TOPIC, SETTER_CAP, HALF_SPREAD = 9, 6, 0.25  # spread 0.5 = target +/- 0.25


def load_bank(path=DATA / "bank.json"):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def fake_bank(seed=0):
    """3,000 placeholder questions with the real shape, for tests."""
    rng = random.Random(seed)
    setters = [s for s in range(40) for _ in range(75)]
    rng.shuffle(setters)
    return [{"id": f"Q{i + 1:04d}", "topic": i // 300, "setter": setters[i],
             "difficulty": round(max(-2.5, min(2.5, rng.gauss(0, 1))), 3),
             "text": f"question {i + 1}", "options": ["a", "b", "c", "d"]}
            for i in range(3000)]


def p_correct(difficulty):
    """Rasch model: chance of a correct answer at each ability in ABILITIES."""
    return 1 / (1 + np.exp(-(ABILITIES - np.asarray(difficulty, float)[..., None])))


class Generator:
    def __init__(self, bank):
        self.bank = bank
        self.p = p_correct([q["difficulty"] for q in bank])
        self.setter = [q["setter"] for q in bank]
        topics = sorted({q["topic"] for q in bank})
        self.pools = [sorted((i for i, q in enumerate(bank) if q["topic"] == t),
                             key=lambda i: bank[i]["difficulty"]) for t in topics]
        self.target = sum(PER_TOPIC * self.p[pool].mean(axis=0) for pool in self.pools)

    def _pick(self, rng):
        """One item from each of 9 difficulty bands per topic, then swap until fair."""
        used, chosen = [0] * (max(self.setter) + 1), []
        for pool in self.pools:
            for band in np.array_split(pool, PER_TOPIC):
                allowed = [int(i) for i in band if used[self.setter[i]] < SETTER_CAP]
                if not allowed:
                    return None
                i = rng.choice(allowed)
                used[self.setter[i]] += 1
                chosen.append(i)
        total = self.p[chosen].sum(axis=0)
        for _ in range(2000):
            worst = np.abs(total - self.target).max()
            if worst <= HALF_SPREAD:
                return chosen
            slot = rng.randrange(len(chosen))
            new = rng.choice(self.pools[slot // PER_TOPIC])
            old = chosen[slot]
            if new in chosen or (self.setter[new] != self.setter[old]
                                 and used[self.setter[new]] >= SETTER_CAP):
                continue
            swapped = total - self.p[old] + self.p[new]
            if np.abs(swapped - self.target).max() < worst:
                used[self.setter[old]] -= 1
                used[self.setter[new]] += 1
                chosen[slot], total = new, swapped
        return None

    def paper(self, seed: bytes, centre: int, round_: int, variant: int):
        """Same inputs, same paper, so anyone holding the seed can re-check it."""
        for attempt in range(50):
            digest = hashlib.sha256(seed + f"|{centre}|{round_}|{variant}|{attempt}".encode()).digest()
            rng = random.Random(digest)
            chosen = self._pick(rng)
            if chosen:
                rng.shuffle(chosen)
                return {"centre": centre, "round": round_, "variant": variant,
                        "questions": [self.bank[i]["id"] for i in chosen],
                        "option_order": [rng.sample(range(4), 4) for _ in chosen]}
        raise RuntimeError("could not build a fair paper from this bank")

    def expected_scores(self, paper):
        index = {q["id"]: i for i, q in enumerate(self.bank)}
        return self.p[[index[q] for q in paper["questions"]]].sum(axis=0)


def certify(papers, bank):
    """Brute-force worst cases over one set of papers, run before release."""
    index = {q["id"]: i for i, q in enumerate(bank)}
    m = np.zeros((len(papers), len(bank)), dtype=np.float32)
    setter_max = 0
    for row, paper in enumerate(papers):
        items = [index[q] for q in paper["questions"]]
        m[row, items] = 1
        setter_max = max(setter_max, int(np.bincount([bank[i]["setter"] for i in items]).max()))
    shared = m @ m.T
    np.fill_diagonal(shared, 0)
    triple = 0
    for i in range(len(papers)):
        both = m[i + 1:] * m[i]          # items paper i shares with each later paper
        common = both @ both.T           # items shared by i, j and k
        np.fill_diagonal(common, 0)
        triple = max(triple, int(common.max(initial=0)))
    gen = Generator(bank)
    scores = np.array([gen.expected_scores(p) for p in papers])
    return {"papers": len(papers), "max_shared_by_2": int(shared.max()),
            "max_shared_by_3": triple, "max_per_setter": setter_max,
            "score_spread": [round(float(x), 3) for x in np.ptp(scores, axis=0)]}
