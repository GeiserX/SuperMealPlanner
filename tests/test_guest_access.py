"""A guest can read the household pages after signing in."""

import datetime as dt
import hashlib
import secrets
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from fastapi.testclient import TestClient

from supermealplanner import access
from supermealplanner.i18n import Translator
from supermealplanner.planner import Dish, Plan, Session, generate, plans_dir
from supermealplanner.web import create_app

from .conftest import MONDAY, write_data

GUEST = {"X-SMP-Access": "guest"}
PW = secrets.token_urlsafe(12)  # made at run time, never a literal
POST_EXCEPTIONS = {"/login", "/push/subscribe", "/push/unsubscribe"}
ROUTE_PARAMS = {"rid": "merienda-a", "pid": "ana", "sid": "fictional", "device_id": 1}


def _registered_routes():
    with TemporaryDirectory() as root:
        app = create_app(write_data(Path(root)))
        return sorted(
            (method, route.path)
            for route in app.routes
            for method in getattr(route, "methods", None) or ()
        )


ROUTES = _registered_routes()
READS = [(method, path) for method, path in ROUTES if method in {"GET", "HEAD"}]
WRITES = (
    [
        (method, path)
        for method, path in ROUTES
        if method not in {"GET", "HEAD"}
        and not path.startswith("/api/")
        and path not in POST_EXCEPTIONS
    ]
    + [(method, "/week") for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS")]
    + [("POST", "/healthz"), ("POST", "/static/app.css"), ("POST", "/manifest.webmanifest")]
)


def _db_digest(db):
    with db.conn() as conn:
        dump = "\n".join(conn.iterdump()).encode()
    return hashlib.sha256(dump).digest()


@pytest.fixture
def app(data_dir, data, monkeypatch):
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setenv("SMP_BOT", "0")
    monkeypatch.setenv("SMP_GUEST_PASSWORD", PW)
    monkeypatch.setattr(access, "WRONG_WAIT_S", 0)
    plan = generate(data, MONDAY, 4)
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    app = create_app(data_dir)
    monkeypatch.setattr(app.state.smp, "today", lambda: MONDAY)
    return app, plan


def _guest(app, signed=True):
    c = TestClient(app, base_url="https://comidas.example", headers=GUEST)
    if signed:
        r = c.post("/login", data={"password": PW}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/week"
    return c


def test_the_household_never_logs_in(app):
    c = TestClient(app[0])
    for path in ("/", f"/week?d={MONDAY}", f"/list?d={MONDAY}", "/log", "/tasks"):
        assert c.get(path, follow_redirects=False).status_code == 200, path


def test_a_guest_without_the_password_sees_only_the_password_page(app):
    c = _guest(app[0], signed=False)
    for path in ("/", f"/week?d={MONDAY}", f"/list?d={MONDAY}", "/log", "/recipe/x"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login", path
    page = c.get("/login")
    assert page.status_code == 200 and 'type="password"' in page.text
    r = c.post("/login", data={"password": PW[::-1]}, follow_redirects=False)
    assert r.headers["location"] == "/login?wrong=1" and access.COOKIE not in r.cookies
    assert c.get(f"/week?d={MONDAY}", follow_redirects=False).status_code == 303


@pytest.mark.parametrize(("method", "route"), READS)
def test_guest_can_read_each_household_route(app, method, route):
    web, _ = app
    c = _guest(web)
    path = route.format_map(ROUTE_PARAMS)
    db = web.state.smp.db
    before = _db_digest(db)
    actual = c.request(method, path, params={"d": str(MONDAY)}, follow_redirects=False)
    assert _db_digest(db) == before
    if path.startswith("/api/") and path != "/api/v1/ping":
        assert actual.status_code == 401  # a guest cookie grants no API access
        return
    expected = TestClient(web).request(
        method, path, params={"d": str(MONDAY)}, follow_redirects=False
    )
    assert actual.status_code == expected.status_code
    assert actual.status_code in {200, 301, 303}
    if method == "HEAD":
        assert not actual.content
        assert "set-cookie" not in actual.headers
    if actual.headers.get("content-type", "").startswith("text/html"):
        assert actual.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(("method", "route"), WRITES)
def test_signed_in_guest_cannot_write(app, method, route):
    c = _guest(app[0])
    path = route.format_map(ROUTE_PARAMS)
    assert c.request(method, path, follow_redirects=False).status_code == 404


def test_guest_sees_household_content_without_write_controls(app):
    web, plan = app
    db = web.state.smp.db
    rid = plan.days[0].lunch
    db.rate(rid, "ana", 1, MONDAY)
    db.set_daily("ana", MONDAY, water=2, note="Fictional log entry", binge=0)
    db.add_weight("ana", MONDAY, 59.3)
    db.tick(MONDAY, "aceite", True)
    guest, household = _guest(web), TestClient(web)
    for c in (guest, household):
        select_person = c.get("/who/ana", follow_redirects=False)
        assert select_person.headers["location"] == "/log"
        assert c.cookies.get("who") == "ana"

    pages = {
        f"/recipe/{rid}?d={MONDAY}": ('action="/rate"', "kcal", "Ana", "👍 1"),
        f"/?d={MONDAY}": ('action="/rate"', "kcal", "Ana"),
        f"/list?d={MONDAY}": ('action="/list/have"', "AOVE"),
        "/log": ('action="/log"', "Fictional log entry"),
    }
    for path, (form, *content) in pages.items():
        home_page, guest_page = household.get(path).text, guest.get(path).text
        assert form in home_page
        assert (
            "<form" not in guest_page and "<input" not in guest_page and "<button" not in guest_page
        )
        for value in content:
            assert value in guest_page
    assert 'href="/?d=' in guest.get(f"/week?d={MONDAY}").text
    assert f'href="/list?d={MONDAY}"' in guest.get(f"/week?d={MONDAY}").text
    assert "59.3" in guest.get("/progress").text
    assert "I like it" in guest.get(f"/recipe/{rid}?d={MONDAY}").text
    assert 'aria-label="Bought"' in guest.get(f"/list?d={MONDAY}").text


def test_guest_cookie_does_not_expose_pairing_or_device_management(app):
    from supermealplanner import devices

    web, _ = app
    db = web.state.smp.db
    bearer = secrets.token_urlsafe()
    device_id = db.add_device(
        "Fictional phone", "ana", devices.hash_secret(bearer), web.state.smp.now()
    )
    guest = _guest(web)
    assert guest.get("/api/v1/devices").status_code == 401
    assert guest.delete(f"/api/v1/devices/{device_id}").status_code == 401
    assert guest.post("/api/v1/pair", json={"code": "invalid"}).status_code == 401
    assert guest.get("/devices").status_code == 404
    with_bearer = guest.get("/api/v1/devices", headers={"Authorization": f"Bearer {bearer}"})
    assert with_bearer.status_code == 200
    assert with_bearer.json()["devices"][0]["name"] == "Fictional phone"
    assert bearer not in with_bearer.text


def test_public_routes_and_logout_still_work(app):
    c = _guest(app[0], signed=False)
    assert c.get("/api/v1/ping").status_code == 200
    assert c.get("/healthz").status_code == 200
    assert c.get("/manifest.webmanifest").status_code == 200
    assert c.get("/static/pwa.js").status_code == 200
    assert c.get("/sw.js", follow_redirects=False).headers["location"] == "/login"
    signed = _guest(app[0])
    assert signed.get("/sw.js").status_code == 200
    assert signed.get("/logout", follow_redirects=False).headers["location"] == "/login"
    assert signed.get("/tasks", follow_redirects=False).headers["location"] == "/login"


def test_no_password_set_lets_no_guest_in(app, monkeypatch):
    monkeypatch.setenv("SMP_GUEST_PASSWORD", "")
    c = _guest(app[0], signed=False)
    r = c.post("/login", data={"password": ""}, follow_redirects=False)
    assert r.headers["location"] == "/login?wrong=1"
    assert c.get(f"/week?d={MONDAY}", follow_redirects=False).status_code == 303


def test_a_new_password_signs_every_guest_out(app, monkeypatch):
    c = _guest(app[0])
    assert c.get(f"/week?d={MONDAY}", follow_redirects=False).status_code == 200
    monkeypatch.setenv("SMP_GUEST_PASSWORD", secrets.token_urlsafe(12))
    assert c.get(f"/week?d={MONDAY}", follow_redirects=False).status_code == 303


def test_a_guest_sees_the_calendar_events(app, data):
    c = _guest(app[0])
    plan = app[1]
    plan.days[0].busy = ["Ensayo de música"]
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    assert "Ensayo de música" in c.get(f"/week?d={MONDAY}").text
    assert "Ensayo de música" in c.get(f"/?d={MONDAY}").text


def test_a_kept_cookie_stops_working_after_30_days(app):
    import time

    c = _guest(app[0], signed=False)
    old = access.token(PW, int(time.time()) - (access.COOKIE_DAYS * 86400 + 60))
    c.cookies.set(access.COOKIE, old)
    assert c.get(f"/week?d={MONDAY}", follow_redirects=False).status_code == 303
    fresh = access.token(PW, int(time.time()) - 86400)
    c.cookies.set(access.COOKIE, fresh)
    assert c.get(f"/week?d={MONDAY}", follow_redirects=False).status_code == 200


def test_too_many_wrong_passwords_lock_the_page_even_for_the_right_one(app):
    c = _guest(app[0], signed=False)
    c.headers["X-Forwarded-For"] = "203.0.113.7"
    for _ in range(access.Tries.PER_CLIENT):
        r = c.post("/login", data={"password": PW[::-1]}, follow_redirects=False)
        assert r.headers["location"] == "/login?wrong=1"
    r = c.post("/login", data={"password": PW}, follow_redirects=False)
    assert r.headers["location"] == "/login?wrong=2" and access.COOKIE not in r.cookies
    other = _guest(app[0], signed=False)
    other.headers["X-Forwarded-For"] = "198.51.100.9"
    r = other.post("/login", data={"password": PW}, follow_redirects=False)
    assert r.headers["location"] == "/week"  # another address still gets in


def test_tries_leave_the_window_and_the_global_cap_holds():
    t = access.Tries()
    for i in range(t.PER_CLIENT):
        t.fail("a", now=0)
    assert t.blocked("a", now=1) and not t.blocked("b", now=1)
    assert not t.blocked("a", now=t.WINDOW_S + 1)
    for i in range(t.GLOBAL):
        t.fail(f"x{i}", now=10)
    assert t.blocked("new", now=11)


def test_a_guest_sees_the_swapped_ingredient_in_the_household_total(data_dir, monkeypatch):
    import yaml

    for name, fn in (
        (
            "ingredients.yaml",
            lambda ing: ing.update(
                kefir={"name": "Kéfir", "section": "lacteos-huevos", "unit": "g"}
            ),
        ),
        (
            "household.yaml",
            lambda hh: next(p for p in hh["people"] if p["id"] == "ana").update(
                swaps={"yogur": "kefir"}
            ),
        ),
    ):
        path = data_dir / name
        raw = yaml.safe_load(path.read_text())
        fn(raw)
        path.write_text(yaml.safe_dump(raw, allow_unicode=True))
    from supermealplanner.model import load

    data = load(data_dir)
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setenv("SMP_BOT", "0")
    monkeypatch.setenv("SMP_GUEST_PASSWORD", PW)
    generate(data, MONDAY, 4).save(plans_dir(data) / f"{MONDAY}.yaml")
    app = create_app(data_dir)
    path = f"/recipe/merienda-a?d={MONDAY}"
    total = _guest(app).get(path).text.split('class="who all"', 1)[1].split("</div>", 1)[0]
    assert "Yogur" in total and "Kéfir" in total


@pytest.mark.parametrize("guest", [False, True], ids=["household", "guest"])
def test_the_week_tags_a_batch_session_from_the_next_plan(app, data, guest):
    web, plan = app
    start = plan.end
    cook = start - dt.timedelta(days=1)
    assert all(s.date != cook for s in plan.sessions)
    first = replace(plan.days[0], date=start, lunch_cook=cook)
    session = Session(cook, dishes=[Dish(first.lunch, cook, [start])])
    Plan(start, 1, 0, [first], [session]).save(plans_dir(data) / f"{start}.yaml")

    c = _guest(web) if guest else TestClient(web)
    r = c.get("/week", params={"d": cook})
    assert r.status_code == 200
    t = Translator(data.locale)
    day_label = t.date(cook).capitalize()
    heading = r.text.split(day_label, 1)[1].split("</h2>", 1)[0]
    assert f'<span class="tag">{t("tag_batch")}</span>' in heading


@pytest.mark.parametrize("value", ["²³.abc", "9" * 400 + ".abc", ".abc", "12x.abc", ""])
def test_a_malformed_guest_cookie_goes_to_the_password_page(app, value):
    c = _guest(app[0], signed=False)
    raw = f"{access.COOKIE}={value}".encode("latin-1")  # a browser may send any byte
    r = c.get(f"/week?d={MONDAY}", headers={"cookie": raw}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
