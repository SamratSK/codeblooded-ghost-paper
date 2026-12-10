"""Offline adversarial smoke benchmark for app.forensics (no model downloads)."""
from __future__ import annotations

import random
import time

from app.forensics.attributor import SoftAttributor
from app.forensics.calibrator import FakeCalibrator
from app.forensics.reranker import LocalReranker
from app.forensics.retriever import HybridRetriever


def fixture(seed: int = 42):
    rng = random.Random(seed)
    concepts = ["acceleration", "velocity", "resistance", "energy", "force", "pressure", "current", "momentum"]
    contexts = ["incline", "circuit", "projectile", "spring", "fluid", "pendulum", "lens", "reaction"]
    bank = []
    for idx in range(3000):
        topic = idx // 300
        setter = idx % 40
        a, b = rng.randrange(11, 91), rng.randrange(11, 91)
        concept, context = concepts[(idx + topic) % len(concepts)], contexts[(idx * 3 + topic) % len(contexts)]
        formula = f"x^{2 + idx % 3}"
        text = (f"In topic {topic}, calculate the {concept} of an object on a {context} when "
                f"the measured values are {a} and {b} units; evaluate {formula} from 0 to {a % 7 + 2}.")
        bank.append({"id": f"Q{idx + 1:04d}", "topic": topic, "setter": setter,
                     "difficulty": 0.0, "text": text,
                     "options": [f"{a + k} units" for k in range(4)]})
    papers = []
    for centre in range(500):
        used = [0] * 40
        questions = []
        for topic in range(10):
            pool = [q for q in bank[topic * 300:(topic + 1) * 300]
                    if used[q["setter"]] < 6]
            # Bounded retries retain exactly nine per topic and no more than six per setter.
            chosen = []
            while len(chosen) < 9:
                q = rng.choice(pool)
                if q["id"] not in {item["id"] for item in chosen} and used[q["setter"]] < 6:
                    chosen.append(q)
                    used[q["setter"]] += 1
            questions.extend(item["id"] for item in chosen)
        papers.append({"centre": centre, "round": 1, "variant": 0,
                       "questions": questions, "option_order": [[0, 1, 2, 3]] * 90})
    return bank, papers


def _soft(qids, *, confidence=0.96, fake=0.04):
    return [{"candidates": [{"question_id": qid, "probability": confidence}],
             "p_fake": fake} for qid in qids]


def test_forensics_benchmark():
    bank, papers = fixture()
    retrieval = HybridRetriever(bank, use_model=False)
    reranker = LocalReranker(use_model=False)
    timings = {}

    # 1. Cropped and synonym-edited snippet resolves to its source question.
    target = bank[811]
    snippet = target["text"].replace("calculate", "determine").split()
    query = "determine " + " ".join(snippet[12:])
    start = time.perf_counter()
    candidates = retrieval.search(query, top_k=8)
    timings["search"] = time.perf_counter() - start
    assert target["id"] in {row.question_id for row in candidates}
    batch_start = time.perf_counter()
    for question in bank[100:125]:
        words = question["text"].split()
        retrieval.search("determine " + " ".join(words[12:]), top_k=8)
    timings["25_fragments"] = time.perf_counter() - batch_start

    # 2. Swapped numeric constants are exposed as a contradiction feature.
    original_number = str(int(target["text"].split("values are ")[1].split()[0]))
    swapped = target["text"].replace(original_number, str(int(original_number) + 1), 1)
    found = next((row for row in reranker.score(swapped, retrieval.search(swapped, top_k=8))
                  if row["question_id"] == target["id"]), None)
    assert found is not None and found["numeric_contradiction"] > 0

    attributor = SoftAttributor(papers, bank)
    # 3. A setter-memory leak can explain ten items, more than the six-item centre cap.
    setter_qids = [q["id"] for q in bank if q["setter"] == 0][:10]
    result = attributor.attribute(_soft(setter_qids))
    assert result["top_hypotheses"][0]["hypothesis"] == "setter"
    assert result["top_hypotheses"][0]["sources"] == [0]

    # 4. Uneven two-centre collusion (18 + 10 items) survives a decoy share.
    first, second = papers[12], papers[277]
    left = list(dict.fromkeys(first["questions"][:18] + second["questions"][:10]))
    result2 = attributor.attribute(_soft(left) + [{"candidates": [], "p_fake": 1.0} for _ in range(6)])
    assert any(row["hypothesis"] == "collusion_2" and set(row["sources"]) == {12, 277}
               for row in result2["top_hypotheses"])

    # 5. Three independent centre subsets need the three-source model.
    triple_qids = list(dict.fromkeys(papers[31]["questions"][:9] + papers[204]["questions"][:8]
                                    + papers[421]["questions"][:7]))
    result3 = attributor.attribute(_soft(triple_qids) + [{"candidates": [], "p_fake": 1.0} for _ in range(5)])
    assert any(row["hypothesis"] == "collusion_3" and set(row["sources"]) == {31, 204, 421}
               for row in result3["top_hypotheses"])

    # 6. A vague/fabricated leak stays inconclusive/fabricated and integrity failure blocks attribution.
    fake = attributor.attribute([{"candidates": [], "p_fake": 0.95} for _ in range(6)])
    assert fake["verdict"] in {"LIKELY_FABRICATED", "INCONCLUSIVE"}
    blocked = attributor.attribute(_soft([q["id"] for q in bank[:10]]), merkle_verified=False)
    assert blocked["error"] == "INTEGRITY_CHECK_FAILED"
    assert timings["25_fragments"] < 3.0, f"25-fragment retrieval took {timings['25_fragments']:.3f}s"
    print({"tests": 6, "questions": len(bank), "centres": len(papers),
           "single_search_seconds": round(timings["search"], 3),
           "25_fragment_seconds": round(timings["25_fragments"], 3), "status": "PASS"})
