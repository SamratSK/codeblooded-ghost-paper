"""Generate, seal, and automatically publish Ghost Paper releases in Supabase."""

import argparse
from datetime import datetime
import fcntl
import json
import logging
import math
import os
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import NamedTemporaryFile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener
from uuid import UUID

from app.relay_client import NoRedirects
from papers import DATA
from papers.matrix import generate_batch, validate_batch
from release import DrandLock, TooEarly
from release.handoff import (
    APPROVALS_NEEDED,
    DEMO_MODE,
    QUICKNET_MODE,
    TRUSTEES,
    import_approval,
    issue_tokens,
    prepare_release,
    read_json,
    release_status,
    sealed_drand_round,
    time_gate_ready,
    validate_approval,
)


LOG = logging.getLogger(__name__)
BUCKET = "ghost-paper"
ACTIVE_STATES = {"generating": "draft", "sealing": "generated", "sealed": "sealed"}


class BackendError(RuntimeError):
    def __init__(self, method, route, status=None):
        self.status = status
        reason = f"HTTP {status}" if status else "unreachable"
        super().__init__(f"Supabase {method} {route} {reason}")


class SetupError(ValueError):
    """An organizer can correct the request and submit it again."""


class Supabase:
    def __init__(self, url, key):
        origin = urlsplit(url)
        local = origin.hostname in {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
        allowed_scheme = origin.scheme == "https" or (origin.scheme == "http" and local)
        if (not allowed_scheme or not origin.hostname or origin.username is not None
                or origin.path not in {"", "/"} or origin.query or origin.fragment):
            raise ValueError("SUPABASE_URL must be an HTTPS origin or local HTTP URL")
        if not key or key.startswith("sb_publishable_"):
            raise ValueError("Set SUPABASE_SECRET_KEY or SUPABASE_SERVICE_ROLE_KEY to a private service key")
        self.origin = url.rstrip("/")
        self.headers = {"apikey": key}
        if not key.startswith("sb_secret_"):
            self.headers["Authorization"] = f"Bearer {key}"
        self.opener = build_opener(NoRedirects())

    def _request(self, route, *, method="GET", params=None, data=None, headers=None):
        url = self.origin + route
        if params:
            url += "?" + urlencode(params)
        request = Request(url, data=data, headers=self.headers | (headers or {}), method=method)
        try:
            with self.opener.open(request, timeout=15) as response:
                return response.read()
        except HTTPError as error:
            with error:
                status = error.code
                if status == 400 and route.startswith("/storage/"):
                    try:
                        if str(json.loads(error.read(4096)).get("statusCode")) == "404":
                            status = 404
                    except (AttributeError, ValueError):
                        pass
            raise BackendError(method, route, status) from None
        except (URLError, TimeoutError):
            raise BackendError(method, route) from None

    def _rest(self, route, *, method="GET", params=None, data=None, prefer=None):
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(data).encode()
        if prefer:
            headers["Prefer"] = prefer
        result = self._request(f"/rest/v1/{route}", method=method, params=params, data=data, headers=headers)
        return json.loads(result) if result else None

    def active_exams(self):
        params = {"status": f"in.({','.join(ACTIVE_STATES)})",
                  "select": "id,exam_number,status,seed,bank_sha256,unlock_at,drand_round,round_available,last_error",
                  "order": "id", "limit": 100}
        while page := self._rest("exams", params=params):
            yield from page
            if len(page) < 100:
                return
            params["id"] = f"gt.{page[-1]['id']}"

    def centres(self, exam_id):
        rows = self._rest("exam_roles", params={"exam_id": f"eq.{exam_id}", "role": "eq.centre",
                                               "select": "centre_number", "order": "centre_number"})
        return [row["centre_number"] for row in rows]

    def update_exam(self, exam, **fields):
        changed = self._rest("exams", method="PATCH", data=fields, prefer="return=representation",
                             params={"id": f"eq.{exam['id']}", "status": f"eq.{exam['status']}", "select": "id"})
        return bool(changed)

    def download(self, path):
        return self._request(f"/storage/v1/object/authenticated/{BUCKET}/{quote(path)}")

    def upload(self, path, data):
        self._request(f"/storage/v1/object/{BUCKET}/{quote(path)}", method="POST", data=data,
                      headers={"Content-Type": "application/json", "x-upsert": "true", "Cache-Control": "no-store"})

    def put_packages(self, rows):
        self._rest("centre_packages", method="POST", data=rows,
                   params={"on_conflict": "exam_id,centre_number"}, prefer="resolution=merge-duplicates")

    def approvals(self, exam_id):
        return self._rest("trustee_approvals", params={"exam_id": f"eq.{exam_id}", "status": "in.(pending,accepted)",
                                                       "select": "trustee_slot,share,status,submitted_at"})

    def verify_approval(self, exam_id, approval, accepted):
        return self._rest("rpc/verify_approval", method="POST", data={
            "p_exam_id": exam_id,
            "p_trustee_slot": approval["trustee_slot"],
            "p_submitted_at": approval["submitted_at"],
            "p_accepted": accepted,
        })

    def publish(self, exam_id, tokens):
        return self._rest("rpc/publish_release", method="POST", data={"p_exam_id": exam_id, "p_tokens": tokens})


def write_private(path, data):
    """Persist a complete file before returning, including across abrupt worker restarts."""
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            os.replace(temporary, path)
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        finally:
            temporary.unlink(missing_ok=True)


class Worker:
    def __init__(self, store, directory, *, local_clock=False, bank=DATA / "bank.json"):
        self.store = store
        self.directory = Path(directory)
        self.local_clock = local_clock
        self.default_bank = Path(bank)

    def _generate(self, exam, directory):
        exam_id = exam["id"]
        bank_path = directory / "bank.json"
        batch_path = directory / "batch.json"
        if bank_path.exists():
            bank_data = bank_path.read_bytes()
        else:
            try:
                bank_data = self.store.download(f"{exam_id}/bank.json")
            except BackendError as error:
                if error.status != 404:
                    raise
                bank_data = self.default_bank.read_bytes()
        bank = json.loads(bank_data)
        batch = None
        if batch_path.exists():
            try:
                cached = read_json(batch_path)
                certificate = validate_batch(bank, cached)
                if certificate["valid"]:
                    batch = cached
                else:
                    LOG.info("Discarding stale cached batch for exam %s: %s", exam_id,
                             "; ".join(certificate["errors"][:3]))
            except (ValueError, KeyError, TypeError) as error:
                LOG.info("Discarding invalid cached batch for exam %s: %s", exam_id, error)
        if batch is None:
            try:
                batch = generate_batch(bank, self.store.centres(exam_id), seed=exam["seed"])
            except ValueError as error:
                raise SetupError(str(error)) from None
            write_private(bank_path, bank_data)
            write_private(batch_path, json.dumps(batch, ensure_ascii=False).encode())
        else:
            # Repair local cache too, so a later restart cannot restore an obsolete layout.
            write_private(batch_path, json.dumps(batch, ensure_ascii=False).encode())
        for path in (bank_path, batch_path):
            self.store.upload(f"{exam_id}/{path.name}", path.read_bytes())
        self.store.update_exam(exam, status="generated", bank_sha256=batch["bank_sha256"], last_error=None)

    def _seal(self, exam, directory):
        exam_id = exam["id"]
        centres = self.store.centres(exam_id)
        batch = read_json(directory / "batch.json")
        bank = json.loads((directory / "bank.json").read_bytes())
        if batch["bank_sha256"] != exam["bank_sha256"] or [paper["centre"] for paper in batch["papers"]] != centres:
            raise SetupError("Frozen batch no longer matches this exam or its centre assignments.")
        unlock_at = math.ceil(datetime.fromisoformat(exam["unlock_at"]).timestamp())
        release = directory / "release"
        if release.exists():
            status = release_status(release)
            if (status["exam"] != exam["exam_number"] or status["unlock_at"] != unlock_at
                    or status["centres"] != centres):
                raise RuntimeError("Private release state does not match the requested seal")
        else:
            if unlock_at <= time.time():
                raise SetupError("Scheduled time passed before sealing. Schedule a new release time.")
            try:
                status = prepare_release(bank, batch, release, centres, unlock_at, exam=exam["exam_number"],
                                         local_clock=self.local_clock, quicknet=not self.local_clock)
            except ValueError as error:
                raise SetupError(str(error)) from None
        drand_round = sealed_drand_round(release)
        packages = []
        for centre in centres:
            package = f"centre-{centre:03d}.package.json"
            credential = f"centre-{centre:03d}.credential.json"
            for name in (package, credential):
                self.store.upload(f"{exam_id}/{name}", (release / "centres" / name).read_bytes())
            packages.append({"exam_id": exam_id, "centre_number": centre, "package_path": f"{exam_id}/{package}",
                             "credential_path": f"{exam_id}/{credential}"})
        for slot in TRUSTEES:
            name = f"trustee-{slot}.json"
            self.store.upload(f"{exam_id}/{name}", (release / "trustees" / name).read_bytes())
        self.store.put_packages(packages)
        self.store.update_exam(exam, status="sealed", drand_round=drand_round, release_mode=status["mode"],
                               last_error=None)

    def _sync_approvals(self, exam_id, release):
        for approval in self.store.approvals(exam_id):
            share = approval["share"]
            if approval["status"] == "accepted":
                if validate_approval(release, share) != approval["trustee_slot"]:
                    raise RuntimeError("Accepted share does not match its trustee slot")
                import_approval(release, share)
                continue
            try:
                valid = validate_approval(release, share) == approval["trustee_slot"]
            except ValueError:
                valid = False
            if self.store.verify_approval(exam_id, approval, valid) and valid:
                import_approval(release, share)

    def _release(self, exam, directory):
        exam_id = exam["id"]
        release = directory / "release"
        status = release_status(release)
        if status["mode"] == DEMO_MODE and not self.local_clock:
            raise RuntimeError("The local rehearsal release requires GHOST_PAPER_LOCAL_CLOCK=1")
        if status["mode"] not in {DEMO_MODE, QUICKNET_MODE} or sealed_drand_round(release) != exam["drand_round"]:
            raise RuntimeError("Private release state does not match the published round")
        self._sync_approvals(exam_id, release)
        if not exam["round_available"]:
            if not time_gate_ready(release):
                return
            if not self.store.update_exam(exam, round_available=True, last_error=None):
                return
        status = release_status(release)
        if len(status["approved"]) < APPROVALS_NEEDED:
            if exam["round_available"] and exam["last_error"]:
                self.store.update_exam(exam, last_error=None)
            return
        tokens_file = directory / "tokens.json"
        if not tokens_file.exists():
            try:
                tokens = issue_tokens(release, status["centres"])
            except TooEarly:
                return
            write_private(tokens_file, json.dumps(tokens).encode())
        self.store.publish(exam_id, read_json(tokens_file))

    def tick(self):
        for exam in self.store.active_exams():
            try:
                directory = self.directory / str(UUID(exam["id"]))
                directory.mkdir(mode=0o700, exist_ok=True)
                match exam["status"]:
                    case "generating":
                        self._generate(exam, directory)
                    case "sealing":
                        self._seal(exam, directory)
                    case "sealed":
                        self._release(exam, directory)
            except SetupError as error:
                LOG.warning("Request for exam %s needs correction: %s", exam["id"], error)
                self.store.update_exam(exam, status=ACTIVE_STATES[exam["status"]], last_error=str(error))
            except (OSError, RuntimeError, TimeoutExpired, ValueError) as error:
                LOG.warning("Exam %s will retry: %s", exam["id"], error)
                message = "Worker will retry. Check the worker log for details."
                if exam["last_error"] != message:
                    self.store.update_exam(exam, last_error=message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process one iteration and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        key = os.environ.get("SUPABASE_SECRET_KEY") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
        store = Supabase(os.environ.get("SUPABASE_URL", ""), key)
        directory = Path(os.environ.get("GHOST_PAPER_WORKER_DIR", "run/hosted-worker"))
        delay = float(os.environ.get("GHOST_PAPER_POLL_SECONDS", "2"))
        if not math.isfinite(delay) or delay <= 0:
            raise ValueError("GHOST_PAPER_POLL_SECONDS must be positive")
        local_clock = os.environ.get("GHOST_PAPER_LOCAL_CLOCK") == "1"
        if not local_clock and not (DrandLock.DRAND / "bin" / "tlockhelper.exe").is_file():
            raise ValueError("Build the Quicknet helper with uv run python drand/build.py --helper-only")
        os.umask(0o077)
        directory.mkdir(parents=True, exist_ok=True)
        if directory.stat().st_mode & 0o077:
            raise ValueError("GHOST_PAPER_WORKER_DIR must be private (chmod 700)")
        worker = Worker(store, directory, local_clock=local_clock)
        with (directory / ".worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Only one worker can use this persistent directory") from None
            LOG.info("Worker ready in %s mode", DEMO_MODE if local_clock else QUICKNET_MODE)
            while True:
                try:
                    worker.tick()
                except BackendError as error:
                    if args.once:
                        raise
                    LOG.warning("Worker will retry: %s", error)
                if args.once:
                    return
                time.sleep(delay)
    except (ValueError, BackendError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
