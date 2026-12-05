"""Subscriptions are private to their browser. A scheduled task gets one push attempt."""

import datetime as dt
import json
import secrets
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from py_vapid import Vapid
from pywebpush import WebPushException
from requests import Response, Session, Timeout

from supermealplanner import push
from supermealplanner.db import DB
from supermealplanner.tasks import Task
from supermealplanner.web import create_app, week_tasks

ORIGIN = "https://comidas.example"
PROVIDER = "https://fcm.googleapis.com/fcm/send/fictional-"


@pytest.fixture
def subscription():
    browser = Vapid()
    browser.generate_keys()
    return {
        "endpoint": PROVIDER + "browser",
        "expirationTime": None,
        "keys": {"p256dh": push.public_key(browser), "auth": secrets.token_urlsafe(16)},
    }


@pytest.fixture
def web(data_dir, monkeypatch):
    monkeypatch.setenv("SMP_GUEST_PASSWORD", secrets.token_urlsafe())
    return create_app(data_dir)


@pytest.mark.parametrize("guest", [False, True], ids=["household", "guest"])
def test_browser_can_subscribe_and_unsubscribe(web, subscription, guest):
    from supermealplanner import access

    c = TestClient(web, base_url=ORIGIN)
    if guest:
        c.headers["X-SMP-Access"] = "guest"
        assert c.post("/login", data={"password": access.password()}).status_code == 200
    db = web.state.smp.db
    for _ in range(2):  # retrying an interrupted response does not add another row
        assert c.post("/push/subscribe", json=subscription).status_code == 200
    with db.conn() as conn:
        created, count = conn.execute("SELECT created, COUNT(*) FROM push_subscription").fetchone()
    assert count == 1 and 0 <= dt.datetime.now(dt.UTC).timestamp() - created < 60
    different_keys = subscription | {
        "keys": subscription["keys"] | {"auth": secrets.token_urlsafe(16)}
    }
    assert c.post("/push/subscribe", json=different_keys).status_code == 409
    assert c.post("/push/unsubscribe", json=different_keys).status_code == 200
    assert db.has_push_subscriptions()
    assert c.post("/push/unsubscribe", json=subscription).status_code == 200
    assert not db.has_push_subscriptions()


def test_guest_push_posts_require_login(web, subscription):
    c = TestClient(web, base_url=ORIGIN, headers={"X-SMP-Access": "guest"})
    for action in ("subscribe", "unsubscribe"):
        r = c.post(f"/push/{action}", json=subscription, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    assert not web.state.smp.db.has_push_subscriptions()


@pytest.mark.parametrize("action", ["subscribe", "unsubscribe"])
def test_cross_site_push_posts_are_refused(web, subscription, action):
    c = TestClient(web, base_url=ORIGIN)
    assert (
        c.post(
            f"/push/{action}", json=subscription, headers={"Origin": "https://other.example"}
        ).status_code
        == 403
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/m/fictional",
        "https://other.example/fictional",
        "https://fcm.googleapis.com:8443/m/fictional",
        "https://example@fcm.googleapis.com/m/fictional",
        "https://fcm.googleapis.com/m/fictional#fragment",
        "https://fcm.googleapis.com/m/" + "a" * 2048,
    ],
)
def test_subscription_requires_a_valid_https_push_endpoint(web, subscription, endpoint):
    c = TestClient(web, base_url=ORIGIN)
    assert c.post("/push/subscribe", json=subscription | {"endpoint": endpoint}).status_code == 400


@pytest.mark.parametrize("field", ["auth", "p256dh"])
def test_subscription_validates_the_browser_keys(web, subscription, field):
    c = TestClient(web, base_url=ORIGIN)
    body = subscription | {"keys": subscription["keys"] | {field: "short"}}
    assert c.post("/push/subscribe", json=body).status_code == 400


def test_subscription_requires_json_and_limits_streamed_body(web, subscription):
    c = TestClient(web, base_url=ORIGIN)
    target = "/push/subscribe"
    assert c.post(target, data={"not": "JSON"}).status_code == 415
    assert (
        c.post(target, json={"endpoint": subscription["endpoint"], "keys": []}).status_code == 400
    )
    # This can be a valid subscription with extra JSON whitespace and no Content-Length.
    chunks = iter([json.dumps(subscription).encode(), b" " * push.MAX_BODY])
    assert (
        c.post(target, content=chunks, headers={"Content-Type": "application/json"}).status_code
        == 413
    )


def test_subscription_cap_keeps_existing_browsers(web, subscription, monkeypatch):
    monkeypatch.setattr(push, "MAX_SUBSCRIPTIONS", 1)
    c = TestClient(web, base_url=ORIGIN)
    target = "/push/subscribe"
    assert c.post(target, json=subscription).status_code == 200
    new = subscription | {"endpoint": PROVIDER + "new-browser"}
    assert c.post(target, json=new).status_code == 409
    assert c.post(target, json=subscription).status_code == 200


def test_vapid_key_survives_restart_and_only_public_key_is_on_the_page(web, data_dir):
    state = web.state.smp
    key = push.public_key(push.load_vapid(state.db))
    other = create_app(data_dir)
    assert push.public_key(push.load_vapid(other.state.smp.db)) == key
    page = TestClient(other).get("/tasks").text
    assert f'data-key="{key}"' in page
    assert "PRIVATE KEY" not in page
    assert '<script src="/static/pwa.js" defer>' in page


