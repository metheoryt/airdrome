"""ListenBrainz API: fetch a user's listens after a moment, oldest first, page by page."""

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from datetime import datetime
from email.message import Message
from typing import cast

from pydantic import SecretStr, ValidationError

from .scrobble import ListenBrainzScrobble


API_ROOT = "https://api.listenbrainz.org/1"
PAGE_SIZE = 1000  # the API's maximum listens per request (MAX_ITEMS_PER_GET)
TIMEOUT = 30  # seconds per request
MAX_RETRIES = 5  # per page, for rate limiting (429) and the API's transient 5xx answers


class ListenBrainzError(RuntimeError):
    """The pull cannot go on (network, HTTP, a bad token or a malformed answer); nothing names the token."""


class ListenBrainzClient:
    """A read-only client for one user's listens; the token goes only into the Authorization header."""

    def __init__(
        self, user: str, token: SecretStr | None, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        """Bind the client to `user`; `token` is optional for public listens but lifts rate limits."""
        self.user = user
        self._token = token
        self._sleep = sleep

    def listens(self, after: datetime | None) -> Iterator[ListenBrainzScrobble]:
        """Every listen strictly after `after` (all of them when None), in pages of `PAGE_SIZE`.

        With `min_ts` the API returns the *oldest* `count` listens after it (ascending in the database,
        reversed in the answer), so the next page starts after the newest listen of this one. Listens
        sharing the boundary second may be cut off; that is harmless, since one moment stores one
        scrobble anyway (docs/model.md *Scrobble*).
        """
        # `min_ts=0` is falsy on the server, which then returns the *latest* listens instead: start at 1.
        cursor = max(int(after.timestamp()), 1) if after else 1
        while True:
            page = self._get_page(cursor)
            if not page:
                return
            newest = cursor
            for raw in page:
                try:
                    listen = ListenBrainzScrobble.model_validate(raw)
                except ValidationError:
                    raise ListenBrainzError("ListenBrainz returned a malformed listen") from None
                newest = max(newest, int(listen.listened_at.timestamp()))
                yield listen
            if newest <= cursor:  # no progress: never loop on a misbehaving answer
                return
            cursor = newest

    def _get_page(self, min_ts: int) -> list[dict]:
        """One page of raw listens after `min_ts`, retrying rate limits and transient server errors."""
        query = urllib.parse.urlencode({"min_ts": min_ts, "count": PAGE_SIZE})
        url = f"{API_ROOT}/user/{urllib.parse.quote(self.user, safe='')}/listens?{query}"
        headers = {"Accept": "application/json", "User-Agent": "airdrome"}
        if self._token is not None:
            headers["Authorization"] = f"Token {self._token.get_secret_value()}"
        request = urllib.request.Request(url, headers=headers)

        for _ in range(MAX_RETRIES):
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
                    body = json.load(resp)
                    self._respect_rate_limit(resp.headers)
                return _listens_of(body)
            except urllib.error.HTTPError as exc:
                if exc.code == 429 or exc.code >= 500:
                    self._sleep(_reset_in(exc.headers, default=5.0))
                    continue
                if exc.code == 401:
                    raise ListenBrainzError("ListenBrainz rejected the user token (HTTP 401)") from None
                if exc.code == 404:
                    raise ListenBrainzError(f"ListenBrainz has no user {self.user!r} (HTTP 404)") from None
                raise ListenBrainzError(f"ListenBrainz answered HTTP {exc.code}") from None
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException) as e:
                # `from None`: the cause would carry the request, and the request carries the token.
                raise ListenBrainzError(f"ListenBrainz request failed: {type(e).__name__}") from None
        raise ListenBrainzError(f"ListenBrainz kept refusing after {MAX_RETRIES} tries")

    def _respect_rate_limit(self, headers: Message) -> None:
        """Wait out the window when this answer used the last request it allowed."""
        if headers.get("X-RateLimit-Remaining") == "0":
            self._sleep(_reset_in(headers, default=1.0))


def _reset_in(headers: Message | None, default: float) -> float:
    """Seconds until the rate-limit window resets, from `X-RateLimit-Reset-In`, else `default`."""
    try:
        return float(headers.get("X-RateLimit-Reset-In", default)) if headers is not None else default
    except TypeError, ValueError:
        return default


def _listens_of(body: object) -> list[dict]:
    """The raw listens of one decoded answer; anything malformed is a `ListenBrainzError`."""
    try:
        listens = cast(dict, body)["payload"]["listens"]
    except KeyError, TypeError:
        raise ListenBrainzError("ListenBrainz returned a malformed answer") from None
    if not isinstance(listens, list):
        raise ListenBrainzError("ListenBrainz returned a malformed answer")
    return listens
