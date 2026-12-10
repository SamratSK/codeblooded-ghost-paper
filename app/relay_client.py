"""Publish and retrieve a centre's signed release token over HTTPS."""

import hashlib
import hmac
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


TOKEN_PATH = re.compile(r"/v1/releases/[0-9a-f]{32}/centres/(?:0|[1-9][0-9]{0,4})/token")
MAX_TOKEN_RESPONSE = 1024
RELAY_KEY_ENV = "GHOST_PAPER_RELAY_KEY"


def publisher_key(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", value):
        raise ValueError(f"Set {RELAY_KEY_ENV} to a random URL-safe secret of at least 32 characters")
    return value


def token_path(release_id, centre):
    path = f"/v1/releases/{release_id}/centres/{centre}/token"
    if not TOKEN_PATH.fullmatch(path):
        raise ValueError("Invalid release or centre for token delivery")
    return path


def reader_key(key, path):
    return hmac.new(key.encode("ascii"), b"ghost-paper read token\0" + path.encode("ascii"),
                    hashlib.sha256).hexdigest()


def https_origin(value):
    origin = urlsplit(value)
    if (origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.path not in ("", "/") or origin.query or origin.fragment):
        raise ValueError("Use the relay's HTTPS origin, such as https://your-relay.example")
    return f"https://{origin.netloc}"


class TokenPending(Exception):
    """The organizer has yet to publish the release token."""


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Authorization is valid only for the configured HTTPS origin.
        return None


def _exchange(origin, path, secret, method, token=None):
    headers = {"Authorization": f"Bearer {secret}", "Accept": "application/json"}
    body = None
    if token is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps({"token": token}).encode()
    request = Request(origin + path, data=body, headers=headers, method=method)
    try:
        with build_opener(NoRedirects()).open(request, timeout=6) as response:
            payload = response.read(MAX_TOKEN_RESPONSE + 1)
        if len(payload) > MAX_TOKEN_RESPONSE:
            raise ValueError("Token response exceeds size limit")
        reply = json.loads(payload)
        if not isinstance(reply, dict) or not isinstance(reply.get("token"), str):
            raise ValueError("Missing token in response")
        return reply["token"]
    except HTTPError as error:
        if method == "GET" and error.code == 409:
            raise TokenPending("Waiting for the organizer to issue the release token.") from None
        raise RuntimeError(f"Token relay returned HTTP {error.code}.") from None
    except (URLError, OSError, ValueError):
        raise RuntimeError("Token relay unavailable or returned an invalid response.") from None


def publish_token(origin, key, release_id, centre, token):
    return _exchange(origin, token_path(release_id, centre), key, "PUT", token)


def fetch_token(origin, key, release_id, centre):
    return _exchange(origin, token_path(release_id, centre), key, "GET")
