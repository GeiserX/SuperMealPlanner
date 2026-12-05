"""Guests: people outside the household who may look at the menu, and nothing else.

The reverse proxy in front of the app knows where a request comes from. It marks a request from
outside the home network with the header `X-SMP-Access: guest` and removes that header from every
other request, so the household never logs in. The app trusts that header and nothing else; with
no proxy (the LAN port, tests) there is no header and the page opens as before.

A guest gives one password (`SMP_GUEST_PASSWORD`, no user name) and gets a cookie for 30 days.
The cookie is an HMAC of the password, so changing the password signs every guest out. With no
password set, a guest gets no page at all.

A signed-in guest sees the week's menu and the recipes, without the people's portions, calories,
calendar events or votes. Every other page (the shopping list, tasks, cooking, the log, weights)
and every form post is refused. The phone API (`/api/...`) keeps its own bearer tokens and passes
through untouched.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re

HEADER = "x-smp-access"
COOKIE = "smp_guest"
COOKIE_DAYS = 30
WRONG_WAIT_S = 1.0  # each wrong password costs a second, so guessing is slow

# what a signed-in guest may open (GET and HEAD only)
_GUEST_PAGES = re.compile(r"^/(week|recipe/[^/]+|receta/[^/]+)$")
_OPEN = re.compile(r"^/(static/.*|healthz|manifest\.webmanifest|login|logout)$")


def is_guest(headers) -> bool:
    return headers.get(HEADER, "").strip().lower() == "guest"


def password() -> str:
    return os.environ.get("SMP_GUEST_PASSWORD", "")


def token(pw: str) -> str:
    return hmac.new(pw.encode(), b"smp-guest-v1", hashlib.sha256).hexdigest()


def signed_in(cookies) -> bool:
    pw = password()
    got = cookies.get(COOKIE, "")
    return bool(pw) and bool(got) and hmac.compare_digest(token(pw), got)


def right_password(given: str) -> bool:
    pw = password()
    return bool(pw) and hmac.compare_digest(pw.encode(), given.encode("utf-8", "replace"))


async def wrong_wait() -> None:
    await asyncio.sleep(WRONG_WAIT_S)


def verdict(method: str, path: str, cookies) -> str:
    """What to do with a guest's request: 'pass', 'login' (show the password page), 'home' (send
    to the week) or 'deny'."""
    if path.startswith("/api/"):
        return "pass"  # bearer tokens, checked by each route
    if _OPEN.match(path):
        return "pass"
    if not signed_in(cookies):
        return "login"
    if method not in ("GET", "HEAD"):
        return "deny"
    if path == "/" or path == "/semana":
        return "home"
    if _GUEST_PAGES.match(path):
        return "pass"
    return "deny"
