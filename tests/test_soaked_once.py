"""One dish's pulses are soaked once. The plan's own soak and one set in the chat for the same dish
were both asked for, with two amounts, and a session that moved a day asked for the soak again; and
a dish cooked in two sessions of one day had two tasks under one key, so only the last amount
reached the list the cook ticks."""

import dataclasses
import datetime as dt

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
