"""A guest from outside the home sees the menu after a password, and nothing else (access.py)."""

import secrets

import pytest
from fastapi.testclient import TestClient

from supermealplanner import access
from supermealplanner.planner import generate, plans_dir

from .conftest import MONDAY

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
