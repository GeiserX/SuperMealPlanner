"""One dish's pulses are soaked once. The plan's own soak and one set in the chat for the same dish
were both asked for, with two amounts, and a session that moved a day asked for the soak again; and
a dish cooked in two sessions of one day had two tasks under one key, so only the last amount
reached the list the cook ticks."""

import dataclasses
import datetime as dt

import pytest

from supermealplanner import tasks
from supermealplanner.db import DB
from supermealplanner.model import load
from supermealplanner.planner import Plans

from .conftest import MONDAY
from .test_chains import at
from .test_doctor import keys
from .test_settings_stores_bot import FakeBot
from .test_soak import soaking

ONE = dt.timedelta(days=1)


def eve_of(data_dir, tmp_path):
    """The bot, its database, the day of a session with chickpeas, and the app's soak for it."""
    data, session, _ = soaking(data_dir)
    db = DB(tmp_path / "b.db")
    b = FakeBot(data, db, MONDAY)
    (x,) = soaks(b, session.date - ONE)
    return b, db, session.date, x


def soaks(b, day):
    return [x for x in b.kitchen_tasks(day, day) if x.kind == "soak" and x.source == "auto"]


def chat_soak(b, db, x, when, kind="soak", eat=None):
    chat = tasks.household_chat(b.data, db)
    day = str(eat or x.eat)
    return db.add_reminder(chat, "ana", when, "Soak the chickpeas", 7, x.recipe, day, kind)


def test_a_dish_in_two_sessions_of_a_day_is_soaked_once_with_all_it_needs(
    data_dir, tmp_path, monkeypatch
):
    b, _, day, x = eve_of(data_dir, tmp_path)
    grams = int(x.line.split(": ")[1].split(" g")[0])
    real = tasks.session_sheets

    def twice(data, db, plans, on):
        return [
            (dataclasses.replace(s, morning=m), sheet)
            for s, sheet in real(data, db, plans, on)
            for m in (True, False)
        ]

    monkeypatch.setattr(tasks, "session_sheets", twice)
    (both,) = soaks(b, day - ONE)
    assert both.key == x.key
    said = int(both.line.split(": ")[1].split(" g")[0])
    assert abs(said - 2 * grams) <= 1  # rounded once, not twice
    assert b.batch_message(day - ONE).count("• Garbanzo") == 1


def test_a_soak_set_in_the_chat_is_the_task_and_the_app_does_not_ask_again(data_dir, tmp_path):
    b, db, day, x = eve_of(data_dir, tmp_path)
    for kind, when in (("soak", at(day - ONE, "16:00")), ("soak-fridge", at(day - ONE, "08:00"))):
        rid = chat_soak(b, db, x, when, kind)
        assert soaks(b, day - ONE) == []
        assert "🫘" not in (b.batch_message(day - ONE) or "")
        db.settle_reminder(rid, "cancelled")  # taken back: the app's own is needed again
        assert [y.key for y in soaks(b, day - ONE)] == [x.key]
    db.settle_reminder(chat_soak(b, db, x, at(day - ONE, "16:00")), "sent")
    assert soaks(b, day - ONE) == []


@pytest.fixture
def two_soaks(data_dir, tmp_path):
    """A dish with two foods to soak, and a soak of the chat for it in those words."""
    b, db, day, x = eve_of(data_dir, tmp_path)
    foods = b.data.ingredients
    recipe = b.data.recipes[x.recipe]
    other = next(i.id for i in recipe.ingredients if i.id != x.ingredient)
    foods[other].soak = True
    foods[x.ingredient].name, foods[other].name = "Alubia blanca seca", "Alubia roja seca"

    def left(text=None, state=None):
        rid = None
        if text:
            chat = tasks.household_chat(b.data, db)
            when = at(day - ONE, "16:00")
            rid = db.add_reminder(chat, "ana", when, text, 7, x.recipe, str(x.eat), "soak")
        if state:
            db.mark_task(f"r:{rid}", state, "ana")
        found = {y.ingredient for y in soaks(b, day - ONE) if y.recipe == x.recipe}
        if rid:
            db.settle_reminder(rid, "cancelled")
        return {"white" if i == x.ingredient else "red" for i in found}

    return left


