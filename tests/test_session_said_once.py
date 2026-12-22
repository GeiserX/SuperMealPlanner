"""A cooking session is announced once, as it stands now: not after it was done, called off, started
or moved to another hour in the chat. The evening message was written from the plan alone, and the
answers only took its buttons away, so a cook who had finished, or had called it off, was told to
cook it all."""

import dataclasses
import datetime as dt

import pytest

from supermealplanner import bot as botmod
from supermealplanner import tasks
from supermealplanner.model import Reminder
from supermealplanner.planner import Plans
from supermealplanner.portions import session_sheets

from .test_chains import at
from .test_reminders import setup
from .test_step_links import rename, session
from .test_task_done import BATCH, DAY, DEFROST, press, tick
from .test_turns import buttons, sends

HEAD = "Batch cooking today"


def said(b, day):
    return b.batch_message(day) or ""


def cook(db, day, hm, dish, text="Cook it", kind="cook", state="sent"):
    """A chat reminder about a dish of the session."""
    rid = db.add_reminder(
        -100, "ana", at(day, hm), text, 7, dish.recipe.id, str(dish.containers[0].eat), kind
    )
    if state != "pending":
        db.settle_reminder(rid, state)
    return rid


def test_a_session_done_or_called_off_is_not_said_again(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, _ = session(b, db)
    key = tasks.session_key(day, False)
    assert HEAD in said(b, day)
    for state in (tasks.DONE, tasks.NOT_DONE):
        db.mark_task(key, state, "ana")
        assert HEAD not in said(b, day)
        assert key not in {x.key for x in b.batch_jobs(day)}
    db.mark_task(key, "unknown", None)  # the answer taken back
    assert HEAD in said(b, day)


def test_a_chat_step_to_cook_answered_not_yet_is_still_said(data_dir, tmp_path):
    """«Not done» on a reminder of the chat often means not yet; on a session it is called off."""
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    rid = cook(db, day, "16:00", sheet[0])
    (step,) = [x for x in b.kitchen_tasks(day, day) if x.key == f"r:{rid}"]
    db.mark_task(step.key, tasks.NOT_DONE, "ana")
    assert tasks.still_open(db, [step]) == [step]
    db.mark_task(step.key, tasks.DONE, "ana")
    assert tasks.still_open(db, [step]) == []


def test_nothing_is_sent_when_nothing_is_left(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, _ = session(b, db)
    for x in b.batch_jobs(day):
        db.mark_task(x.key, tasks.DONE, "ana")
    tick(b, day, "21:30", BATCH)
    assert sends(b, -100) == []


def test_a_session_the_chat_moved_to_the_afternoon_is_not_said_again_at_night(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    for state in ("sent", "pending"):  # started, or still to come tonight
        rids = [cook(db, day, "16:00", dish, state=state) for dish in sheet]
        assert HEAD not in said(b, day)
        with db.conn() as c:
            c.execute("UPDATE reminder SET state='cancelled' WHERE id=?", (rids[0],))
        assert sheet[0].recipe.name in said(b, day)  # no longer in the chat: the app says it
        with db.conn() as c:
            c.execute("UPDATE reminder SET state='cancelled'")


@pytest.mark.parametrize("kind", [None, "", "note", "buy"])
def test_only_a_reminder_to_cook_has_a_dish_cooked(data_dir, tmp_path, kind):
    """A reminder stored without its step is a note: «buy lemons for the beans» cooks no beans."""
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    rid = cook(db, day, "17:00", sheet[0], "Buy lemons for it", kind=kind)
    assert sheet[0].recipe.name in said(b, day)
    db.mark_task(f"r:{rid}", tasks.DONE, "ana")
    b.close_sessions([f"r:{rid}"], "ana")
    assert tasks.state(db, tasks.session_key(day, False)) == tasks.UNKNOWN


@pytest.mark.parametrize(
    ("name", "words"),
    [
        ("Crema de verduras", "Añade la crema a la salsa"),
        ("Alubias con tomate", "No hagas las alubias hoy"),
        ("Alubias con tomate", "Leave the Alubias con tomate for tomorrow"),
        ("Alubias con tomate", "Heat up the Alubias con tomate for dinner"),
    ],
)
def test_words_about_a_dish_never_silence_it(data_dir, tmp_path, name, words):
    """A word two dishes share, or a dish named to say it is not cooked, proves nothing: only the
    dish a reminder is linked to is said by it."""
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    rename(b, sheet, "Lasaña de carne", name)
    cook(db, day, "17:00", sheet[0], words)
    other = {"kind": "cook", "recipe": "ensalada-0", "date": str(day + dt.timedelta(days=2))}
    db.add_reminder(-100, "ana", at(day, "16:30"), words, 7, **other)
    assert name in said(b, day)


@pytest.mark.parametrize(
    "words",
    [
        "No hagas el curry hoy",
        "Hoy no hagas el curry",
        "Don't cook it",
        "⚠️ No hagas el curry hoy",
        "¡No hagas el curry!",
        "Hoy, no hagas el curry",
        "Ojo: no hagas el curry",
        "1. Don't cook it",
        "No: el curry es mañana",
    ],
)
def test_a_reminder_not_to_cook_its_own_dish_does_not_silence_it(data_dir, tmp_path, words):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    rid = cook(db, day, "17:00", sheet[0], words)
    assert sheet[0].recipe.name in said(b, day)
    with db.conn() as c:  # control: a «not» further on is of how it is cooked
        words = "Cook the curry: if it is not tender, 5 minutes more"
        c.execute("UPDATE reminder SET text=? WHERE id=?", (words, rid))
    assert sheet[0].recipe.name not in said(b, day)


def test_a_dish_someone_said_was_not_cooked_is_said_again(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    rid = cook(db, day, "16:00", sheet[0])
    assert sheet[0].recipe.name not in said(b, day)
    db.mark_task(f"r:{rid}", tasks.NOT_DONE, "ana")
    assert sheet[0].recipe.name in said(b, day)
    db.mark_task(f"r:{rid}", tasks.DONE, "ana")
    assert sheet[0].recipe.name not in said(b, day)


def test_only_the_dishes_the_chat_did_not_say_are_left(data_dir, tmp_path):
    """One dish brought forward says nothing of the others: they are never lost."""
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    rename(b, sheet, "Lasaña de carne", "Curry de garbanzos")
    one, two = sheet[:2]
    cook(db, day, "17:00", one)
    text = said(b, day)
    assert HEAD in text and two.recipe.name in text and one.recipe.name not in text
    (job,) = [x for x in b.batch_jobs(day) if x.kind == "cook"]
    assert two.recipe.name in job.text and one.recipe.name not in job.text
    (rid,) = [r["id"] for r in db.reminders(-100, "sent")]
    db.mark_task(f"r:{rid}", tasks.DONE, "ana")
    b.close_sessions([f"r:{rid}"], "ana")
    assert tasks.state(db, tasks.session_key(day, False)) == tasks.UNKNOWN  # nor closes them


def test_a_reminder_that_does_not_cook_it_leaves_the_session_said(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    for hm, kind in (("16:00", "thaw"), ("17:00", "buy"), ("09:00", "cook")):
        cook(db, day, hm, sheet[0], kind=kind)
    assert sheet[0].recipe.name in said(b, day)
    db.add_reminder(
        -200,
        "ana",
        at(day, "17:00"),
        "x",
        7,
        sheet[0].recipe.id,
        str(sheet[0].containers[0].eat),
        "cook",
    )  # another chat
    assert sheet[0].recipe.name in said(b, day)


def test_done_on_the_chats_reminders_of_a_session_closes_the_session_and_back(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    rename(b, sheet, "Lasaña de carne", "Curry de garbanzos")
    one, two = sheet[:2]
    key = tasks.session_key(day, False)
    a, c = cook(db, day, "16:00", one), cook(db, day, "18:00", two)
    b.task_buttons(b.once_tasks([db.reminder(a), db.reminder(c)]))
    _, rows = b.task_buttons(b.once_tasks([db.reminder(a), db.reminder(c)]))
    keys = {"inline_keyboard": [[{"text": x, "callback_data": d} for x, d in r] for r in rows]}
    sent = {"chat_id": -100, "reply_markup": keys}
    assert len(buttons(sent)) == 4
    press(b, sent, "1. ✅ Done", 7)
    assert tasks.state(db, key) == tasks.UNKNOWN  # the other dish is not said to be done
    press(b, sent, "2. ✅ Done", 7)
    assert tasks.state(db, key) == tasks.DONE
    press(b, sent, "2. ✗ Not done", 7)
    assert tasks.state(db, key) == tasks.UNKNOWN
    db.mark_task(key, tasks.DONE, "ana")  # said of the whole session: one more done keeps it
    press(b, sent, "1. ✗ Not done", 7)
    db.mark_task(key, tasks.DONE, "ana")
    press(b, sent, "1. ✅ Done", 7)
    assert tasks.state(db, key) == tasks.DONE


def morning(b, db, monkeypatch):
    """The session cooked in the morning instead: its day, its key and its sheet."""
    day, sheet = session(b, db)

    def early(data, db_, plans, on):
        return [
            (dataclasses.replace(s, morning=True), x)
            for s, x in session_sheets(data, db_, plans, on)
        ]

    for mod in (tasks, botmod):
        monkeypatch.setattr(mod, "session_sheets", early)
    return day, tasks.session_key(day, True), sheet


def test_the_evening_reminders_of_tomorrows_morning_session_close_it(
    data_dir, tmp_path, monkeypatch
):
    """They took the place of its announcement, the evening before: their answers are its own."""
    b, db = setup(data_dir, tmp_path)
    day, key, sheet = morning(b, db, monkeypatch)
    eve = day - dt.timedelta(days=1)
    assert sheet[0].recipe.name in said(b, eve)
    rids = [cook(db, eve, "18:00", dish) for dish in sheet]
    assert sheet[0].recipe.name not in said(b, eve)
    keys = [f"r:{rid}" for rid in rids]
    for k in keys[:-1]:
        db.mark_task(k, tasks.DONE, "ana")
        b.close_sessions([k], "ana")
        assert tasks.state(db, key) == tasks.UNKNOWN  # another dish is not said to be done
    db.mark_task(keys[-1], tasks.DONE, "ana")
    b.close_sessions([keys[-1]], "ana")
    assert tasks.state(db, key) == tasks.DONE
    assert key not in {x.key for x in b.unanswered(day + dt.timedelta(days=1))}
    db.mark_task(keys[0], tasks.NOT_DONE, "ana")
    b.close_sessions([keys[0]], "ana")
    assert tasks.state(db, key) == tasks.UNKNOWN


def test_a_reminder_closes_no_session_it_did_not_silence(data_dir, tmp_path):
    """Of before noon, or of another evening: the session was announced all the same."""
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    for on, hm in ((day, "09:00"), (day - dt.timedelta(days=1), "18:00")):
        keys = [f"r:{cook(db, on, hm, dish)}" for dish in sheet]
        assert HEAD in said(b, day)
        for k in keys:
            db.mark_task(k, tasks.DONE, "ana")
        b.close_sessions(keys, "ana")
        assert tasks.state(db, tasks.session_key(day, False)) == tasks.UNKNOWN


def test_a_dish_left_out_of_a_session_marked_done_is_asked_about(data_dir, tmp_path):
    """The message's button was under the other dishes only; an answer for all of it asks nothing."""
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    key = tasks.session_key(day, False)
    rid = cook(db, day, "16:00", sheet[0])

    def asked():
        found = b.unanswered(day + dt.timedelta(days=1))
        return {r for x in found if x.key in (key, f"r:{rid}") for r in [x.recipe, *dict(x.dishes)]}

    for other in sheet[1:]:
        db.mark_task(tasks.dish_key(key, other.recipe.id), tasks.DONE, "ana")
    assert asked() - {None} == {sheet[0].recipe.id}
    db.mark_task(key, tasks.DONE, "ana")
    assert asked() == set()


def test_the_morning_asks_about_a_session_once(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    rid = cook(db, day, "16:00", sheet[0])
    asked = {x.key for x in b.unanswered(day + dt.timedelta(days=1))}
    assert tasks.session_key(day, False) in asked and f"r:{rid}" not in asked


def test_a_container_moved_or_the_shopping_done_is_not_said_again(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    shop = Reminder(id="shop", kind="shopping", at=["09:00", "18:00"])
    b.data.settings.reminders = [shop, DEFROST, DAY]
    day = session(b, db)[0]
    key = f"shop:{day}"
    assert b.reminder_text(shop, day)
    db.mark_task(key, tasks.NOT_DONE, "ana")  # not yet: the second time still says it
    assert b.reminder_text(shop, day)
    db.mark_task(key, tasks.DONE, "ana")
    assert b.reminder_text(shop, day) is None
    assert Plans(b.data).day(day)
