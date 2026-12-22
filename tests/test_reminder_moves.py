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


def test_listed_again_without_the_cancel_it_moves_the_one_of_its_day(data_dir, tmp_path):
    b, db, (tray, bake), link = dish_steps(data_dir, tmp_path, TRAY, BAKE)
    when, at = ahead(2, 13)
    ask(b, data_dir, (when, "Turn the oven on", "ana", "", link))
    assert pending(db) == [(ahead(1, 21)[1], "Make the tray ready"), (at, "Turn the oven on")]
    assert db.reminder(bake)["at"] == at and db.reminder(tray)["at"] == ahead(1, 21)[1]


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


def test_a_corrected_offer_gives_way_and_the_dishs_other_step_stays_offered(data_dir, tmp_path):
    from .test_settings_stores_bot import run

    b, _ = setup(data_dir, tmp_path)
    step = {"recipe": "stew", "date": "2026-11-03", "kind": "cook", "person": "ana", "done": None}
    tray, bake = ({**step, "at": ahead(d, h)[1], "text": x} for d, h, x in (TRAY, BAKE))
    first = {"key": "o1", "chat": -100, "msg": 7, "alone": True, "for": [7], "items": [tray, bake]}
    b.state.db.set_kv(botmod.REMIND, [{**first, "ts": time.time()}])
    new = [{**step, "at": ahead(2, 13)[1], "text": "Turn the oven on"}]
    run(b.keep_offer(None, -100, "o2", 8, new, [], alone=True, correction=True))
    old, _ = b._offers()
    assert [r["done"] for r in old["items"]] == [None, "replaced"]


def test_the_ai_is_told_how_to_move_a_step_to_another_day(data_dir, tmp_path):
    b, _ = setup(data_dir, tmp_path)
    direct(b)
    said = " ".join(context.rules(b.data).split())
    assert "To move any other step to another day, cancel its reminder and list it again" in said
