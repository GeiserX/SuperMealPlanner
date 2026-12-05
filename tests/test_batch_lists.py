"""The candidate's lists, pantry and plan check, read together: a week whose only cooking is the
opening session of the next plan has a list, a tick stocks it and its food is used; the list's
«I have it» reads the same week on write and read; the plan check reads one snapshot of the
plans; and guests at a lunch a shown session cooks change the check."""

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from supermealplanner import doctor, pantry, verifier, web
from supermealplanner.db import DB
from supermealplanner.model import Ahead
from supermealplanner.planner import Plan, Plans, Swap, generate
from supermealplanner.portions import needs

from .test_app_api import auth, pair
from .test_list_every_plan import D, chicken_tuesday_and_saturday, cooked, day, write
from .test_menu import change


def relaxed(data):
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    return data


@pytest.fixture
def opening_session(data):
    relaxed(data)
    plan = generate(data, D(7), 1)
    write(data, plan)
    change(
        data,
        {"set": {"date": str(D(7)), "meal": "lunch", "recipe": "pescado-batch", "cook": str(D(5))}},
    )
    assert Plans(data).plan(D(0)) is None
    return data


def test_app_lists_a_session_in_a_week_with_no_plan(opening_session, monkeypatch):
    data = opening_session
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setattr(web.App, "today", lambda self: D(0))
    with TestClient(web.create_app(data.root)) as client:
        h = auth(pair(client, data.root)["token"])
        response = client.get(f"/api/v1/list?d={D(0)}", headers=h)
    assert response.status_code == 200
    lines = {
        x["ingredient"]
        for s in response.json()["stores"]
        for sec in s["sections"]
        for x in sec["lines"]
    }
    assert "merluza" in lines


def test_pantry_ticks_a_session_in_a_week_with_no_plan(opening_session, tmp_path):
    data = opening_session
    db = DB(tmp_path / "review.db")
    assert needs(data, db, Plans(data), D(0))["merluza"] > 0
    assert pantry.bought(data, db, D(0), "merluza") is not None


def test_unused_food_keeps_ingredients_for_a_session_in_a_week_with_no_plan(data, tmp_path):
    write(
        data,
        Plan(D(7), 1, 0, [day(D(7), "pescado-batch", D(5))], [cooked(D(5), "pescado-batch", D(7))]),
    )
    db = DB(tmp_path / "review.db")
    db.tick(D(0), "merluza", True, dt.datetime.combine(D(0), dt.time(), dt.UTC))
    assert needs(data, db, Plans(data), D(0))["merluza"] > 0
    assert data.ingredients["merluza"].name not in doctor.unused_food(data, db, D(0))


def test_every_list_shows_a_session_in_a_week_with_no_plan(opening_session, monkeypatch, capsys):
    """The web page, the chat's /list, the AI's facts and the command line read the same week."""
    import asyncio
    from types import SimpleNamespace

    from supermealplanner import cli
    from supermealplanner.bot import Bot
    from supermealplanner.context import list_now

    data = opening_session
    db = DB(data.state / "supermealplanner.db")
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setattr(web.App, "today", lambda self: D(0))
    with TestClient(web.create_app(data.root)) as client:
        assert "Merluza" in client.get(f"/list?d={D(0)}").text
    bot = Bot(SimpleNamespace(data=data, db=db, today=lambda: D(0)))
    assert "Merluza" in asyncio.run(bot.cmd_list(None, "", None))
    assert any("[merluza]" in x for x in list_now(data, db, D(0)))
    assert cli.main(["--data", str(data.root), "shopping", "--week", str(D(0))]) == 0
    assert "Merluza" in capsys.readouterr().out


def test_list_have_write_and_read_agree_for_same_week(data_dir, monkeypatch):
    data = chicken_tuesday_and_saturday(data_dir)
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setattr(web.App, "today", lambda self: D(0))
    with TestClient(web.create_app(data.root)) as client:
        h = auth(pair(client, data.root)["token"])
        put = client.post(
            "/api/v1/list/have", headers=h, json={"ingredient": "pollo", "on": True, "d": str(D(0))}
        )
        got = client.get(f"/api/v1/list?d={D(0)}", headers=h)
    assert put.status_code == got.status_code == 200
    assert put.json()["have"] == got.json()["have"]


def test_plan_check_uses_one_snapshot_for_problems_and_menu(data, tmp_path, monkeypatch):
    """A plan saved while the check runs must not split it: the problems and the menu of the
    brief come from the same reading of the plans."""
    db = DB(tmp_path / "review.db")
    data.recipes["merienda-a"].ahead = [Ahead(step="Make dough.", session=True)]
    old = day(D(0))
    old.snack = "merienda-a"
    write(data, Plan(D(0), 1, 0, [old], []))
    real = doctor.problems

    def update_after_check(*args, **kwargs):
        result = real(*args, **kwargs)
        write(data, Plan(D(0), 1, 0, [day(D(0))], []))  # the snack changes after the problems
        return result

    monkeypatch.setattr(doctor, "problems", update_after_check)
    brief, _, found = verifier.plan_state(data, db, D(0))
    late = [p for p in found if p.kind == "prep_late"]
    assert late
    assert "snack Merienda a [merienda-a]" in brief


