"""A change the app did not make is never told as made: the answer is written again, told why, and a
second refusal leaves only the app's line of what was not saved. A change of files and menu is made
whole or not at all, and the assistant's own instructions have room for one more rule."""

import datetime as dt

import pytest
import yaml

from supermealplanner import changes, context, menu, tasks
from supermealplanner.db import DB
from supermealplanner.i18n import Translator
from supermealplanner.model import load
from supermealplanner.planner import generate, plans_dir

from .conftest import MONDAY
from .test_act_without_asking import direct
from .test_conversations import ChatBot, block, git, plugin_data, refusals, reply, turns
from .test_menu import committed
from .test_quiet_turns import own_turn
from .test_settings_stores_bot import bot_data, msg, run
from .test_task_done import evening_session
from .test_turns import cfg, lines, sends
from .test_verifier import say, vsetup

UNKNOWN = {"asked": True, "pantry": {"unicorn": 200}}
RULE = "settings.llm.instructions"


def texts(b, chat=-100):
    return [p["text"] for p in sends(b, chat)]


# ---------------------------------------------------------------- never told as made


@pytest.mark.parametrize("ask_first", [True, False])
def test_an_answer_whose_change_was_refused_is_written_again_and_never_sent(
    data_dir, tmp_path, ask_first
):
    b, db = vsetup(data_dir, tmp_path)
    direct(b, not ask_first)
    cfg(
        data_dir,
        text="Noted, 200 g at home.\n" + block(UNKNOWN),
        revised="I could not note it: which food is it?",
    )
    say(b, "@chefbot we have 200 g of unicorn")
    assert texts(b) == ["I could not note it: which food is it?"]
    _first, second = lines(data_dir, "turns.jsonl")
    assert "was never sent" in second["new"][-1] and "no ingredient unicorn" in second["new"][-1]
    assert any("unicorn" in line for line in second["new"][:-1])  # what they wrote goes again
    assert len(refusals(db)) == 1
    say(b, "@chefbot thanks")  # the reason is told once, not on every turn after it
    assert "was never sent" not in "".join(lines(data_dir, "turns.jsonl")[2]["new"])


def test_a_second_try_that_fits_is_made_and_told(data_dir, tmp_path):
    b, _db = vsetup(data_dir, tmp_path)
    direct(b)
    cfg(
        data_dir,
        text="Noted.\n" + block(UNKNOWN),
        revised="Noted, 200 g of lentils.\n" + block({"asked": True, "pantry": {"lenteja": 200}}),
    )
    say(b, "@chefbot we have 200 g of unicorn lentils")
    (said,) = texts(b)
    assert said.startswith("Noted, 200 g of lentils.") and "✓" in said


def test_a_change_refused_twice_leaves_only_the_line_of_what_was_not_saved(data_dir, tmp_path):
    b, _db = vsetup(data_dir, tmp_path)
    direct(b)
    raw = {"asked": True, "notes": [{"add": {"person": "ana", "text": "x" * 400}}]}
    cfg(data_dir, text="Noted for good, Ana.\n" + block(raw))
    say(b, "@chefbot remember all this")
    (said,) = texts(b)
    assert said == f"Not saved: notes on Ana. {b.t('change_invalid')}"
    assert len(lines(data_dir, "turns.jsonl")) == 2  # twice, never a third time


def test_a_change_that_would_wait_for_a_yes_is_refused_before_its_answer_goes(data_dir, tmp_path):
    """With bot.ask_first on, the AI's own idea is shown under its answer: one the app would refuse
    came as a second message, after the first had told of it."""
    b, _db = vsetup(data_dir, tmp_path)
    cfg(data_dir, text="I put it in the pantry.\n" + block({"pantry": {"unicorn": 200}}))
    say(b, "@chefbot ideas?")
    (said,) = texts(b)
    assert said == f"Not saved: the pantry. {b.t('change_invalid')}"
    assert b.pending(-100) == []


