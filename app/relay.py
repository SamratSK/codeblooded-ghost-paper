"""Host the signed-token API behind an HTTPS reverse proxy."""

from contextlib import closing
import hmac
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import sqlite3

from .relay_client import MAX_TOKEN_RESPONSE, RELAY_KEY_ENV, TOKEN_PATH, publisher_key, reader_key


class TokenRelay:
    def __init__(self, database, key):
        self.database = Path(database)
        self.key = publisher_key(key)
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS release_tokens (path TEXT PRIMARY KEY, token TEXT NOT NULL)")

    def __call__(self, environ, start_response):
        try:
            status, result = self._dispatch(environ)
        except sqlite3.Error:
            status, result = 503, {"error": "Token storage unavailable"}
        body = json.dumps(result).encode()
        start_response(f"{status} {HTTPStatus(status).phrase}", [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ])
        return [body]

    def _dispatch(self, environ):
        path = environ.get("PATH_INFO", "")
        method = environ.get("REQUEST_METHOD")
        if method == "GET" and path == "/healthz":
            with closing(sqlite3.connect(self.database)) as conn:
                conn.execute("SELECT 1 FROM release_tokens LIMIT 1")
            return 200, {"status": "ok"}
        if method not in ("GET", "PUT") or not TOKEN_PATH.fullmatch(path):
            return 404, {"error": "Unknown release"}

        key = self.key if method == "PUT" else reader_key(self.key, path)
        auth = environ.get("HTTP_AUTHORIZATION", "").encode("latin-1")
        if not hmac.compare_digest(auth, f"Bearer {key}".encode("ascii")):
            return 404, {"error": "Unknown release"}

        with closing(sqlite3.connect(self.database)) as conn, conn:
            if method == "PUT":
                try:
                    token = self._read_token(environ)
                except ValueError:
                    return 400, {"error": "Expected a signed release token"}
                # Keep the first token so retries and concurrent publishes return the same bytes.
                conn.execute("INSERT OR IGNORE INTO release_tokens (path, token) VALUES (?, ?)", (path, token))
            row = conn.execute("SELECT token FROM release_tokens WHERE path = ?", (path,)).fetchone()
        return (200, {"token": row[0]}) if row else (409, {"status": "pending"})

    @staticmethod
    def _read_token(environ):
        size = int(environ.get("CONTENT_LENGTH") or 0)
        if not 0 < size <= MAX_TOKEN_RESPONSE or environ.get("CONTENT_TYPE") != "application/json":
            raise ValueError("Invalid token request")
        data = json.loads(environ["wsgi.input"].read(size))
        if not isinstance(data, dict) or set(data) != {"token"}:
            raise ValueError("Invalid token request")
        token = data["token"]
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{174}==", token):
            raise ValueError("Invalid release token encoding")
        return token


def create_app():
    database = Path(os.environ["GHOST_PAPER_RELAY_DB"])
    return TokenRelay(database, os.environ[RELAY_KEY_ENV])
