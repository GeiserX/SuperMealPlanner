"""Guests: read-only access for people outside the household.

The reverse proxy in front of the app knows where a request comes from. It marks a request from
outside the home network with the header `X-SMP-Access: guest` and removes that header from every
other request, so the household never logs in. The app trusts that header and nothing else; with
no proxy (the LAN port, tests) there is no header and the page opens as before.

A guest gives one password (`SMP_GUEST_PASSWORD`, no user name) and gets a cookie for 30 days.
The cookie is an HMAC of the password, so changing the password signs every guest out. With no
password set, a guest gets no page at all.

A signed-in guest can read the household's web pages. The only allowed posts manage that
browser's push subscription. The phone API (`/api/...`) keeps its own authentication.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import time
from collections import deque

HEADER = "x-smp-access"
COOKIE = "smp_guest"
COOKIE_DAYS = 30
WRONG_WAIT_S = 1.0  # each wrong password costs a second, so guessing is slow

READ_METHODS = ("GET", "HEAD")
_PUSH_POSTS = {"/push/subscribe", "/push/unsubscribe"}
_ISSUED = re.compile(r"[0-9]{1,12}")
_OPEN = re.compile(r"^/(static/.*|healthz|manifest\.webmanifest|login|logout)$")


def is_guest(headers) -> bool:
    return headers.get(HEADER, "").strip().lower() == "guest"


def password() -> str:
    return os.environ.get("SMP_GUEST_PASSWORD", "")


def token(pw: str, issued: int | None = None) -> str:
    """The cookie: when it was issued and an HMAC of that time under the password."""
    issued = int(time.time()) if issued is None else issued
    mac = hmac.new(pw.encode(), f"smp-guest-v1.{issued}".encode(), hashlib.sha256).hexdigest()
    return f"{issued}.{mac}"


def _issued_at(cookies, now: float | None = None) -> int | None:
    """Return the issue time of a valid guest cookie."""
    pw = password()
    got = cookies.get(COOKIE, "")
    issued, _, _ = got.partition(".")
    if not pw or not _ISSUED.fullmatch(issued):  # ASCII digits, a sane length: never a 500
        return None
    stamp = int(issued)
    age = (time.time() if now is None else now) - stamp
    if -60 <= age <= COOKIE_DAYS * 86400 and hmac.compare_digest(token(pw, stamp), got):
        return stamp
    return None


def signed_in(cookies, now: float | None = None) -> bool:
    return _issued_at(cookies, now) is not None


def push_generation() -> str | None:
    """An identifier for the current guest password that cannot be used as a login cookie."""
    pw = password()
    return hmac.new(pw.encode(), b"smp-guest-push-v1", hashlib.sha256).hexdigest() if pw else None


def push_grant(cookies) -> tuple[str, float] | None:
    issued = _issued_at(cookies)
    generation = push_generation()
    if issued is None or generation is None:
        return None
    return generation, issued + COOKIE_DAYS * 86400


class Tries:
    """Wrong passwords in the last WINDOW_S: at most PER_CLIENT from one address and GLOBAL from
    everyone, then the password page refuses until the oldest try leaves the window. A guest
    already signed in is not affected."""

    WINDOW_S = 15 * 60
    PER_CLIENT = 10
    GLOBAL = 50

    def __init__(self) -> None:
        self.wrong: dict[str, deque[float]] = {}
        self.all: deque[float] = deque()

    def _trim(self, q: deque[float], now: float) -> deque[float]:
        while q and q[0] <= now - self.WINDOW_S:
            q.popleft()
        return q

    def blocked(self, client: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        mine = self._trim(self.wrong.get(client, deque()), now)
        return len(mine) >= self.PER_CLIENT or len(self._trim(self.all, now)) >= self.GLOBAL

    def fail(self, client: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self.wrong.setdefault(client, deque()).append(now)
        self.all.append(now)
        for k in [k for k, q in self.wrong.items() if not self._trim(q, now)]:
            del self.wrong[k]


def client(headers, fallback: str) -> str:
    """The guest's address: the last X-Forwarded-For entry, the one our proxy added."""
    xff = headers.get("x-forwarded-for", "")
    return xff.rsplit(",", 1)[-1].strip() or fallback


def right_password(given: str) -> bool:
    pw = password()
    return bool(pw) and hmac.compare_digest(pw.encode(), given.encode("utf-8", "replace"))


async def wrong_wait() -> None:
    await asyncio.sleep(WRONG_WAIT_S)


def verdict(method: str, path: str, cookies) -> str:
    """Return 'pass', 'login' or 'deny' for a request marked as coming from a guest."""
    if path.startswith("/api/"):
        return "pass"  # bearer tokens and pairing codes, checked by the API
    read = method in READ_METHODS
    if (read and _OPEN.fullmatch(path)) or (method == "POST" and path == "/login"):
        return "pass"
    if not signed_in(cookies):
        return "login"
    if read or (method == "POST" and path in _PUSH_POSTS):
        return "pass"
    return "deny"
