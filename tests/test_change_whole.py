"""An answer nobody saw changes nothing, and a change is whole or told as it is: its reminders fall
with it, no other change gets in between its files and its menu, a disk or a git that fails leaves
the data folder and the last undo as they were, and only what was saved is told as saved."""

import asyncio
import datetime as dt
import threading

import pytest
import yaml

from supermealplanner import changes, menu, pantry, tasks
from supermealplanner.db import DB
from supermealplanner.i18n import Translator
from supermealplanner.model import load
from supermealplanner.planner import generate, plans_dir

from .conftest import MONDAY
from .test_act_without_asking import direct
from .test_bot_owns_the_menu import ahead
from .test_change_not_made import RULE, UNKNOWN, texts
from .test_conversations import ChatBot, block, git, plugin_data, reply, turns
from .test_menu import committed
from .test_quiet_turns import own_turn
from .test_settings_stores_bot import msg, run
from .test_task_done import evening_session
from .test_turns import cfg, heard, lines
from .test_verifier import say, vsetup

GUESTS = {"household.guests.sunday_lunch": 2}
WEDNESDAY = str(MONDAY + dt.timedelta(days=2))
HAKE = {"set": {"date": WEDNESDAY, "meal": "dinner", "recipe": "merluza-cena-1"}}


def remind(*new, cancel=()):
    rows = [f"- {ahead(2, 20)[0]} | {text}" for text in new]
    return "\n```reminders\n" + "\n".join([*rows, *(f"- cancel | {i}" for i in cancel)]) + "\n```"


def committed_bot(data_dir, tmp_path, monkeypatch):
    data, remote = committed(data_dir, tmp_path, monkeypatch)
    return direct(ChatBot(data, DB(tmp_path / "b.db"))), remote


def ask(b, text="@chefbot two guests on Sunday, hake on Wednesday"):
    run(b.handle(None, msg(text, user=8)))


def pending(db):
    return [r["text"] for r in db.reminders(-100)]


# ---------------------------------------------------------------- an answer nobody saw


def test_the_reminders_of_an_answer_refused_twice_are_neither_set_nor_cancelled(data_dir, tmp_path):
    b, db = vsetup(data_dir, tmp_path)
    direct(b)
    old = db.add_reminder(-100, None, ahead(2, 18)[1], "Take the bread out", 7)
    cfg(data_dir, text="Noted.\n" + block(UNKNOWN) + remind("Soak the unicorn", cancel=[old]))
    say(b, "@chefbot we have unicorn, remind me to soak it instead of the bread")
    assert texts(b) == [f"Not saved: the pantry, the reminders. {b.t('change_invalid')}"]
    assert pending(db) == ["Take the bread out"]
    # the AI hears it too, and was asked to list again the ones that still apply
    assert "nor were its reminders" in heard(b)
    assert "list again every one that still applies" in lines(data_dir, "turns.jsonl")[1]["new"][-1]


def test_only_the_second_answers_reminders_count(data_dir, tmp_path):
    b, db = vsetup(data_dir, tmp_path)
    direct(b)
    cfg(
        data_dir,
        text="Noted.\n" + block(UNKNOWN) + remind("Soak the unicorn"),
        revised="I can only remind you." + remind("Buy the unicorn"),
    )
    say(b, "@chefbot we have unicorn, remind me")
    assert texts(b) == ["I can only remind you."]
    assert pending(db) == ["Buy the unicorn"]


@pytest.mark.parametrize("second", ["refused", "made"])
def test_an_answer_that_was_never_sent_is_never_reviewed(data_dir, tmp_path, second):
    b, _db = vsetup(data_dir, tmp_path)
    direct(b)
    seen = []
    b.verify_later = lambda *a: seen.append(a)
    good = block({"asked": True, "pantry": {"lenteja": 200}})
    bad = block(UNKNOWN)
    cfg(data_dir, text="Noted.\n" + bad, revised="Noted.\n" + (good if second == "made" else bad))
    say(b, "@chefbot we have 200 g of it")
    assert len(seen) == (second == "made")  # the control: a change that was made is


