"""A reminder an answer lists is a step someone has to do: it is never dropped in silence, and the
reminder it replaces is never cancelled when the new one could not be set. Long texts were dropped
while their cancels still went, so the fish nobody froze and the dinner nobody announced."""

import logging
import sqlite3

import pytest

from supermealplanner import bot as botmod
from supermealplanner import llm

from .test_act_without_asking import direct, own_idea, served
from .test_quiet_turns import own_turn
from .test_reminders import ahead, block, setup
from .test_settings_stores_bot import msg, run
from .test_turns import buttons, cfg, sends

LONG = "Freeze the salmon and the hake in two bags with the date on them, " * 12  # ~800 characters


def ask(b, data_dir, *rows):
    cfg(data_dir, text="Done.\n" + block(*rows))
    run(b.handle(None, msg("@chefbot change it", message_id=1)))


def test_a_long_reminder_is_set_and_sent_whole_and_replaces_the_one_it_cancels(
    data_dir, tmp_path, monkeypatch
):
    b, db = setup(data_dir, tmp_path)
    direct(b)
    when, at = ahead(1, 14)
    _, other = ahead(1, 9)
    old = db.add_reminder(-100, "ana", other, "Freeze the fish", 7)
    ask(b, data_dir, (when, LONG, "ana"), ("cancel", str(old)))
    (r,) = db.reminders(-100)
    assert r["text"] == LONG.strip()  # nothing cut on its way to the database either
    assert db.reminder(old)["state"] == "cancelled"
    monkeypatch.setattr(botmod.time, "time", lambda: at + 5)
    run(b.tick_once(None))
    assert LONG.strip() in sends(b, -100)[-1]["text"]


def test_new_words_for_a_reminder_are_never_cut(data_dir, tmp_path):
    _b, db = setup(data_dir, tmp_path)
    _, at = ahead()
    rid = db.add_reminder(-100, "ana", at, "Short", 7)
    db.reword_reminder(rid, {"text": LONG})
    assert db.reminder(rid)["text"] == LONG
    db.move_reminder(rid, {"text": LONG + "!", "at": at, "person": "ana"})
    assert db.reminder(rid)["text"] == LONG + "!"


def test_a_sixth_reminder_and_a_sixth_cancel_are_kept():
    listed = [{"when": f"2026-11-0{n} 18:00", "text": f"Step {n}"} for n in range(1, 8)]
    got = llm.reminders([*listed, *({"cancel": n} for n in range(1, 8))])
    assert [r["text"] for r in got if "cancel" not in r] == [f"Step {n}" for n in range(1, 8)]
    assert [r["cancel"] for r in got if "cancel" in r] == list(range(1, 8))


@pytest.mark.parametrize("bad", ["tomorrow | Freeze the fish", "{past} | Freeze the fish"])
def test_a_cancel_stays_undone_when_the_reminder_that_replaces_it_is_refused(
    data_dir, tmp_path, caplog, bad
):
    b, db = setup(data_dir, tmp_path)
    direct(b)
    _, at = ahead(1, 14)
    old = db.add_reminder(-100, "ana", at, "Freeze the fish tonight", 7)
    row = bad.format(past=ahead(-1, 9)[0]).split(" | ")
    with caplog.at_level(logging.WARNING):
        ask(b, data_dir, ("cancel", str(old)), row)
    assert db.reminder(old)["state"] == "pending"
    assert "was refused" in caplog.text or "was not kept" in caplog.text
    assert "Freeze" not in caplog.text  # never what it says


