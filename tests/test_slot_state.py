"""A slot's rewrite says the state it was made from. It was kept by the reminders' ids alone, up to
half an hour before it went out: a reminder put in other words after it still went out in the old
ones, and food bought after it was still said to have run out."""

import datetime as dt
import json

import pytest

from supermealplanner import bot as botmod
from supermealplanner import pantry, tasks

from .test_chains import at
from .test_reminders import setup
from .test_settings_stores_bot import run
from .test_slots import clock, soon
from .test_turns import sends


def slot(b, db, monkeypatch, during=None):
    """Two reminders at 21:30, rewritten at 21:05 as «Version 1», then 2...: their ids, the day and
    the AI's calls. during: runs while the AI writes."""
    day, calls = soon(), []
    ids = [db.add_reminder(-100, "ana", at(day, "21:30"), x, 7) for x in ("Soak it", "Cut it")]

    async def complete(data, system, messages, timeout=None):
        calls.append(messages[0]["content"])
        if during and len(calls) == 1:
            during(ids)
        return json.dumps({"steps": [{"text": f"Version {len(calls)}", "ids": ids}]})

    monkeypatch.setattr(botmod.llm, "complete", complete)
    prepare(b, monkeypatch, day, "21:05")
    assert len(calls) == 1
    return ids, day, calls


def prepare(b, monkeypatch, day, hm):
    clock(monkeypatch, at(day, hm))
    run(b.prepare_slots())


def sent(b, monkeypatch, day):
    clock(monkeypatch, at(day, "21:30") + 5)
    run(b.tick_once(None))
    return sends(b, -100)[-1]["text"]


def reword(b, db, ids):
    assert db.reword_reminder(ids[0], {"text": "Thaw it"})


def buy(b, db, ids):
    today = dt.datetime.combine(b.state.today(), dt.time(12), dt.UTC)
    pantry.correct(b.data, db, {next(iter(b.data.ingredients)): 500}, at=today)


def answer(b, db, ids):
    db.mark_task(f"r:{ids[1]}", tasks.DONE, "ana")


@pytest.mark.parametrize("change", [reword, buy, answer])
def test_a_change_after_the_rewrite_writes_the_slot_again(data_dir, tmp_path, monkeypatch, change):
    b, db = setup(data_dir, tmp_path)
    ids, day, calls = slot(b, db, monkeypatch)
    change(b, db, ids)
    prepare(b, monkeypatch, day, "21:15")
    prepare(b, monkeypatch, day, "21:16")  # nothing changed since: once
    assert len(calls) == 2
    assert sent(b, monkeypatch, day) == "⏰ Ana: Version 2"


@pytest.mark.parametrize("change", [reword, buy, answer])
def test_a_change_too_late_to_write_again_sends_the_reminders_as_they_are_set(
    data_dir, tmp_path, monkeypatch, change
):
    b, db = setup(data_dir, tmp_path)
    ids, day, calls = slot(b, db, monkeypatch)
    change(b, db, ids)
    prepare(b, monkeypatch, day, "21:29")
    assert len(calls) == 1
    first = "Thaw it" if change is reword else "Soak it"
    assert sent(b, monkeypatch, day) == f"⏰ Ana\n1. {first}\n2. Cut it"


def test_time_alone_does_not_change_the_state(data_dir, tmp_path, monkeypatch):
    b, db = setup(data_dir, tmp_path)
    _, day, calls = slot(b, db, monkeypatch)
    for hm in ("21:10", "21:20", "21:29"):
        prepare(b, monkeypatch, day, hm)
    assert len(calls) == 1
    assert sent(b, monkeypatch, day) == "⏰ Ana: Version 1"


def test_a_change_while_the_ai_writes_is_not_missed(data_dir, tmp_path, monkeypatch):
    b, db = setup(data_dir, tmp_path)
    _, day, calls = slot(b, db, monkeypatch, during=lambda ids: reword(b, db, ids))
    prepare(b, monkeypatch, day, "21:06")
    assert len(calls) == 2 and "Thaw it" in calls[1]
    assert sent(b, monkeypatch, day) == "⏰ Ana: Version 2"


def test_a_slot_that_keeps_changing_is_written_a_few_times_at_most(data_dir, tmp_path, monkeypatch):
    b, db = setup(data_dir, tmp_path)
    ids, day, calls = slot(b, db, monkeypatch)
    for n in range(6):
        db.reword_reminder(ids[0], {"text": f"Soak it, {n}"})
        prepare(b, monkeypatch, day, f"21:{10 + n}")
    assert len(calls) == botmod.SLOT_TRIES
    assert sent(b, monkeypatch, day) == "⏰ Ana\n1. Soak it, 5\n2. Cut it"


def test_a_rewrite_that_says_no_state_or_cannot_be_compared_is_not_used(
    data_dir, tmp_path, monkeypatch
):
    """One kept by the version before, and a state that cannot be read: as they were set."""
    b, db = setup(data_dir, tmp_path)
    _, day, _ = slot(b, db, monkeypatch)
    kept = db.get_kv(botmod.SLOTS)
    ((key, made),) = kept.items()
    old = {k: v for k, v in made.items() if k != "from"}
    db.set_kv(botmod.SLOTS, {key: old})
    rs = db.reminders(-100)
    now = at(day, "21:30")
    assert b.once_steps(rs, now)[1] == ["Soak it", "Cut it"]
    db.set_kv(botmod.SLOTS, kept)
    assert b.once_steps(rs, now)[1] == ["Version 1"]

    def broken(rs):
        raise ValueError("no plan")

    monkeypatch.setattr(b, "slot_state", broken)
    assert b.once_steps(rs, now)[1] == ["Soak it", "Cut it"]
