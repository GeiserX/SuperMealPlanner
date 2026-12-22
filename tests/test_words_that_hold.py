"""What the bot's messages say holds: a session marked not done is not «nobody said», a meal eaten
out is not cooked, a question about yesterday says so, and no internal id or English key shows."""

import datetime as dt

import pytest

from supermealplanner import bot as botmod
from supermealplanner import doctor, tasks
from supermealplanner.model import Reminder
from supermealplanner.planner import Plans, plan_for
from supermealplanner.portions import session_sheets

from .conftest import MONDAY
from .test_chains import at
from .test_reminders import ahead, setup
from .test_reminders_never_lost import ask
from .test_settings_stores_bot import run
from .test_step_links import session
from .test_task_done import DAY, tick
from .test_turns import sends

LUNCH = Reminder(id="lunch", kind="meal", meal="lunch", at=["13:00"])
ONE = dt.timedelta(days=1)


def ahead_lunch(b, frozen=False):
    """A lunch cooked in a session of a day before (kept in the freezer when `frozen`)."""
    plans = Plans(b.data)
    for n in range(28):
        d = plans.day(MONDAY + n * ONE)
        if d and d.lunch and d.lunch_cook < d.date and tasks.session_keys(plans, d):
            if frozen:
                b.data.recipes[d.lunch].fridge_days = 0
            return d
    raise AssertionError("no such lunch")


def says(b, d):
    """Every message about that lunch: the day's menu, its own reminder, the freezer line."""
    menu = b.menu_text(plan_for(b.data, d.date), d.date)
    thaw = [x.text for x in b.kitchen_tasks(d.date - ONE, d.date - ONE) if x.kind == "defrost"]
    return [menu, b.reminder_text(LUNCH, d.date), *thaw]


