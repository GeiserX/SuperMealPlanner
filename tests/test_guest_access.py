"""A guest from outside the home sees the menu after a password, and nothing else (access.py)."""

import datetime as dt
import secrets
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from supermealplanner import access
from supermealplanner.i18n import Translator
from supermealplanner.planner import Dish, Plan, Session, generate, plans_dir
from supermealplanner.portions import person_days, plate

from .conftest import MONDAY
from .test_fields import edit, swapping

GUEST = {"X-SMP-Access": "guest"}
PW = secrets.token_urlsafe(12)  # made at run time, never a literal


@pytest.fixture
def app(data_dir, data, monkeypatch):
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setenv("SMP_BOT", "0")
    monkeypatch.setenv("SMP_GUEST_PASSWORD", PW)
    monkeypatch.setattr(access, "WRONG_WAIT_S", 0)
    plan = generate(data, MONDAY, 4)
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    from supermealplanner.web import create_app

    return create_app(data_dir), plan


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


def test_a_guest_sees_the_week_and_recipes_but_not_people_or_votes(app):
    c = _guest(app[0])
    _, plan = app
    week = c.get(f"/week?d={MONDAY}")
    assert week.status_code == 200
    rid = plan.days[0].lunch
    assert f"/recipe/{rid}" in week.text
    assert 'href="/list"' not in week.text and 'href="/log"' not in week.text
    assert 'href="/?d=' not in week.text  # the day page has the people's portions
    recipe = c.get(f"/recipe/{rid}?d={MONDAY}")
    assert recipe.status_code == 200
    assert "kcal ·" not in recipe.text  # no person's plate
    assert 'action="/rate"' not in recipe.text
    home = c.get(f"/?d={MONDAY}", follow_redirects=False)
    assert home.status_code == 303 and home.headers["location"] == f"/week?d={MONDAY}"


def test_a_guest_cannot_open_the_shopping_list_or_write_anything(app):
    c = _guest(app[0])
    for path in (
        f"/list?d={MONDAY}",
        "/tasks",
        "/batch",
        "/log",
        "/progress",
        "/who/ana",
        "/sw.js",
    ):
        assert c.get(path, follow_redirects=False).status_code == 404, path
    for path, form in (
        ("/list/tick", {"week": str(MONDAY), "item": "aceite"}),
        ("/list/have", {"item": "aceite"}),
        ("/rate", {"recipe": "x", "v": "1"}),
        ("/log", {"person": "ana"}),
        ("/week", {}),
    ):
        assert c.post(path, data=form, follow_redirects=False).status_code == 404, path


def test_the_phone_api_keeps_its_own_tokens_for_a_guest(app):
    c = _guest(app[0], signed=False)
    assert c.get("/api/v1/ping").status_code == 200
    assert c.get("/api/v1/meta").status_code == 401  # a bearer, never the guest cookie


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


def test_a_guest_never_sees_the_calendar_events(app, data):
    c = _guest(app[0])
    plan = app[1]
    plan.days[0].busy = ["Cita con la oncóloga"]
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    assert "oncóloga" in TestClient(app[0]).get(f"/week?d={MONDAY}").text  # the household does
    assert "oncóloga" not in c.get(f"/week?d={MONDAY}").text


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


def test_a_guest_sees_the_total_with_guests_and_without_personal_swaps(data_dir, monkeypatch):
    swapping(data_dir)
    data = edit(data_dir, lambda hh: hh.update(guests={f"{MONDAY}_snack": 2}))
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setenv("SMP_BOT", "0")
    monkeypatch.setenv("SMP_GUEST_PASSWORD", PW)
    plan = generate(data, MONDAY, 4)
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    from supermealplanner.web import create_app

    app = create_app(data_dir)
    assert "Kéfir" in TestClient(app).get(f"/recipe/merienda-a?d={MONDAY}").text  # Ana's plate
    page = _guest(app).get(f"/recipe/merienda-a?d={MONDAY}").text
    assert "Yogur" in page and "Kéfir" not in page
    assert all(p.name not in page for p in data.household.people)
    people = person_days(data, app.state.smp.db, plan, MONDAY)
    factor = sum(p.plates["snack"].factor for p in people) + 2
    assert plate(data, data.recipes["merienda-a"], factor).lines[0] in page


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
    if guest:
        assert 'href="/?d=' not in r.text


@pytest.mark.parametrize("value", ["²³.abc", "9" * 400 + ".abc", ".abc", "12x.abc", ""])
def test_a_malformed_guest_cookie_goes_to_the_password_page(app, value):
    c = _guest(app[0], signed=False)
    raw = f"{access.COOKIE}={value}".encode("latin-1")  # a browser may send any byte
    r = c.get(f"/week?d={MONDAY}", headers={"cookie": raw}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_a_guest_does_not_see_the_recipes_calories(app):
    rid = app[1].days[0].lunch
    assert "kcal" in TestClient(app[0]).get(f"/recipe/{rid}?d={MONDAY}").text
    assert "kcal" not in _guest(app[0]).get(f"/recipe/{rid}?d={MONDAY}").text
