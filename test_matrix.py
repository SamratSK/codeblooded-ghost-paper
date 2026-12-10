"""Regression tests for the batch selector and the frozen matrix certificate."""

from copy import deepcopy
import unittest

from papers import load_bank
from papers.matrix import (
    ITEMS_PER_MATRIX_TOPIC,
    ITEMS_PER_PAPER,
    TOPICS,
    WIDTH,
    _allocate_families,
    _layout,
    _repair,
    generate_batch,
    validate_batch,
)


class MatrixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bank = load_bank()
        cls.batch = generate_batch(cls.bank, range(500), seed=0)

    def test_repository_bank_produces_a_reproducible_certified_batch(self):
        report = validate_batch(self.bank, self.batch)
        self.assertEqual(report, self.batch["certificate"])
        self.assertTrue(report["valid"])
        self.assertEqual(report["papers"], 500)
        self.assertEqual(report["max_shared_by_2"], 3)
        self.assertEqual(report["max_papers_sharing_two_questions"], 2)
        self.assertLessEqual(report["max_per_setter"], 6)
        self.assertLessEqual(max(report["score_spread"]), 0.5)
        self.assertEqual(self.batch, generate_batch(self.bank, reversed(range(500)), seed=0))

    def test_allocator_moves_a_family_to_a_topic_that_needs_it(self):
        questions = {}
        for topic in range(TOPICS):
            for i in range(ITEMS_PER_MATRIX_TOPIC - (topic < 3)):
                question_id = f"fixed-{topic}-{i:03}"
                questions[question_id] = {"id": question_id, "topic": topic}
        for index, choices in enumerate(((0, 1), (0, 2), (0, 2))):
            for topic in choices:
                question_id = f"flex-{index}-{topic}"
                questions[question_id] = {"id": question_id, "topic": topic, "family_id": f"flex-{index}"}

        pools = _allocate_families(questions)
        self.assertEqual([len(pool) for pool in pools], [ITEMS_PER_MATRIX_TOPIC] * TOPICS)
        self.assertIn("flex-0-1", pools[1])

    def test_ten_centres_follow_distinct_seeded_paths(self):
        batch = generate_batch(self.bank, range(42, 52), seed=417)
        self.assertEqual(batch["certificate"]["papers"], 10)
        self.assertEqual(batch["certificate"]["max_shared_by_2"], 0)
        picks = []
        for paper in batch["papers"]:
            selected = set(paper["questions"])
            columns = [next(column for column, question in enumerate(row) if question in selected)
                       for row in batch["matrix"]]
            self.assertGreater(len(set(columns)), 1)
            picks.append(columns)
        self.assertEqual(len(set(map(tuple, picks))), 10)
        for row in range(ITEMS_PER_PAPER):
            self.assertEqual(len({path[row] for path in picks}), 10)
        for path in picks:
            for topic_start in range(0, ITEMS_PER_PAPER, 9):
                topic_path = path[topic_start:topic_start + 9]
                self.assertLessEqual(max(abs(right - left) for left, right in zip(topic_path, topic_path[1:])), 3)
        self.assertEqual(validate_batch(self.bank, batch), batch["certificate"])

    def test_outlier_can_stay_in_reserve(self):
        bank = [{**q, "difficulty": 0.0} for q in self.bank]
        bank[0]["difficulty"] = 3.0
        batch = generate_batch(bank, range(500))
        self.assertNotIn(bank[0]["id"], {question_id for row in batch["matrix"] for question_id in row})
        self.assertEqual(batch["certificate"]["score_spread"], [0.0, 0.0, 0.0])

    def test_repair_can_replace_a_slot_from_its_tier_reserve(self):
        class FirstCell:
            def randrange(self, stop):
                return 0

            def sample(self, population, k):
                return list(population)[:k]

        slots = [f"item-{i}" for i in range(ITEMS_PER_PAPER * WIDTH)]
        questions = {item: {"setter": 0 if row < 7 else 20 + row % 20}
                     for row in range(ITEMS_PER_PAPER) for item in slots[row * WIDTH:(row + 1) * WIDTH]}
        initial_row = set(slots[:WIDTH])
        questions["reserve"] = {"setter": 1}
        reserves = [(["reserve"], [], [])] + [([], [], []) for _ in range(TOPICS - 1)]
        scores = dict.fromkeys(questions, (0.5, 0.5, 0.5))

        _repair(slots, reserves, _layout(1), questions, scores, FirstCell(), max_swaps=4)

        self.assertEqual(slots[0], "reserve")
        self.assertEqual(initial_row - set(slots[:WIDTH]), set(reserves[0][0]))
        self.assertEqual(len(reserves[0][0]), 1)

    def test_validator_rejects_an_overlapping_import(self):
        batch = deepcopy(self.batch)
        first, second = batch["papers"][:2]
        second["questions"] = first["questions"].copy()
        report = validate_batch(self.bank, batch)

        self.assertFalse(report["valid"])
        self.assertEqual(report["max_shared_by_2"], 90)
        self.assertIn("Centres 0 and 1 share 90 questions, above the limit of 3", report["errors"])
        self.assertIn("Centre 1: assignments do not match the frozen matrix", report["errors"])


if __name__ == "__main__":
    unittest.main()
