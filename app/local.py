"""Serve a local organizer or offline centre screen for the release demo."""

import argparse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from threading import Thread
import time
from zipfile import ZIP_DEFLATED, ZipFile

from .relay_client import (
    RELAY_KEY_ENV, TokenPending, fetch_token, https_origin, publish_token, publisher_key, reader_key, token_path,
)
from release import TooEarly
from release.handoff import (
    DEMO_MODE,
    DRAND_MODE,
    QUICKNET_MODE,
    import_approval,
    issue_token,
    prepare_release,
    read_json,
    release_status,
    unlock_centre,
)


PAGE = Path(__file__).with_suffix(".html")
SHARE_PAGE = Path(__file__).with_name("share.html")
ROOT = PAGE.resolve().parent.parent
MAX_REQUEST_BYTES = 256 * 1024


def centre_kit(directory, centre, relay=None):
    """Bundle the offline viewer with one centre's encrypted paper and private credential."""
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as bundle:
        for name in ("app/local.py", "app/local.html", "app/relay_client.py", "release/__init__.py",
                     "release/handoff.py", "release/shamir.py", "pyproject.toml", "uv.lock"):
            bundle.write(ROOT / name, name)
        for kind in ("package", "credential"):
            bundle.write(directory / "centres" / f"centre-{centre:03d}.{kind}.json", f"centre-files/{kind}.json")
        if relay is not None:
            url, key = relay
            release_id = release_status(directory)["release_id"]
            bundle.writestr("centre-files/relay.json", json.dumps({
                "url": url,
                "key": reader_key(key, token_path(release_id, centre)),
            }))
        unlock = ("Click Unlock paper after the organizer publishes the token. The app fetches it over HTTPS."
                  if relay else "Paste the token the organizer sends and click Unlock paper. You can unlock offline.")
        bundle.writestr("START_HERE.txt", f"""Ghost Paper · Centre {centre}

1. Extract this private ZIP and open a terminal in the extracted folder.
2. With uv installed, run this command while online to set up and start the viewer:

   uv run --locked python -m app.local centre --kit

3. Open http://127.0.0.1:8766 in your browser. Your encrypted paper is already loaded.
4. {unlock}
""")
    return buffer.getvalue()


