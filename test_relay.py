"""Exercise organizer publishing and centre retrieval through the token relay."""

from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from zipfile import ZipFile

from app.local import Handler
from app.relay import TokenRelay
from app.relay_client import token_path
from papers import load_bank
from papers.matrix import generate_batch
from release.handoff import import_approval, prepare_release, read_json
from test_lan_handoff import request


class TokenRelayTest(unittest.TestCase):
    def test_relay_delivers_only_the_authorized_centres_published_token(self):
        bank = load_bank()
        batch = generate_batch(bank, [42, 43])
        key = "test-publisher-secret-with-enough-characters"
        origin = "https://relay.example"
        unlock_at = 1_700_000_200

        with TemporaryDirectory() as temp:
            directory = Path(temp) / "release"
            database = Path(temp) / "relay.sqlite3"
            relay = TokenRelay(database, key)
            organizer = SimpleNamespace(args=SimpleNamespace(role="organizer", directory=directory), server_port=8765,
                                        relay=(origin, key))

            def organize(path, body=None):
                return request(Handler, organizer, "127.0.0.1:8765", path, body)

            def http(method, path, secret=None, body=None):
                data = b"" if body is None else body
                env = {"REQUEST_METHOD": method, "PATH_INFO": path, "CONTENT_LENGTH": str(len(data)),
                       "CONTENT_TYPE": "application/json", "wsgi.input": BytesIO(data)}
                if secret:
                    env["HTTP_AUTHORIZATION"] = secret
                results = []
                payload = b"".join(relay(env, lambda status, headers: results.append(int(status.split()[0]))))
                return results[0], payload

            def relay_request(req, timeout):
                status, payload = http(req.get_method(), urlsplit(req.full_url).path,
                                       req.get_header("Authorization"), req.data)
                if status != 200:
                    raise HTTPError(req.full_url, status, "", {}, None)
                return BytesIO(payload)

            with patch("app.relay_client.build_opener", return_value=SimpleNamespace(open=relay_request)):
                with patch("release.handoff.time.time", return_value=unlock_at - 100):
                    release = prepare_release(bank, batch, directory, [42, 43], unlock_at, local_clock=True)
                    status, payload = organize("/exports/centre-042.kit.zip")
                    self.assertEqual(status, 200)
                    with ZipFile(BytesIO(payload)) as kit:
                        package = json.loads(kit.read("centre-files/package.json"))
                        credential = json.loads(kit.read("centre-files/credential.json"))
                        config = json.loads(kit.read("centre-files/relay.json"))
                    self.assertNotEqual(config["key"], key)
                    path = token_path(release["release_id"], 42)
                    reader = "Bearer " + config["key"]
                    self.assertEqual(http("GET", path)[0], 404)
                    self.assertEqual(http("GET", token_path(release["release_id"], 43), reader)[0], 404)
                    self.assertEqual(http("PUT", path, reader)[0], 404)
                    centre = SimpleNamespace(args=SimpleNamespace(role="centre"), server_port=8766,
                                             centre_files=(package, credential), relay=(config["url"], config["key"]))
                    self.assertEqual(request(Handler, centre, "127.0.0.1:8766", "/api/unlock", {"token": ""})[0], 409)
                    for number in (1, 2, 3):
                        share = read_json(directory / "trustees" / f"trustee-{number}.json")
                        import_approval(directory, share)
                    self.assertEqual(organize("/api/token", {"centre": 42})[0], 409)

                with patch("release.handoff.time.time", return_value=unlock_at):
                    status, payload = organize("/api/token", {"centre": 42})
                    self.assertEqual(status, 200)
                    published = json.loads(payload)
                    self.assertTrue(published["relay_published"])
                    self.assertEqual(json.loads(organize("/api/token", {"centre": 42})[1]), published)
                relay = TokenRelay(database, key)
                status, payload = request(Handler, centre, "127.0.0.1:8766", "/api/unlock", {"token": ""})
                self.assertEqual(status, 200, payload[:300])
                self.assertEqual(len(json.loads(payload)["paper"]["questions"]), 90)
