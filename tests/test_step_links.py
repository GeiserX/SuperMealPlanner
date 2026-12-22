"""Each step links its own dish. One reminder that says several things is rewritten as several
steps, and each used to get the one dish the reminder was stored with, so the lasagne step opened
the beans. A step now links the dish the rewrite names for it, checked against the menu, and none
when it names none; a dish a session cooks opens on that session's sheet, which has the amounts for
all of it. The same split: done on one step is not done on them all."""

import datetime as dt
import json

from supermealplanner import bot as botmod
from supermealplanner import tasks
from supermealplanner.planner import Plans
from supermealplanner.portions import session_sheets

from .test_chains import at
from .test_reminders import setup
from .test_settings_stores_bot import run
from .test_slots import clock, fake_complete
from .test_soak import soaking
from .test_task_done import evening_session, press
from .test_turns import lines, sends


def session(b, db, size=2):
    """An evening session of at least `size` dishes: its day and its sheet."""
    plans = Plans(b.data)
    first = evening_session(b.data).date
    for n in range(28):
        day = first + dt.timedelta(days=n)
        for s, sheet in session_sheets(b.data, db, plans, day):
            if not s.morning and len({x.recipe.id for x in sheet}) >= size:
                return day, sheet
    raise AssertionError("no such session")


def rename(b, sheet, *names):
    for dish, name in zip(sheet, names, strict=False):
        b.data.recipes[dish.recipe.id].name = name


def split(b, monkeypatch, day, hm, steps):
    """The slot rewritten as these steps, and sent."""
    fake_complete(monkeypatch, {"steps": steps})
    monkeypatch.setattr(b, "slot_doubts", lambda rs: ["one"])
    h, m = hm.split(":")
    clock(monkeypatch, at(day, f"{int(h) - 1}:{m}") + 45 * 60)
    run(b.prepare_slots())
    clock(monkeypatch, at(day, hm) + 5)
    run(b.tick_once(None))
    return sends(b, -100)[-1]


def test_each_step_of_a_split_reminder_links_its_own_dish_or_none(data_dir, tmp_path, monkeypatch):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    one, two = sheet[:2]
    eat = [str(x.containers[0].eat) for x in (one, two)]
    dinner = Plans(b.data).day(day).dinner
    rid = db.add_reminder(
        -100, "ana", at(day, "16:00"), "All of it", 7, two.recipe.id, eat[1], "cook"
    )
    steps = [
        {"text": "Make the filling", "ids": [rid], "dishes": [f"{one.recipe.id} {eat[0]}"]},
        {"text": "Boil the beans", "ids": [rid], "dishes": [f"{two.recipe.id} {eat[1]}"]},
        {"text": "Dinner", "ids": [rid], "dishes": [f"{dinner} {day}"]},
        {"text": "Freeze the bananas", "ids": [rid], "dishes": []},
        {"text": "Off the menu", "ids": [rid], "dishes": [f"{one.recipe.id} 2020-01-01", "x", 3]},
    ]
    text = split(b, monkeypatch, day, "16:00", steps)["text"]
    assert [x.split('"')[1] for x in text.split("\n") if "href" in x] == [
        f"{b.data.settings.base_url}{path}"
        for path in (
            f"/batch?d={day}#{one.anchor}",
            f"/batch?d={day}#{two.anchor}",
            f"/recipe/{dinner}?d={day}",
        )
    ]
    # neither storing food nor a dish the menu does not have on that day gets a link
    assert text.endswith("</a>\n4. Freeze the bananas\n5. Off the menu")


def test_a_step_that_is_the_whole_reminder_keeps_its_dish_and_a_split_one_loses_it(
    data_dir, tmp_path, monkeypatch
):
    """The rewrite says no dish at all (an answer of before it could)."""
    b, db = setup(data_dir, tmp_path)
    day, _ = session(b, db)
    dinner = Plans(b.data).day(day).dinner
    keep = db.add_reminder(-100, "ana", at(day, "19:00"), "Dinner", 7, dinner, str(day), "cook")
    cut = db.add_reminder(-100, "ana", at(day, "19:05"), "A and B", 7, dinner, str(day), "cook")
    steps = [
        {"text": "Dinner", "ids": [keep]},
        {"text": "A", "ids": [cut]},
        {"text": "B", "ids": [cut]},
    ]
    text = split(b, monkeypatch, day, "19:00", steps)["text"]
    assert text.count("/recipe/") == 1
    assert "1. Dinner\n<a href=" in text and text.endswith("</a>\n2. A\n3. B")


def test_the_rewrite_is_asked_for_the_dishes_of_each_step():
    assert '"dishes"' in botmod.SLOT_SYSTEM.format(locale="en")
    raw = {"steps": [{"text": "x", "ids": [1], "dishes": ["stew 2026-11-02", "no day", None]}]}
    (step,) = botmod._slot_answer(json.dumps(raw), {1})["steps"]
    assert step["dishes"] == [["stew", "2026-11-02"]]
    raw["steps"][0]["dishes"] = "stew"  # not a list: the step still holds, with no dish
    assert "dishes" not in botmod._slot_answer(json.dumps(raw), {1})["steps"][0]


def test_a_step_said_to_be_about_no_dish_gets_no_link(data_dir, tmp_path, monkeypatch):
    b, db = setup(data_dir, tmp_path)
    day, _ = session(b, db)
    dinner = Plans(b.data).day(day).dinner
    rid = db.add_reminder(-100, "ana", at(day, "19:00"), "Freeze it", 7, dinner, str(day), "cook")
    steps = [{"text": "Freeze the rest", "ids": [rid], "dishes": []}]
    assert "href" not in split(b, monkeypatch, day, "19:00", steps)["text"]