def test_a_chat_soak_for_one_food_of_a_dish_leaves_the_dishs_other_soak(two_soaks):
    assert two_soaks() == {"white", "red"}
    assert two_soaks("Pon en remojo las alubias blancas") == {"red"}
    assert two_soaks("Remojo: alubias rojas") == {"white"}
    assert two_soaks("Alubias blancas y rojas en agua") == set()
    # in doubt the app asks for both
    assert two_soaks("Pon las alubias en remojo") == {"white", "red"}
    assert two_soaks("Remoja la alubia blanca, no la roja") == {"white", "red"}


def test_a_chat_soak_not_done_brings_the_apps_own_back(two_soaks, data_dir, tmp_path):
    text = "Pon en remojo las alubias blancas"
    assert two_soaks(text, tasks.DONE) == {"red"}
    assert two_soaks(text, tasks.NOT_DONE) == {"white", "red"}


def test_a_chat_reminder_not_to_soak_leaves_the_dishs_only_soak(data_dir, tmp_path):
    b, db, day, x = eve_of(data_dir, tmp_path)
    chat = tasks.household_chat(b.data, db)
    text = "No pongas nada en remojo"
    db.add_reminder(chat, "ana", at(day - ONE, "16:00"), text, 7, x.recipe, str(x.eat), "soak")
    assert [y.key for y in soaks(b, day - ONE)] == [x.key]


def test_a_soak_for_another_meal_or_another_session_does_not_count(data_dir, tmp_path):
    b, db, day, x = eve_of(data_dir, tmp_path)
    chat_soak(b, db, x, at(day - ONE, "16:00"), eat=x.eat + dt.timedelta(days=60))
    chat_soak(b, db, x, at(day - 4 * ONE, "16:00"))  # too long before
    chat_soak(b, db, x, at(day, "23:30"))  # after the session
    chat_soak(b, db, x, at(day - ONE, "16:00"), "cook")
    assert [y.key for y in soaks(b, day - ONE)] == [x.key]


def moved(x, day, n=1):
    """The soak's key when its session was still `n` days earlier."""
    return x.key.replace(str(day), str(day - n * ONE))


def test_what_was_soaked_for_a_session_that_moved_is_not_soaked_again(data_dir, tmp_path):
    b, db, day, x = eve_of(data_dir, tmp_path)
    before = [d.recipe for _, s in Plans(b.data).sessions_on(day - ONE) for d in s.dishes]
    assert x.recipe not in before
    db.mark_task(moved(x, day), tasks.NOT_DONE, "ana")
    assert [y.key for y in soaks(b, day - ONE)] == [x.key]  # it was not soaked: asked for
    db.mark_task(moved(x, day), tasks.DONE, "ana")
    assert soaks(b, day - ONE) == []
    assert "🫘" not in (b.batch_message(day - ONE) or "")
    # it stays the task of the evening it was done, with its answer, and is not said there again
    assert [y.key for y in soaks(b, day - 2 * ONE)] == [moved(x, day)]
    assert "🫘" not in (b.batch_message(day - 2 * ONE) or "")
    db.mark_task(moved(x, day), tasks.UNKNOWN, None)  # the answer taken back
    assert [y.key for y in soaks(b, day - ONE)] == [x.key]


def test_the_check_reads_the_soak_of_a_session_that_moved(data_dir, tmp_path):
    """It says the pulse is long in water, which is true, and not that nothing soaks it."""
    b, db, day, x = eve_of(data_dir, tmp_path)
    db.mark_task(moved(x, day), tasks.DONE, "ana")
    found = keys(b.data, db, today=day - 2 * ONE)
    assert not [k for k in found if k.startswith(f"no_soak:{x.recipe}:")]


def test_nothing_is_soaked_for_a_session_called_off(data_dir, tmp_path):
    b, db, day, x = eve_of(data_dir, tmp_path)
    (s,) = [
        s for _, s in Plans(b.data).sessions_on(day) if x.recipe in {d.recipe for d in s.dishes}
    ]
    assert "🫘" in b.batch_message(day - ONE)
    db.mark_task(tasks.session_key(day, s.morning), tasks.NOT_DONE, "ana")
    assert "🫘" not in (b.batch_message(day - ONE) or "")
    db.mark_task(tasks.session_key(day, s.morning), tasks.UNKNOWN, None)
    assert "🫘" in b.batch_message(day - ONE)