def test_without_a_token_the_reminders_of_the_answer_are_told_as_not_set(
    data_dir, tmp_path, monkeypatch
):
    monkeypatch.delenv("SMP_GIT_WRITE_TOKEN", raising=False)
    b = direct(ChatBot(plugin_data(data_dir), DB(tmp_path / "b.db")))
    change = block({"asked": True, "set": GUESTS})
    reply(data_dir, text="Saved.\n" + change + remind("Lay two more places"))
    ask(b)
    (said,) = texts(b)
    assert said.startswith(b.t("change_manual")) and said.endswith("Not saved: the reminders.")
    assert pending(b.state.db) == []


def test_an_automatic_turn_written_twice_with_what_it_may_not_change_sets_no_reminder(
    data_dir, tmp_path
):
    """The menu it may change is made, in the app's own line; the answer itself is never sent."""
    b, db = vsetup(data_dir, tmp_path)
    direct(b)
    old = db.add_reminder(-100, None, ahead(2, 18)[1], "Take the bread out", 7)
    plan = [{"set": {"date": "2026-10-16", "meal": "dinner", "recipe": "merluza-cena-0"}}]
    change = block({"set": GUESTS, "plan": plan})
    cfg(data_dir, text="Fixed.\n" + change + remind("Lay two more places", cancel=[old]))
    who = {"first_name": b.t("plan_check_who")}
    own_turn(b, lambda: b.take(-100, who, None, None, "[check]", True, review=True))
    (said,) = texts(b)
    assert said.startswith("✓ Done: the menu.")
    assert said.endswith("Not saved: guests (Sun, lunch), the reminders.")
    assert pending(db) == ["Take the bread out"]


@pytest.mark.parametrize("raw", [{"stock": {"rice": 2}}, {"set": {"household.nothing": 1}}])
def test_an_automatic_turn_never_tells_as_done_what_the_app_cannot_even_name(
    data_dir, tmp_path, raw
):
    b, _db = vsetup(data_dir, tmp_path)
    direct(b)
    cfg(data_dir, text="Fixed: two guests on Sunday.\n" + block(raw))
    who = {"first_name": b.t("plan_check_who")}
    own_turn(b, lambda: b.take(-100, who, None, None, "[check]", True, review=True))
    assert texts(b) == ["Not saved: the change."]


def test_a_refused_recipe_without_a_name_is_told_as_a_new_recipe(data):
    raw = {"recipe": {"meals": ["dinner"]}}
    assert changes.unsaved(raw, data, Translator("en")) == "a new recipe"
    assert changes.unsaved(raw, data, Translator("es")) == "una receta nueva"


# ---------------------------------------------------------------- one change at a time


def test_a_second_change_waits_until_the_files_and_the_menu_of_the_first_are_in(
    data_dir, tmp_path, monkeypatch
):
    b, _remote = committed_bot(data_dir, tmp_path, monkeypatch)
    order, real_files, real_menu = [], changes.apply, menu.apply
    inside = threading.Event()

    def files(root, p, *a, **k):
        order.append(f"files {p.edits[0].value}")
        inside.set()
        return real_files(root, p, *a, **k)

    def plan(data, ops, *a, **k):
        if data.root == b.data.root:  # not the rehearsal's copy
            order.append(f"menu {ops[0].args['recipe']}")
        return real_menu(data, ops, *a, **k)

    monkeypatch.setattr(changes, "apply", files)
    monkeypatch.setattr(menu, "apply", plan)

    def item(n, recipe):
        swap = {"set": {**HAKE["set"], "recipe": recipe}}
        change = {"asked": True, "set": {"household.guests.sunday_lunch": n}, "plan": [swap]}
        return {"change": change, "asker": "ana", "chat": -100, "name": "Ana"}

    async def both():
        first = asyncio.create_task(b.apply(item(1, "merluza-cena-1"), asked=True))
        await asyncio.to_thread(inside.wait, 10)
        second = asyncio.create_task(b.apply(item(2, "merluza-cena-0"), asked=True))
        return await asyncio.wait_for(asyncio.gather(first, second), 60)

    said = run(both())
    assert all("Done" in x for x in said)
    assert order == ["files 1", "menu merluza-cena-1", "files 2", "menu merluza-cena-0"]


