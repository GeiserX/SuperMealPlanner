"""Browser subscriptions and one delivery attempt per scheduled task and subscription."""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException, Request
from py_vapid import Vapid
from pywebpush import WebPushException, webpush
from requests import RequestException, Session

from . import access
from .db import DB
from .i18n import Translator
from .render import link_labels
from .tasks import still_open

log = logging.getLogger("supermealplanner")
MAX_SUBSCRIPTIONS = 50
MAX_GUEST_SUBSCRIPTIONS = 20
MAX_BODY = 6144
LATE = dt.timedelta(minutes=15)
_VAPID = "push.vapid"
_CONTACT = "https://github.com/GeiserX/SuperMealPlanner/issues"
_PUSH_SERVICES = {"fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com"}
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def load_vapid(db: DB) -> Vapid:
    private = db.get_kv(_VAPID)
    if private is None:
        new = Vapid()
        new.generate_keys()
        private = db.init_kv(_VAPID, new.private_pem().decode("ascii"))
    vapid = Vapid.from_pem(private.encode("ascii"))
    # RFC 8292 permits an HTTPS contact URI with a path, which py-vapid's strict regex disallows.
    vapid.conf["no-strict"] = True
    return vapid


def public_key(vapid: Vapid) -> str:
    return _b64(
        vapid.public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
    )


def _endpoint(value: str) -> str:
    """Accept only browser push services. Subscription data must not choose arbitrary destinations."""
    if not isinstance(value, str) or not 1 <= len(value) <= 2048:
        raise ValueError
    if any(not 33 <= ord(c) <= 126 for c in value) or "\\" in value:
        raise ValueError
    url = urlsplit(value)
    host = url.hostname or ""
    if (
        url.scheme != "https"
        or url.netloc != host
        or url.fragment
        or not url.path.startswith("/")
        or not (host in _PUSH_SERVICES or host.endswith(".notify.windows.com"))
    ):
        raise ValueError
    return value


def _decode_key(value, size: int) -> bytes:
    if not isinstance(value, str) or not _BASE64URL.fullmatch(value):
        raise ValueError
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if len(raw) != size or _b64(raw) != value:
        raise ValueError
    return raw


def _subscription(body) -> tuple[str, str, str]:
    endpoint = _endpoint(body["endpoint"])
    p256dh, auth = body["keys"]["p256dh"], body["keys"]["auth"]
    point = _decode_key(p256dh, 65)
    if point[0] != 4:  # RFC 8291 uses an uncompressed P-256 public key.
        raise ValueError
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    _decode_key(auth, 16)
    return endpoint, p256dh, auth


async def read_subscription(request: Request) -> tuple[tuple, tuple | None]:
    if request.headers.get("content-type", "").partition(";")[0].strip() != "application/json":
        raise HTTPException(415, "expected JSON")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "subscription too large")
        raw.extend(chunk)
    try:
        body = json.loads(raw)
        current = _subscription(body)
        previous = _subscription(body["previous"]) if "previous" in body else None
    except (ValueError, KeyError, TypeError, RecursionError):
        raise HTTPException(400, "invalid push subscription") from None
    return current, previous


def subscribe(db: DB, current: tuple, previous: tuple | None, grant: tuple[str, float] | None):
    db.expire_guest_push(access.push_generation(), dt.datetime.now(dt.UTC).timestamp())
    return db.add_push_subscription(
        *current,
        MAX_SUBSCRIPTIONS,
        guest_limit=MAX_GUEST_SUBSCRIPTIONS,
        grant=grant,
        previous=previous,
    )


class _PushSession(Session):
    def post(self, url, **kwargs):
        return super().post(url, **kwargs, allow_redirects=False)


def _deliver(db: DB, vapid: Vapid, key: str, row: dict, payload: str, ttl: int) -> None:
    if not db.claim_push(row, key, access.push_generation()):
        return
    try:
        with _PushSession() as session:
            webpush(
                subscription_info={
                    "endpoint": _endpoint(row["endpoint"]),
                    "keys": {"p256dh": row["p256dh"], "auth": row["auth"]},
                },
                data=payload,
                vapid_private_key=vapid,
                vapid_claims={"sub": _CONTACT},
                headers={"content-type": "application/octet-stream"},
                timeout=5,
                ttl=ttl,
                requests_session=session,
            )
    except WebPushException as exc:
        if exc.status_code in (404, 410):
            db.drop_push_subscription(row)
        else:
            log.warning("web push provider refused a notification (HTTP %s)", exc.status_code)
    except (RequestException, ValueError):
        log.warning("web push could not send a notification")


def send_due(db: DB, vapid: Vapid, now: dt.datetime, locale: str, kitchen_tasks) -> None:
    """Read the same task list as the web page and send the tasks due in the last 15 minutes."""
    if not db.has_push_subscriptions():
        return
    zone = now.tzinfo
    now_utc = now.astimezone(dt.UTC)
    db.expire_guest_push(access.push_generation(), now_utc.timestamp())
    earliest = now_utc - LATE
    jobs = kitchen_tasks(earliest.astimezone(zone).date(), now.date())
    t = Translator(locale)
    with ThreadPoolExecutor(max_workers=8) as workers:
        sent = []
        for job in jobs:
            at = dt.datetime.combine(job.day, dt.time.fromisoformat(job.at), zone).astimezone(
                dt.UTC
            )
            if not earliest < at <= now_utc or not still_open(db, [job]):
                continue
            # Keep link labels as on the page. Each character uses at most six bytes in JSON.
            body = link_labels(job.text)[:600]
            payload = json.dumps({"title": t("app_short"), "body": body}, ensure_ascii=False)
            ttl = max(1, int((at - earliest).total_seconds()))
            for row in db.pending_push(job.key, at.timestamp()):
                sent.append(workers.submit(_deliver, db, vapid, job.key, row, payload, ttl))
        for result in sent:
            result.result()