@pytest.fixture
def app(data_dir, tmp_path, monkeypatch):
    """What each place that asks for the soak says of it on its evening: Telegram, the app's day
    and web push. twice: the day has two sessions that cook the dish."""
    from fastapi.testclient import TestClient

    from supermealplanner.web import create_app

    from .test_app_api import auth, pair

    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setenv("SMP_BOT", "0")
    b, _, day, x = eve_of(data_dir, tmp_path)
    eve, real, two = day - ONE, tasks.session_sheets, [False]

    def sheets(data, db, plans, on):
        found = real(data, db, plans, on)
        if not two[0]:
            return found
        return [
            (dataclasses.replace(s, morning=m), sheet) for s, sheet in found for m in (True, False)
        ]

    monkeypatch.setattr(tasks, "session_sheets", sheets)
    db = b.state.db = DB(load(data_dir).state / "supermealplanner.db")
    with TestClient(create_app(data_dir)) as c:
        h = auth(pair(c, data_dir)["token"])

        def asked():
            """The grams each asks for (0: not asked)."""
            line = next(
                (y for y in (b.batch_message(eve) or "").split("\n") if "Garbanzo" in y), ""
            )
            page = c.get(f"/api/v1/day?d={eve}", headers=h).json()["soak_for_tomorrow"]
            pushed = tasks.still_open(db, soaks(b, eve))
            return (
                int(line.split(": ")[1].split(" g")[0]) if line else 0,
                round(sum(y["qty"] for y in page)),
                int(pushed[0].line.split(": ")[1].split(" g")[0]) if pushed else 0,
            )

        yield b, db, day, x, two, asked


@pytest.mark.parametrize("state", [tasks.NOT_DONE, tasks.DONE])
def test_nobody_asks_to_soak_for_a_session_called_off_or_done(app, state):
    b, db, day, x, _, asked = app
    grams = asked()[0]
    assert grams and asked() == (grams,) * 3
    both = [tasks.session_key(day, m) for m in (True, False)]
    (key,) = [y.key for y in b.kitchen_tasks(day, day) if y.key in both]
    db.mark_task(key, state, "ana")
    assert asked() == (0, 0, 0)
    # the step stays in the list the pages and the checks read, and nobody is asked about it
    assert [y.key for y in soaks(b, day - ONE)] == [x.key]
    assert x.key not in {y.key for y in b.unanswered(day)}
    assert not [k for k in keys(b.data, db, today=day) if k.startswith("no_soak:")]
    db.mark_task(key, tasks.UNKNOWN, None)  # the answer taken back
    assert asked() == (grams,) * 3


def test_with_one_of_two_sessions_called_off_only_the_others_amount_is_asked(app):
    _, db, day, _, two, asked = app
    grams = asked()[0]
    two[0] = True
    assert all(abs(n - 2 * grams) <= 1 for n in asked())
    db.mark_task(tasks.session_key(day, True), tasks.NOT_DONE, "ana")
    assert asked() == (grams,) * 3
    db.mark_task(tasks.session_key(day, False), tasks.DONE, "ana")
    assert asked() == (0, 0, 0)


def test_a_meal_eaten_out_is_not_soaked_for(data_dir, tmp_path):
    b, _, day, x = eve_of(data_dir, tmp_path)
    recipe = b.data.recipes[x.recipe]
    recipe.tags = [*recipe.tags, "out"]
    assert soaks(b, day - ONE) == []


def test_the_app_and_the_page_do_not_ask_for_it_either(data_dir, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from supermealplanner.web import create_app

    from .test_app_api import auth, pair

    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setenv("SMP_BOT", "0")
    b, _, day, x = eve_of(data_dir, tmp_path)
    eve = day - ONE
    with TestClient(create_app(data_dir)) as c:
        h = auth(pair(c, data_dir)["token"])
        assert c.get(f"/api/v1/day?d={eve}", headers=h).json()["soak_for_tomorrow"]
        db = DB(load(data_dir).state / "supermealplanner.db")
        chat_soak(b, db, x, at(eve, "16:00"))
        assert c.get(f"/api/v1/day?d={eve}", headers=h).json()["soak_for_tomorrow"] == []
        jobs = c.get(f"/api/v1/tasks?d={eve}", headers=h).json()
        assert x.key not in str(jobs)