def test_days_replaced_for_a_retired_recipe_belong_to_the_same_change(
    data_dir, tmp_path, monkeypatch
):
    b, _remote = committed_bot(data_dir, tmp_path, monkeypatch)
    generate(b.data, MONDAY, 4).save(plans_dir(b.data) / f"{MONDAY}.yaml")
    held, real = [], menu.retire

    def retire(data, *a):
        if data.root == b.data.root:
            held.append(b.writing.locked())
        return real(data, *a)

    monkeypatch.setattr(menu, "retire", retire)
    change = {"asked": True, "recipes": {"desayuno-a": {"meals": ["snack"]}}}
    run(b.apply({"change": change, "asker": "ana", "chat": -100, "name": "Ana"}, asked=True))
    assert held == [True] and not b.writing.locked()


def test_the_menu_is_tried_on_the_data_as_pulled(data_dir, tmp_path, monkeypatch):
    """Somebody else's push takes the dish away: the menu is refused before the files are committed,
    never after."""
    b, remote = committed_bot(data_dir, tmp_path, monkeypatch)
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    git(other, "rm", "-q", "recipes/merluza-cena-1.yaml")
    git(other, "commit", "-q", "-m", "no more hake")
    git(other, "push", "-q")
    head = git(other, "rev-parse", "HEAD")
    change = block({"asked": True, "set": GUESTS, "plan": [HAKE]})
    reply(data_dir, text="Done.\n" + change)
    ask(b)
    (said,) = texts(b)
    assert said == f"Not saved: the menu, guests (Sun, lunch). {b.t('change_failed')}"
    assert git(data_dir, "rev-parse", "HEAD") == head == git(remote, "rev-parse", "HEAD")


def test_a_menu_is_never_written_on_data_that_could_not_be_read_again(
    data_dir, tmp_path, monkeypatch
):
    b, _remote = committed_bot(data_dir, tmp_path, monkeypatch)
    generate(b.data, MONDAY, 4).save(plans_dir(b.data) / f"{MONDAY}.yaml")
    plans = {p: p.read_text() for p in plans_dir(b.data).glob("*.yaml")}

    def broken():
        raise OSError("busy")

    b.state.reload = broken
    reply(data_dir, text="Done.\n" + block({"asked": True, "set": GUESTS, "plan": [HAKE]}))
    ask(b)
    (said,) = texts(b)
    assert "Done: guests (Sun, lunch)" in said and said.endswith("Not saved: the menu.")
    assert {p: p.read_text() for p in plans} == plans
    assert len(turns(data_dir)) == 1


# ---------------------------------------------------------------- a disk or a git that fails


def break_second_write(monkeypatch, root):
    """The disk takes the first file of a change and fails in the middle of the second."""
    real, wrote = changes.Path.write_text, []

    def write(self, text, *a, **k):
        if self.is_relative_to(root) and "state" not in self.parts:
            wrote.append(self)
            if len(wrote) == 2:
                real(self, text[:10], *a, **k)
                raise OSError("disk full")
        return real(self, text, *a, **k)

    monkeypatch.setattr(changes.Path, "write_text", write)
    return wrote


NEW = {
    "id": "lentejas-nuevas",
    "name": "Lentejas nuevas",
    "meals": ["lunch"],
    "kind": "batch",
    "ingredients": [{"id": "lenteja", "qty": 70}],
    "nutrition": {"kcal": 500, "protein_g": 30},
}