def test_an_automatic_turn_says_what_it_may_not_change(data_dir, tmp_path):
    """The bot's own turn may not touch settings: its block lost them with no word, while its text
    told of them as done."""
    b, _db = vsetup(data_dir, tmp_path)
    direct(b)
    raw = {"set": {"household.guests.sunday_lunch": 2}}
    cfg(data_dir, text="Fixed: two guests on Sunday.\n" + block(raw), revised="Who comes?")
    who = {"first_name": b.t("plan_check_who")}

    def turn():
        own_turn(b, lambda: b.take(-100, who, None, None, "[check]", True, review=True))

    turn()
    assert texts(b) == ["Who comes?"]
    told = lines(data_dir, "turns.jsonl")[1]["new"][-1]
    assert "never set" in told and "was never sent" in told
    cfg(data_dir, text="", revised="Fixed: two guests on Sunday.\n" + block(raw))
    turn()
    assert texts(b)[1:] == ["Not saved: guests (Sun, lunch)."]
    assert b.data.household.guests == {}


def test_someone_outside_the_household_is_not_told_their_change_was_made(data_dir, tmp_path):
    b = ChatBot(plugin_data(data_dir, group_open=True), DB(tmp_path / "b.db"))
    reply(
        data_dir, text="Done, lunch at 15:00.\n" + block({"set": {"household.lunch_time": "15:00"}})
    )
    run(b.handle(None, msg("@chefbot lunch at 15", user=555)))
    assert texts(b) == [b.t("change_members_only")]


def test_a_quiet_fix_may_tell_what_someone_asked_for_and_cannot_be_done(data_dir, tmp_path):
    b, _db = vsetup(data_dir, tmp_path)
    direct(b)
    cfg(data_dir, text="I moved the soak.\n[not done] Monday stays without cooking: no time.")
    own_turn(b, lambda: b.fix_quietly(None, -100, ["the soak has no reminder"]))
    assert texts(b) == ["Monday stays without cooking: no time."]
    assert "[not done]" in lines(data_dir, "turns.jsonl")[0]["new"][-1]  # the turn says how


# ---------------------------------------------------------------- whole or not at all


def test_a_setting_is_not_saved_when_the_menu_of_the_same_change_is_refused(
    data_dir, tmp_path, monkeypatch
):
    """The files were committed first and the menu refused after, under «nothing was changed»."""
    data, _remote = committed(data_dir, tmp_path, monkeypatch)
    b = direct(ChatBot(data, DB(tmp_path / "b.db")))
    before = git(data_dir, "rev-parse", "HEAD")
    past = str(MONDAY - dt.timedelta(days=3))
    raw = {
        "asked": True,
        "set": {"household.guests.sunday_lunch": 2},
        "plan": [{"set": {"date": past, "meal": "dinner", "recipe": "merluza-cena-1"}}],
    }
    reply(data_dir, text="Done.\n" + block(raw))
    run(b.handle(None, msg("@chefbot two guests on Sunday", user=8)))
    (said,) = texts(b)
    assert said == f"Not saved: the menu, guests (Sun, lunch). {b.t('change_failed')}"
    assert git(data_dir, "rev-parse", "HEAD") == before
    assert load(data_dir).household.guests == {}


def test_a_menu_that_fails_after_the_files_were_saved_says_which_half_is_in(
    data_dir, tmp_path, monkeypatch
):
    data, _remote = committed(data_dir, tmp_path, monkeypatch)
    b = direct(ChatBot(data, DB(tmp_path / "b.db")))
    monkeypatch.setattr(changes, "rehearse", lambda *a: None)

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(menu, "apply", broken)
    day = str(MONDAY + dt.timedelta(days=2))
    raw = {
        "asked": True,
        "set": {"household.guests.sunday_lunch": 2},
        "plan": [{"set": {"date": day, "meal": "dinner", "recipe": "merluza-cena-1"}}],
    }
    reply(data_dir, text="All done.\n" + block(raw))
    run(b.handle(None, msg("@chefbot two guests on Sunday, hake on Wednesday", user=8)))
    (said,) = texts(b)
    assert "All done." not in said and b.t("change_failed") not in said
    assert "Done: guests (Sun, lunch)" in said and "Not saved: the menu." in said
    assert load(data_dir).household.guests == {"sunday_lunch": 2}