def test_a_cancel_whose_step_a_kept_reminder_says_still_goes(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    direct(b)
    when, at = ahead(1, 14)
    old = db.add_reminder(-100, "luis", at, "Soak 200 g of beans", 7)
    left = db.add_reminder(-100, "luis", at + 7200, "Freeze the fish", 7)
    ask(
        b,
        data_dir,
        ("cancel", str(old)),
        ("cancel", str(left)),
        (when, "Soak 300 g of beans"),
        ("later", "Freeze the hake"),
    )
    assert [r["text"] for r in db.reminders(-100)] == ["Soak 300 g of beans", "Freeze the fish"]


@pytest.mark.parametrize("linked", [False, True])
def test_a_refused_replacement_never_costs_the_step_beside_another_at_its_minute(
    data_dir, tmp_path, linked
):
    """Another good reminder shares the old one's minute, or its dish and kind: it is not its
    replacement, which was refused, so the old one stays."""
    b, db = setup(data_dir, tmp_path)
    direct(b)
    when, at = ahead(1, 14)
    recipe, day = served(b, ahead(2)[0])
    link = f"dish {recipe} {day} cook" if linked else ""
    step = (recipe, day, "cook") if linked else ()
    old = db.add_reminder(-100, "luis", at + 60 * linked, "Bake it", 7, *step)
    row = (when, "Make the tray ready", "luis", "", link) if linked else (when, "Buy bread")
    ask(b, data_dir, ("cancel", str(old)), ("late", "Bake it now"), row)
    assert db.reminder(old)["state"] == "pending"
    assert {r["text"] for r in db.reminders(-100)} == {"Bake it", row[1]}


def test_a_kept_reminder_takes_the_place_of_one_cancelled_one_only(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    direct(b)
    when, at = ahead(1, 14)
    ids = [db.add_reminder(-100, "luis", at + n, "Thaw a bag", 7) for n in (0, 3 * 3600)]
    cancels = [("cancel", str(i)) for i in ids]
    ask(b, data_dir, *cancels, (when, "Thaw a bag"), ("later", "Thaw a bag"))
    assert len(db.reminders(-100)) == 2


def test_a_moved_reminder_whose_new_one_does_not_go_in_stays(data_dir, tmp_path, monkeypatch):
    b, db = setup(data_dir, tmp_path)
    direct(b)
    when, at = ahead(1, 14)
    old = db.add_reminder(-100, "ana", at + 7200, "Freeze the fish", 7)

    def full(*a, **k):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(db, "add_reminder", full)
    ask(b, data_dir, ("cancel", str(old)), (when, "Put the fish in the freezer"))
    assert db.reminder(old)["state"] == "pending"


def test_a_cancel_alone_or_beside_good_reminders_goes_as_before(data_dir, tmp_path):
    b, db = setup(data_dir, tmp_path)
    direct(b)
    when, at = ahead(1, 14)
    old = db.add_reminder(-100, "ana", at + 7200, "Freeze the fish", 7)
    ask(b, data_dir, ("cancel", str(old)), (when, "Buy bread"))
    assert [r["text"] for r in db.reminders(-100)] == ["Buy bread"]


def test_a_change_waiting_for_a_yes_does_not_take_a_cancel_whose_replacement_was_refused(
    data_dir, tmp_path
):
    b, db = setup(data_dir, tmp_path)
    _, at = ahead(1, 14)
    old = db.add_reminder(-100, "ana", at, "Freeze the fish", 7)
    change = "```change\nset: {household.lunch_time: '14:30'}\n```\n"
    cfg(data_dir, text="Later?\n" + change + block(("cancel", str(old)), ("soon", "Freeze it")))
    run(b.handle(None, msg("@chefbot change it", message_id=1)))
    (waiting,) = b.pending(-100)
    assert not waiting.get("cancels")


def test_a_text_over_several_lines_a_line_without_its_dash_and_two_blocks_are_read_whole():
    text, found = llm.extract_reminders(
        "Hi\n```reminders\n- 2026-11-01 18:00 | Cook the beans\n  with bay leaf | ana | | dish "
        "stew 2026-11-02 cook\n2026-11-01 21:00 | Soak the peas\n```\nand\n"
        "```reminders\n- cancel | 7\n- 2026-11-03 09:00 | Shop\n```"
    )
    assert "reminders" not in text
    assert [r.get("text") for r in found] == [
        "Cook the beans with bay leaf",
        "Soak the peas",
        "Shop",
        None,
    ]
    assert (found[0]["recipe"], found[0]["kind"], found[0]["person"]) == ("stew", "cook", "ana")
    assert found[-1] == {"cancel": 7}


def test_a_held_menu_change_keeps_the_reminder_its_new_one_would_have_replaced(data_dir, tmp_path):
    """The bot's own menu change is not made (pre_check), so its new reminders are not set: the
    ones they replace stay. A cancel with nothing new beside it still goes."""
    b, db = setup(data_dir, tmp_path)
    direct(b)
    when, at = ahead(1, 14)

    async def held(chat_id, change, offered):
        return ["it leaves the week worse"]

    b.pre_check = held
    b.fix_quietly = lambda *a, **k: None
    who = {"first_name": b.t("plan_check_who")}
    for rows, state in ([(when, "Freeze the hake")], "pending"), ([], "cancelled"):
        old = db.add_reminder(-100, "ana", at, "Freeze the fish", 7)
        cfg(data_dir, text="Fixed.\n" + own_idea() + "\n" + block(("cancel", str(old)), *rows))
        own_turn(b, lambda: b.take(-100, who, None, None, "[check]", True, review=True))
        assert db.reminder(old)["state"] == state


def test_a_bare_line_whose_time_cannot_be_read_keeps_the_reminder_it_would_replace():
    """Without its bullet too: it is a reminder, refused, never a line of no kind."""
    head = "```reminders\n"
    _, got = llm.extract_reminders(head + "tomorrow | Freeze the fish\ncancel | 7\n```")
    assert got == [{"cancel": 7, "refused": True}]
    _, got = llm.extract_reminders(head + "These are wrong now:\ncancel | 7\n```")
    assert got == [{"cancel": 7}]  # control: words of its own are no reminder


@pytest.mark.parametrize("gone", [None, 403])
def test_the_part_of_a_long_reminder_telegram_did_not_take_goes_later(
    data_dir, tmp_path, monkeypatch, gone
):
    """The first message arrived and the second did not: the rest goes at the next tick, with the
    buttons, and what arrived is not said twice."""
    b, db = setup(data_dir, tmp_path)
    _, at = ahead()
    first, last = "Freeze the fish. " * 200, "Then cook the beans. " * 100
    rid = db.add_reminder(-100, "ana", at, f"{first.strip()}\n{last.strip()}", 7)
    monkeypatch.setattr(botmod.time, "time", lambda: at + 5)
    real, down = b.call, [True]

    async def call(client, method, *a, **params):
        if down[0] and method == "sendMessage" and "Then cook" in params["text"]:
            raise botmod.TelegramError(method, "down", down[0] if down[0] is not True else None)
        return await real(client, method, *a, **params)

    monkeypatch.setattr(b, "call", call)
    run(b.tick_once(None))
    assert len(sends(b, -100)) == 1 and db.reminder(rid)["state"] == "sent"
    with pytest.raises(botmod.TelegramError):
        run(b.send_rest(None))  # still down: it waits
    down[0] = gone
    run(b.send_rest(None))
    run(b.send_rest(None))
    if gone:  # the chat is gone: given up
        assert len(sends(b, -100)) == 1
    else:
        one, two = sends(b, -100)
        assert "Then cook" not in one["text"] and not one.get("reply_markup")
        assert two["text"] == last.strip()
        assert [x["text"] for x in buttons(two)] == ["✅ Done", "✗ Not done"]
    assert db.get_kv(botmod.REST) is None