def test_a_disk_that_fails_on_the_second_file_leaves_the_data_folder_clean(
    data_dir, tmp_path, monkeypatch
):
    data, _remote = committed(data_dir, tmp_path, monkeypatch)
    p = changes.parse({"set": GUESTS, "recipe": NEW}, data, "ana")
    with monkeypatch.context() as m:
        wrote = break_second_write(m, data_dir)
        with pytest.raises(OSError, match="disk full"):
            changes.apply(data_dir, p, "chat: x", "token")
        assert len(wrote) == 2
    assert git(data_dir, "status", "--porcelain", "--untracked-files=no") == ""
    assert not (data_dir / "recipes" / "lentejas-nuevas.yaml").exists()
    assert changes.apply(data_dir, p, "chat: x", "token")  # and the next change goes through


@pytest.mark.parametrize("fails", ["disk", "push"])
def test_a_change_that_fails_never_loses_somebodys_own_edits(
    data_dir, tmp_path, monkeypatch, fails
):
    """Someone edits the shopping stores by hand while the change is being saved."""
    data, remote = committed(data_dir, tmp_path, monkeypatch)
    before = git(data_dir, "rev-parse", "HEAD")
    p = changes.parse({"set": GUESTS, "recipe": NEW}, data, "ana")
    mine = data_dir / "recipes" / "desayuno-a.yaml"
    real = changes.validate

    def edit(root, texts):
        real(root, texts)
        mine.write_text("# mine\n" + mine.read_text())

    with monkeypatch.context() as m:
        m.setattr(changes, "validate", edit)
        if fails == "push":
            git(data_dir, "remote", "set-url", "--push", "origin", str(remote) + "-gone")
        else:

            def broken(root, *args, **k):
                if args[0] == "commit":
                    raise OSError("disk full")
                return git_(root, *args, **k)

            git_ = changes._git
            m.setattr(changes, "_git", broken)
        with pytest.raises((OSError, changes.ChangeError)):
            changes.apply(data_dir, p, "chat: x", "token")
    assert mine.read_text().startswith("# mine\n")
    assert git(data_dir, "rev-parse", "HEAD") == before
    changed = git(data_dir, "status", "--porcelain", "--untracked-files=no")
    assert changed.split() == ["M", "recipes/desayuno-a.yaml"]
    assert not (data_dir / "recipes" / "lentejas-nuevas.yaml").exists()


@pytest.mark.parametrize("step", ["pull", "push"])
def test_a_git_that_fails_starts_no_second_try_and_its_words_stay_in_the_log(
    data_dir, tmp_path, monkeypatch, step
):
    b, remote = committed_bot(data_dir, tmp_path, monkeypatch)
    gone = str(remote) + "-gone"
    git(data_dir, "remote", "set-url", *(["--push"] if step == "push" else []), "origin", gone)
    reply(data_dir, text="Two guests.\n" + block({"asked": True, "set": GUESTS}))
    ask(b)
    assert texts(b) == [f"Not saved: guests (Sun, lunch). {b.t('change_failed')}"]
    assert len(turns(data_dir)) == 1
    assert "-gone" not in heard(b) and "fatal" not in heard(b)


def test_a_menu_change_that_fails_keeps_the_undo_of_the_one_before(data_dir, monkeypatch):
    data = load(data_dir)
    generate(data, MONDAY, 4).save(plans_dir(data) / f"{MONDAY}.yaml")
    plan = plans_dir(data) / f"{MONDAY}.yaml"
    before = plan.read_text()
    menu.apply(data, menu.parse([HAKE], data), MONDAY)
    made = plan.read_text()
    assert made != before

    def broken(_data):
        raise OSError("disk full")

    other = {"set": {**HAKE["set"], "recipe": "merluza-cena-0"}}
    with monkeypatch.context() as m:
        m.setattr(menu, "_seal", broken)
        with pytest.raises(OSError, match="disk full"):
            menu.apply(data, menu.parse([other], data), MONDAY)
    assert plan.read_text() == made
    menu.apply(data, menu.parse([{"undo": True}], data), MONDAY)
    assert plan.read_text() == before