def test_a_change_that_broke_half_way_is_put_back_and_never_tried_again(
    data_dir, tmp_path, monkeypatch
):
    """The disk fails after the menu was written: the plans go back, and the AI is not asked to
    send again a change that would move the days twice."""
    data, _remote = committed(data_dir, tmp_path, monkeypatch)
    b = direct(ChatBot(data, DB(tmp_path / "b.db")))
    plans = {p: p.read_text() for p in (data_dir / "state" / "plans").glob("*.yaml")}

    def broken(_data):
        raise OSError("disk full")

    monkeypatch.setattr(menu, "_seal", broken)
    day = str(MONDAY + dt.timedelta(days=2))
    swap = {"set": {"date": day, "meal": "dinner", "recipe": "merluza-cena-1"}}
    reply(data_dir, text="Moved.\n" + block({"asked": True, "plan": [swap]}))
    run(b.handle(None, msg("@chefbot hake on Wednesday", user=8)))
    assert texts(b) == [f"Not saved: the menu. {b.t('change_failed')}"]
    assert len(turns(data_dir)) == 1
    assert plans and {p: p.read_text() for p in plans} == plans


def test_an_undo_that_breaks_half_way_leaves_the_menu_as_it_was(data_dir, monkeypatch):
    data = load(data_dir)
    generate(data, MONDAY, 4).save(plans_dir(data) / f"{MONDAY}.yaml")
    day = str(MONDAY + dt.timedelta(days=2))
    ops = [
        {"set": {"date": day, "meal": "dinner", "recipe": "merluza-cena-1"}},
        {"pause": {"from": day, "to": day}},
    ]
    menu.apply(data, menu.parse(ops, data), MONDAY)

    def files():
        return {p: p.read_text() for p in [*plans_dir(data).iterdir(), data.state / "paused.yaml"]}

    before, copy = files(), menu.shutil.copy2

    def broken(src, dst):
        copy(src, dst)
        raise OSError("disk full")

    monkeypatch.setattr(menu.shutil, "copy2", broken)
    with pytest.raises(OSError, match="disk full"):
        menu.apply(data, menu.parse([{"undo": True}], data), MONDAY)
    assert files() == before
    monkeypatch.setattr(menu.shutil, "copy2", copy)
    menu.apply(data, menu.parse([{"undo": True}], data), MONDAY)  # and it can still be undone
    assert not (data.state / "paused.yaml").exists()


def test_files_saved_with_a_reload_that_fails_are_told_as_saved(data_dir, tmp_path, monkeypatch):
    data, _remote = committed(data_dir, tmp_path, monkeypatch)
    b = direct(ChatBot(data, DB(tmp_path / "b.db")))

    def broken():
        raise OSError("busy")

    b.state.reload = broken
    raw = {"asked": True, "set": {"household.guests.sunday_lunch": 2}}
    reply(data_dir, text="Two guests.\n" + block(raw))
    run(b.handle(None, msg("@chefbot two guests on Sunday", user=8)))
    (said,) = texts(b)
    assert said.startswith("Two guests.") and "Done: guests (Sun, lunch)" in said
    assert len(turns(data_dir)) == 1
    assert load(data_dir).household.guests == {"sunday_lunch": 2}


def test_without_a_token_only_the_lines_to_copy_by_hand_go_out(data_dir, tmp_path, monkeypatch):
    monkeypatch.delenv("SMP_GIT_WRITE_TOKEN", raising=False)
    b = direct(ChatBot(plugin_data(data_dir), DB(tmp_path / "b.db")))
    raw = {"asked": True, "set": {"household.guests.sunday_lunch": 2}}
    reply(data_dir, text="Saved for good.\n" + block(raw))
    run(b.handle(None, msg("@chefbot two guests on Sunday", user=8)))
    (said,) = texts(b)
    assert "Saved for good." not in said and said.startswith(b.t("change_manual"))
    assert len(turns(data_dir)) == 1  # another try would save nothing either