def _add(db, subscription, name):
    endpoint = PROVIDER + name
    assert db.add_push_subscription(endpoint, **subscription["keys"], limit=50)
    return endpoint


def _job(key, at, text="Preparación"):
    return Task(key, at.date(), at.strftime("%H:%M"), "note", text)


def _now():
    zone = ZoneInfo("Europe/Madrid")
    # Even a run near midnight creates the subscriptions before every task below.
    return (dt.datetime.now(zone) + dt.timedelta(days=2)).replace(
        hour=0, minute=3, second=0, microsecond=0
    )


def test_scheduler_sends_each_due_task_once_per_subscription_across_restarts(
    web, subscription, monkeypatch
):
    db = web.state.smp.db
    endpoints = [_add(db, subscription, name) for name in ("one", "two")]
    now = _now()
    yesterday = now - dt.timedelta(minutes=4)
    tasks = [
        _job("older", now - dt.timedelta(minutes=16), "Older task"),
        _job("soak:one", yesterday, "Preparación de [garbanzos](https://example.test/receta)"),
        _job("r:42", now, "Sacar pollo"),
        _job("future", now + dt.timedelta(minutes=1), "Future task"),
    ]

    def kitchen_tasks(first, last):
        assert first == yesterday.date()
        assert last == now.date()
        return tasks

    calls = []

    def send(**options):
        endpoint = options["subscription_info"]["endpoint"]
        payload = json.loads(options["data"])
        calls.append((endpoint, payload["title"], payload["body"]))

    monkeypatch.setattr(push, "webpush", send)
    push.send_due(db, push.load_vapid(db), now, "es", kitchen_tasks)
    restored = DB(db.path)
    push.send_due(restored, push.load_vapid(restored), now, "es", kitchen_tasks)
    assert sorted(calls) == sorted(
        (endpoint, "Comidas", text)
        for endpoint in endpoints
        for text in ("Preparación de garbanzos", "Sacar pollo")
    )


def test_scheduled_reminder_uses_the_tasks_page_text_and_time(web, subscription, monkeypatch):
    state = web.state.smp
    now = _now().astimezone(state.now().tzinfo)
    day = now.date()
    reminder = state.db.add_reminder(1, None, now.timestamp(), "Preparación de la sopa")
    _add(state.db, subscription, "browser")
    day_monday = day - dt.timedelta(days=day.weekday())

    def kitchen_tasks(first, last):
        return [
            job
            for date, jobs in week_tasks(state, day_monday)
            if first <= date <= last
            for job in jobs
        ]

    jobs = kitchen_tasks(day, day)
    assert len(jobs) == 1 and jobs[0].key == f"r:{reminder}"
    page = TestClient(web).get("/tasks", params={"d": day.isoformat()}).text
    assert f"<small>{now:%H:%M}</small> {jobs[0].text}" in page
    payloads = []
    monkeypatch.setattr(
        push, "webpush", lambda **kwargs: payloads.append(json.loads(kwargs["data"]))
    )
    push.send_due(state.db, push.load_vapid(state.db), now, state.data.locale, kitchen_tasks)
    assert [p["body"] for p in payloads] == [jobs[0].text]


@pytest.mark.parametrize("status", [404, 410])
def test_expired_subscription_is_removed_and_does_not_stop_other_sends(
    web, subscription, monkeypatch, status
):
    db = web.state.smp.db
    gone = _add(db, subscription, "expired")
    live = _add(db, subscription, "live")
    now = _now()
    calls = []

    def send(**options):
        endpoint = options["subscription_info"]["endpoint"]
        calls.append(endpoint)
        if endpoint == gone:
            response = Response()
            response.status_code = status
            raise WebPushException("expired", response=response)

    monkeypatch.setattr(push, "webpush", send)
    push.send_due(db, push.load_vapid(db), now, "es", lambda *_: [_job("a", now)])
    push.send_due(db, push.load_vapid(db), now, "es", lambda *_: [_job("b", now)])
    assert calls.count(gone) == 1 and calls.count(live) == 2
    with db.conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM push_subscription").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM push_delivery").fetchone()[0] == 2


def test_delivery_claim_guards_against_a_second_worker(web, subscription, monkeypatch):
    db = web.state.smp.db
    _add(db, subscription, "browser")
    now = _now()
    vapid = push.load_vapid(db)
    [row] = db.pending_push("task", now.timestamp())
    calls = []

    def send(**kwargs):
        calls.append(1)
        raise Timeout("Private endpoint would normally be in this error.")

    monkeypatch.setattr(push, "webpush", send)
    # The workers already obtained the same pending row when both try to send.
    push._deliver(db, vapid, "task", row, "{}", 60)
    push._deliver(DB(db.path), vapid, "task", row, "{}", 60)
    assert len(calls) == 1


def test_push_transport_refuses_redirects(monkeypatch):
    def capture(_session, _url, *, allow_redirects):
        assert allow_redirects is False

    monkeypatch.setattr(Session, "post", capture)
    push._PushSession().post(PROVIDER + "browser")