def test_a_session_marked_not_done_is_said_so_and_its_lunch_is_in_no_fridge(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    d = ahead_lunch(b, frozen=True)
    key = tasks.session_keys(Plans(b.data), d)[0]
    assert len(says(b, d)) == 3
    assert all("nobody has said so yet" in x and "was not done" not in x for x in says(b, d))
    db.mark_task(key, tasks.NOT_DONE, "ana")
    for x in says(b, d):
        assert "was not done: this dish is not cooked" in x and "nobody has said" not in x
        assert "(cooked" not in x  # nor does it come from anywhere
    db.mark_task(key, tasks.DONE, "ana")
    assert not any("⚠️" in x for x in says(b, d))
    assert "(cooked" in says(b, d)[1]


def test_a_lunch_cooked_by_a_chat_reminder_after_all_has_no_warning(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    d = ahead_lunch(b)
    db.mark_task(tasks.session_keys(Plans(b.data), d)[0], tasks.NOT_DONE, "ana")
    when = at(d.date - ONE, "18:00")
    rid = db.add_reminder(-100, "ana", when, "Cook it", 7, d.lunch, str(d.date), "cook")
    db.settle_reminder(rid, "sent")
    assert "⚠️" in b.reminder_text(LUNCH, d.date)
    db.mark_task(f"r:{rid}", tasks.DONE, "ana")
    assert "⚠️" not in b.reminder_text(LUNCH, d.date)
    # its tray was ready, and the baking still to do: the dish is not cooked yet
    bake = db.add_reminder(-100, "ana", when + 3600, "Bake it", 7, d.lunch, str(d.date), "cook")
    assert "⚠️" in b.reminder_text(LUNCH, d.date)
    db.settle_reminder(bake, "sent")
    assert "⚠️" in b.reminder_text(LUNCH, d.date)
    db.mark_task(f"r:{bake}", tasks.DONE, "ana")
    assert "⚠️" not in b.reminder_text(LUNCH, d.date)


def test_a_meal_eaten_out_is_not_cooked_in_a_session(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    out, other = sheet[0].recipe, sheet[1].recipe
    assert out.id != other.id
    out.tags = [*out.tags, "out"]
    (cook,) = [x for x in b.kitchen_tasks(day, day) if x.kind == "cook" and x.source == "auto"]
    assert out.name not in cook.text and out.name not in cook.line
    assert other.name in cook.text
    assert out.id not in {rid for rid, _ in cook.dishes}
    other.tags = [*other.tags, "out"]
    for b_ in sheet:
        b_.recipe.tags = [*b_.recipe.tags, "out"]
    assert not [x for x in b.kitchen_tasks(day, day) if x.kind == "cook"]  # nothing to cook


def test_a_lunch_eaten_out_comes_from_no_fridge_and_waits_for_no_session(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    d = ahead_lunch(b, frozen=True)
    rec = b.data.recipes[d.lunch]
    rec.tags = [*rec.tags, "out"]
    said = says(b, d)
    assert len(said) == 2  # nothing to take out of the freezer
    assert not any("⚠️" in x or "(cooked" in x for x in said)
    assert b.if_cooked(d.date) == []
    db.mark_task(tasks.session_key(d.lunch_cook, False), tasks.NOT_DONE, "ana")
    found = {p.key for p in doctor.problems(b.data, db, d.date)}
    assert f"uncooked:{d.date}" not in found


def test_the_morning_question_says_the_day_each_step_was_for(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, _ = session(b, db)
    db.settle_reminder(
        db.add_reminder(-100, "ana", at(day, "21:30"), "Tonight, soak it", 7), "sent"
    )
    tick(b, day + ONE, "08:00", DAY)
    text = sends(b, -100)[0]["text"].split("Nobody said whether these were done:")[1]
    asked = [x for x in text.splitlines() if x.strip()]
    assert f"From {b.t.date(day)}: ⏰ Tonight, soak it" in text
    assert asked and all("From " in x for x in asked)


def test_a_morning_question_telegram_took_in_part_is_asked_once(data_dir, tmp_path, monkeypatch):
    """Its rest goes at the next tick: the steps it asks about are asked from then on, and the week
    is reorganised around them, instead of all of it asked again the next day."""
    b, db = setup(data_dir, tmp_path)
    day, _ = session(b, db)
    db.settle_reminder(db.add_reminder(-100, "ana", at(day, "21:30"), "Soak it", 7), "sent")
    monkeypatch.setattr(b, "reminder_text", lambda r, d: "The menu. " * 400)
    real, down, turns = b.call, [True], []

    async def call(client, method, *a, **params):
        if down[0] and method == "sendMessage" and "Nobody said" in params["text"]:
            raise botmod.TelegramError(method, "down", None)
        return await real(client, method, *a, **params)

    monkeypatch.setattr(b, "call", call)
    monkeypatch.setattr(b, "reorganise", lambda *a, **k: turns.append(a))
    morning = day + ONE
    due = {x.key for x in b.unanswered(morning)}
    session_ = tasks.session_key(day, False)
    assert session_ in due and len(due) > 1
    tick(b, morning, "08:00", DAY)
    assert {x.key for x in b.unanswered(morning)} == due and turns == []  # nobody read it yet
    answered = next(k for k in due if k.startswith("r:"))
    db.mark_task(answered, tasks.DONE, "ana")  # said meanwhile: the week is not asked about it
    down[0] = False
    run(b.send_rest(None))
    assert b.unanswered(morning) == [] and b.unanswered(morning + ONE) != due
    assert not {x.key for x in b.unanswered(morning + ONE)} & due
    ((*_, words),) = turns
    assert session_ in words and answered not in words
    run(b.send_rest(None))
    assert len(turns) == 1 and db.get_kv(botmod.REST) is None


@pytest.mark.parametrize(("locale", "word"), [("en", "guests"), ("es", "invitados")])
def test_guests_are_said_in_the_households_language(data_dir, tmp_path, locale, word):
    b, db = setup(data_dir, tmp_path)
    b.data.settings.locale = locale
    day, sheet = session(b, db)
    eat = sheet[0].containers[0].eat
    b.data.household.guests = {f"{eat}_lunch": 3}
    ((_, sheet),) = session_sheets(b.data, db, Plans(b.data), day)
    assert f"{word} 3.00" in b.sheet_text(sheet)


def test_a_reminder_says_the_dish_and_never_its_id(data_dir, tmp_path):
    b, _ = setup(data_dir, tmp_path)
    rid = next(r for r in b.data.recipes if "-" in r)
    name = b.data.recipes[rid].name
    for text, said in (
        (f"Freeze the fillets for Friday ({rid})", "Freeze the fillets for Friday"),
        (f"Freeze it [{rid}], today", "Freeze it, today"),
        (f"Take out what {rid} needs", f"Take out what {name} needs"),
        (f"Fish (for {rid})", f"Fish (for {name})"),
        (f"See https://x.example/recipe/{rid}", f"See https://x.example/recipe/{rid}"),
        ("Well-done, 2 half-kilo bags (semi-dry)", "Well-done, 2 half-kilo bags (semi-dry)"),
        (f"({rid})", f"({rid})"),
    ):
        (r,) = b._offered([{"when": ahead()[0], "text": text}], "ana")
        assert r["text"] == said


def test_a_reminder_that_went_out_early_is_not_set_again(data_dir, tmp_path, monkeypatch):
    """It goes with one of half an hour before it: at its own time it is said already."""
    b, db = setup(data_dir, tmp_path)
    b.state.data.settings.bot.ask_first = False
    when, there = ahead(1, 21)
    db.settle_reminder(db.add_reminder(-100, "ana", there, "Freeze the fish", 7), "sent")
    ask(b, data_dir, (when, "Freeze the fish", "ana"))
    assert db.reminders(-100) == []
    assert b.near_reminder(-100, there, "Freeze the fish", "luis") is None  # not to him
    day = dt.datetime.fromtimestamp(there).date()
    (row,) = [x for x in tasks.tasks_now(b.data, db, day, day) if '"reminder"' in x]
    assert '"sent": true' in row
    monkeypatch.setattr(botmod.time, "time", lambda: there + 60)  # its time has passed
    assert b.near_reminder(-100, there + 120, "Freeze the fish", "ana") is None
