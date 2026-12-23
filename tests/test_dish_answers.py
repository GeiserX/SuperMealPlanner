"""A dish is cooked when someone said so of that dish: its session marked done, or every reminder of
the chat to cook it. The menu, the pages and the reminders read one rule. Done under a message that
shows some of a session's dishes says nothing of the others: they stay unknown, and still warn."""

import datetime as dt

import pytest

from supermealplanner import doctor, menu, tasks
from supermealplanner.db import DB
from supermealplanner.planner import Plans, plan_for, plans_dir
from supermealplanner.portions import lunch_status

from .test_chains import at
from .test_reminders import setup
from .test_session_said_once import HEAD, cook, morning, said
from .test_settings_stores_bot import run
from .test_step_links import session
from .test_task_done import BATCH, DAY, press, tick
from .test_turns import buttons, sends

ONE = dt.timedelta(days=1)


def answer_to(b, said):
    """Someone says it in the chat: a change block records it."""
    raw = {"asked": True, "tasks": said}
    run(b.apply({"change": raw, "asker": "ana", "chat": -100, "name": "Ana"}, asked=True))


def lunch_of(b, dish):
    return Plans(b.data).day(dish.containers[0].eat)


def seen(b, dish):
    """What each reader says of that dish: the rule, the page, the day's menu, the messages."""
    d, plans = lunch_of(b, dish), Plans(b.data)
    menu_ = b.menu_text(plan_for(b.data, d.date), d.date)
    return (
        tasks.cook_state(b.state.db, plans, d),
        lunch_status(b.data, b.state.db, plans, d, b.t)[0],
        "Confirmed" in menu_ and "⚠️" not in menu_,
        tasks.unconfirmed_cook(b.state.db, plans, d) == "",
    )


CONFIRMED = (tasks.DONE, tasks.DONE, True, True)