def test_a_setting_that_already_says_that_is_refused_and_can_be_answered_again(
    data_dir, tmp_path, monkeypatch
):
    """Git has nothing to commit then, which is no failure of git: the AI answers that it is so."""
    b, _remote = committed_bot(data_dir, tmp_path, monkeypatch)
    reply(data_dir, text="Two guests.\n" + block({"asked": True, "set": GUESTS}))
    ask(b)
    ask(b, "@chefbot two guests on Sunday")
    first, second = texts(b)
    assert first.startswith("Two guests.") and "Two guests." not in second
    assert "already says" in turns(data_dir)[2]["new"][-1]["content"]


# ---------------------------------------------------------------- only what was saved is told


@pytest.mark.parametrize("breaks", ["pantry", "tasks"])
def test_a_pantry_or_a_step_that_fails_after_the_commit_is_told_and_never_replayed(
    data_dir, tmp_path, monkeypatch, breaks
):
    b, _remote = committed_bot(data_dir, tmp_path, monkeypatch)
    generate(b.data, MONDAY, 4).save(plans_dir(b.data) / f"{MONDAY}.yaml")
    key = tasks.session_key(evening_session(b.data).date, False)

    def broken(*_a, **_k):
        raise OSError("disk full")

    if breaks == "pantry":
        monkeypatch.setattr(pantry, "correct", broken)
    else:
        monkeypatch.setattr(b.state.db, "mark_task", broken)
    raw = {"asked": True, "set": GUESTS, "pantry": {"lenteja": 200}, "tasks": {key: "done"}}
    reply(data_dir, text="All noted.\n" + block(raw))
    ask(b)
    ask(b, "@chefbot thanks")
    said, *_ = texts(b)
    assert "All noted." not in said and b.t("bot_error") not in said
    assert "Done: guests (Sun, lunch).\n" in said
    assert said.endswith("Not saved: the pantry, what was done.")
    assert b.state.db.lots() == []  # the pantry written before the step failed goes back too
    asked = [t for t in turns(data_dir) if "two guests on Sunday" in t["new"][0]["content"]]
    assert len(asked) == 1


def test_a_pantry_that_fails_alone_changed_nothing_and_says_so(data_dir, tmp_path, monkeypatch):
    b = direct(ChatBot(plugin_data(data_dir), DB(tmp_path / "b.db")))

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(pantry, "correct", broken)
    reply(data_dir, text="Noted.\n" + block({"asked": True, "pantry": {"lenteja": 200}}))
    ask(b)
    assert texts(b) == [f"Not saved: the pantry. {b.t('change_failed')}"]
    assert len(turns(data_dir)) == 1


def test_a_pantry_that_fails_on_its_second_food_keeps_none_of_it(data_dir, tmp_path, monkeypatch):
    b = direct(ChatBot(plugin_data(data_dir), DB(tmp_path / "b.db")))
    db, real = b.state.db, b.state.db.add_lot

    def second_fails(iid, *a, **k):
        if db.lots():
            raise OSError("disk full")
        real(iid, *a, **k)

    monkeypatch.setattr(db, "add_lot", second_fails)
    raw = {"asked": True, "pantry": {"lenteja": 200, "lechuga": 300}}
    reply(data_dir, text="Noted.\n" + block(raw))
    ask(b)
    assert texts(b) == [f"Not saved: the pantry. {b.t('change_failed')}"]
    assert db.lots() == []


def test_a_step_that_cannot_be_stored_beside_a_change_that_waits_starts_no_second_try(
    data_dir, tmp_path, monkeypatch
):
    b, db = vsetup(data_dir, tmp_path)
    key = tasks.session_key(evening_session(b.data).date, False)

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(db, "mark_task", broken)
    cfg(data_dir, text="Noted.\n" + block({"tasks": {key: "done"}}))
    say(b, "@chefbot we cooked")
    assert texts(b) == [f"Not saved: what was done. {b.t('change_failed')}"]
    assert len(lines(data_dir, "turns.jsonl")) == 1