class Handler(BaseHTTPRequestHandler):
    def _send(self, status, body, content_type, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, body):
        self._send(status, json.dumps(body, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _allowed(self):
        host = self.headers.get("Host")
        port = self.server.server_port
        return host in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _status(self):
        if self.server.args.role == "centre":
            status = {"role": "centre"}
            if self.server.centre_files is not None:
                package, _ = self.server.centre_files
                status["loaded_centre"] = package.get("centre")
            if getattr(self.server, "relay", None) is not None:
                status["relay_enabled"] = True
            return status
        args = self.server.args
        handoff = getattr(self.server, "handoff", None)
        if not (args.directory / "organizer.json").is_file():
            return {"role": "organizer", "release": None, "centres": args.centres,
                    "handoff": handoff,
                    "mode": DEMO_MODE if args.local_clock else QUICKNET_MODE if args.quicknet else DRAND_MODE}
        return {"role": "organizer", "release": release_status(args.directory), "handoff": handoff}

    def _download(self, filename):
        directory = self.server.args.directory
        status = release_status(directory)
        trustees = {f"trustee-{index}.json" for index in range(1, 6)}
        centres = {f"centre-{centre:03d}.{kind}.json" for centre in status["centres"]
                   for kind in ("package", "credential")}
        kits = {f"centre-{centre:03d}.kit.zip": centre for centre in status["centres"]}
        if filename in kits:
            kit = centre_kit(directory, kits[filename], getattr(self.server, "relay", None))
            self._send(200, kit, "application/zip", filename)
            return
        if filename in trustees:
            folder = "trustees"
        elif filename in centres:
            folder = "centres"
        else:
            self._json(404, {"error": "Unknown export file"})
            return
        self._send(200, (directory / folder / filename).read_bytes(), "application/json", filename)

    def do_GET(self):
        if not self._allowed():
            self._json(403, {"error": "Open this app from its local address"})
            return
        try:
            if self.path == "/":
                self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/status":
                self._json(200, self._status())
            elif self.server.args.role == "organizer" and self.path.startswith("/exports/"):
                self._download(self.path.removeprefix("/exports/"))
            else:
                self._json(404, {"error": "Unknown page"})
        except (OSError, ValueError) as error:
            self._json(400, {"error": str(error)})

    def _request_json(self):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Expected a JSON request")
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= MAX_REQUEST_BYTES:
            raise ValueError("Invalid request size")
        value = json.loads(self.rfile.read(size))
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object")
        return value

    def do_POST(self):
        if not self._allowed() or self.headers.get("Origin") != "http://" + self.headers["Host"]:
            self._json(403, {"error": "Use the app from the same localhost page"})
            return
        args = self.server.args
        try:
            data = self._request_json()
            if args.role == "centre" and self.path == "/api/unlock":
                centre_files = self.server.centre_files
                token = data.get("token")
                if centre_files is None:
                    centre_files = data.get("package"), data.get("credential")
                elif not token and (relay := getattr(self.server, "relay", None)):
                    package, _ = centre_files
                    token = fetch_token(*relay, package["release_id"], package["centre"])
                self._json(200, unlock_centre(*centre_files, token))
            elif args.role == "organizer" and self.path == "/api/seal":
                from papers import load_bank

                delay = data.get("delay")
                if type(delay) is not int or not 1 <= delay <= 3600:
                    raise ValueError("Choose a delay from 1 to 3,600 seconds")
                state = prepare_release(load_bank(), read_json(args.batch), args.directory, args.centres,
                                        int(time.time()) + delay, args.exam, local_clock=args.local_clock,
                                        quicknet=args.quicknet)
                self.server.published_token = None
                self._json(200, state)
            elif args.role == "organizer" and self.path == "/api/approve":
                added = import_approval(args.directory, data.get("share"))
                self._json(200, {"added": added, "release": release_status(args.directory)})
            elif args.role == "organizer" and self.path == "/api/token":
                centre = data.get("centre")
                token = issue_token(args.directory, centre)
                handoff = getattr(self.server, "handoff", None)
                if handoff and centre == handoff["centre"]:
                    self.server.published_token = token
                result = {"token": token}
                if relay := getattr(self.server, "relay", None):
                    release_id = release_status(args.directory)["release_id"]
                    try:
                        result["token"] = publish_token(*relay, release_id, centre, token)
                        result["relay_published"] = True
                    except RuntimeError as error:
                        result["relay_error"] = str(error)
                self._json(200, result)
            else:
                self._json(404, {"error": "Unknown action"})
        except TooEarly:
            self._json(409, {"error": "Release blocked. Waiting for the target time or drand round."})
        except TokenPending as error:
            self._json(409, {"error": str(error)})
        except PermissionError as error:
            self._json(409, {"error": str(error)})
        except (OSError, RuntimeError, ValueError) as error:
            self._json(400, {"error": str(error)})


class ShareHandler(Handler):
    """Serve one centre's sealed package and an organizer-published token on the LAN."""

    def log_message(self, format, *args):
        # The invite path should not appear in access logs.
        pass

    def do_GET(self):
        host, port = self.server.server_address
        prefix = "/" + self.server.invite + "/"
        expected_host = host if port == 80 else f"{host}:{port}"
        if self.headers.get("Host") != expected_host or not self.path.startswith(prefix):
            self._json(404, {"error": "Unknown handoff link"})
            return

        route = self.path.removeprefix(prefix)
        organizer = self.server.organizer
        if route == "":
            page = SHARE_PAGE.read_text(encoding="utf-8").replace("__CENTRE__", str(self.server.centre))
            self._send(200, page.encode(), "text/html; charset=utf-8")
        elif route == "package":
            filename = f"centre-{self.server.centre:03d}.package.json"
            file = organizer.args.directory / "centres" / filename
            try:
                self._send(200, file.read_bytes(), "application/json", filename)
            except FileNotFoundError:
                self._json(409, {"error": "The organizer has not sealed this paper yet."})
        elif route == "token":
            token = organizer.published_token
            if token is None:
                self._json(409, {"error": "Waiting for the organizer to release the token."})
            else:
                self._json(200, {"token": token})
        else:
            self._json(404, {"error": "Unknown handoff page"})

    def do_POST(self):
        self._json(405, {"error": "This link only delivers the sealed paper and published token."})


def _private_address(value):
    try:
        address = IPv4Address(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use your laptop's private IPv4 address") from None
    if not address.is_private or address.is_unspecified:
        raise argparse.ArgumentTypeError("Use your laptop's private IPv4 address")
    return str(address)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    roles = parser.add_subparsers(dest="role", required=True)
    organizer = roles.add_parser("organizer")
    organizer.add_argument("--directory", type=Path, required=True)
    organizer.add_argument("--batch", type=Path, required=True)
    organizer.add_argument("--centres", type=int, nargs="+", default=[42, 43])
    organizer.add_argument("--exam", type=int, default=1)
    organizer.add_argument("--port", type=int, default=8765)
    clock = organizer.add_mutually_exclusive_group()
    clock.add_argument("--local-clock", action="store_true", help="Rehearse with the local test clock")
    clock.add_argument("--quicknet", action="store_true", help="Use the public drand Quicknet network")
    organizer.add_argument("--share-host", type=_private_address, help="Enable a read-only handoff on this private IPv4 address")
    organizer.add_argument("--share-port", type=int, default=8767)
    organizer.add_argument("--share-centre", type=int, help="Centre for the handoff link (default: first selected centre)")
    organizer.add_argument("--relay-url", help="HTTPS origin for publishing signed release tokens")
    centre = roles.add_parser("centre")
    centre.add_argument("--port", type=int, default=8766)
    centre.add_argument("--kit", action="store_true", help="Load the paper and credential included in the centre ZIP")
    args = parser.parse_args()

    centre_files = None
    relay = None
    if args.role == "organizer" and args.relay_url:
        try:
            relay = https_origin(args.relay_url), publisher_key(os.environ.get(RELAY_KEY_ENV, ""))
        except ValueError as error:
            parser.error(str(error))
    if args.role == "centre" and args.kit:
        files = ROOT / "centre-files"
        try:
            centre_files = read_json(files / "package.json"), read_json(files / "credential.json")
            if (files / "relay.json").is_file():
                config = read_json(files / "relay.json")
                relay = https_origin(config["url"]), publisher_key(config["key"])
        except (KeyError, OSError, TypeError, ValueError) as error:
            parser.exit(2, f"Could not load the centre kit. Extract the full ZIP before starting the app.\n{error}\n")

    with ExitStack() as stack:
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", args.port), Handler))
        server.args = args
        server.centre_files = centre_files
        server.relay = relay
        if args.role == "organizer" and args.share_host:
            selected = args.centres[0] if args.share_centre is None else args.share_centre
            if selected not in args.centres:
                parser.error("The shared centre must be one of --centres")
            guest = stack.enter_context(ThreadingHTTPServer((args.share_host, args.share_port), ShareHandler))
            guest.organizer = server
            guest.centre = selected
            guest.invite = token_urlsafe(18)
            server.handoff = {"centre": selected, "url": f"http://{args.share_host}:{guest.server_port}/{guest.invite}/"}
            server.published_token = None
            runner = Thread(target=guest.serve_forever, daemon=True)
            runner.start()
            stack.callback(guest.shutdown)
            print(f"Centre {selected} handoff: {server.handoff['url']}", flush=True)
        print(f"Ghost Paper {args.role}: http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