def test_plan_check_reads_its_tasks_from_the_same_snapshot(data, tmp_path, monkeypatch):
    """The brief's task list comes from the reading the problems came from: a session the
    problems saw is still a task in the brief after a plan without it is saved."""
    db = DB(tmp_path / "review.db")
    write(data, Plan(D(0), 1, 0, [day(D(1), "pollo-0", D(0))], [cooked(D(0), "pollo-0", D(1))]))
    real = doctor.problems

    def update_after_check(*args, **kwargs):
        result = real(*args, **kwargs)
        write(data, Plan(D(0), 1, 0, [day(D(1))], []))  # the session goes after the problems
        return result

    monkeypatch.setattr(doctor, "problems", update_after_check)
    brief, _, _ = verifier.plan_state(data, db, D(0))
    assert "## Tasks" in brief


def test_guests_change_the_check_when_this_weeks_session_cooks_for_next(data, tmp_path):
    """A session in the two weeks can cook a lunch eaten after them. Guests at that lunch change
    the pot the session makes, so they change the plan check too."""
    db = DB(tmp_path / "review.db")
    write(
        data, Plan(D(14), 1, 0, [day(D(14), "pollo-0", D(12))], [cooked(D(12), "pollo-0", D(14))])
    )
    text, before = verifier.plan_brief(data, db, D(0))
    assert f"pollo-0 for {D(14)}" in text
    qty = needs(data, db, Plans(data), D(7))["pollo"]
    data.household.guests = {f"{D(14)}_lunch": 3}
    assert needs(data, db, Plans(data), D(7))["pollo"] == pytest.approx(qty + 450)
    text, after = verifier.plan_brief(data, db, D(0))
    assert after != before
    assert f"{D(14)} lunch: 3 guest servings" in text


def test_guests_at_a_lunch_eaten_out_stay_off_the_check(data, tmp_path):
    """A lunch eaten out (tag `out`) cooks nothing for guests, as on the list: a session's lunch
    after the two weeks counts none either."""
    db = DB(tmp_path / "review.db")
    data.recipes["pollo-0"].tags.append("out")
    write(
        data, Plan(D(14), 1, 0, [day(D(14), "pollo-0", D(12))], [cooked(D(12), "pollo-0", D(14))])
    )
    data.household.guests = {f"{D(14)}_lunch": 3}
    text, _ = verifier.plan_brief(data, db, D(0))
    assert f"{D(14)} lunch" not in text


@pytest.mark.parametrize("bad", ["friday", 20261012], ids=["word", "number"])
def test_have_rejects_a_bad_date_before_it_saves(opening_session, monkeypatch, bad):
    """A `d` that is not a date is a client error, and the mark it came with is not saved."""
    data = opening_session
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setattr(web.App, "today", lambda self: D(0))
    app = web.create_app(data.root)
    with TestClient(app, raise_server_exceptions=False) as client:
        h = auth(pair(client, data.root)["token"])
        put = client.post("/api/v1/list/have", headers=h, json={"ingredient": "merluza", "d": bad})
        assert put.status_code == 400
    assert app.state.smp.db.have() == set()


def test_have_without_a_week_answers_the_marks_as_before(data, monkeypatch):
    """An app that sends no `d` reads the answer it always got: what «I have it» holds today,
    with no plan needed."""
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setattr(web.App, "today", lambda self: D(0))
    app = web.create_app(data.root)
    with TestClient(app) as client:
        h = auth(pair(client, data.root)["token"])
        put = client.post("/api/v1/list/have", headers=h, json={"ingredient": "aceite"})
    assert put.status_code == 200
    assert put.json() == {"ok": True, "have": ["aceite"]}


def test_answer_review_reads_one_snapshot_for_problems_and_menu(data, tmp_path, monkeypatch):
    """The review of an answer shows the menu and the problems of one reading of the plans: a
    plan saved while it runs does not drop a problem of the menu it shows."""
    db = DB(tmp_path / "review.db")
    data.recipes["merienda-a"].ahead = [Ahead(step="Make dough.", session=True)]
    old = day(D(0))
    old.snack = "merienda-a"
    write(data, Plan(D(0), 1, 0, [old], []))
    assert any("Merienda a" in line for line in verifier.as_is(data, db, D(0), ())["standing"])
    real = verifier.Plans

    def read_then_save(data):
        plans = real(data)
        write(data, Plan(D(0), 1, 0, [day(D(0))], []))  # the snack changes after this reading
        return plans

    monkeypatch.setattr(verifier, "Plans", read_then_save)
    after = verifier.as_is(data, db, D(0), ())
    assert any("snack Merienda a [merienda-a]" in line for line in after["menu"])
    assert any("Merienda a" in line for line in after["standing"])