def test_a_chat_reminder_to_cook_or_soak_a_session_dish_opens_the_sheet(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    dish, eat = sheet[0], str(sheet[0].containers[0].eat)

    def link(kind, on, hm="16:00", recipe=dish.recipe.id, eaten=eat, text="Step"):
        r = {"text": text, "at": at(on, hm), "recipe": recipe, "date": eaten, "kind": kind}
        return b.once_line(r, at(on, hm)).split("\n")[-1]

    place = f"/batch?d={day}#{dish.anchor})"
    assert link("cook", day).endswith(place)
    assert link("soak", day - dt.timedelta(days=1)).endswith(place)
    # its container thawed, or the lunch itself warmed up on its day: the page for one meal
    page = f"/recipe/{dish.recipe.id}?d={eat})"
    assert link("thaw", day).endswith(page)
    assert link("cook", dish.containers[0].eat, "13:30").endswith(page)
    dinner = Plans(b.data).day(day).dinner
    assert link("cook", day, recipe=dinner, eaten=str(day)).endswith(f"/recipe/{dinner}?d={day})")


def test_a_reminder_of_the_whole_session_opens_the_session(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    rename(b, sheet, "Lasaña de carne", "Curry de garbanzos")
    dinner = Plans(b.data).day(day).dinner  # stored with a dish of another meal
    r = {"at": at(day, "16:00"), "recipe": dinner, "date": str(day), "kind": "cook"}
    line = b.once_line({**r, "text": "Session: lasana filling, then the CURRY"}, r["at"])
    assert line.endswith(f"/batch?d={day}#cook:{day}:pm)")
    line = b.once_line({**r, "text": "Make the curry"}, r["at"])
    assert line.endswith(f"/recipe/{dinner}?d={day})")


def test_a_broken_plan_never_holds_a_reminder_back(data_dir, tmp_path, monkeypatch):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    rid, eat = sheet[0].recipe.id, str(sheet[0].containers[0].eat)

    def broken(*a, **k):
        raise ValueError("broken plan")

    monkeypatch.setattr(botmod, "Plans", broken)
    r = {"text": "Cook", "at": at(day, "16:00"), "recipe": rid, "date": eat, "kind": "cook"}
    assert b.once_line(r, r["at"]).endswith(f"/recipe/{rid}?d={eat})")


def test_the_apps_own_soak_opens_the_dish_on_the_sheet_and_a_session_its_place(data_dir, tmp_path):
    data, soak, _ = soaking(data_dir)
    b, db = setup(data_dir, tmp_path)
    b.data.settings.reminders = data.settings.reminders
    eve = soak.date - dt.timedelta(days=1)
    (task,) = [x for x in b.kitchen_tasks(eve, eve) if x.kind == "soak"]
    sheet = next(sh for s, sh in session_sheets(b.data, db, Plans(b.data), soak.date) if sh)
    dish = next(x for x in sheet if x.recipe.id == task.recipe)
    for words in (task.text, task.line):
        assert f"[{dish.recipe.name}](https://" in words
        assert words.endswith(f"/batch?d={soak.date}#{dish.anchor})")
    s = evening_session(b.data)
    (cook,) = [x for x in b.kitchen_tasks(s.date, s.date) if x.key == f"cook:{s.date}:pm"]
    assert f"/batch?d={s.date}#cook:{s.date}:pm)" in cook.text
    assert f"/batch?d={s.date}#cook:{s.date}:pm)" in b.batch_message(s.date)


def test_done_on_one_step_does_not_mark_the_reminder_until_every_step_is(
    data_dir, tmp_path, monkeypatch
):
    b, db = setup(data_dir, tmp_path)
    day, _ = session(b, db)
    rid = db.add_reminder(-100, "ana", at(day, "16:00"), "Filling, beans and curry", 7)
    steps = [{"text": x, "ids": [rid]} for x in ("Filling", "Beans", "Curry")]
    sent = split(b, monkeypatch, day, "16:00", steps)
    key = f"r:{rid}"
    press(b, sent, "1. ✅ Done", 7)
    assert tasks.state(db, key) == tasks.UNKNOWN
    press(b, sent, "2. ✗ Not done", 7)  # one step missing: the reminder is not done
    assert tasks.state(db, key) == tasks.NOT_DONE
    assert not lines(data_dir, "turns.jsonl")  # a note asks for no turn, as before
    press(b, sent, "2. ✅ Done", 7)  # after all: the third is still open
    assert tasks.state(db, key) == tasks.UNKNOWN
    press(b, sent, "3. ✅ Done", 7)
    assert tasks.state(db, key) == tasks.DONE


def test_a_whole_answer_to_a_split_reminder_is_not_taken_back_by_one_of_its_steps(
    data_dir, tmp_path, monkeypatch
):
    b, db = setup(data_dir, tmp_path)
    day, _ = session(b, db)
    rid = db.add_reminder(-100, "ana", at(day, "16:00"), "Filling and beans", 7)
    sent = split(b, monkeypatch, day, "16:00", [{"text": x, "ids": [rid]} for x in "AB"])
    db.mark_task(f"r:{rid}", tasks.DONE, "ana")  # said in words, or in the morning
    press(b, sent, "1. ✅ Done", 7)
    assert tasks.state(db, f"r:{rid}") == tasks.DONE


def test_only_words_that_tell_two_dishes_apart_name_one(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    _, sheet = session(b, db)
    rename(b, sheet, "Chicken with peppers", "Chicken curry")
    ids = [x.recipe.id for x in sheet[:2]]
    assert tasks.named(b.data, "Roast the chicken", ids) == []
    assert tasks.named(b.data, "chicken curry, and nothing else", ids) == [ids[1]]
