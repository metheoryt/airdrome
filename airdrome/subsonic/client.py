"""A small Subsonic API client: one POST per call, the credentials in its body, JSON back.

docs/model.md *Library player*. The library player's standard API works while the player runs, which its
own database does not. Every call is a form POST: a whole playlist fits in one request (a GET's URL would
not), and the credentials never sit in a URL an error message or a proxy log could repeat. Auth is the
Subsonic token scheme (`t` = md5(password + salt), a fresh salt per call), which every Subsonic server
takes; the password itself never leaves this process.
"""

import hashlib
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence

from pydantic import SecretStr

from airdrome.conf import settings


API_VERSION = "1.16.1"  # what Navidrome 0.65 reports; the calls used here are all older
CLIENT = "airdrome"  # the player row the server keeps for this client (its "report real path" lives there)
TIMEOUT = 30  # seconds per request

# Subsonic error codes (subsonic.org API docs).
NOT_FOUND = 70

type Post = Callable[[str, bytes], bytes]
"""POST a form body to a URL and return the response body; raises `urllib.error.URLError` / `OSError`."""

type Params = Sequence[tuple[str, str]]
"""Call parameters as pairs: a Subsonic parameter repeats (`songId`), so a dict would not do."""


class SubsonicError(RuntimeError):
    """A call failed: the server was unreachable, or answered an error or something unreadable."""

    def __init__(self, message: str, code: int | None = None, *, answered: bool = False) -> None:
        """Keep the Subsonic error code beside the message; `answered`: the server refused the call itself
        (a Subsonic error answer), so the call changed nothing, where a lost or unreadable answer may have."""
        super().__init__(message)
        self.code = code
        self.answered = answered


def _post(url: str, body: bytes) -> bytes:
    """The real transport: one form POST through urllib."""
    # Navidrome keeps one player row per client *and* User-Agent, and "Report Real Path" lives on that row:
    # urllib's default agent names the Python version, so an upgrade would start a new row with the option
    # off. A fixed agent keeps the one row.
    headers = {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": CLIENT}
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def missing_settings() -> list[str]:
    """The settings the player's API needs that `.env` leaves unset: its URL, user and password."""
    return [
        name
        for name, value in (
            ("NAVIDROME_URL", settings.navidrome_url),
            ("NAVIDROME_USER", settings.navidrome_user),
            ("NAVIDROME_PASSWORD", settings.navidrome_password),
        )
        if not value
    ]


def client_from_settings() -> SubsonicClient:
    """A client for the configured player; a `ValueError` naming what is unset when something is."""
    if missing := missing_settings():
        raise ValueError(f"the player's API needs {', '.join(missing)} in .env")
    assert settings.navidrome_url and settings.navidrome_user and settings.navidrome_password
    return SubsonicClient(settings.navidrome_url, settings.navidrome_user, settings.navidrome_password)


class SubsonicClient:
    """Calls one Subsonic server as one user."""

    def __init__(self, url: str, user: str, password: SecretStr, *, post: Post = _post) -> None:
        """`url` is the server's base (`http://host:4533`); `post` is swapped out by the tests."""
        self.base = url.rstrip("/")
        self.user = user
        self._password = password
        self._post = post

    def _auth(self) -> list[tuple[str, str]]:
        """The token-auth parameters of one call, with a fresh salt."""
        salt = secrets.token_hex(8)
        token = hashlib.md5((self._password.get_secret_value() + salt).encode()).hexdigest()
        return [("u", self.user), ("t", token), ("s", salt), ("v", API_VERSION), ("c", CLIENT), ("f", "json")]

    def call(self, endpoint: str, params: Params = ()) -> dict:
        """Run `endpoint` (`getPlaylists`, ...) and return its `subsonic-response` object.

        Raises `SubsonicError` when the server cannot be reached or answers an error; the message names
        the server and the call, never a credential.
        """
        url = f"{self.base}/rest/{endpoint}"
        body = urllib.parse.urlencode([*self._auth(), *params]).encode()
        try:
            raw = self._post(url, body)
        except urllib.error.HTTPError as exc:
            raise SubsonicError(f"{endpoint}: {self.base} answered HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise SubsonicError(f"{endpoint}: cannot reach {self.base} ({reason})") from None
        try:
            answer = json.loads(raw)["subsonic-response"]
        except ValueError, KeyError, TypeError:
            raise SubsonicError(
                f"{endpoint}: {self.base} answered something that is not Subsonic JSON"
            ) from None
        if answer.get("status") != "ok":
            error = answer.get("error") or {}
            code = error.get("code")
            raise SubsonicError(
                f"{endpoint}: {error.get('message', 'failed')} (code {code})", code, answered=True
            )
        return answer
