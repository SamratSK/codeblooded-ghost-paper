"""F6: which papers explain a leak, and how sure are we.

A match is {"question_id": "Q0001" | None, "option_order": [2,0,3,1] | None}.
Better to say "can't tell" than to name an innocent centre.
"""
from collections import Counter
from math import comb

CHANCE_LIMIT = 0.01
LEAKED_ORDER_BONUS = 1.0


def tail(n, k, p):
    """P(at least k successes in n tries)."""
    return min(1.0, sum(comb(n, i) * p**i * (1 - p)**(n - i) for i in range(k, n + 1)))


def chance_any(papers, n, k, p):
    """Chance that some paper out of `papers` explains k of n questions by luck."""
    one = tail(n, k, p)
    if one > 1e-9:
        return 1 - (1 - one) ** papers
    return min(1.0, papers * one)


class Index:
    def __init__(self, papers):
        self.papers = papers
        self.orders = [dict(zip(p["questions"], map(tuple, p["option_order"]))) for p in papers]
        self.where = {}
        for n, paper in enumerate(papers):
            for q in paper["questions"]:
                self.where.setdefault(q, []).append(n)


def attribute(matches, papers, bank=None, live=None, unlocked_at=None, first_seen=None):
    """papers: every paper version ever made (or an Index of them).

    live        {(centre, round, variant)} actually released at T
    unlocked_at {centre: time}; with first_seen, centres that unlocked later are ruled out
    """
    index = papers if isinstance(papers, Index) else Index(papers)
    found = {}
    for m in matches:
        if m.get("question_id") in index.where:
            order = m.get("option_order")
            found[m["question_id"]] = tuple(order) if order else None
    result = {"leaked": len(matches), "matched_to_bank": len(found), "sources": [],
              "excluded_by_time": [], "notes": []}

    excluded = set()
    if first_seen is not None and unlocked_at:
        excluded = {c for c, t in unlocked_at.items() if t > first_seen}
        result["excluded_by_time"] = sorted(excluded)

    left = dict(found)
    while left:
        hits, ordered = Counter(), Counter()
        for q, order in left.items():
            for n in index.where[q]:
                hits[n] += 1
                if order and index.orders[n][q] == order:
                    ordered[n] += 1
        for n in list(hits):
            p = index.papers[n]
            # the time cone only applies to the released paper of a centre
            if p["centre"] in excluded and (live is None or (p["centre"], p["round"], p["variant"]) in live):
                del hits[n]
        if not hits:
            break
        score = {n: hits[n] + LEAKED_ORDER_BONUS * ordered[n] for n in hits}
        top = max(score.values())
        best = [n for n in score if score[n] == top]
        n = best[0]
        # chance one random paper holds one of the leftover questions
        p_hit = sum(len(index.where[q]) for q in left) / len(left) / len(index.papers)
        k = hits[n]
        if any(left.values()) and ordered[n]:
            # matching option order too is 24 times less likely by luck
            chance = chance_any(len(index.papers), len(left), ordered[n], p_hit / 24)
            chance = min(chance, chance_any(len(index.papers), len(left), k, p_hit))
        else:
            chance = chance_any(len(index.papers), len(left), k, p_hit)
        if chance >= CHANCE_LIMIT:
            break
        covered = [q for q in left if n in index.where[q]]
        if len(best) > 1:
            result["notes"].append(
                f"{len(best)} papers explain {k} questions equally well; none is named")
            result["tied_centres"] = sorted({index.papers[i]["centre"] for i in best})
        else:
            paper = index.papers[n]
            version = (paper["centre"], paper["round"], paper["variant"])
            result["sources"].append({
                "centre": paper["centre"], "round": paper["round"], "variant": paper["variant"],
                "questions": k, "option_orders_matching": ordered[n], "chance": chance,
                "released": None if live is None else version in live,
            })
        for q in covered:
            del left[q]

    result["unexplained"] = sorted(left)
    result["verdict"] = _verdict(result, left, bank)
    return result


def _verdict(result, left, bank):
    sources = result["sources"]
    if sources:
        if any(s["released"] is False for s in sources):
            result["notes"].append("a never-released version matches: stolen before T")
        if left:
            result["notes"].append(f"{len(left)} questions left over: possible extra source, low confidence")
        return "single source" if len(sources) == 1 else "mixed sources"
    if result["matched_to_bank"] < max(1, result["leaked"] / 2):
        return "likely fabricated"
    if result.get("tied_centres"):
        return "cannot tell"
    if bank:
        setter_of = {q["id"]: q["setter"] for q in bank}
        counts = Counter(setter_of[q] for q in left)
        if counts:
            setter, k = counts.most_common(1)[0]
            setters = len(set(setter_of.values()))
            if chance_any(setters, len(left), k, 1 / setters) < CHANCE_LIMIT:
                result["setter"] = setter
                return "setter memory"
    return "real bank questions, no paper: bank leak or too little evidence"


def shared_wrong_answers(sheets, answers, leaked, min_shared=8, limit=1e-6):
    """Pairs of candidates who gave the same wrong answers on leaked questions.

    sheets {candidate: {question_id: chosen index}} for ONE centre,
    answers {question_id: correct index}. A lead for investigators, not proof.
    """
    wrong = {c: {(q, a) for q, a in s.items() if q in leaked and a != answers[q]}
             for c, s in sheets.items()}
    names, flagged = sorted(wrong), []
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            both = len({q for q, _ in wrong[a]} & {q for q, _ in wrong[b]})
            same = len(wrong[a] & wrong[b])
            if same >= min_shared and tail(both, same, 1 / 3) < limit:
                flagged.append((a, b, same))
    return flagged


# Keep exact-ID attribution backward compatible while exposing text retrieval.
from .search import QuestionSearch, SearchResult, search_fragments
