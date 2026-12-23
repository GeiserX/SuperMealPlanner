"""bot.reminders_for: a reminder set from the chat that names nobody is for the person who cooks,
whoever asked for it or tapped it: a kitchen step reminded to the person who only asked about it
pings the one who will not do it. It is a default: a reminder that names a person is for that
person. It used to go to the cook all the same, so she was told to put the lunch in the oven while
she was out, and the person who had been told it was his turn heard nothing."""

import pytest

from supermealplanner import bot as botmod
from supermealplanner import context

from .test_act_without_asking import direct
from .test_chains import at
from .test_merge_reminders import soon
from .test_reminders import ahead, block, offer_of, setup
from .test_reminders_never_lost import ask
from .test_settings_stores_bot import msg, run
from .test_turns import cfg, sends, tap


def cook(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path, reminders_for="ana")
    direct(b)
    return b, db


def test_a_reminder_that_names_nobody_is_for_the_cook_and_one_that_names_someone_theirs(
    data_dir, tmp_path
):
    b, _ = setup(data_dir, tmp_path, reminders_for="ana")
    when, _ = ahead()
    listed = [
        {"when": when, "text": "Cook the beans", "person": "luis"},
        {"when": when, "text": "Soak the chickpeas"},
        {"when": when, "text": "Buy bread", "person": "nobody of the household"},
    ]
    assert [r["person"] for r in b._offered(listed, "luis")] == ["luis", "ana", "ana"]


def test_without_the_setting_the_asker_keeps_it(data_dir, tmp_path):
    b, _ = setup(data_dir, tmp_path)
    when, _ = ahead()
    (r,) = b._offered([{"when": when, "text": "Soak the chickpeas"}], "luis")
    assert r["person"] == "luis"


@pytest.mark.parametrize(("stored", "name"), [("luis", "Luis"), (None, "Ana"), ("gone", "Ana")])
def test_a_stored_reminder_goes_out_to_its_person_and_one_of_nobody_to_the_cook(
    data_dir, tmp_path, monkeypatch, stored, name
):
    b, db = setup(data_dir, tmp_path, reminders_for="ana")
    day = soon()
    db.add_reminder(-100, stored, at(day, "17:30"), "Cook the beans", 7)
    monkeypatch.setattr(botmod.time, "time", lambda: at(day, "17:30") + 30)
    run(b.tick_once(None))
    (sent,) = sends(b, -100)
    assert sent["text"] == f"⏰ {name}: Cook the beans"


def test_an_offer_tapped_by_the_cook_stays_for_the_person_it_names(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path, reminders_for="ana", people={"luis": 7, "ana": 8})
    cfg(data_dir, text="Done.\n" + block((ahead()[0], "Put the lunch in the oven", "luis")))
    run(b.handle(None, msg("@chefbot who does lunch", user=8, message_id=1)))
    (offer,) = b._offers()
    assert offer_of(b)
    run(tap(b, f"r:{offer['key']}:0h", 8, 1))
    (r,) = db.reminders(-100)
    assert r["person"] == "luis"


@pytest.mark.parametrize("cancels", [False, True])
def test_a_reminder_moved_without_a_name_stays_with_its_person(data_dir, tmp_path, cancels):
    b, db = cook(data_dir, tmp_path)
    rid = db.add_reminder(-100, "luis", ahead(2, 14)[1], "Lunch in the oven", 7)
    when, moved = ahead(2, 13)
    gone = [("cancel", str(rid))] if cancels else []
    ask(b, data_dir, (when, "Lunch in the oven"), *gone)
    (r,) = db.reminders(-100)
    assert (r["person"], r["at"]) == ("luis", moved)


def test_new_words_without_a_name_keep_its_person(data_dir, tmp_path):
    b, db = cook(data_dir, tmp_path)
    when, there = ahead(2, 14)
    rid = db.add_reminder(-100, "luis", there, "Lunch in the oven", 7)
    ask(b, data_dir, (when, "Lunch in the oven, 25 minutes"), ("cancel", str(rid)))
    (r,) = db.reminders(-100)
    assert (r["id"], r["person"]) == (rid, "luis")
    assert r["text"] == "Lunch in the oven, 25 minutes"


def test_the_same_step_given_to_someone_else_changes_hands(data_dir, tmp_path):
    b, db = cook(data_dir, tmp_path)
    when, there = ahead(2, 14)
    db.add_reminder(-100, "ana", there, "Lunch in the oven", 7)
    ask(b, data_dir, (when, "Lunch in the oven", "luis"))
    (r,) = db.reminders(-100)
    assert (r["person"], r["at"]) == ("luis", there)


def test_the_same_words_for_two_people_are_two_reminders(data_dir, tmp_path):
    b, db = cook(data_dir, tmp_path)
    when, _ = ahead(2, 14)
    ask(b, data_dir, (when, "Take your lunch", "luis"), (when, "Take your lunch", "ana"))
    assert sorted(r["person"] for r in db.reminders(-100)) == ["ana", "luis"]


def test_the_ai_is_told_who_a_reminder_that_names_nobody_is_for(data_dir, tmp_path):
    b, _ = cook(data_dir, tmp_path)
    for asks in (True, False):
        direct(b, not asks)
        said = " ".join(context.rules(b.data).split())
        assert "when that is not `ana`, who cooks: here a reminder that names nobody is" in said
        assert "field empty when it is for them" not in said
        assert "{remind" not in said and "{cook}" not in said
    b.data.settings.bot.reminders_for = None
    direct(b, False)
    said = " ".join(context.rules(b.data).split())
    assert "when that is not the person you are answering. Only" in said
    assert "field empty when it is for them" in said
