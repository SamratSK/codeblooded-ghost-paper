"""Verify the two-device file handoff without a live drand network."""

from copy import deepcopy
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from papers import load_bank
from papers.matrix import generate_batch
from release import DrandLock, LocalClock, TooEarly
from release.handoff import QUICKNET_MODE, import_approval, issue_token, prepare_release, read_json, unlock_centre


class HandoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bank = load_bank()
        cls.batch = generate_batch(cls.bank, [42, 43])

    def test_two_device_release_respects_both_gates_and_centre_identity(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp) / "release"
            with patch("release.handoff.time.time", return_value=100):
                status = prepare_release(self.bank, self.batch, directory, [42, 43], 200, local_clock=True)
                self.assertEqual(status["approved"], [])
                for trustee in (1, 2):
                    share = read_json(directory / "trustees" / f"trustee-{trustee}.json")
                    self.assertTrue(import_approval(directory, share))
                self.assertFalse(import_approval(directory, share))
                with self.assertRaisesRegex(PermissionError, "3 different"):
                    issue_token(directory, 42)

                third = read_json(directory / "trustees/trustee-3.json")
                wrong_release = {**third, "release_id": "wrong"}
                with self.assertRaisesRegex(ValueError, "different release"):
                    import_approval(directory, wrong_release)
                self.assertTrue(import_approval(directory, third))
                with self.assertRaises(TooEarly):
                    issue_token(directory, 42)

            with patch("release.handoff.time.time", return_value=200):
                tokens = {centre: issue_token(directory, centre) for centre in (42, 43)}
            package = read_json(directory / "centres/centre-042.package.json")
            credential = read_json(directory / "centres/centre-042.credential.json")

        # The organizer directory is gone. Only the delivered files and token remain.
        with self.assertRaisesRegex(ValueError, "another exam or centre"):
            unlock_centre(package, credential, tokens[43])
        changed = {**package, "manifest": {**package["manifest"], "verify_key": "00" * 32}}
        with self.assertRaisesRegex(ValueError, "different releases or centres"):
            unlock_centre(changed, credential, tokens[42])
        opened = unlock_centre(package, credential, tokens[42])
        self.assertEqual(opened["centre"], 42)
        self.assertEqual(len(opened["paper"]["questions"]), 90)

    def test_rejects_modified_batch_without_creating_output(self):
        changed = deepcopy(self.batch)
        changed["papers"][1]["questions"] = changed["papers"][0]["questions"].copy()
        with TemporaryDirectory() as temp:
            directory = Path(temp) / "release"
            with self.assertRaisesRegex(ValueError, "Batch certification failed"):
                prepare_release(self.bank, changed, directory, [42, 43], 200, local_clock=True)
            self.assertFalse(directory.exists())

    def test_quicknet_release_reuses_public_chain_for_unlock(self):
        clock = LocalClock(clock=lambda: 200)

        def run_helper(command, *, input, capture_output, timeout):
            _, operation, _, relay, _, chain, *extra = command
            self.assertEqual(relay, DrandLock.QUICKNET_RELAYS[0])
            self.assertEqual(chain, DrandLock.QUICKNET_CHAIN)
            data = clock.lock(input, int(extra[1])) if operation == "lock" else clock.unlock(input, 200)
            return subprocess.CompletedProcess(command, 0, stdout=data)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / "release"
            (root / "bin").mkdir()
            (root / "bin/tlockhelper.exe").touch()
            with patch.object(DrandLock, "DRAND", root), patch("release.subprocess.run", side_effect=run_helper) as helper:
                with patch("release.handoff.time.time", return_value=100):
                    status = prepare_release(self.bank, self.batch, directory, [42], 200, quicknet=True)
                    self.assertEqual(status["mode"], QUICKNET_MODE)
                    for trustee in (1, 2, 3):
                        import_approval(directory, read_json(directory / "trustees" / f"trustee-{trustee}.json"))
                    with self.assertRaises(TooEarly):
                        issue_token(directory, 42)
                    self.assertEqual(helper.call_count, 1)

                with patch("release.handoff.time.time", return_value=200):
                    token = issue_token(directory, 42)
                self.assertEqual(helper.call_count, 2)

            package = read_json(directory / "centres/centre-042.package.json")
            credential = read_json(directory / "centres/centre-042.credential.json")
            self.assertEqual(len(unlock_centre(package, credential, token)["paper"]["questions"]), 90)


if __name__ == "__main__":
    unittest.main()
