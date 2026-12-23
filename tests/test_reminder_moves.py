"""A changed reminder takes the place of the one it changes, and of no other. A dish can take two
steps: its tray made ready the night before, baked the next day. Both are «cook» for one dish and
one day, so a new time for the baking took the place of the evening's step, whose amounts were then
never said."""

import time

from supermealplanner import bot as botmod
from supermealplanner import context

from .test_act_without_asking import direct, served
from .test_reminders import ahead
from .test_reminders_never_lost import ask
from .test_turns import setup
from .test_verifier import vsetup


def dish_steps(data_dir, tmp_path, *steps, kind="cook"):
    """A dish eaten in two days, with a pending reminder of that kind per (days, hour, text)."""
    b, db = vsetup(data_dir, tmp_path)
    direct(b)
    recipe, day = served(b, ahead(2)[0])
    ids = [
        db.add_reminder(-100, "ana", ahead(d, h)[1], text, 7, recipe, day, kind)
        for d, h, text in steps
    ]
    return b, db, ids, f"dish {recipe} {day} {kind}"


def pending(db):
    return [(r["at"], r["text"]) for r in db.reminders(-100)]


TRAY, BAKE = (1, 21, "Make the tray ready"), (2, 14, "Bake it")


def test_a_new_time_for_one_step_leaves_the_dishs_other_step_alone(data_dir, tmp_path):
    b, db, (tray, bake), link = dish_steps(data_dir, tmp_path, TRAY, BAKE)
    when, at = ahead(2, 13)
    ask(b, data_dir, (when, "Turn the oven on", "ana", "", link), ("cancel", str(bake)))
    assert pending(db) == [(ahead(1, 21)[1], "Make the tray ready"), (at, "Turn the oven on")]
    assert db.reminder(tray)["state"] == "pending"
    assert db.reminder(bake)["state"] == "cancelled"


def test_listed_again_without_the_cancel_the_same_words_move_and_others_stay_beside(
    data_dir, tmp_path
):
    b, db, (_, bake), link = dish_steps(data_dir, tmp_path, TRAY, BAKE)
    when, at = ahead(2, 13)
    ask(b, data_dir, (when, "Turn the oven on", "ana", "", link))
    kept = [(ahead(1, 21)[1], "Make the tray ready"), (ahead(2, 14)[1], "Bake it")]
    assert sorted(pending(db)) == sorted([*kept, (at, "Turn the oven on")])
    ask(b, data_dir, (when, "Bake it!", "ana", "", link))
    assert db.reminder(bake)["at"] == at and len(pending(db)) == 3


def test_two_steps_of_a_dish_on_one_day_never_take_each_others_place(data_dir, tmp_path):
    """Both are «cook» for one dish and one day: only the words tell them apart."""
    b, db, _, link = dish_steps(data_dir, tmp_path, (2, 16, "Boil the potatoes"))
    when, at = ahead(2, 20)
    ask(b, data_dir, (when, "Brown the top", "ana", "", link))
    boil = (ahead(2, 16)[1], "Boil the potatoes")
    assert pending(db) == [boil, (at, "Brown the top")]
    later, then = ahead(2, 21)
    ask(b, data_dir, (later, "Brown the top", "ana", "", link))
    assert pending(db) == [boil, (then, "Brown the top")]  # a new time for the same step


def test_two_foods_of_a_dish_to_thaw_or_soak_are_two_steps(data_dir, tmp_path):
    for kind in ("soak", "thaw"):
        path = tmp_path / kind
        path.mkdir()
        b, db, _, link = dish_steps(data_dir, path, (1, 20, "Start the beans"), kind=kind)
        when, at = ahead(1, 21)
        ask(b, data_dir, (when, "Start the peas", "ana", "", link))
        assert pending(db) == [(ahead(1, 20)[1], "Start the beans"), (at, "Start the peas")]