def test_a_dish_is_cooked_only_when_every_step_known_for_it_is_done(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    tray = cook(db, day, "16:00", sheet[0], "Prepare the tray")
    bake = cook(db, day, "18:00", sheet[0], "Bake it")
    db.mark_task(f"r:{tray}", tasks.DONE, "ana")
    assert seen(b, sheet[0]) == (tasks.UNKNOWN, tasks.UNKNOWN, False, False)
    db.mark_task(f"r:{bake}", tasks.NOT_DONE, "ana")
    assert seen(b, sheet[0]) == (tasks.NOT_DONE, tasks.NOT_DONE, False, False)
    db.mark_task(f"r:{bake}", tasks.DONE, "ana")
    assert seen(b, sheet[0]) == CONFIRMED
    db.mark_task(f"r:{bake}", tasks.UNKNOWN, None)
    db.mark_task(tasks.session_key(day, False), tasks.DONE, "ana")  # its session, for every dish
    assert seen(b, sheet[0]) == CONFIRMED


def test_half_a_dish_does_not_close_its_session(data_dir, tmp_path):
    """The tray tonight, the baking tomorrow: tonight's answer is not the session's."""
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    keys = [f"r:{cook(db, day, '16:00', dish)}" for dish in sheet]
    bake = cook(db, day + ONE, "09:00", sheet[0], "Bake it")
    for k in keys:
        db.mark_task(k, tasks.DONE, "ana")
    b.close_sessions(keys, "ana")
    assert tasks.state(db, tasks.session_key(day, False)) == tasks.UNKNOWN
    db.mark_task(f"r:{bake}", tasks.DONE, "ana")
    assert seen(b, sheet[0]) == CONFIRMED


def evening(b, db):
    """The evening message of a session whose first dish has a reminder of its own."""
    day, sheet = session(b, db)
    rid = cook(db, day, "16:00", sheet[0])
    tick(b, day, "21:30", BATCH)
    msg = next(p for p in sends(b, -100) if HEAD in p["text"])
    assert sheet[0].recipe.name not in msg["text"] and sheet[1].recipe.name in msg["text"]
    return (
        day,
        sheet,
        f"r:{rid}",
        msg,
        next(x["text"] for x in buttons(msg) if x["text"].endswith("✅ Done")),
    )


def test_done_under_some_dishes_says_nothing_of_the_others(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet, own, msg, done = evening(b, db)
    key = tasks.session_key(day, False)
    press(b, msg, done, 7)
    assert all(seen(b, x) == CONFIRMED for x in sheet[1:])
    assert seen(b, sheet[0]) == (tasks.UNKNOWN, tasks.UNKNOWN, False, False)
    assert tasks.state(db, key) == tasks.UNKNOWN
    assert said(b, day) == "" or HEAD not in said(b, day)  # neither half is announced again
    # the morning asks once about the dish nobody said, and only about it
    asked = {x.key: {r for r, _ in x.dishes} for x in b.unanswered(day + ONE)}
    assert asked[key] == {sheet[0].recipe.id} and own not in asked
    (doubt,) = [p for p in doctor.problems(b.data, db, day + ONE) if p.key == f"unconfirmed:{key}"]
    assert sheet[0].recipe.id in str(doubt) and sheet[1].recipe.id not in str(doubt)
    (row,) = [x for x in tasks.tasks_now(b.data, db, day, day) if f'"key": "{key}"' in x]
    assert f'"{sheet[1].recipe.id}": "done"' in row and f'"{sheet[0].recipe.id}": "' not in row
    db.mark_task(own, tasks.DONE, "ana")
    b.close_sessions([own], "ana")
    assert seen(b, sheet[0]) == CONFIRMED and tasks.state(db, key) == tasks.DONE


def test_a_part_of_tomorrow_mornings_session_closes_it_with_the_rest(
    data_dir, tmp_path, monkeypatch
):
    b, db = setup(data_dir, tmp_path)
    day, key, sheet = morning(b, db, monkeypatch)
    own = f"r:{cook(db, day - ONE, '18:00', sheet[0])}"
    db.mark_task(own, tasks.DONE, "ana")
    (part,) = [x for x in b.batch_jobs(day - ONE) if x.key == key]
    assert set(part.keys) == {tasks.dish_key(key, x.recipe.id) for x in sheet[1:]}
    for k in part.keys:
        db.mark_task(k, tasks.DONE, "ana")
    b.close_sessions(list(part.keys), "ana")
    assert tasks.state(db, key) == tasks.DONE


def test_not_done_after_all_takes_back_only_its_dish(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet, own, msg, done = evening(b, db)
    key = tasks.session_key(day, False)
    press(b, msg, done, 7)
    for state in (tasks.DONE, tasks.NOT_DONE):
        db.mark_task(own, state, "ana")
        b.close_sessions([own], "ana")
    assert tasks.state(db, key) == tasks.UNKNOWN
    assert seen(b, sheet[0])[0] == tasks.NOT_DONE and seen(b, sheet[1]) == CONFIRMED
    press(b, msg, done.replace("✅ Done", "✗ Not done"), 7)
    assert seen(b, sheet[1])[0] == tasks.NOT_DONE


def test_an_answer_for_the_whole_session_covers_every_dish_and_replaces_the_earlier_ones(
    data_dir, tmp_path
):
    b, db = setup(data_dir, tmp_path)
    day, sheet, _, msg, done = evening(b, db)
    key = tasks.session_key(day, False)
    press(b, msg, done, 7)
    for state in (tasks.NOT_DONE, tasks.DONE, tasks.UNKNOWN):
        answer_to(b, {key: state})
        assert {seen(b, x)[0] for x in sheet} == {state}


def test_the_whole_sessions_button_still_covers_every_dish_after_a_part_was_shown(
    data_dir, tmp_path
):
    """Each message's button keeps its own meaning."""
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    tick(b, day, "21:30", BATCH)
    whole = next(p for p in sends(b, -100) if HEAD in p["text"])
    cook(db, day, "16:00", sheet[0])
    part = b.batch_jobs(day)
    assert {r for r, _ in part[0].dishes} == {x.recipe.id for x in sheet[1:]}
    b.task_buttons(part)  # shown later
    press(b, whole, next(x["text"] for x in buttons(whole) if "✅ Done" in x["text"]), 7)
    assert all(seen(b, x) == CONFIRMED for x in sheet)


def test_a_redraw_keeps_the_dish_that_was_cooked_and_no_other(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    key = tasks.session_key(day, False)
    path = plans_dir(b.data) / "x.yaml"
    plan = plan_for(b.data, day)

    def kept():
        found = menu._cooked_lunches(b.data, db, {path: plan}, plan.start, plan.end, day)
        return [
            ({x.recipe for x in s.dishes}, {d.lunch for d in days})
            for s, days in found
            if s.date == day
        ]

    db.set_kv(tasks.SINCE, plan.start.isoformat())
    one, both = {sheet[1].recipe.id}, {x.recipe.id for x in sheet}
    assert kept() == []
    db.mark_task(f"{key}:{sheet[1].recipe.id}", tasks.DONE, "ana")
    assert kept() == [(one, one)]
    db.mark_task(key, tasks.DONE, "ana")
    assert kept() == [(both, both)]


def test_the_days_menu_names_every_dish_its_button_answers_for(data_dir, tmp_path):
    """It carries the session's buttons under one lunch: the others are said beside them."""
    b, db = setup(data_dir, tmp_path)
    _, sheet = session(b, db)
    eat = lunch_of(b, sheet[0]).date
    if lunch_of(b, sheet[0]).lunch_cook >= eat:
        pytest.skip("eaten the day it is cooked")
    db.set_kv("task.asked", {x.key: str(eat) for x in b.unanswered(eat)})  # no question beside it
    tick(b, eat, "08:00", DAY)
    (msg,) = [p for p in sends(b, -100) if p["text"].startswith("📅")]
    assert buttons(msg) and all(x.recipe.name in msg["text"] for x in sheet)


@pytest.mark.parametrize("whole", [False, True])
def test_words_in_the_chat_close_the_session_as_the_buttons_do(data_dir, tmp_path, whole):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    key = tasks.session_key(day, False)
    own = [f"r:{cook(db, day, '16:00', dish)}" for dish in sheet]
    answer_to(b, dict.fromkeys(own, tasks.DONE))
    assert tasks.state(db, key) == tasks.DONE
    answer_to(b, {own[0]: tasks.UNKNOWN if whole else tasks.NOT_DONE})  # and back
    assert tasks.state(db, key) == tasks.UNKNOWN
    assert seen(b, sheet[0])[0] == (tasks.UNKNOWN if whole else tasks.NOT_DONE)
    assert all(seen(b, x) == CONFIRMED for x in sheet[1:])
    # the session was done but for one dish, in one message
    answer_to(b, {key: tasks.DONE, own[0]: tasks.NOT_DONE})
    assert seen(b, sheet[0])[0] == tasks.NOT_DONE
    assert all(seen(b, x) == CONFIRMED for x in sheet[1:])


def test_the_page_reads_the_same_rule(data_dir, tmp_path):
    """lunch_status opens the same database the app does."""
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    db.add_reminder(
        7,
        "ana",
        at(day, "18:00"),
        "Bake it",
        7,
        sheet[0].recipe.id,
        str(sheet[0].containers[0].eat),
        "cook",
    )  # a step set in a private chat is a step too
    rid = cook(db, day, "16:00", sheet[0])
    db.mark_task(f"r:{rid}", tasks.DONE, "ana")
    d = lunch_of(b, sheet[0])
    assert lunch_status(b.data, DB(db.path), Plans(b.data), d, b.t)[0] == tasks.UNKNOWN


def test_a_reminder_not_to_cook_marked_done_is_no_cooked_dish(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    rid = cook(db, day, "16:00", sheet[0], "Don't cook it today")
    db.mark_task(f"r:{rid}", tasks.DONE, "ana")
    assert seen(b, sheet[0])[0] == tasks.UNKNOWN


def test_not_done_under_a_part_is_kept_when_it_reopens_the_session(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db)
    early = f"r:{cook(db, day, '11:00', sheet[1])}"  # not the evening's: it hides nothing
    db.mark_task(early, tasks.DONE, "ana")
    own = f"r:{cook(db, day, '16:00', sheet[0])}"
    part = tasks.dish_key(tasks.session_key(day, False), sheet[1].recipe.id)
    for key, state in ((part, tasks.DONE), (own, tasks.DONE), (part, tasks.NOT_DONE)):
        with db.conn() as c:  # the answers before were given earlier
            c.execute("UPDATE task_state SET at = substr(at, 1, 11) || '00:00:00+00:00'")
        db.mark_task(key, state, "ana")
        b.close_sessions([key], "ana")
    assert tasks.state(db, tasks.session_key(day, False)) == tasks.UNKNOWN
    assert seen(b, sheet[1])[0] == tasks.NOT_DONE and seen(b, sheet[0]) == CONFIRMED
    # and taken back, nothing of it is left
    db.mark_task(part, tasks.UNKNOWN, "ana")
    b.close_sessions([part], "ana")
    assert tasks.state(db, part) == tasks.UNKNOWN


def test_one_pot_for_two_days_is_cooked_for_both_or_for_none(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    day, sheet = session(b, db, 1)
    dish = next(x for x in sheet if len(x.containers) > 1)
    plans, path = Plans(b.data), plans_dir(b.data) / "x.yaml"
    first, second = (c.eat for c in dish.containers[:2])
    db.set_kv(tasks.SINCE, (day - ONE).isoformat())
    steps = [
        db.add_reminder(-100, "ana", at(day, hm), text, 7, dish.recipe.id, str(eat), "cook")
        for eat, hm, text in ((first, "16:00", "Prepare the tray"), (second, "18:00", "Bake it"))
    ]

    def known():
        """What the menu says of both days, and the days of it a new draw keeps."""
        kept = menu._cooked_lunches(
            b.data, db, {path: plan_for(b.data, day)}, first, second + ONE, day
        )
        days = {x.date for _, ds in kept for x in ds if x.lunch == dish.recipe.id}
        return [tasks.cook_state(db, plans, plans.day(e)) for e in (first, second)], days

    db.mark_task(f"r:{steps[0]}", tasks.DONE, "ana")
    assert known() == ([tasks.UNKNOWN] * 2, set())
    db.mark_task(f"r:{steps[1]}", tasks.DONE, "ana")
    assert known() == ([tasks.DONE] * 2, {first, second})