def test_the_rehearsal_reads_what_was_cooked_from_the_apps_database(data_dir, monkeypatch):
    """A redraw keeps the lunches already cooked, and the database knows which: a copy without it
    could refuse a change the real menu takes."""
    data = load(data_dir)
    data.state.mkdir(exist_ok=True)
    DB(data.state / "supermealplanner.db").mark_task("cook:2026-10-12:am", tasks.DONE, "ana")
    seen = []

    def look(sim, *_a):
        assert sim.state != data.state
        seen.append(tasks.state(DB(sim.state / "supermealplanner.db"), "cook:2026-10-12:am"))

    monkeypatch.setattr(menu, "apply", look)
    p = changes.parse({"set": {"household.guests.sunday_lunch": 2}}, data, "ana")
    changes.rehearse(data, p, MONDAY, "person")
    assert seen == [tasks.DONE]
    assert tasks.state(DB(data.state / "supermealplanner.db"), "cook:2026-10-12:am") == tasks.DONE


def test_what_was_done_is_recorded_when_the_rest_of_the_change_is_refused(data_dir, tmp_path):
    """With a change that waits for a yes, what someone said they did never waits for the second
    try, which may leave it out."""
    b, db = vsetup(data_dir, tmp_path)
    s = evening_session(b.data)
    key = tasks.session_key(s.date, False)
    cfg(
        data_dir,
        text="Noted.\n" + block({"tasks": {key: "done"}, "pantry": {"unicorn": 200}}),
        revised="Which food is it?",
    )
    say(b, "@chefbot cooked, and there is unicorn left")
    assert texts(b) == ["Which food is it?"]
    assert tasks.state(db, key) == tasks.DONE
    assert "Only this was made" in lines(data_dir, "turns.jsonl")[1]["new"][-1]


def test_a_refused_note_names_a_person_whose_id_came_as_a_number(data):
    data.household.people[0].id = "1"
    name = data.household.people[0].name
    note = {"notes": [{"add": {"person": 1, "text": "x"}}]}
    assert changes.unsaved(note, data, Translator("en")) == f"notes on {name}"


# ---------------------------------------------------------------- room for one more rule


def test_a_rule_is_added_to_instructions_already_longer_than_the_old_limit(data_dir):
    bot_data(data_dir)
    raw = yaml.safe_load((data_dir / "settings.yaml").read_text())
    raw["llm"] = {"instructions": "Short answers. " * 300}  # 4,500 characters
    (data_dir / "settings.yaml").write_text(yaml.safe_dump(raw))
    data = load(data_dir)
    longer = data.settings.llm.instructions + "Rice is always cooked fresh."
    (edit,) = changes.parse({"set": {RULE: longer}}, data, "ana").edits
    assert edit.value == longer
    # a text over the limit, written by hand, can still be edited, but not grow
    text = "x" * (changes.INSTRUCTIONS_MAX + 100)
    data.settings.llm.instructions = text
    assert changes.parse({"set": {RULE: text[1:]}}, data, "ana").edits
    with pytest.raises(changes.ChangeError, match="whole new text"):
        changes.parse({"set": {RULE: text + "x"}}, data, "ana")


# ---------------------------------------------------------------- what the AI is told


def test_the_rules_say_who_a_guest_is_and_where_a_promise_is_kept(data):
    rules = context.rules(data)
    assert "Guests are extra people" in rules and "never a guest" in rules
    assert f"At most {changes.NOTES_MAX} chat notes" in rules
    assert "Only the block changes anything" in rules
    assert "`frozen: true`" in rules and "a cooked pulse keeps `legume`" in rules
    n = len(data.household.people)
    assert f"on top of the {n} who live here" in context.settings_now(data)
