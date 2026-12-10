"""Build and verify one tier-shifted batch before sealing exam papers."""

from collections import Counter, defaultdict
from hashlib import sha256
from itertools import combinations
import json
from math import fsum, isfinite
from random import Random

from . import ABILITIES, PER_TOPIC, SETTER_CAP, p_correct


WIDTH = 31
TOPICS = 10
MAX_CENTRES = 500
MAX_SPREAD = 0.5
MAX_OVERLAP = 3
MAX_CANDIDATES_FOR_TWO_ITEMS = 2
SLOTS_PER_TIER = 3
ITEMS_PER_PAPER = TOPICS * PER_TOPIC
ITEMS_PER_MATRIX_TOPIC = PER_TOPIC * WIDTH


def _bank_index(bank):
    questions = {}
    for question in bank:
        if not isinstance(question, dict):
            raise ValueError("Every bank entry must be a question object")
        question_id = question.get("id")
        family = question.get("family_id", question_id)
        topic, setter = question.get("topic"), question.get("setter")
        difficulty = question.get("difficulty")
        if not isinstance(question_id, str) or not question_id.strip() or question_id in questions:
            raise ValueError(f"Missing or duplicate question ID: {question_id!r}")
        if not isinstance(family, str) or not family.strip():
            raise ValueError(f"{question_id}: expected a nonempty question family ID")
        if type(topic) is not int or not 0 <= topic < TOPICS or type(setter) is not int or not 0 <= setter < 40:
            raise ValueError(f"{question_id}: invalid topic or setter")
        try:
            finite = type(difficulty) in (int, float) and isfinite(difficulty)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError(f"{question_id}: expected a finite difficulty")
        text = question.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{question_id}: expected question text")
        options = question.get("options")
        if not isinstance(options, list) or len(options) != 4 or any(
            not isinstance(option, str) or not option.strip() for option in options
        ):
            raise ValueError(f"{question_id}: expected four options")
        questions[question_id] = question

    if Counter(q["setter"] for q in questions.values()) != dict.fromkeys(range(40), 75):
        raise ValueError("The bank needs 3,000 questions, with 75 from each of 40 setters")
    return questions


def _family(question):
    return question.get("family_id", question["id"])