def test_a_step_told_again_by_the_second_try_never_undoes_a_button_tapped_meanwhile(
    data_dir, tmp_path
):
    b, db = vsetup(data_dir, tmp_path)
    key = tasks.session_key(evening_session(b.data).date, False)
    told = {"tasks": {key: "done"}}
    cfg(
        data_dir,
        text="Noted.\n" + block({**told, "pantry": {"unicorn": 200}}),
        revised="Noted, but which food is it?\n" + block(told),
    )
    real, seen = b.refused, []

    def tapped(*a, **k):  # while the answer is written again, somebody says it was not done
        seen.append(tasks.state(db, key))
        db.mark_task(key, tasks.NOT_DONE, "ben")
        return real(*a, **k)

    b.refused = tapped
    say(b, "@chefbot cooked, and there is unicorn left")
    assert seen == [tasks.DONE] and tasks.state(db, key) == tasks.NOT_DONE
    (said,) = texts(b)
    assert said.startswith("Noted, but which food is it?") and "✓" not in said


def test_a_change_being_saved_when_the_bot_is_stopped_is_finished_and_remembered(
    data_dir, tmp_path, monkeypatch
):
    b, _remote = committed_bot(data_dir, tmp_path, monkeypatch)
    generate(b.data, MONDAY, 4).save(plans_dir(b.data) / f"{MONDAY}.yaml")
    inside, go_on, real = threading.Event(), threading.Event(), changes.apply

    def files(*a, **k):
        inside.set()
        go_on.wait(10)
        return real(*a, **k)

    monkeypatch.setattr(changes, "apply", files)
    item = {"change": {"asked": True, "set": GUESTS, "plan": [HAKE]}, "asker": "ana", "chat": -100}

    async def stopped():
        work = asyncio.create_task(b.apply(item, asked=True))
        await asyncio.to_thread(inside.wait, 10)
        work.cancel()
        await asyncio.sleep(0.05)
        held = b.writing.locked()
        go_on.set()
        with pytest.raises(asyncio.CancelledError):
            await work
        return held

    assert run(stopped()) is True and not b.writing.locked()
    assert load(data_dir).household.guests == {"sunday_lunch": 2}
    plan = yaml.safe_load((plans_dir(b.data) / f"{MONDAY}.yaml").read_text())
    assert "merluza-cena-1" in str(next(d for d in plan["days"] if str(d["date"]) == WEDNESDAY))
    assert "Done: the menu, guests (Sun, lunch)" in heard(b)


def test_the_bots_own_change_saved_by_half_is_told_too(data_dir, tmp_path, monkeypatch):
    """A refusal of the bot's own change is the AI's to hear only, but a menu that did move is not."""
    b, _db = vsetup(data_dir, tmp_path)
    direct(b)

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(pantry, "correct", broken)
    plan = [{"set": {"date": "2026-10-16", "meal": "dinner", "recipe": "merluza-cena-0"}}]
    cfg(data_dir, text="Fixed.\n" + block({"plan": plan, "pantry": {"lenteja": 200}}))
    who = {"first_name": b.t("plan_check_who")}
    own_turn(b, lambda: b.take(-100, who, None, None, "[check]", True, review=True))
    assert texts(b) == ["✓ Done: the menu.\nNot saved: the pantry."]


def test_without_a_token_only_the_menu_is_told_as_done(data_dir, tmp_path, monkeypatch):
    monkeypatch.delenv("SMP_GIT_WRITE_TOKEN", raising=False)
    b = direct(ChatBot(plugin_data(data_dir), DB(tmp_path / "b.db")))
    generate(b.data, MONDAY, 4).save(plans_dir(b.data) / f"{MONDAY}.yaml")
    raw = {"asked": True, "set": {**GUESTS, RULE: "Short."}, "plan": [HAKE]}
    reply(data_dir, text="All done.\n" + block(raw))
    ask(b)
    (said,) = texts(b)
    done, _, rest = said.partition("\n")
    assert done.startswith("✓ Done: the menu.") and "guests" not in done
    assert b.t("change_manual") in rest