def test_a_time_inside_the_words_is_not_another_step(data_dir, tmp_path):
    b, db, _, link = dish_steps(data_dir, tmp_path, (2, 13, "Bake it at 13:00, tray 1"))
    when, at = ahead(2, 14)
    ask(b, data_dir, (when, "Bake it at 14:00, tray 1", "ana", "", link))
    assert pending(db) == [(at, "Bake it at 14:00, tray 1")]
    when, two = ahead(2, 15)
    ask(b, data_dir, (when, "Bake it at 15:00, tray 2", "ana", "", link))
    assert pending(db) == [(at, "Bake it at 14:00, tray 1"), (two, "Bake it at 15:00, tray 2")]


def test_the_same_words_about_another_dish_are_another_step(data_dir, tmp_path):
    b, db, _, _ = dish_steps(data_dir, tmp_path, (2, 13, "Take it out"))
    other, day = served(b, ahead(3)[0])
    when, at = ahead(2, 14)
    ask(b, data_dir, (when, "Take it out", "ana", "", f"dish {other} {day} cook"))
    assert pending(db) == [(ahead(2, 13)[1], "Take it out"), (at, "Take it out")]


def test_the_same_words_for_two_dishes_minutes_apart_are_two_reminders(data_dir, tmp_path):
    b, db, _, _ = dish_steps(data_dir, tmp_path, kind="thaw")
    (one, day), (two, then) = served(b, ahead(2)[0]), served(b, ahead(3)[0])
    assert one != two
    when, at = ahead(1, 13)
    later = when.replace(":00", ":15")
    links = [f"dish {one} {day} thaw", f"dish {two} {then} thaw"]
    ask(
        b,
        data_dir,
        *((w, "Thaw it", "ana", "", x) for w, x in zip((when, later), links, strict=True)),
    )
    assert [(r["at"], r["recipe"]) for r in db.reminders(-100)] == [(at, one), (at + 900, two)]
    ask(b, data_dir, (when, "Thaw it", "ana", "", links[0]))  # said again: still two
    assert len(db.reminders(-100)) == 2


def test_another_tray_at_the_same_minute_is_another_reminder(data_dir, tmp_path):
    b, db, _, link = dish_steps(data_dir, tmp_path, (2, 14, "Bake tray 1"))
    when, _ = ahead(2, 14)
    ask(b, data_dir, (when, "Bake tray 2", "ana", "", link))
    assert [x for _, x in pending(db)] == ["Bake tray 1", "Bake tray 2"]


def test_a_new_step_the_night_before_does_not_take_the_place_of_the_cooking(data_dir, tmp_path):
    b, db, _, link = dish_steps(data_dir, tmp_path, BAKE)
    when, at = ahead(1, 21)
    ask(b, data_dir, (when, "Make the tray ready", "ana", "", link))
    assert pending(db) == [(at, "Make the tray ready"), (ahead(2, 14)[1], "Bake it")]


def test_of_two_steps_of_a_day_the_nearest_moves(data_dir, tmp_path):
    early = (2, 9, "Cut it")
    b, db, _, link = dish_steps(data_dir, tmp_path, early, BAKE)
    when, at = ahead(2, 13)
    ask(b, data_dir, (when, "Bake it", "ana", "", link))
    assert pending(db) == [(ahead(2, 9)[1], "Cut it"), (at, "Bake it")]


def test_the_replacement_of_a_cancelled_step_moves_no_other_of_its_day(data_dir, tmp_path):
    early = (2, 12, "Cut it")
    b, db, (cut, bake), link = dish_steps(data_dir, tmp_path, early, BAKE)
    when, at = ahead(2, 13)
    ask(b, data_dir, (when, "Bake it now", "ana", "", link), ("cancel", str(bake)))
    assert pending(db) == [(ahead(2, 12)[1], "Cut it"), (at, "Bake it now")]
    assert db.reminder(cut)["state"] == "pending"


def test_a_soak_happens_once_so_it_moves_to_another_day(data_dir, tmp_path):
    for kind in ("soak", "thaw"):
        path = tmp_path / kind
        path.mkdir()
        b, db, (rid,), link = dish_steps(data_dir, path, (2, 9, "Start it"), kind=kind)
        when, at = ahead(1, 21)
        ask(b, data_dir, (when, "Start it", "ana", "", link))
        assert pending(db) == [(at, "Start it")] and db.reminder(rid)["at"] == at