@pytest.mark.parametrize("edit", ["recipe", "swap"])
def test_plan_key_tracks_a_lunch_a_session_cooks_for_later(data, tmp_path, edit):
    """A session of the two weeks cooks a lunch eaten after them. A change to that lunch's recipe,
    or a swap on its day, changes what the session cooks and buys, so it changes the check."""
    db = DB(tmp_path / "review.db")
    later = day(D(14), "pollo-0", D(12))
    plan = Plan(D(14), 1, 0, [later], [cooked(D(12), "pollo-0", D(14))])
    write(data, plan)
    text, before = verifier.plan_brief(data, db, D(0))
    assert f"pollo-0 for {D(14)}" in text
    qty = needs(data, db, Plans(data), D(7))["pollo"]
    if edit == "recipe":
        data.recipes["pollo-0"].ingredients[0].qty += 10
    else:
        later.swaps.append(Swap("lunch", "pollo", "merluza"))
        write(data, plan)
    assert needs(data, db, Plans(data), D(7)).get("pollo", 0) != qty
    text, after = verifier.plan_brief(data, db, D(0))
    assert after != before
    if edit == "swap":
        assert f"{D(14)} lunch pollo-0: Merluza [merluza] instead of Pollo [pollo]" in text


def test_chat_context_warns_of_an_opening_session_food_not_bought(data, tmp_path):
    """The chat's list says what an opening session needs and nobody bought, even on a day no
    plan covers: the session cooks the next plan's lunch on the Saturday before it."""
    from supermealplanner import context

    db = DB(tmp_path / "review.db")
    write(
        data,
        Plan(D(7), 1, 0, [day(D(7), "pescado-batch", D(5))], [cooked(D(5), "pescado-batch", D(7))]),
    )
    data.household.shopping_day = "monday"
    assert [(i.id, r.id) for i, r in pantry.unbought(data, db, Plans(data), D(5))] == [
        ("merluza", "pescado-batch")
    ]
    assert any(
        "needed today or tomorrow and not bought" in line and "merluza" in line
        for line in context.list_now(data, db, D(5))
    )


def test_the_chat_list_names_the_product_and_packs_to_buy(data_dir):
    """With a store catalogue, /list in the chat says what to take from the shelf, as the web
    list and the command line do."""
    import asyncio
    from types import SimpleNamespace

    from supermealplanner.bot import Bot
    from supermealplanner.i18n import Translator
    from supermealplanner.model import load
    from supermealplanner.planner import plans_dir
    from supermealplanner.portions import shopping_list

    from .conftest import MONDAY
    from .test_settings_stores_bot import CATALOG
    from .test_settings_stores_bot import write as write_file

    write_file(data_dir, "stores/store.yaml", dict(CATALOG, store="store"))  # the default store
    data = load(data_dir)
    generate(data, MONDAY).save(plans_dir(data) / f"{MONDAY}.yaml")
    db = DB(data.state / "supermealplanner.db")
    t = Translator(data.locale)
    shop = shopping_list(data, db, Plans(data), MONDAY, t, today=MONDAY)
    oil = next(x for s in shop.stores for x in s.lines if x.ingredient.id == "aceite")
    assert oil.pick is not None

    bot = Bot(SimpleNamespace(data=data, db=db, today=lambda: MONDAY))
    text = asyncio.run(bot.cmd_list(None, "", None))

    assert oil.pick.text(t) in text and oil.amount in text


def test_a_week_with_every_day_paused_has_an_empty_list_not_no_plan(data_dir, monkeypatch, capsys):
    """A plan still covers a week the household paused whole: its list is empty."""
    import asyncio
    from types import SimpleNamespace

    from supermealplanner import cli, menu
    from supermealplanner.bot import Bot
    from supermealplanner.i18n import Translator
    from supermealplanner.model import load
    from supermealplanner.planner import plans_dir

    from .conftest import MONDAY

    data = load(data_dir)
    generate(data, MONDAY).save(plans_dir(data) / f"{MONDAY}.yaml")
    week = MONDAY + dt.timedelta(days=14)
    pause = {"pause": {"from": str(week), "to": str(week + dt.timedelta(days=6))}}
    menu.apply(data, menu.parse([pause], data), MONDAY)
    assert not Plans(data).shops(week) and Plans(data).plan(week) is not None
    db = DB(data.state / "supermealplanner.db")

    assert cli.main(["--data", str(data.root), "shopping", "--week", str(week)]) == 0
    assert "no plan covers" not in capsys.readouterr().err
    reply = asyncio.run(
        Bot(SimpleNamespace(data=data, db=db, today=lambda: week)).cmd_list(None, "", None)
    )
    assert reply != Translator(data.locale)("no_plan_week")
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setenv("SMP_BOT", "0")
    with TestClient(web.create_app(data.root)) as client:
        empty = client.get(f"/list?d={week}").text
        missing = client.get(f"/list?d={MONDAY + dt.timedelta(days=70)}").text
    assert empty != missing