def _bank_digest(questions):
    canonical = json.dumps([questions[q] for q in sorted(questions)], sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


def _allocate_families(questions):
    """Fill topic capacity using augmenting paths through cross-topic families."""
    choices = defaultdict(dict)
    for question_id in sorted(questions):
        question = questions[question_id]
        choices[_family(question)].setdefault(question["topic"], question_id)

    topics = [[] for _ in range(TOPICS)]
    flexible = []
    for family, placements in choices.items():
        if len(placements) == 1:
            topics[next(iter(placements))].append(family)
        else:
            flexible.append(family)

    def place(family, visited):
        for topic in sorted(choices[family], key=lambda t: (len(topics[t]), t)):
            if topic in visited:
                continue
            visited.add(topic)
            residents = topics[topic]
            if len(residents) < ITEMS_PER_MATRIX_TOPIC:
                residents.append(family)
                return True
            for index, resident in enumerate(residents):
                if len(choices[resident]) > 1 and place(resident, visited):
                    residents[index] = family
                    return True
        return False

    unused = [family for family in flexible if not place(family, set())]
    short = [f"topic {topic}: {len(families)}" for topic, families in enumerate(topics)
             if len(families) < ITEMS_PER_MATRIX_TOPIC]
    if short:
        raise ValueError(f"Matrix requires {ITEMS_PER_MATRIX_TOPIC} distinct families per topic; " + ", ".join(short))
    for family in unused:
        topic = min(choices[family], key=lambda t: (len(topics[t]), t))
        topics[topic].append(family)
    return [[choices[family][topic] for family in families] for topic, families in enumerate(topics)]


def _initial_slots(questions, rng):
    slots, reserves = [], []
    for pool in _allocate_families(questions):
        ranked = sorted(pool, key=lambda q: (questions[q]["difficulty"], q))
        start = (len(ranked) - ITEMS_PER_MATRIX_TOPIC) // 2
        end = start + ITEMS_PER_MATRIX_TOPIC
        reserves.append((ranked[:start], [], ranked[end:]))
        for offset in range(start, end, WIDTH):
            row = ranked[offset:offset + WIDTH]
            rng.shuffle(row)
            slots.extend(row)
    return slots, reserves


def _layout(centre_count, seed=0):
    # One seeded column offset per matrix row makes every centre follow a
    # different, repeatable path while preserving the batch overlap geometry.
    path_rng = Random(seed ^ 0x47504D4154524958)
    row_offsets = []
    offset = 0
    for row in range(ITEMS_PER_PAPER):
        if row % PER_TOPIC == 0:
            # Keep the first ten centres inside the grid without wraparound.
            offset = path_rng.randrange(WIDTH - 10 + 1)
        else:
            offset += path_rng.choice((-3, -2, -1, 1, 2, 3))
            if offset < 0:
                offset = -offset
            elif offset > WIDTH - 10:
                offset = 2 * (WIDTH - 10) - offset
        row_offsets.append(offset)
    forms = []
    for index in range(centre_count):
        slope, intercept = divmod(index, WIDTH)
        form = []
        for row in range(ITEMS_PER_PAPER):
            topic, slot = divmod(row, PER_TOPIC)
            tier, tier_slot = divmod(slot, SLOTS_PER_TIER)
            x = topic * SLOTS_PER_TIER + tier_slot
            column = (slope * x + intercept + tier * slope * slope + row_offsets[row]) % WIDTH
            form.append(row * WIDTH + column)
        forms.append(form)
    return forms


def _scores(questions):
    probabilities = p_correct([question["difficulty"] for question in questions.values()])
    return {q: tuple(map(float, row)) for q, row in zip(questions, probabilities, strict=True)}


def _repair(slots, reserves, forms, questions, scores, rng, max_swaps):
    postings = [[] for _ in slots]
    counts, marks = [], []
    setters = {q: question["setter"] for q, question in questions.items()}
    for centre, form in enumerate(forms):
        for position in form:
            postings[position].append(centre)
        ids = [slots[position] for position in form]
        counts.append(Counter(setters[q] for q in ids))
        marks.append(tuple(map(fsum, zip(*(scores[q] for q in ids)))))

    excess = sum(max(0, count - SETTER_CAP) for row in counts for count in row.values())
    targets = [fsum(column) / len(forms) for column in zip(*marks)]
    reserve_start = max_swaps // 2

    def fairness_cost(row):
        return sum(max(0, abs(mark - target) - 0.24) ** 2 for mark, target in zip(row, targets))

    for attempt in range(max_swaps):
        if attempt % 128 == 0:
            columns = tuple(zip(*marks))
            if not excess and all(max(column) - min(column) <= MAX_SPREAD for column in columns):
                return
            if attempt >= reserve_start:
                targets = [fsum(column) / len(forms) for column in columns]

        row = rng.randrange(ITEMS_PER_PAPER)
        left, right = (row * WIDTH + column for column in rng.sample(range(WIDTH), 2))
        topic, slot = divmod(row, PER_TOPIC)
        spare = reserves[topic][slot // SLOTS_PER_TIER]
        spare_index = None
        old = slots[left]
        if spare and attempt >= reserve_start and attempt % 3 == 0:
            spare_index = rng.randrange(len(spare))
            replacements = [(left, old, spare[spare_index])]
        else:
            new = slots[right]
            replacements = [(left, old, new), (right, new, old)]

        changes = [(centre, old_id, new_id) for position, old_id, new_id in replacements
                   for centre in postings[position]]
        setter_delta = 0
        for centre, old_id, new_id in changes:
            previous, incoming = setters[old_id], setters[new_id]
            if previous != incoming:
                count = counts[centre]
                setter_delta += (count[incoming] >= SETTER_CAP) - (count[previous] > SETTER_CAP)
        if setter_delta > 0:
            continue

        updated = [tuple(mark + after - before for mark, before, after in
                         zip(marks[centre], scores[old_id], scores[new_id]))
                   for centre, old_id, new_id in changes]
        if setter_delta == 0 and sum(fairness_cost(values) - fairness_cost(marks[centre])
                                    for (centre, _, _), values in zip(changes, updated)) > 1e-12:
            continue

        for position, _, item in replacements:
            slots[position] = item
        if spare_index is not None:
            spare[spare_index] = old
        excess += setter_delta
        for (centre, old_id, new_id), values in zip(changes, updated):
            counts[centre][setters[old_id]] -= 1
            counts[centre][setters[new_id]] += 1
            marks[centre] = values


def _certificate(papers, questions, scores):
    errors, masks, marks = [], [], []
    roster = []
    exposure = defaultdict(int)
    family_bits = {family: 1 << i for i, family in enumerate(sorted({_family(q) for q in questions.values()}))}
    max_setter = 0
    topics = dict.fromkeys(range(TOPICS), PER_TOPIC)

    for paper_index, paper in enumerate(papers):
        if not isinstance(paper, dict):
            raise ValueError("Every batch entry must be a paper object")
        centre = paper.get("centre")
        if type(centre) is not int or not 0 <= centre <= 65535:
            raise ValueError(f"Invalid centre ID: {centre!r}")
        roster.append(centre)
        ids, orders = paper.get("questions"), paper.get("option_order")
        if not isinstance(ids, list) or len(ids) != ITEMS_PER_PAPER or any(
            not isinstance(q, str) or q not in questions for q in ids
        ):
            raise ValueError(f"Centre {centre}: expected 90 known question IDs")
        if not isinstance(orders, list) or len(orders) != len(ids) or any(
            not isinstance(order, list) or len(order) != 4 or
            any(type(i) is not int for i in order) or set(order) != {0, 1, 2, 3} for order in orders
        ):
            raise ValueError(f"Centre {centre}: invalid option ordering")
        items = [questions[q] for q in ids]
        families = {_family(item) for item in items}
        if len(families) != ITEMS_PER_PAPER or Counter(item["topic"] for item in items) != topics:
            errors.append(f"Centre {centre}: requires 90 distinct questions, nine per topic")
        setter_count = Counter(q["setter"] for q in items).most_common(1)[0]
        setter, count = setter_count
        if count > SETTER_CAP:
            errors.append(f"Centre {centre}: setter {setter} contributes {count} questions")
        max_setter = max(max_setter, count)
        masks.append(sum(family_bits[family] for family in families))
        marks.append(tuple(map(fsum, zip(*(scores[q] for q in ids)))))
        for family in families:
            exposure[family] |= 1 << paper_index

    if len(roster) != len(set(roster)):
        errors.append("Each centre must appear once in a matrix batch")
    spreads = []
    for ability, column in zip(ABILITIES, zip(*marks), strict=True):
        low, high = min(column), max(column)
        spreads.append(high - low)
        if high - low > MAX_SPREAD + 1e-12:
            errors.append(f"Ability {ability:g}: spread {high - low:.6f} exceeds {MAX_SPREAD} marks "
                          f"(centres {roster[column.index(low)]} and {roster[column.index(high)]})")

    overlap, left_centre, right_centre = max(
        (((left & right).bit_count(), a, b) for (a, left), (b, right) in combinations(zip(roster, masks), 2)),
        default=(0, None, None),
    )
    pair_exposure = max(((left & right).bit_count() for left, right in combinations(exposure.values(), 2)), default=0)
    if overlap > MAX_OVERLAP:
        errors.append(f"Centres {left_centre} and {right_centre} share {overlap} questions, "
                      f"above the limit of {MAX_OVERLAP}")
    if pair_exposure > MAX_CANDIDATES_FOR_TWO_ITEMS:
        errors.append(f"Two questions appear together in {pair_exposure} papers, above the limit of 2")
    return {"valid": not errors, "errors": errors, "papers": len(papers), "score_spread": spreads,
            "max_per_setter": max_setter, "max_shared_by_2": overlap,
            "max_papers_sharing_two_questions": pair_exposure}


def validate_batch(bank, batch):
    """Recompute the certificate from a saved batch and its original bank."""
    questions = _bank_index(bank)
    if not isinstance(batch, dict) or batch.get("bank_sha256") != _bank_digest(questions):
        raise ValueError("The batch belongs to a different question bank")
    papers, matrix = batch.get("papers"), batch.get("matrix")
    if not isinstance(papers, list) or not 1 <= len(papers) <= MAX_CENTRES:
        raise ValueError(f"Expected a batch of 1–{MAX_CENTRES} papers")
    if not isinstance(matrix, list) or len(matrix) != ITEMS_PER_PAPER:
        raise ValueError(f"Expected a {ITEMS_PER_PAPER}-row question matrix")

    slots = []
    for row, candidates in enumerate(matrix):
        if not isinstance(candidates, list) or len(candidates) != WIDTH or any(
            not isinstance(q, str) or q not in questions or questions[q]["topic"] != row // PER_TOPIC
            for q in candidates
        ):
            raise ValueError(f"Matrix row {row + 1}: expected {WIDTH} candidates from topic {row // PER_TOPIC}")
        slots.extend(candidates)
    if len({_family(questions[q]) for q in slots}) != len(slots):
        raise ValueError("Every matrix cell needs its own question family")

    report = _certificate(papers, questions, _scores(questions))
    round_ = batch.get("round")
    if type(round_) is not int or not 0 <= round_ <= 15:
        raise ValueError("Exam round must be between 0 and 15")
    layout_seed = batch.get("layout_seed", 0)
    if type(layout_seed) is not int:
        raise ValueError("Expected an integer layout seed")
    for paper, form in zip(papers, _layout(len(papers), layout_seed), strict=True):
        if paper.get("round") != round_ or paper.get("variant") != 0:
            report["errors"].append(f"Centre {paper['centre']}: incorrect round or variant")
        if set(paper["questions"]) != {slots[position] for position in form}:
            report["errors"].append(f"Centre {paper['centre']}: assignments do not match the frozen matrix")
    report["valid"] = not report["errors"]
    return report


def generate_batch(bank, centres, seed=0, round_=1, max_swaps=50_000):
    """Produce one certified question set per centre in the release module's paper format."""
    centres = list(centres)
    if (not 1 <= len(centres) <= MAX_CENTRES or
            any(type(centre) is not int or not 0 <= centre <= 65535 for centre in centres) or
            len(set(centres)) != len(centres)):
        raise ValueError(f"Expected 1–{MAX_CENTRES} distinct centre IDs from 0 to 65535")
    if type(round_) is not int or not 0 <= round_ <= 15:
        raise ValueError("Exam round must be between 0 and 15")
    if type(max_swaps) is not int or max_swaps < 0:
        raise ValueError("Swap limit must be a nonnegative integer")

    questions = _bank_index(bank)
    rng = Random(seed)
    slots, reserves = _initial_slots(questions, rng)
    forms = _layout(len(centres), seed)
    _repair(slots, reserves, forms, questions, _scores(questions), rng, max_swaps)
    papers = []
    for centre, form in zip(sorted(centres), forms, strict=True):
        ids = [slots[position] for position in form]
        paper_rng = Random(sha256(f"{seed}|{round_}|{centre}".encode()).digest())
        paper_rng.shuffle(ids)
        papers.append({"centre": centre, "round": round_, "variant": 0, "questions": ids,
                       "option_order": [paper_rng.sample(range(4), 4) for _ in ids]})

    batch = {"bank_sha256": _bank_digest(questions), "round": round_, "layout_seed": seed, "papers": papers,
             "matrix": [slots[start:start + WIDTH] for start in range(0, len(slots), WIDTH)]}
    certificate = validate_batch(bank, batch)
    if not certificate["valid"]:
        detail = "\n".join(certificate["errors"][:8])
        raise ValueError(f"Matrix batch did not pass certification after {max_swaps} allowed swaps:\n{detail}")
    batch["certificate"] = certificate
    return batch