def test_the_same_words_on_another_day_are_another_reminder(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    direct(b)
    db.add_reminder(-100, "ana", ahead(1)[1], "Take the bread out", 7)
    when, at = ahead(2)
    ask(b, data_dir, (when, "Take the bread out", "ana"))
    assert [r["at"] for r in db.reminders(-100)] == [ahead(1)[1], at]


def test_a_corrected_offer_gives_way_and_the_dishs_other_steps_stay_offered(data_dir, tmp_path):
    """The step it corrects is the one with its words; in other words it is another step."""
    from .test_settings_stores_bot import run

    b, _ = setup(data_dir, tmp_path)
    step = {"recipe": "stew", "date": "2026-11-03", "kind": "cook", "person": "ana", "done": None}

    def corrected(day, hour, text, *more):
        steps = [
            {**step, "at": ahead(d, h)[1], "text": x} for d, h, x in ((2, 9, "Cut it"), BAKE, *more)
        ]
        first = {"key": "o1", "chat": -100, "msg": 7, "alone": True, "for": [7], "items": steps}
        b.state.db.set_kv(botmod.REMIND, [{**first, "ts": time.time()}])
        new = [{**step, "at": ahead(day, hour)[1], "text": text}]
        run(b.keep_offer(None, -100, "o2", 8, new, [], alone=True, correction=True))
        return [r["done"] for r in b._offers()[0]["items"]]

    assert corrected(2, 13, "Bake it") == [None, "replaced"]  # its new time
    assert corrected(2, 13, "Turn the oven on") == [None, None]
    assert corrected(2, 14, "Make the sauce") == [None, None]
    beans = (2, 14, "Boil 200 g of beans")
    assert corrected(2, 14, "Boil 300 g of beans", beans) == [None, None, "replaced"]


def test_the_ai_is_told_how_to_move_a_step_to_another_day(data_dir, tmp_path):
    b, _ = setup(data_dir, tmp_path)
    direct(b)
    said = " ".join(context.rules(b.data).split())
    assert "cancel it by its id and list it again: without the cancel both stay" in said
    assert "list one line for each dish the session cooks, each with its own dish" in said


def test_another_dose_at_the_same_minute_never_takes_the_place_of_the_first(data_dir, tmp_path):
    """Whatever it is linked to: only a cancel lets one dose take the place of another."""
    b, db = vsetup(data_dir, tmp_path)
    direct(b)
    when, _ = ahead(2, 14)
    for dose in ("Take 5 mg of X", "Take 10 mg of X", "Take 5 ml of Y", "Take 10 ml of Y"):
        ask(b, data_dir, (when, dose, "ana", ""))
    assert len(pending(db)) == 4
    recipe, day = served(b, ahead(2)[0])  # one taken with a dish is linked to it
    for n, kind in enumerate(("", " cook"), 1):
        for dose in ("Take 5 mg of Z", "Take 10 mg of Z"):
            ask(b, data_dir, (when, f"{dose}{n}", "ana", "", f"dish {recipe} {day}{kind}"))
    assert len(pending(db)) == 8


def test_a_reminder_listed_twice_keeps_that_it_was_asked_for():
    from supermealplanner.llm import extract_reminders

    line = "- 2026-12-01 18:00 | Take the bread out | ana"
    block = "```reminders\n{}\n```"
    for lines in ((line, line + " | set"), (line + " | set", line)):
        (one,) = extract_reminders("Ok.\n\n" + "\n\n".join(block.format(x) for x in lines))[1]
        assert one["set"] is True
    thaw = "- 2026-12-01 18:00 | Thaw it | ana | {} | dish {} 2026-12-02 thaw"
    lines = (thaw.format("", "pie"), thaw.format("set", "soup"))
    pie, soup = extract_reminders("Ok.\n\n" + block.format("\n".join(lines)))[1]
    assert "set" not in pie and soup["set"] is True
