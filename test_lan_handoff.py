"""Drive the two-device handoffs in memory without opening a network port."""

from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from app.local import Handler, ShareHandler
from papers import load_bank
from papers.matrix import generate_batch
from release.handoff import import_approval, prepare_release, read_json, unlock_centre


class MemoryConnection:
    def __init__(self, request):
        self.request = BytesIO(request)
        self.response = BytesIO()

    def makefile(self, *_):
        return self.request

    def sendall(self, data):
        self.response.write(data)


def request(handler, server, host, path, body=None):
    method = "GET" if body is None else "POST"
    headers = [f"{method} {path} HTTP/1.1", f"Host: {host}", "Connection: close"]
    data = b"" if body is None else json.dumps(body).encode()
    if body is not None:
        headers += [f"Origin: http://{host}", "Content-Type: application/json", f"Content-Length: {len(data)}"]
    wire = ("\r\n".join(headers) + "\r\n\r\n").encode() + data
    connection = MemoryConnection(wire)
    with patch.object(handler, "log_message"):
        handler(connection, ("127.0.0.1", 1), server)
    head, response = connection.response.getvalue().split(b"\r\n\r\n", 1)
    return int(head.split()[1]), response


class LanHandoffTests(unittest.TestCase):
    def test_link_only_delivers_sealed_package_and_published_token(self):
        bank = load_bank()
        batch = generate_batch(bank, [42, 43])
        with TemporaryDirectory() as temp:
            directory = Path(temp) / "release"
            organizer = SimpleNamespace(
                args=SimpleNamespace(role="organizer", directory=directory),
                server_port=8765, published_token=None, handoff={"centre": 42},
            )
            guest = SimpleNamespace(organizer=organizer, centre=42, invite="demo-link",
                                    server_address=("192.168.1.20", 8767))
            address = "192.168.1.20:8767"

            def visit(path, body=None):
                return request(ShareHandler, guest, address, path, body)

            with patch("release.handoff.time.time", return_value=100):
                self.assertEqual(visit("/demo-link/package")[0], 409)
                prepare_release(bank, batch, directory, [42, 43], 200, local_clock=True)
                self.assertEqual(visit("/demo-link/")[0], 200)
                self.assertEqual(visit("/package")[0], 404)
                self.assertEqual(visit("/demo-link/../organizer.json")[0], 404)
                self.assertEqual(visit("/demo-link/centre-042.credential.json")[0], 404)
                self.assertEqual(visit("/demo-link/centre-042.kit.zip")[0], 404)
                self.assertEqual(visit("/demo-link/trustee-1.json")[0], 404)
                self.assertEqual(visit("/api/status")[0], 404)
                self.assertEqual(visit("/api/approve", {"share": 1})[0], 405)
                status, package = visit("/demo-link/package")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(package)["centre"], 42)
                for trustee in range(1, 4):
                    import_approval(directory, read_json(directory / "trustees" / f"trustee-{trustee}.json"))
                self.assertEqual(visit("/demo-link/token")[0], 409)

            with patch("release.handoff.time.time", return_value=200):
                self.assertEqual(visit("/demo-link/token")[0], 409)
                self.assertEqual(request(Handler, organizer, "127.0.0.1:8765", "/api/token", {"centre": 43})[0], 200)
                self.assertEqual(visit("/demo-link/token")[0], 409)
                self.assertEqual(request(Handler, organizer, "127.0.0.1:8765", "/api/token", {"centre": 42})[0], 200)

            status, token = visit("/demo-link/token")
            self.assertEqual(status, 200)
            credential = read_json(directory / "centres/centre-042.credential.json")
            self.assertEqual(len(unlock_centre(json.loads(package), credential, json.loads(token)["token"])
                                 ["paper"]["questions"]), 90)

    def test_private_centre_kit_opens_with_token_only(self):
        bank = load_bank()
        batch = generate_batch(bank, [42, 43])
        unlock_at = 1_700_000_200
        with TemporaryDirectory() as temp:
            directory = Path(temp) / "release"
            organizer = SimpleNamespace(args=SimpleNamespace(role="organizer", directory=directory), server_port=8765)
            with patch("release.handoff.time.time", return_value=unlock_at - 100):
                prepare_release(bank, batch, directory, [42, 43], unlock_at, local_clock=True)
                status, payload = request(Handler, organizer, "127.0.0.1:8765", "/exports/centre-042.kit.zip")
                self.assertEqual(status, 200, payload[:300])
                with ZipFile(BytesIO(payload)) as kit:
                    self.assertEqual(set(kit.namelist()), {
                        "app/local.py", "app/local.html", "app/relay_client.py", "release/__init__.py", "release/handoff.py",
                        "release/shamir.py", "pyproject.toml", "uv.lock", "START_HERE.txt",
                        "centre-files/package.json", "centre-files/credential.json",
                    })
                    package = json.loads(kit.read("centre-files/package.json"))
                    credential = json.loads(kit.read("centre-files/credential.json"))
                    self.assertEqual(package["centre"], 42)
                    self.assertEqual(credential["centre"], 42)
                for trustee in (1, 2, 3):
                    import_approval(directory, read_json(directory / "trustees" / f"trustee-{trustee}.json"))

            with patch("release.handoff.time.time", return_value=unlock_at):
                status, payload = request(Handler, organizer, "127.0.0.1:8765", "/api/token", {"centre": 42})
                self.assertEqual(status, 200)
                token = json.loads(payload)["token"]

        centre = SimpleNamespace(args=SimpleNamespace(role="centre"), server_port=8766,
                                 centre_files=(package, credential))
        status, payload = request(Handler, centre, "127.0.0.1:8766", "/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {"role": "centre", "loaded_centre": 42})
        status, payload = request(Handler, centre, "127.0.0.1:8766", "/api/unlock", {"token": token})
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(payload)["paper"]["questions"]), 90)


if __name__ == "__main__":
    unittest.main()
