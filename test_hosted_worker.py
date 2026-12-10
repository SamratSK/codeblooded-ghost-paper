"""Exercise automatic release with real file handoff and a controlled clock."""

from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.hosted_worker import BackendError, Worker
from papers import DATA
from release import DrandLock
from release.handoff import QUICKNET_MODE, read_json, sealed_drand_round, unlock_centre


EXAM_ID = "ac23cc9e-9caf-4ee5-ab31-cba41597a75b"


class Store:
    def __init__(self):
        self.exam = {"id": EXAM_ID, "exam_number": 9, "seed": 0, "status": "generating", "last_error": None,
                     "drand_round": None, "round_available": False}
        self.files = {f"{EXAM_ID}/bank.json": (DATA / "bank.json").read_bytes()}
        self.packages = []
        self.submissions = []
        self.publish_attempts = []
        self.reject_first_publish = False

    def active_exams(self):
        if self.exam["status"] in {"generating", "sealing", "sealed"}:
            yield dict(self.exam)

    def centres(self, exam_id):
        return [42, 43]

    def update_exam(self, exam, **fields):
        if exam["status"] != self.exam["status"]:
            return False
        self.exam.update(fields)
        return True

    def download(self, path):
        return self.files[path]

    def upload(self, path, data):
        self.files[path] = data

    def put_packages(self, rows):
        self.packages = rows

    def approvals(self, exam_id):
        return [dict(row) for row in self.submissions if row["status"] != "rejected"]

    def verify_approval(self, exam_id, approval, accepted):
        row = next(row for row in self.submissions if row["trustee_slot"] == approval["trustee_slot"])
        if row["submitted_at"] != approval["submitted_at"]:
            return False
        row["status"] = "accepted" if accepted else "rejected"
        return True

    def publish(self, exam_id, tokens):
        self.publish_attempts.append(tokens)
        if self.reject_first_publish and len(self.publish_attempts) == 1:
            raise BackendError("POST", "rpc/publish_release", 503)
        self.exam["status"] = "released"
        return tokens


class WorkerTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.directory = Path(root.name)
        self.release = self.directory / EXAM_ID / "release"
        self.store = Store()
        self.worker = Worker(self.store, self.directory, local_clock=True, bank=self.directory / "missing-bank.json")
        self.now = 100
        timer = patch("app.hosted_worker.time.time", side_effect=lambda: self.now)
        timer.start()
        self.addCleanup(timer.stop)
        self.worker.tick()
        self.assertEqual(self.store.exam["status"], "generated")
        self.assertEqual(self.store.files[f"{EXAM_ID}/bank.json"], (DATA / "bank.json").read_bytes())
        self.store.exam.update(status="sealing", unlock_at=datetime.fromtimestamp(200, UTC).isoformat())
        self.worker.tick()
        self.assertEqual(self.store.exam["status"], "sealed")
        self.assertEqual([row["centre_number"] for row in self.store.packages], [42, 43])

    def submit(self, slot, from_slot=None):
        share = read_json(self.release / "trustees" / f"trustee-{from_slot or slot}.json")
        self.store.submissions.append({"trustee_slot": slot, "share": share, "status": "pending",
                                       "submitted_at": f"{self.now}:{slot}"})

    def test_early_quorum_waits_for_round(self):
        for slot in (1, 2, 3):
            self.submit(slot)
        self.worker.tick()
        self.assertFalse(self.store.exam["round_available"])
        self.assertEqual(self.store.publish_attempts, [])
        self.now = 200
        self.worker.tick()
        self.assertEqual(self.store.exam["status"], "released")
        self.assertTrue(self.store.exam["round_available"])

    def test_late_quorum_checks_slot_and_keeps_original_tokens_across_restart(self):
        self.submit(1)
        self.submit(2)
        self.submit(4, from_slot=1)
        self.worker.tick()
        self.assertEqual(self.store.submissions[-1]["status"], "rejected")
        self.now = 200
        self.worker.tick()
        self.assertTrue(self.store.exam["round_available"])
        self.assertEqual(self.store.publish_attempts, [])

        self.now = 201
        self.submit(3)
        self.store.reject_first_publish = True
        with self.assertLogs("app.hosted_worker", level="WARNING"):
            self.worker.tick()
        self.assertEqual(self.store.exam["status"], "sealed")
        restarted = Worker(self.store, self.directory, local_clock=True)
        restarted.tick()
        self.assertEqual(self.store.exam["status"], "released")
        first, second = self.store.publish_attempts
        self.assertEqual(first, second)
        package = read_json(self.release / "centres/centre-042.package.json")
        credential = read_json(self.release / "centres/centre-042.credential.json")
        self.assertEqual(len(unlock_centre(package, credential, second["42"])["paper"]["questions"]), 90)
        with self.assertRaisesRegex(ValueError, "another exam or centre"):
            unlock_centre(package, credential, second["43"])


class SealedRoundTests(unittest.TestCase):
    def test_round_comes_from_tlock_ciphertext(self):
        chain = DrandLock.QUICKNET_CHAIN
        lock = f"age-encryption.org/v1\n-> tlock 67890 {chain}\nciphertext".encode()
        with patch("release.handoff.read_json", return_value={"mode": QUICKNET_MODE, "public": {"box": lock.hex()}}):
            self.assertEqual(sealed_drand_round(Path("unused")), 67890)
        lock = lock.replace(chain.encode(), b"wrong-chain")
        with patch("release.handoff.read_json", return_value={"mode": QUICKNET_MODE, "public": {"box": lock.hex()}}):
            with self.assertRaisesRegex(ValueError, "Missing pinned Quicknet round"):
                sealed_drand_round(Path("unused"))


if __name__ == "__main__":
    unittest.main()
