"""Telegram bot for the household group: commands, reminders, and questions answered by the AI.

Setup (settings.yaml, `bot`): create a bot with @BotFather, put its token in the env var named by
token_env, add the bot to the household group, send /chatid there and copy the id into bot.chat_id.
Map each person to their Telegram user id in bot.people.

In a private chat the bot always answers. A voice note is always answered, in the group too, because
it cannot mention the bot, and so is a photo, a video, a GIF, a round video note, a sticker or any
file. In the group it answers only a text message that mentions its @handle or replies to it; with
bot.answer_scope all, every text message of someone it answers (Item.heard), which the AI may answer
with only a reaction (put on every message of the turn) or with no words (context.NO_REPLY): such a
message keeps its SEEN, never left with nothing.

In every chat, each person's message a turn will answer gets SEEN (👀) the moment the bot receives
it, before it waits behind any turn (Bot.take, Bot.eye), and again at its turn's start only where that
one did not land, so the household sees at once it is being worked on. It never waits on Telegram; a
text answer leaves it, a reaction-only answer replaces it, a failed turn keeps it.

A photo or a file goes to a provider that can look at it (llm.sees_files) as turn["attachments"],
its caption as the message's text. It is queued like any message, by its Telegram file id, and its
bytes are fetched when its turn starts: FILE_MAX each, TURN_FILES_MAX in all. One too big, or one
whose download fails, gets a short note under it.

One answer per burst: a chat's messages wait DEBOUNCE_S after the newest one, and for each voice
note of the chat still being transcribed (as long as transcription takes, VOICE_WAIT_S), and go to
the AI together. What arrives while it writes is handed to the running answer (llm.py,
turn["incoming"]). An answer that did not take one of those is still sent, and the next turn answers
the rest at once: an answer the chat waits for is worth more than one that covers everything. Only
a correction of a message the answer answers (an edit made while it was written) means the answer
cannot stand: then it is not sent, and the turn runs again at once with all of them, told its last
answer did not go out (AGAIN, once in a row). An answer that covers one message replies to it; one
that covers several is sent plainly. An answer that changes anything goes out at once and is
reviewed afterwards (verifier.after); what the review finds that would go wrong in the kitchen or
for health, the bot fixes in one follow-up turn of its own. The answer of a turn the bot asked
itself (a follow-up, the plan check, the weekly review, a step not done) is never reviewed, so
automatic turns never chain, and it never edits a recipe or a setting (AUTO_KEYS). With bot.ask_first
off, a menu change of the bot's own turn is checked on a copy before it is made (pre_check): one
that adds a problem is not made, and one follow-up turn, checked the same way, fixes it. A change that waits for a yes waits for the person whose request it answers. An edited
message is handled by where it is: still waiting, its new text goes; in the running answer, a
correction joins it; already answered, the correction starts a new answer; an edit that adds the
mention is a new message. Changes, proposals and the provider's asks come with inline buttons; a
typed yes or no still works, and only the person asked (or an admin) can tap.

When an answer tells someone to do something at a time, the AI lists those steps and the bot offers
each as a reminder with buttons: here (the bot posts it in the chat at that time), in the calendar
(with bot.reminder_calendar, a turn in which the provider adds the event; that tap approves its first
ask when the ask adds an event at that very time) or nothing. An offer nobody taps expires and
nothing happens. /reminders lists the ones set, with a button to cancel each.

Every message that reminds of a task (tasks.py: a cooking session, a soak, a thaw, a container to
move, the shopping, a reminder set from the chat) carries two buttons per task, done and not done;
the answer is stored with the task, and a later tap (or a `tasks` change block, for an answer given
in words) changes it. A message that says "only if the session was done" of a lunch carries that
session's buttons. The next morning's day message asks once about each task of the last days nobody
answered. A "not done", or no answer by then for a step a dish still to come counts on (doctor's
unconfirmed), starts a turn the bot asks itself to reorganise the rest of the week; a "done" after
a "not done" starts one that puts back what was moved for it. Nothing counts a task as done until
someone marked it done.

Telegram shows a bot with privacy mode on (the default) only commands and replies to it, so for
mentions (and edits of messages without one) make the bot a group admin or turn privacy off
(BotFather, /setprivacy -> Disable). The bot logs a warning at start when it cannot see them.

A restart loses no message: each one Telegram hands over is stored before its update is confirmed,
and each one the bot takes stays stored until a turn that took it ends, so the next process answers
what was waiting, being transcribed or being answered when the last one stopped (resume).

Only the configured group and private chats with the people in bot.people are answered.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import threading
import time
import unicodedata
import uuid
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from . import __version__, changes, context, doctor, gestures, llm, menu, pantry, render, verifier
from . import tasks as tasklist
from .i18n import Translator
from .model import WEEKDAYS
from .planner import ICONS, MEALS, Plans, day_menu, paused_days, plan_for
from .portions import (
    MORNING,
    away_text,
    batch_dish_text,
    batch_sheet,
    person_days,
    session_at,
    session_sheets,
    session_when,
    shopping_list,
)

log = logging.getLogger("supermealplanner.bot")
API = "https://api.telegram.org/bot{token}/{method}"


class TelegramError(Exception):
    """A failed Bot API call. Bot.send sets `partly_sent` when a chunk arrived, and `rest`, the
    text of the ones that did not."""

    def __init__(
        self, method: str, description: str, code: int | None = None, params: dict | None = None
    ):
        super().__init__(f"telegram {method}: {code} {description}")
        self.code = code
        self.params = params or {}
        self.partly_sent = False
        self.rest = ""


# [{chat, text, buttons, asked, day, ts}]: the rest of reminders partly delivered, with the steps
# the morning message of `day` asks about in it
REST = "bot.rest"
REST_TTL = 86400
ANNOUNCED = "bot.announced_version"  # the last version the bot told its admins about


def safe(e: BaseException) -> str:
    """An exception as text that is safe to log, with only the code for Telegram and HTTP errors."""
    if isinstance(e, TelegramError):
        return f"TelegramError ({e.code})" if e.code is not None else "TelegramError"
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}"
    if isinstance(e, httpx.HTTPError):
        return type(e).__name__
    return f"{type(e).__name__}: {str(e)[:300]}"


# command -> handler name; Spanish aliases share handlers
COMMANDS = {
    "start": "help",
    "help": "help",
    "ayuda": "help",
    "today": "today",
    "hoy": "today",
    "tomorrow": "tomorrow",
    "manana": "tomorrow",
    "week": "week",
    "semana": "week",
    "list": "list",
    "lista": "list",
    "weight": "weight",
    "peso": "weight",
    "waist": "waist",
    "cintura": "waist",
    "craving": "craving",
    "antojo": "craving",
    "water": "water",
    "agua": "water",
    "pills": "pills",
    "pastillas": "pills",
    "about": "about",
    "presentacion": "about",
    "new": "new",
    "nuevo": "new",
    "batch": "batch",
    "cocinar": "batch",
    "reminders": "reminders",
    "recordatorios": "reminders",
    "pair": "pair",
    "vincular": "pair",
    "devices": "devices",
    "dispositivos": "devices",
}
USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")  # Telegram usernames (4-letter ones exist)
NUMBER = re.compile(r"(\d+(?:[.,]\d+)?)")
AI = "ai"  # the `who` of the AI's own answers in the chat log
# the mark on a group line that did not call the bot (context.WHO); "[no mention]" when the bot
# answers those too (bot.answer_scope all)
NOT_TO_YOU, NO_MENTION = context.NOT_TO_YOU, context.NO_MENTION
# the AI's deliberate "nothing to send" (context.NO_REPLY), however it spaces or cases it
NO_REPLY_RE = re.compile(r"\[\s*no[ _-]?reply\s*\]", re.IGNORECASE)
# Every chat: SEEN goes on each person's message as soon as it is queued for a turn (eye), so they
# see it is being worked on; a text answer leaves it, a reaction-only answer replaces it.
# bot.answer_scope all: a group turn that shows nothing keeps it; a SEEN Telegram refuses there gets
# NOTED once instead
SEEN, NOTED = "👀", "👍"
REACTS_KEEP = 500  # message ids per chat whose bot reaction is known (Bot.reacts)
EYES_WAIT_S = 10  # how long a reaction at the end of a turn waits for its start's SEEN to land
# bot.answer_scope all: a failed turn's held lines get a turn of their own after these waits, one
# per failure in a row, so they never wait for someone to write again (retry_held)
HELD_RETRY_S = (120, 300, 900)
PENDING_TTL = 3600  # a proposed change waits this long for its yes
# What waits for a yes, as a list. 0.3.x kept one change as a dict under bot.pending.<chat> and reads
# nothing else, so the list lives under its own key: a rollback to 0.3.x finds nothing it cannot read.
WAITING = "bot.waiting.{}"
LEGACY_PENDING = "bot.pending.{}"
RUNNING = "bot.running"  # proposals the plugin is carrying out now, across every chat
# A restart (a redeploy replaces the container at any moment) loses no message. INBOX holds
# Telegram's offset and each message it handed over until the bot has taken it; QUEUED holds, per
# chat, each message taken for an answer until a turn that took it ends. resume() replays both.
INBOX = "bot.inbox"  # {"offset": next update id, "messages": [Telegram message, ...]}
QUEUED = "bot.queued"  # {"<chat id>": [{"row", "mid", "uid", "who", "grant"}, ...]}
# the chat rows of the last quiet fixes of a chat (bot.quiet_rows.<chat id>): no person's turn
# reads them, queued or not
QUIET_ROWS = "bot.quiet_rows.{}"
QUIET_ROWS_KEEP = 200
# ask() returns this when its answer was not sent because it missed messages handed to it: the
# chat's next turn, right away, answers them all
AGAIN: list = []
ACT_TIMEOUT = 3600  # the longest a plugin may take on a proposal (a code draft takes minutes)
# a chat's turn starts this long after its newest message, so a burst goes together
DEBOUNCE_S = 2.5
# A turn waits for a voice note of its chat still being transcribed: VOICE_WAIT_S plus VOICE_PER_S
# for each second of audio, never longer than transcription.timeout_s. The servers Qwen runs on took
# 2.3 to 2.5 s per second of audio plus about 10 s to start (2026-10-28: a 47 s note took 119 s), so
# a fixed 30 s let a second note miss the turn it belonged to.
VOICE_WAIT_S = 30
VOICE_PER_S = 3
# The plan raise (raise_plan), one record:
# "said": {"<chat id>": {"key", "found"}}: what that chat heard, written only when a plan-check
#   answer reached it: a digest of each problem (plan_id) that answer raised or showed as heard
#   before, and the plan whose check verdict its facts held (None: the check had not judged it, so
#   the findings heard before stay heard)
# "open": {"until", "id", "at"}: a raise is owed (the morning checkup, a plan the app drew). Until
#   `until` it waits for the check to judge the plan as it is, then it goes with the sure problems
#   alone; None: a turn already said the sure problems, and only what the check finds is owed.
#   "id" grows with each raise owed, so a turn settles only what was owed when it gathered its
#   facts. "at": when it was last owed: the failures before it never delay it, and with a morning
#   checkup one owed since an earlier day waits for today's
# "on": the day the morning checkup last opened a raise
# "turn": the plan-check turn queued or running {"row", "chat"}, with, once its facts are built,
#   what the chat has heard once its answer lands ({"key", "found"}, as in "said"), the problems
#   it raises ("new": none when nothing is new) and the "open" id they answer
# "fails": when each recent plan-check try ended without reaching the chat (the last PLAN_TRIES)
PLAN_RAISED = "verifier.plan_raised"
PLAN_RAISE_H = 2  # hours after bot.checkup_at a raise waits for the plan check to judge the plan
# a plan-check turn whose answer never reached the chat goes again this long after the last one
# ended, one wait per failure in a row (the last for every later one), whatever the day
PLAN_RETRY_S = (600, 1800, 3600)
# plan-check turns that may fail in one day: then none until the next day (after its morning
# checkup, when there is one), whatever plan the app draws, so a provider that keeps failing is not
# called every tick
PLAN_TRIES = len(PLAN_RETRY_S) + 1
# a raise for a plan the app drew, or after a failed turn, waits this long for the check of the plan
# as it is (a check takes minutes), so it says what the check finds; then it goes with the sure
# problems alone, and what the check finds later goes in one more turn
PLAN_CHECK_WAIT_S = 2 * 3600
# the line a turn's answer leaves in the chat's history when it never reached the chat after its
# change was made, so the next turn knows the change is already done and never makes it twice
UNSENT_CHANGE = "(bot) This answer never reached the chat, but its change was made:"
# what an automatic turn's change block may hold: the menu of the days ahead, the pantry and what
# was done of a step. Never a recipe's text, a new ingredient, a setting or a note nobody asked for
AUTO_KEYS = frozenset({"plan", "pantry", "tasks"})
# quiet fixes in a row whose menu change the check held (fix_quietly): then the bot stops trying
# and the morning's plan check takes it, never a question in the chat
FIX_TRIES = 5


def sure_problems(found: list) -> list:
    """The consistency check's problems a plan turn raises: the ones it is sure of."""
    return [p for p in found if p.kind not in (*verifier.SKIP, "avoided", "unconfirmed")]


def verifier_act(found: list[str]) -> list[str]:
    """The plan check's findings a plan turn raises (timeline, health, nonsense), in order."""
    return sorted(f for f in found if f.split(":", 1)[0] in verifier.ACT)


def plan_id(problem) -> str:
    """A problem a plan turn raises, as the plan raise keeps it: a sure problem by its key ("s…"),
    a check finding by its line ("f…"), without their words."""
    if isinstance(problem, str):
        return "f" + hashlib.sha256(problem.encode()).hexdigest()[:16]
    return "s" + hashlib.sha256(problem.key.encode()).hexdigest()[:16]


def plan_ids(sure: list, found: list[str]) -> list[str]:
    """What a plan turn raises (sure_problems, verifier_act), so the same problem is never raised
    twice in one chat."""
    return sorted({plan_id(x) for x in [*sure, *found]})


def plan_heard(said: list[str], shown: list[str], new: list[str], judged: bool) -> list[str]:
    """What a chat has heard once a plan turn's answer reached it: what the turn raised (`new`)
    and what its facts showed (`shown`) that the chat had heard before (`said`). A problem it
    showed as background but never raised (a sure problem an edit brought while only the check's
    findings were owed) is not heard. When the check had not judged the plan (`judged` False) the
    facts could show no finding, so the findings heard before stay heard."""
    before, raised = set(said), set(new)
    kept = set() if judged else {i for i in before if i.startswith("f")}
    return sorted({i for i in shown if i in before or i in raised} | kept)


PLAN_EVERY_S = 600  # how often the plan as it stands is checked again (judged only when it changed)
# a new plan's announcement waits for the plan check of the plan as it stands, at most this long;
# then it goes, saying the review could not run
ANNOUNCE_WAIT_S = 1800
TYPING_S = 4  # Telegram shows "typing" for about 5 s: sent again this often while an answer is made
# A provider that is out of capacity raises an error with `retry_after` (seconds): the chat's messages
# wait that long, at least BUSY_MIN_S, and are answered then, with nobody writing again.
BUSY_MIN_S = 60
FILE_MAX = 20 * 1024 * 1024  # the largest file the Bot API lets a bot download
TURN_FILES_MAX = 25 * 1024 * 1024  # the photos and files one turn carries at most
# what in a message is a file for the AI, document last: Telegram sets it on an animation too
FILE_KEYS = ("photo", "video", "animation", "video_note", "sticker", "document")
# what a replied-to message is, as its reply tag names it (anything else is a "message")
REPLY_KINDS = {
    "photo": "photo",
    "video": "video",
    "animation": "animation",
    "video_note": "video note",
    "sticker": "sticker",
    "voice": "voice note",
    "audio": "audio",
    "document": "file",
}
OPTIONS = "bot.options.{}"  # choices offered as buttons under an answer, per chat
OPTIONS_TTL = 12 * 3600  # a choice can be tapped this long
OPTIONS_KEEP = 20
REMIND = "bot.remind"  # reminders offered with buttons and not yet settled, across every chat
REMIND_TTL = 1800  # an offer can be tapped this long; then nothing is done
REMIND_WHAT = 20  # characters of a reminder's text on its buttons
REMIND_DAYS = 60  # the furthest ahead a reminder may be
LATE_S = 600  # a reminder posted this much after its time says so
MERGE_S = tasklist.MERGE_S  # reminders of one chat this close go out as one message, the earliest
SLOTS = "bot.slots"  # {"id,id,...": the slot's rewrite}: one consistent message for a slot
# a slot is rewritten from this long before it goes out: a provider that runs a job per call (the
# plugin's) takes minutes for one, and the rewrite has to land before the message leaves
SLOT_AHEAD_S = 1800
SLOT_MARGIN_S = 60  # the rewrite ends this long before its slot goes out
SLOT_MIN_S = 30  # less time than this left: the slot goes out as it was set, nothing is tried
SLOT_TRIES = 3  # a slot whose state keeps changing is written this many times at most
SLOT_TIMEOUT_S: float | None = None  # a cap on the rewrite's AI call; unset: one review's time
SLOT_KEEP_S = 2 * 86400  # a rewrite is kept this long (a slot that changed never uses it)
SLOT_RAN_OUT_DAYS = 7  # food that came in this many days back and is gone now ran out
SLOT_CHAT_N = 40  # the most chat messages since a slot's reminders were set the rewrite reads
SLOT_CHAT_CHARS = 600  # of each
# the steps a later one counts on: one of them nobody marked done makes the slot say "if"
SLOT_NEEDS = tasklist.STEPS
TASK_BUTTONS = (
    "task.buttons"  # {short id: {"key", "what", "kind", "day"}}: the tasks under messages
)
TASK_BUTTONS_KEEP = 400  # Telegram's 64 bytes of callback data hold the short id, not the key
TASK_ASKED = "task.asked"  # {task key: the morning the day message asked about it}: asked once
# why a change the app could not word was refused, for the AI
UNREADABLE = "the app could not read this change; nothing of it was made. Write it again, simpler"
TASK_CHANGE_DAYS = 31  # how far back a change block may say a task was done (a freezer lunch)
# A spoken turn from the app (POST /api/v1/chef): the message it becomes carries its id under this
# key, which no Telegram message has. Its answer is kept this long for the app to read.
SPOKEN = "_spoken"
SPOKEN_TTL = 3600
SPOKEN_MAX = 2000  # the longest thing anyone says in one go, as characters
# an id of several words, as the AI writes one in a text: «salmon-bake», «(salmon-bake)»
_RECIPE_ID = re.compile(
    r"(?P<open>\s*[(\[]`?)?(?<![\w/#-])(?P<id>[a-z0-9]+(?:-[a-z0-9]+)+)(?![\w-])(?P<close>`?[)\]])?"
)
SLOT_DISH = re.compile(r"([a-z0-9][a-z0-9-]*)\s+(\d{4}-\d{2}-\d{2})")  # a step's dish, its day
SLOT_SYSTEM = """Reminders set in a household's chat at different times, by different answers, go
out together as one message to the person who does them. They can repeat each other, contradict
each other, or count on something that did not happen. Write them again as one consistent message
from the state below, as it is now:
- every step once: two reminders that say the same step become one step; where they disagree, the
  state below wins, then what the chat said after the reminders were set, then the newest
  reminder (the highest id);
- where one food serves several things, say the amounts apart (for example: keep 2 green peppers,
  1 for X and 1 for Y, and cut the rest into strips); this is for food only;
- a step about a medication, a supplement or a dose is kept word for word with its amount, and is
  never dropped; never change, start or stop a dose;
- never cut, skip or shrink a meal or a portion, and never suggest eating less after a binge;
- leave out what the state or the chat contradicts: a dish no longer on that day's menu, food the
  pantry says ran out, a thaw or a defrost of food the chat says nobody froze;
- a step that counts on another (a soak, a thaw, a cooking session) nobody marked done is said
  with an if: "if you soaked the chickpeas last night, cook them; if not, ...";
- a reminder that says several things becomes one step for each; every step names the dishes of
  the menu it is about, and only those (the app links each to its recipe);
- short and plain, written to the person who does it, in the household's language ({locale}); no
  greeting and no links (the app adds the recipe links).
Answer with JSON only: {{"steps": [{{"text": "...", "ids": [the ids of the reminders this step
says], "dishes": ["<recipe id> <the date it is eaten, YYYY-MM-DD>", from the menu below; none when
the step is about no dish of it (freezing or storing food on its own)]}}], "dropped": [the ids of reminders none of whose step still holds]}}. One step per thing
to do, in the order they are done. Every id goes in a step or in dropped, never both."""

# (chat id, list) pairs: each list collects what the bot says in that chat while a spoken turn
# listens. A context variable, so only the task running that turn (and what it starts) is heard,
# never a typed command answered in the same chat at the same moment.
HEARING: ContextVar[tuple[tuple[int, list[str]], ...]] = ContextVar("hearing", default=())
# (chat id, list) pairs: each list gets an entry when something of a turn reaches that chat (a
# message, a file, a reaction), so a turn that showed nothing is known (bot.answer_scope all: SEEN)
SHOWN: ContextVar[tuple[tuple[int, list[bool]], ...]] = ContextVar("shown", default=())


@dataclass
class Item:
    """A message that called the bot, waiting for its answer or in one."""

    row: int  # its row in the chat log
    mid: int | None  # its Telegram message id (what the answer replies to)
    uid: int | None  # who sent it
    who: str | None  # their person id
    ts: float  # when it arrived (the bot's clock)
    # a tap on a reminder's "in the calendar": approves the turn's first ask when it adds the
    # event at that time {"by": user id, "at": epoch seconds, "used": bool}
    grant: dict | None = None
    # a photo or a file it carries, fetched when its turn starts {"file_id", "name", "mime", "size"}
    file: dict | None = None
    # the bot asked itself (a task not done): what the turn changes waits for a tap, even when it
    # runs as a private chat's person so that it sees only what they may see
    auto: bool = False
    # a turn the bot asked itself to review the week (the weekly review, the plan check's turn).
    # Answered alone it is not reviewed; with someone's message beside it, the review of that
    # answer counts the whole week (verifier.in_scope)
    review: bool = False
    # the bot's own turn that fixes what the review of a sent answer found: what it changes waits
    # for a tap, like an auto one. No answer to the bot's own turns is reviewed (one follow-up at
    # most, and none after an automatic turn)
    followup: bool = False
    # an edit of a message of the running turn: the answer written before it cannot stand (AGAIN)
    corrects: bool = False
    # a group message that neither mentions the bot nor replies to it, answered because
    # bot.answer_scope is "all": the AI may answer it with only a reaction, or with no words (SEEN)
    heard: bool = False
    # `mid` is a bot's message (no reaction goes on it): the question a button was tapped under,
    # the echo the bot posted of something said to the app, or another bot's message that called it
    bots_mid: bool = False
    # the provider's conversation took it before a restart (ask): what it answered then was
    # never seen here, so a later answer that covers it did not raise a plan's problems
    replayed: bool = False
    # the bot's own turn that fixes what a change left wrong (fix_quietly): a follow-up the chat
    # never hears of. Its change is made at once and what the app says of it goes to the AI only;
    # the chat sees words only when the AI needs a fact no one but the household knows
    silent: bool = False
    # how many quiet fixes came before this one in a row, each held by the check (FIX_TRIES)
    tries: int = 0


@dataclass
class Spoken:
    """Something said to the app, on its way through the household group (or, with no group or
    bot.voice_to_group off, the person's private chat with the bot)."""

    id: str
    person: str
    uid: int  # their Telegram user id
    text: str
    chat: int = 0  # where the turn happens: the group, or their private chat (0: uid)
    ts: float = field(default_factory=time.time)
    state: str = "thinking"  # then "done", or "failed" when nothing answered it
    answer: str = ""  # what the bot said, cleaned to be read out
    row: int | None = None  # its row in the chat log, once it is queued for an answer
    ready: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class Turn:
    """One answer being written for a chat."""

    chat: int
    items: list[Item]  # the messages it was started with
    pulled: list[Item] = field(default_factory=list)  # handed to it while it ran
    asks: list[str] = field(default_factory=list)  # keys of the provider's asks it posted
    closed: bool = False

    def rows(self) -> set[int]:
        return {i.row for i in [*self.items, *self.pulled]}

    def users(self) -> list[int]:
        return list(dict.fromkeys(i.uid for i in [*self.items, *self.pulled] if i.uid))

    def grants(self) -> list[dict]:
        return [i.grant for i in [*self.items, *self.pulled] if i.grant is not None]


class Bot:
    def __init__(self, state):
        self.state = state  # web.App: .data, .db, .today()
        cfg = state.data.settings.bot
        self.token = os.environ.get(cfg.token_env, "")
        self.username = ""
        self.offset = (state.db.get_kv(INBOX) or {}).get("offset", 0)
        # a group Telegram upgraded to a supergroup: {"from": old id, "to": new id}
        self.migration: dict | None = state.db.get_kv("bot.migrated_chat")
        self.ai = asyncio.Semaphore(1)  # one AI answer at a time, in arrival order
        self.usernames: dict[str, str] = {}  # person id -> Telegram username, from getChatMember
        self.tasks: set[asyncio.Task] = set()
        self.started = False
        self.bot_id = 0
        self.writing = asyncio.Lock()  # one settings change at a time
        self.debounce, self.voice_wait, self.clock = DEBOUNCE_S, VOICE_WAIT_S, time.monotonic
        # per chat: messages waiting for a turn. The provider's thread takes from it while a turn
        # runs (turn["incoming"]), so it is guarded by a thread lock, never held across an await
        self.queues: dict[int, list[Item]] = {}
        self.qlock = threading.Lock()
        self.driving: set[int] = set()  # chats with a loop running their turns
        # chat -> until when each note being transcribed holds the chat's turn (clock())
        self.voicing: dict[int, list[float]] = {}
        self.running: dict[int, Turn] = {}
        self.asks: dict[str, dict] = {}  # open asks of the provider, by key
        self.resting: dict[int, float] = {}  # chat -> clock() its answer waits for (busy provider)
        self.again: set[int] = set()  # chats whose next turn rewrites an answer that was not sent
        # chats whose next turn writes again an answer whose change was not made, with the reason
        self.unmade: dict[int, str] = {}
        # and what that answer said was done of a step, which was recorded all the same
        self.recorded: dict[int, dict[str, str]] = {}
        # bot.answer_scope all: the people's messages of a turn that failed before anything reached
        # the chat; they join the chat's next turn, so its answer covers them (hold)
        self.held: dict[int, list[Item]] = {}
        # per chat: the turns tried for held lines since the last that did not fail (retry_held),
        # the rows such a turn retried (a failure says nothing of them again), and the waiting tries
        self.retries: dict[int, int] = {}
        self.retried: set[int] = set()
        self.retrying: dict[int, asyncio.Task] = {}
        # per chat: message id -> the bot's reaction on it (sent or on its way), oldest first, so
        # SEEN goes once; and the tasks putting SEEN on at the start of a turn (eye), which
        # end-of-turn reactions wait for, so a SEEN that lands late never replaces their own
        self.reacts: dict[int, dict[int, str]] = {}
        self.eyeing: dict[int, set[asyncio.Task]] = {}
        self.told_busy: set[int] = set()  # chats told of the wait, until an answer goes out
        # quiet turns queued in a chat since a person last wrote there (FIX_TRIES bounds them all)
        self.quiet_runs: dict[int, int] = {}
        # chats whose running turn handed what held its change to a quiet fix (pre_check)
        self.handed: set[int] = set()
        self.client: httpx.AsyncClient | None = None  # the running loop's, for the app's turns
        self.spoken: dict[str, Spoken] = {}  # what was said to the app, by turn id
        self.spoken_rows: dict[int, str] = {}  # chat log row -> the spoken turn it is
        self.stickers: dict = {}  # the settings' sticker set, read once ({"name", "set"})
        self.planned_at: float | None = None  # clock() of the last plan check started
        self.checking = False  # a plan check runs
        self.announce_since: dict[str, float] = {}  # a new plan -> clock() its announcement waits
        # slot (_slot_key) -> the states (slot_from) a rewrite was tried from, once each
        self.slot_tried: dict[str, list[str]] = {}
        self.preparing = False  # prepare_slots runs
        # per chat: answers sent and not reviewed yet (verify_later), and chats a review runs for
        self.unchecked: dict[int, list[dict]] = {}
        self.verifying: set[int] = set()
        # a change's key -> whether its yes made it (False: a no, or it failed), for the review
        self.settled: dict[str, bool] = {}

    # ------------------------------------------------------------- plumbing
    @property
    def data(self):
        return self.state.data

    @property
    def t(self) -> Translator:
        return Translator(self.data.locale)

    @property
    def direct(self) -> bool:
        """bot.ask_first is off: a change is made and a reminder set at once, never offered for a
        tap; the same checks still refuse what may not be made."""
        return not self.data.settings.bot.ask_first

    def tt(self, key: str, **kw) -> str:
        """An automatic turn's text: its `_direct` wording when nothing waits for a tap."""
        return self.t(f"{key}_direct" if self.direct else key, **kw)

    async def call(
        self,
        client: httpx.AsyncClient,
        method: str,
        _tries: int = 0,
        _files=None,
        _dropped: bool = False,
        **params,
    ):
        """One Bot API call. `_files` ({field: (name, bytes, mime)}) sends it as multipart, the
        other params as form fields (non-strings as JSON)."""
        try:
            if _files:
                form = {
                    k: v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
                    for k, v in params.items()
                    if v is not None
                }
                r = await client.post(
                    API.format(token=self.token, method=method), data=form, files=_files, timeout=70
                )
            else:
                r = await client.post(
                    API.format(token=self.token, method=method), json=params, timeout=70
                )
            body = r.json()
        except httpx.ConnectError as e:
            # The request never reached Telegram, so sending it again cannot post it twice.
            if method != "getUpdates" and _tries < 2:
                await asyncio.sleep(2 * (_tries + 1))
                return await self.call(
                    client, method, _tries + 1, _files, _dropped=_dropped, **params
                )
            raise TelegramError(method, safe(e)) from None
        except httpx.RemoteProtocolError as e:
            # Telegram closed the connection without an answer, almost always a kept-alive one it had
            # already dropped, so it never read the request. Once more on a new connection: a rare
            # double post beats an answer lost behind "something failed".
            if method != "getUpdates" and not _dropped:
                return await self.call(client, method, _tries, _files, _dropped=True, **params)
            raise TelegramError(method, safe(e)) from None
        except (httpx.HTTPError, ValueError) as e:
            raise TelegramError(method, safe(e)) from None
        if body.get("ok"):
            return body["result"]
        err = TelegramError(
            method, body.get("description", ""), body.get("error_code"), body.get("parameters")
        )
        if err.code == 429 and method != "getUpdates" and _tries < 2:  # flood control: wait as told
            await asyncio.sleep(min(int(err.params.get("retry_after", 5)), 60))
            return await self.call(client, method, _tries + 1, _files, _dropped=_dropped, **params)
        raise err

    async def download(self, client, file_id: str) -> tuple[bytes, str]:
        """A file Telegram holds for the bot, FILE_MAX at most, with its path on Telegram's side."""
        f = await self.call(client, "getFile", file_id=file_id)
        if (f.get("file_size") or 0) > FILE_MAX:
            raise TelegramError("getFile", "file is too big", 413)
        url = f"https://api.telegram.org/file/bot{self.token}/{f['file_path']}"
        try:
            r = await client.get(url, timeout=120)
            r.raise_for_status()
        except httpx.HTTPError as e:
            raise TelegramError("getFile download", safe(e)) from None
        return r.content, f["file_path"]

    async def transcribe(self, client, voice: dict) -> str:
        audio, path = await self.download(client, voice["file_id"])
        name = path.rsplit("/", 1)[-1] or "voice.ogg"
        return await asyncio.wait_for(
            llm.transcribe(self.data, audio, name),
            timeout=self.data.settings.transcription.timeout_s,
        )

    async def send(
        self,
        client,
        chat_id: int,
        text: str,
        reply_to: int | None = None,
        record: bool = True,
        markdown: bool = False,
        who: str | None = None,
        ids: list[int] | None = None,
        buttons: list[list[tuple[str, str]]] | None = None,
        spoken: str | None = None,
    ) -> int | None:
        """markdown: the text is the AI's Markdown, sent as Telegram HTML; a chunk Telegram refuses
        to parse goes again as plain text. Returns the id of the last message sent; `ids` collects
        the id of every piece. buttons: rows of (label, callback data), under the last piece.
        spoken: what a spoken turn listening in this chat hears instead of `text` ("" for
        nothing). A partial send keeps only the delivered chunks and still raises the error."""
        sent = None
        chunks = render.split(text) if markdown else list(_chunks(text))
        delivered = []
        try:
            for n, chunk in enumerate(chunks):
                params = {"chat_id": chat_id, "disable_web_page_preview": True}
                if buttons and n == len(chunks) - 1:
                    params["reply_markup"] = keyboard(buttons)
                if reply_to:
                    params["reply_parameters"] = {
                        "message_id": reply_to,
                        "allow_sending_without_reply": True,
                    }
                sent = await self._send_chunk(client, chunk, markdown, params)
                delivered.append(chunk)
                if ids is not None and isinstance(sent, dict) and sent.get("message_id"):
                    ids.append(sent["message_id"])
        except TelegramError as e:
            e.partly_sent = bool(delivered)
            e.rest = "\n".join(chunks[len(delivered) :])
            raise
        finally:
            if delivered:
                _show(chat_id)
            if delivered or not chunks:
                complete = len(delivered) == len(chunks)
                received = text if complete else ("\n\n" if markdown else "\n").join(delivered)
                if record:
                    self.state.db.add_chat(chat_id, "assistant", who, received, truncate=complete)
                heard = spoken if complete and spoken is not None else received
                for chat, ears in HEARING.get():
                    if chat == chat_id and heard and spoken != "":
                        ears.append(heard)
        return sent.get("message_id") if isinstance(sent, dict) else None

    async def _send_chunk(self, client, chunk: str, markdown: bool, params: dict):
        if markdown:
            try:
                return await self.call(
                    client, "sendMessage", text=to_html(chunk), parse_mode="HTML", **params
                )
            except TelegramError as e:
                if e.code != 400:
                    raise
                log.info("Telegram refused the formatting, sending plain text")
        if render.has_link(chunk):
            try:
                return await self.call(
                    client,
                    "sendMessage",
                    text=render.links_html(chunk),
                    parse_mode="HTML",
                    **params,
                )
            except TelegramError as e:
                if e.code != 400:
                    raise
                log.info("Telegram refused the links, sending plain text")
        return await self.call(client, "sendMessage", text=chunk, **params)

    async def _send_notice(
        self, client, chat_id: int, text: str, keep: dict | None = None, **kwargs
    ) -> bool:
        """A notice retried by its caller. A partial send settles it and returns False; keep: a
        reminder, whose undelivered rest waits for the next tick (send_rest) with these fields."""
        try:
            await self.send(client, chat_id, text, **kwargs)
        except TelegramError as e:
            if not e.partly_sent:
                raise
            log.warning("Telegram only accepted part of a notice: %s", safe(e))
            if keep is not None:
                rest = {**keep, "chat": chat_id, "text": e.rest, "buttons": kwargs.get("buttons")}
                waiting = self.state.db.get_kv(REST) or []
                self.state.db.set_kv(REST, [*waiting, {**rest, "ts": time.time()}])
            return False
        return True

    async def send_rest(self, client) -> None:
        """What Telegram did not take of a long reminder, with its buttons: the part that arrived
        is not said again. The steps a morning message asks about count as asked once it is there.
        Given up after REST_TTL, or when the chat is gone."""
        db = self.state.db
        for x in db.get_kv(REST) or []:
            again, arrived = [], False
            try:
                if time.time() - x["ts"] <= REST_TTL:
                    await self.send(client, x["chat"], x["text"], buttons=x["buttons"])
                    arrived = True
            except TelegramError as e:
                if e.partly_sent:
                    again = [{**x, "text": e.rest}]
                elif e.code not in (400, 403):
                    raise
            db.set_kv(REST, [*again, *(y for y in db.get_kv(REST) or [] if y != x)] or None)
            if arrived and x.get("asked"):
                day = dt.date.fromisoformat(x["day"])
                fresh = [y for y in self.unanswered(day) if y.key in x["asked"]]
                await self.asked(client, x["chat"], fresh, day)

    def quiet(self, chat_id: int, text: str) -> None:
        """A line the chat never reads (a reminder set, moved or cancelled): kept in the chat's
        history so the AI knows, and heard by a spoken turn listening in that chat, whose person
        asked and would otherwise hear nothing back."""
        self.state.db.add_chat(chat_id, "assistant", None, text)
        for chat, ears in HEARING.get():
            if chat == chat_id:
                ears.append(text)

    async def announce_version(self, client) -> None:
        """A new version says so once: privately to each admin, or in the group when no admin can
        be written to. The version is kept only once a message went out, so a failed send retries
        at the next start; a restart on the same version says nothing."""
        before = self.state.db.get_kv(ANNOUNCED)
        if not __version__ or before == __version__:
            return
        t = self.t
        text = (
            t("bot_upgraded", version=__version__, previous=before)
            if before
            else t("bot_upgraded_first", version=__version__)
        )
        cfg = self.data.settings.bot
        targets = [cfg.people[p] for p in cfg.admins if p in cfg.people]
        sent = False
        for uid in targets:
            try:
                await self._send_notice(client, uid, text, record=False)
                sent = True
            except Exception as e:  # noqa: BLE001  an admin who never opened a private chat
                log.info("could not tell admin about the new version: %s", safe(e))
        if not sent and self.chat_id is not None:
            try:
                await self._send_notice(client, self.chat_id, text, record=False)
                sent = True
            except Exception as e:  # noqa: BLE001  the next start tries again
                log.warning("could not announce the new version: %s", safe(e))
        if sent:
            self.state.db.set_kv(ANNOUNCED, __version__)

    @property
    def chat_id(self) -> int | None:
        configured = self.data.settings.bot.chat_id
        m = self.migration
        if isinstance(m, dict) and configured == m.get("from"):
            return m["to"]  # only while settings still name the old group
        return configured

    def mention(self, pid: str) -> str:
        """How the bot names a person it addresses: their @handle, so Telegram notifies them;
        the plain name when they have none."""
        for handle in (self.data.settings.bot.handles.get(pid), self.usernames.get(pid)):
            name = (handle or "").strip().removeprefix("@")
            if USERNAME.fullmatch(name):  # a typo in settings never replaces a working handle
                return f"@{name}"
        return self.data.household.person(pid).name

    async def learn_usernames(self, client) -> None:
        """Look up each person's Telegram username once at start (group first, then their own chat)."""
        for pid, uid in self.data.settings.bot.people.items():
            for chat in (self.chat_id, uid):
                if chat is None:
                    continue
                try:
                    m = await self.call(client, "getChatMember", chat_id=chat, user_id=uid)
                    username = (m.get("user") or {}).get("username")
                except (TelegramError, KeyError, AttributeError, TypeError) as e:
                    log.info("username lookup failed: %s", safe(e))
                    continue
                if username:
                    self.usernames[pid] = username
                break

    def person_of(self, user_id: int) -> str | None:
        for pid, uid in self.data.settings.bot.people.items():
            if uid == user_id:
                return pid
        return None

    def allowed(self, chat: dict, user_id: int) -> bool:
        """Private chats with household members, and the household group. In the group only household
        members are answered unless bot.group_open is set."""
        cfg = self.data.settings.bot
        member = user_id in cfg.people.values()
        if chat.get("type") == "private":
            return member and cfg.private_chats
        if self.chat_id is None or chat["id"] != self.chat_id:
            return False
        return member or cfg.group_open

    def url(self, path: str) -> str:
        base = self.data.settings.base_url.rstrip("/")
        return f"{base}{path}" if base else path

    def link(self, label: str, path: str) -> str:
        """A page of the app as words to tap: `[label](address)`, sent as a link. Without a
        public address there is nothing to tap: the words alone."""
        url = self.url(path)
        if not url.startswith(("http://", "https://")):
            return label
        return f"[{label.replace('[', '(').replace(']', ')')}]({url})"

    # ------------------------------------------------------------- loops
    async def run(self) -> None:
        """Keep the bot alive: any failure restarts it after a growing pause, never ends it."""
        if not self.token:
            log.warning("bot enabled but %s is empty", self.data.settings.bot.token_env)
            return
        backoff = 5
        while True:
            try:
                async with httpx.AsyncClient() as client:
                    self.client = client
                    await self.call(
                        client, "deleteWebhook"
                    )  # polling and a webhook exclude each other
                    me = await self.call(client, "getMe")
                    self.username = me.get("username", "")
                    self.bot_id = me.get("id", 0)
                    if self.data.settings.bot.sync_profile:
                        await self.sync_profile(client)
                    await self.learn_usernames(client)
                    await self.check_group(client, me)
                    if not self.started:  # once per process: a loop restart cuts nothing off
                        if self.state.db.get_kv(tasklist.SINCE) is None:  # tasks.py: SINCE
                            self.state.db.set_kv(tasklist.SINCE, self.state.today().isoformat())
                        await self.announce_version(client)
                        await self.interrupted(client)
                        await self.resume(client)
                        self.started = True  # only now: a failed resume runs again on the retry
                    log.warning("bot @%s up", self.username)
                    backoff = 5
                    loops = [
                        asyncio.create_task(self.poll(client)),
                        asyncio.create_task(self.reminders(client)),
                    ]
                    try:
                        done, _ = await asyncio.wait(loops, return_when=asyncio.FIRST_EXCEPTION)
                        for task in done:
                            task.result()  # re-raise what stopped it
                    finally:
                        for task in loops:  # never leave a loop running on a closed client
                            task.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("bot stopped (%s); restarting in %ss", safe(e), backoff)
            finally:
                self.client = None  # closed: the app's turns wait for the next one (api.chef)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300)

    async def poll(self, client) -> None:
        while True:
            try:
                updates = await self.call(
                    client,
                    "getUpdates",
                    offset=self.offset,
                    timeout=50,
                    allowed_updates=["message", "edited_message", "callback_query"],
                )
            except TelegramError as e:
                if e.code == 409:
                    log.warning("another instance is polling this bot token; waiting")
                    await asyncio.sleep(30)
                elif e.code == 401:
                    raise
                else:
                    log.warning("getUpdates failed: %s", e)
                    await asyncio.sleep(10)
                continue
            for u in updates:
                msg = u.get("message")
                kept = bool(msg) and _for_handle(msg)
                # stored before Telegram is told it arrived (the next getUpdates), in one write;
                # a failed write leaves the offset where it was, so the update comes again
                self.inbox(add=msg if kept else None, offset=u["update_id"] + 1)
                if u.get("edited_message") or u.get("callback_query"):
                    work = (
                        self.edited(client, u["edited_message"])
                        if u.get("edited_message")
                        else self.tapped(client, u["callback_query"])
                    )
                    task = asyncio.create_task(self.quietly(work))
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)
                    continue
                if not msg:
                    continue
                if msg.get("migrate_to_chat_id") and msg["chat"]["id"] == self.chat_id:
                    self.migration = {"from": msg["chat"]["id"], "to": msg["migrate_to_chat_id"]}
                    self.state.db.set_kv("bot.migrated_chat", self.migration)
                    log.warning("the group became %s: set bot.chat_id to it", self.migration["to"])
                    continue
                if _for_handle(msg):
                    task = asyncio.create_task(self.guarded(client, msg))
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)

    async def guarded(self, client, msg: dict) -> None:
        """One message in its own task, so a slow AI never blocks the next command."""
        # no overall limit: the AI and transcription calls carry their own, and waiting in line
        # for the one AI slot must not count against an answer
        try:
            await self.handle(client, msg)
        except Exception as e:  # noqa: BLE001
            self.inbox(done=msg)
            log.warning("handling a message failed: %s", safe(e))
            try:
                await self.send(client, msg["chat"]["id"], self.t("bot_error"), record=False)
            except Exception as e2:  # noqa: BLE001  the reply is best effort
                log.warning("could not send the error reply: %s", safe(e2))
        else:
            self.inbox(done=msg)

    def spawn(self, work) -> None:
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def resume(self, client) -> None:
        """Once at start: what the last process left goes on. Each chat's queued messages (still
        waiting, or taken by a turn that never ended) get a turn, and each message Telegram handed
        over that the bot never took is handled again."""
        queued = self.state.db.get_kv(QUEUED) or {}
        inbox = (self.state.db.get_kv(INBOX) or {}).get("messages") or []
        # a stop between queueing a message and dropping it from the inbox leaves it in both
        taken = {(int(k), x.get("mid")) for k, kept in queued.items() for x in kept}
        twice = [m for m in inbox if (m["chat"]["id"], m.get("message_id")) in taken]
        for msg in twice:
            self.inbox(done=msg)
        inbox = [m for m in inbox if m not in twice]
        with self.qlock:
            for key, kept in queued.items():
                items = [
                    Item(
                        x["row"],
                        x.get("mid"),
                        x.get("uid"),
                        x.get("who"),
                        self.clock(),
                        x.get("grant"),
                        x.get("file"),
                        bool(x.get("auto")),
                        bool(x.get("review")),
                        bool(x.get("followup")),
                        heard=bool(x.get("heard")),
                        bots_mid=bool(x.get("bots_mid")),
                        silent=bool(x.get("silent")),
                        tries=int(x.get("tries") or 0),
                    )
                    for x in kept
                ]
                self.queues[int(key)] = [*items, *self.queues.get(int(key), [])]
        self.plan_adopt(queued)
        for key in queued:
            self.spawn(self.drive(client, int(key)))
        for msg in inbox:
            self.spawn(self.guarded(client, msg))
        if queued or inbox:
            log.warning("resumed: chats=%d messages=%d", len(queued), len(inbox))

    def inbox(
        self, add: dict | None = None, done: dict | None = None, offset: int | None = None
    ) -> None:
        """INBOX: store the next `offset`, with `add` (the message Telegram just handed over), in
        one write, and move `self.offset` once it is stored; or drop `done`, a message the bot has
        taken (queued, answered or ignored)."""
        db = self.state.db
        messages = (db.get_kv(INBOX) or {}).get("messages") or []
        if add is not None:
            messages.append(add)
        if done is not None:
            key = (done["chat"]["id"], done.get("message_id"))
            left = [m for m in messages if (m["chat"]["id"], m.get("message_id")) != key]
            if len(left) == len(messages):
                return
            messages = left
        db.set_kv(
            INBOX, {"offset": offset if offset is not None else self.offset, "messages": messages}
        )
        if offset is not None:
            self.offset = offset

    def queued(self, chat_id: int, add: Item | None = None) -> None:
        """QUEUED for one chat: with `add`, one more message to answer; without, what is left once
        a turn ended or /nuevo emptied the queue, which is what the chat's queue still holds (a
        message handed to the turn and not covered went back to it). Called with `qlock` held."""
        db, key = self.state.db, str(chat_id)
        every = db.get_kv(QUEUED) or {}
        kept = every.get(key) or []
        if add is not None:
            kept.append(
                {
                    "row": add.row,
                    "mid": add.mid,
                    "uid": add.uid,
                    "who": add.who,
                    "grant": add.grant,
                    "file": add.file,
                    "auto": add.auto,
                    "review": add.review,
                    "followup": add.followup,
                    "heard": add.heard,
                    "bots_mid": add.bots_mid,
                    "silent": add.silent,
                    "tries": add.tries,
                }
            )
        else:  # what a failed turn held stays too: a restart answers it (resume)
            left = {i.row for i in [*(self.queues.get(chat_id) or []), *self.held.get(chat_id, [])]}
            kept = [x for x in kept if x["row"] in left]
        if kept:
            every[key] = kept
        else:
            every.pop(key, None)
        db.set_kv(QUEUED, every or None)

    async def quietly(self, work) -> None:
        """An edit or a tap in its own task; a failure is logged, never posted."""
        try:
            await work
        except Exception as e:  # noqa: BLE001
            log.warning("handling an edit or a tap failed: %s", safe(e))

    async def reminders(self, client) -> None:
        while True:
            try:
                await self.accept_waiting(client)
            except Exception as e:  # noqa: BLE001
                log.warning("accepting what waited failed: %s", safe(e))
            try:
                await self.send_rest(client)
            except Exception as e:  # noqa: BLE001
                log.warning("sending the rest of a reminder failed: %s", safe(e))
            try:
                await self.tick_reminders(client)
            except Exception as e:  # noqa: BLE001
                log.warning("reminder tick failed: %s", safe(e))
            try:
                await self.tick_announce(client)
            except Exception as e:  # noqa: BLE001
                log.warning("new menu announcement failed: %s", safe(e))
            try:
                await self.tick_once(client)
            except Exception as e:  # noqa: BLE001
                log.warning("one-off reminder tick failed: %s", safe(e))
            self.start_prepare()
            try:
                await self.tick_checkup(client)
            except Exception as e:  # noqa: BLE001
                log.warning("morning checkup failed: %s", safe(e))
            try:
                self.tick_plan()
                await self.raise_plan(client)
            except Exception as e:  # noqa: BLE001
                log.warning("plan check failed: %s", safe(e))
            try:
                await self.expire_asks(client)
                await self.expire_offers(client)
            except Exception as e:  # noqa: BLE001
                log.warning("ask expiry failed: %s", safe(e))
            await asyncio.sleep(30)

    # ------------------------------------------------------------- messages
    def mentioned(self, text: str) -> bool:
        """The text mentions the bot's @handle. Nothing else in a group message calls it."""
        if not self.username:
            return False
        return bool(re.search(rf"@{re.escape(self.username)}\b", text, re.IGNORECASE))

    def replied(self, msg: dict) -> bool:
        """The message replies to one of the bot's own."""
        sender = (msg.get("reply_to_message") or {}).get("from") or {}
        if self.bot_id and sender.get("id") == self.bot_id:
            return True
        return bool(self.username) and sender.get("username") == self.username

    def reply_tag(self, msg: dict) -> str:
        """What a reply points at, in front of its text: "(replying to luis's photo of <UTC
        time>) ", so the AI can find an older message it cannot see. The time, not the message id:
        an id the bot sees may not match the same message elsewhere. Nothing for a reply to the
        bot's own message, which the AI already has."""
        to = msg.get("reply_to_message")
        if not isinstance(to, dict) or self.replied(msg) or to.get("forum_topic_created"):
            return ""
        sender = to.get("from") or {}
        who = (
            self.person_of(sender.get("id", 0))
            or sender.get("first_name")
            or (to.get("sender_chat") or {}).get("title")
            or "someone"
        )
        kind = next((k for k in REPLY_KINDS if to.get(k)), "message")
        when = to.get("date")
        at = (
            f" of {dt.datetime.fromtimestamp(when, dt.UTC).isoformat()}"
            if isinstance(when, int)
            else ""
        )
        return f"(replying to {who}'s {REPLY_KINDS.get(kind, kind)}{at}) "

    async def handle(self, client, msg: dict) -> None:
        chat, user = msg["chat"], msg.get("from", {})
        private = chat.get("type") == "private"
        cfg = self.data.settings.bot
        voice = msg.get("voice") or msg.get("audio")
        if voice and not msg.get("text"):
            if not self.allowed(chat, user.get("id", 0)) or not cfg.voice:
                return
            # a voice note always calls the bot, in the group too: it cannot mention or reply by itself.
            # While it is transcribed, the chat's next turn waits for it (hold_for), so a burst of
            # notes, or a note and a text, gets one answer.
            until = self.clock() + self.hold_for(voice)
            notes = self.voicing.setdefault(chat["id"], [])
            notes.append(until)
            try:
                try:
                    text = await self.transcribe(client, voice)
                except Exception as e:  # noqa: BLE001
                    log.warning("transcription failed: %s", safe(e))
                    await self.send(
                        client,
                        chat["id"],
                        self.t("bot_voice_failed"),
                        msg["message_id"],
                        record=False,
                    )
                    return
                who = self.person_of(user.get("id", 0))
                await self.send(client, chat["id"], f"🎤 {text}", msg["message_id"], record=False)
                tagged = f"{self.reply_tag(msg)}🎤 {text}"
                self.take(chat["id"], user, who, msg, tagged, asked=True)
                self.inbox(done=msg)  # queued now: QUEUED keeps it from here
            finally:
                notes.remove(until)
                if not notes:
                    self.voicing.pop(chat["id"], None)
            await self.drive(client, chat["id"])
            return
        if any(msg.get(k) for k in FILE_KEYS) and not msg.get("text"):
            await self.on_file(client, msg)
            return
        text = msg["text"].strip()
        if text.startswith("/chatid"):  # setup: household members only, nothing stored
            if user.get("id") in cfg.people.values():
                await self.send(
                    client, chat["id"], self.t("bot_chat_id", id=chat["id"]), record=False
                )
            return
        if not self.allowed(chat, user.get("id", 0)):
            log.info(
                "ignored chat %s (%s) from user %s", chat["id"], chat.get("type"), user.get("id")
            )
            return
        who = self.person_of(user.get("id", 0))
        if await self.answer_pending(client, chat["id"], user, msg, text):
            return
        if text.startswith("/"):
            cmd, _, arg = text[1:].partition(" ")
            cmd = cmd.split("@")[0].lower()
            handler = COMMANDS.get(cmd)
            if handler:
                reply = await getattr(self, f"cmd_{handler}")(who, arg.strip(), user, chat)
                reply, rows = reply if isinstance(reply, tuple) else (reply, None)
                await self.send(
                    client,
                    chat["id"],
                    reply,
                    msg["message_id"],
                    record=handler != "new",
                    buttons=rows,
                )
            return
        asked = private or self.mentioned(text) or self.replied(msg) or SPOKEN in msg
        # bot.answer_scope all: a group message without a mention starts a turn too, still logged
        # as not addressed, so the AI sees it marked "[no mention]"
        # a bare yes or no to an offer waiting for this person keeps its own handling: without a
        # mention it is not the answer (answer_pending), and stays context only, as before
        heard = (
            not asked and self.hears(chat, user) and not self.bare_answer(chat["id"], user, text)
        )
        if asked or heard or "all" in (cfg.history_scope, cfg.answer_scope):
            self.take(chat["id"], user, who, msg, self.reply_tag(msg) + text, asked, heard=heard)
            self.inbox(done=msg)  # logged, and queued when called: QUEUED keeps it from here
        if asked or heard:
            await self.drive(client, chat["id"])

    def bare_answer(self, chat_id: int, user: dict, text: str) -> bool:
        """The message is only a yes or a no, and something waits for this person's answer."""
        if not any(
            user.get("id") in (by if isinstance(by := i.get("by"), list) else [by])
            for i in self.pending(chat_id)
        ):
            return False
        words = re.sub(r"[^\w\s]", " ", text.lower()).split()
        answers = set(self.t.raw("change_yes_words") or []) | set(
            self.t.raw("change_no_words") or []
        )
        return bool(words) and set(words) <= answers

    def hears(self, chat: dict, user: dict) -> bool:
        """bot.answer_scope all: a group message that does not call the bot is answered too, when a
        person the bot would answer wrote it (the caller checked allowed()); never one of a bot."""
        return (
            chat.get("type") != "private"
            and self.data.settings.bot.answer_scope == "all"
            and not user.get("is_bot")
            and not (self.bot_id and user.get("id") == self.bot_id)
        )

    async def on_file(self, client, msg: dict) -> None:
        """A photo, a video, a GIF, a video note, a sticker or any file. Like a voice note it always
        calls the bot,
        in the group too; its caption is the message. It is queued with its file id, and its bytes
        are fetched when its turn starts (fetch_files)."""
        chat, user = msg["chat"], msg.get("from", {})
        if not self.allowed(chat, user.get("id", 0)):
            return
        mid = msg.get("message_id")

        async def note(key: str) -> None:
            await self.send(client, chat["id"], self.t(key), mid, record=False)

        if not llm.sees_files(self.data):
            await note("bot_file_unseen")
            return
        if msg.get("photo"):
            sizes = [s for s in msg["photo"] if isinstance(s, dict) and s.get("file_id")]
            if not sizes:
                return
            big = max(sizes, key=lambda s: (s.get("file_size") or 0, s.get("width") or 0))
            label, mime, name = "photo", "image/jpeg", "photo.jpg"
            file_id, size = big["file_id"], big.get("file_size")
        else:
            kind = next(k for k in FILE_KEYS if msg.get(k))
            media = msg[kind]
            if not isinstance(media, dict) or not media.get("file_id"):
                return
            mime, name = _media(kind, media)
            label = "file" if kind == "document" else kind.replace("_", " ")
            file_id, size = media["file_id"], media.get("file_size")
        if isinstance(size, int) and size > FILE_MAX:
            await note("bot_file_too_big")
            return
        file = {"file_id": file_id, "name": f"inbox/{mid}-{name}", "mime": mime, "size": size}
        caption = (msg.get("caption") or "").strip()
        text = f"{self.reply_tag(msg)}[{label}: {file['name']}] {caption}".rstrip()
        who = self.person_of(user.get("id", 0))
        self.take(chat["id"], user, who, msg, text, asked=True, file=file)
        self.inbox(done=msg)  # queued now: QUEUED keeps it from here
        await self.drive(client, chat["id"])

    async def fetch_files(self, client, chat_id: int, items: list[Item]) -> list[dict]:
        """The photos and files of a turn's messages, as turn["attachments"]: FILE_MAX each and
        TURN_FILES_MAX in all. One that cannot be fetched or does not fit gets a note under its
        message, and the message still goes without it."""
        out, total = [], 0
        for i in items:
            if not i.file:
                continue
            try:
                data, _ = await self.download(client, i.file["file_id"])
            except TelegramError as e:
                log.warning("file not fetched: %s", safe(e))
                big = e.code == 413 or "too big" in str(e).lower()
                key = "bot_file_too_big" if big else "bot_file_failed"
                await self.send(client, chat_id, self.t(key), i.mid, record=False)
                continue
            if len(data) > FILE_MAX or total + len(data) > TURN_FILES_MAX:
                await self.send(client, chat_id, self.t("bot_file_too_big"), i.mid, record=False)
                continue
            total += len(data)
            out.append(
                {"name": i.file["name"], "mime": i.file["mime"], "data": data, "from": i.who}
            )
        return out

    def take(
        self,
        chat_id: int,
        user: dict,
        who,
        msg: dict | None,
        text: str,
        asked: bool,
        log_mid: bool = True,
        grant: dict | None = None,
        file: dict | None = None,
        auto: bool = False,
        review: bool = False,
        followup: bool = False,
        corrects: bool = False,
        heard: bool = False,
        tapped: bool = False,
        silent: bool = False,
        tries: int = 0,
    ) -> int:
        """Log a message and, when it calls the bot, queue it for the chat's next turn (or the
        running one). No await in here: a turn that starts reads the log and the queue together.
        log_mid False: the answer replies to msg, but the log row is not that message (an edit's
        correction), so an edit of msg still finds msg's own row. A spoken turn from the app is
        marked "[voice]" for the AI, which then answers for the ear (context.WHO). A follow-up is
        logged under its own name (user's first_name), never as the person it acts for. heard: a
        group message that did not call the bot, queued anyway (bot.answer_scope all) and logged as
        not addressed. tapped: a button's tap, msg being the bot's message it was under. A queued
        message gets SEEN at once (eye), however long it then waits for its turn."""
        spoken = self.spoken.get((msg or {}).get(SPOKEN) or "")
        if spoken is not None:
            text = f"[voice] {text}"
        row = self.state.db.add_chat(
            chat_id,
            "user",
            (None if followup else who) or user.get("first_name"),
            text,
            mid=(msg or {}).get("message_id") if log_mid else None,
            asked=asked,
        )
        if asked or heard:
            if spoken is not None:
                spoken.row = row
                self.spoken_rows[row] = spoken.id
            mid = (msg or {}).get("message_id")
            item = Item(
                row, mid, user.get("id"), who, self.clock(), grant, file, auto, review, followup
            )
            item.corrects = corrects
            item.heard = heard and not asked
            item.silent = silent
            item.tries = tries
            if silent:
                key = QUIET_ROWS.format(chat_id)
                kept = [*(self.state.db.get_kv(key) or []), row][-QUIET_ROWS_KEEP:]
                self.state.db.set_kv(key, kept)
            if not (auto or review or followup):  # a person wrote: quiet fixes may run again
                self.quiet_runs.pop(chat_id, None)
            # an anonymous admin writes as Telegram's placeholder bot, with the group as sender_chat:
            # a person all the same
            from_bot = bool(user.get("is_bot")) and not (msg or {}).get("sender_chat")
            item.bots_mid = tapped or spoken is not None or from_bot
            with self.qlock:
                self.queues.setdefault(chat_id, []).append(item)
                self.queued(chat_id, add=item)
            # a turn will answer it: seen now, before it waits behind any turn of any chat
            self.eye(self.client, chat_id, [item])
        return row

    async def drive(self, client, chat_id: int) -> None:
        """Run the chat's turns until its queue is empty. One loop per chat: a message that arrives
        while it runs only joins the queue, and the loop (or the running turn) takes it."""
        if chat_id in self.driving:
            return
        self.driving.add(chat_id)
        try:
            while True:
                if self.resting.get(chat_id, 0) > self.clock():
                    # the provider is busy: wake() runs the chat's turn when it is back. A person
                    # who wrote meanwhile hears of the wait once (a bot's own turn told no one)
                    with self.qlock:
                        asked = [i for i in self.queues.get(chat_id, []) if not _nobody_asked([i])]
                    if asked:
                        left = self.resting[chat_id] - self.clock()
                        await self.busy_notice(client, chat_id, asked, left)
                    return
                await self.settle(chat_id)
                async with self.ai:
                    with self.qlock:
                        # in the order the messages came: a turn reads the chat up to its newest
                        # row and the conversation then counts every row before it as taken, so
                        # a turn that ran ahead of an older message would leave it unanswered
                        items = sorted(self.queues.pop(chat_id, []), key=lambda i: i.row)
                        # a quiet fix never shares a turn: beside anyone's message, it would be
                        # answered as theirs, out loud. A turn takes the leading run of one kind;
                        # the rest stays queued for the next turn
                        cut = next(
                            (n for n, i in enumerate(items) if i.silent != items[0].silent),
                            len(items),
                        )
                        if cut < len(items):
                            self.queues[chat_id] = [*items[cut:], *self.queues.get(chat_id, [])]
                            items = items[:cut]
                        # a failed turn's people's lines (bot.answer_scope all) older than a quiet
                        # fix go first, in a turn of their own: the fix would read them as taken
                        held = self.held.get(chat_id, [])
                        if items and items[0].silent and any(h.row < items[0].row for h in held):
                            self.queues[chat_id] = [*items, *self.queues.get(chat_id, [])]
                            items = self.held.pop(chat_id)
                        later = [i.row for i in self.queues.get(chat_id, []) if i.silent]
                    if not items:
                        return
                    # what a failed turn held (bot.answer_scope all) goes with this one, first;
                    # never with a turn only the bot asked itself (it stays automatic)
                    if not all(i.auto or i.review or i.followup for i in items):
                        rows_in = {i.row for i in items}
                        held = [i for i in self.held.pop(chat_id, []) if i.row not in rows_in]
                        items = [*held, *items]
                    # read with the queue, before any await: a later message goes to the turn
                    # through incoming(), never in both
                    rows = self.state.db.chat_rows(
                        chat_id, self.data.settings.bot.history, self.data.settings.bot.history_days
                    )
                    rows = _rows_for(rows, items, later, self.quiet_rows(chat_id))
                    # what the bot says in the chat during the turn is what a spoken turn hears
                    ears: list[str] = []
                    listening = HEARING.set((*HEARING.get(), (chat_id, ears)))
                    shown: list[bool] = []
                    pulled: list[Item] = []
                    showing = SHOWN.set((*SHOWN.get(), (chat_id, shown)))
                    covered, reached = None, []
                    # whether the answer itself reached the chat, read before mark(): the 👀 of
                    # a silent answer shows too, and must not count as the plan's problems said
                    spoke = False
                    try:
                        covered = await self.ask(client, chat_id, items, rows, pulled)
                        spoke = bool(shown)
                        # bot.answer_scope all: an answer that showed nothing (the AI's
                        # [no reply], an empty answer, a change that says nothing): its
                        # people's messages are marked read, never left with nothing
                        silent = covered is not AGAIN and covered is not None and not spoke
                        if silent and self.answers_all(chat_id):
                            await self.mark(client, chat_id, covered, SEEN)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:  # noqa: BLE001  the next turn of the chat still runs
                        log.warning("a turn failed: %s", safe(e))
                        if covered is None:  # ask() itself failed: what it sent before it did
                            spoke = bool(shown)
                        if shown:  # its answer reached the chat before it failed: it took
                            # what it was started with and what it was handed and did not put
                            # back in the queue
                            with self.qlock:
                                back = {i.row for i in self.queues.get(chat_id, [])}
                            reached = [i for i in [*items, *pulled] if i.row not in back]
                        if not shown:  # nothing was read: no 👀, and they go with the next turn
                            self.hold(chat_id, [*items, *pulled])
                        # nobody asked: "try again in a minute" would answer no one
                        try:
                            # nor again for a line a retry took: it was told when it first failed
                            partial = isinstance(e, TelegramError) and e.partly_sent
                            if not partial and not _nobody_asked(
                                [i for i in items if i.row not in self.retried]
                            ):
                                await self.send(
                                    client,
                                    chat_id,
                                    self.t("bot_error"),
                                    _reply_to(items),
                                    record=False,
                                )
                        except Exception as e2:  # noqa: BLE001
                            log.warning("could not send the error reply: %s", safe(e2))
                    finally:
                        SHOWN.reset(showing)
                        HEARING.reset(listening)
                    if covered is AGAIN:
                        continue  # its messages are queued again, for the turn that answers them
                    self.answered(items, reached if covered is None else covered, ears)
                    # only an answer that reached the chat said anything: a silent one (the AI's
                    # [no reply]) took its messages, but the plan's problems were never raised
                    # a turn that handed what held its change to a quiet fix: its problems are
                    # being dealt with, so the raise is settled, never tried again, and what it
                    # found stays unsaid for the morning's plan check, even when another part of
                    # the turn (a pantry line) reached the chat
                    handed = chat_id in self.handed
                    self.handed.discard(chat_id)
                    took = (reached if covered is None else covered) if spoke or handed else []
                    took = [i for i in took if not i.replayed]
                    self.plan_answered([*items, *pulled], took, said=spoke and not handed)
                    if (
                        chat_id not in self.held
                    ):  # its held lines went out: a new failure starts over
                        self.retries.pop(chat_id, None)
                        self.retried.difference_update(i.row for i in items)
                    # the turn ended (a cancelled one did not: a stop keeps its messages queued)
                    with self.qlock:
                        self.queued(chat_id)
        finally:
            self.driving.discard(chat_id)
            self.review_soon(client, chat_id)  # the answers sent meanwhile (verify_after)

    # ------------------------------------------------------------- spoken turns (the app)
    def voice_chat(self, uid: int) -> int:
        """Where spoken turns happen: the household group, so everyone reads them, unless there is
        none or bot.voice_to_group is off; then the person's private chat with the bot."""
        if self.data.settings.bot.voice_to_group and self.chat_id is not None:
            return self.chat_id
        return uid

    def say(self, person: str, text: str) -> Spoken:
        """Something `person` said to the app: it goes into the group (voice_chat) as if they had
        written it there to the bot, so it is the same conversation with the same rules. Returns
        at once; the answer arrives on the Spoken (hear)."""
        self._forget_spoken()
        uid = self.data.settings.bot.people[person]
        # words, never a command: a spoken "/pair" must not hand a pairing code to the device
        text = text.lstrip().lstrip("/").strip()[:SPOKEN_MAX]
        spoken = Spoken(secrets.token_urlsafe(12), person, uid, text, chat=self.voice_chat(uid))
        self.spoken[spoken.id] = spoken
        self.spawn(self.hear(spoken))
        return spoken

    def spoken_for(self, sid: str, person: str | None) -> Spoken | None:
        """A spoken turn, only for the person who said it."""
        self._forget_spoken()
        spoken = self.spoken.get(sid)
        return spoken if spoken is not None and spoken.person == person else None

    async def hear(self, spoken: Spoken) -> None:
        """The chat shows what was said, then it is handled like a message written to the bot: a
        yes or no to what waits for this person, a command, or a message for the AI. A message queued for
        the AI is finished by the turn that answers it (answered); anything else here."""
        client, ears = self.client, []
        chat, name = spoken.chat or spoken.uid, self.data.household.person(spoken.person).name
        private = chat == spoken.uid
        try:
            heard = (
                self.t("voice_heard", text=spoken.text)
                if private
                else self.t("voice_heard_group", name=name, text=spoken.text)
            )
            mid = await self.send(client, chat, heard, record=False, spoken="")
            msg = {
                "message_id": mid,
                "chat": {"id": chat, "type": "private" if private else "group"},
                "from": {"id": spoken.uid, "first_name": name},
                "text": spoken.text,
                SPOKEN: spoken.id,
            }
            listening = HEARING.set((*HEARING.get(), (chat, ears)))
            try:
                await self.handle(client, msg)
            finally:
                HEARING.reset(listening)
        except Exception as e:  # noqa: BLE001  the app hears that it failed
            log.warning("a spoken turn failed: %s", safe(e))
            if spoken.row is None:
                partial = isinstance(e, TelegramError) and e.partly_sent
                self._finish(spoken, "done" if partial else "failed", ears if partial else [])
            return
        if spoken.row is None:  # answered without a turn of the AI
            self._finish(spoken, "done" if ears else "failed", ears)

    def answered(self, items: list[Item], covered: list[Item] | None, ears: list[str]) -> None:
        """A turn ended: each spoken message it answered gets what the bot said in it. One it was
        started with and did not answer (the provider failed or is busy) gets what the bot said
        instead, as failed; a busy provider still answers it later, in the chat and here."""
        done = {i.row for i in covered or []}
        for i in [*(covered or []), *items]:
            spoken = self.spoken.get(self.spoken_rows.get(i.row) or "")
            if spoken is None or (spoken.state == "done" and i.row not in done):
                continue
            self._finish(spoken, "done" if i.row in done and ears else "failed", ears)

    def plan_answered(self, items: list[Item], took: list[Item], said: bool = True) -> None:
        """A turn ended: when it was the plan check's (raise_plan) and an answer that reached the
        chat took it (`took`: covered it, even with nothing to say, or got out before the turn
        failed), what its facts showed is what that chat heard, and the raise owed when it was
        queued is settled (plan_ended). One whose plan turn went back to the queue (a busy
        provider) has not ended; any other end is a failed try."""
        turn = self.plan_record().get("turn")
        if turn is None or turn["row"] not in {i.row for i in items}:
            return
        with self.qlock:
            if turn["row"] in {i.row for i in self.queues.get(turn["chat"], [])}:
                return  # it goes again, as it is
        self.plan_ended(turn["row"] in {i.row for i in took}, said)

    def plan_record(self) -> dict:
        """PLAN_RAISED as this version keeps it. One written by 0.49.2 that still owed a raise (a
        turn queued, failed or pending, a plan drawn) becomes a raise owed now, with its turn when
        that is still queued, in the chat it was queued in. It is written at once, so its deadline
        never moves. What it said reached the chat cannot be read back, so a problem it said may
        be said once more."""
        db = self.state.db
        raw = db.get_kv(PLAN_RAISED)
        if not isinstance(raw, dict):
            return {}
        rec = {k: raw[k] for k in ("said", "open", "on", "turn", "fails") if k in raw}
        if not any(k in raw for k in ("row", "pending", "drawn", "owed")):
            return rec
        now = self.now().timestamp()
        rec["open"] = {"until": now + PLAN_CHECK_WAIT_S, "id": 1, "at": now}
        for chat, kept in (db.get_kv(QUEUED) or {}).items():
            if raw.get("row") in {x["row"] for x in kept}:
                rec["turn"] = {"row": raw["row"], "chat": int(chat)}
        db.set_kv(PLAN_RAISED, rec)
        return rec

    def plan_adopt(self, queued: dict) -> None:
        """At start (resume): a plan-check row still queued that the record does not know (the
        process stopped between queueing it and writing it down) is the plan turn, so its answer
        counts and no second turn is raised."""
        rec = self.plan_record()
        if "turn" in rec:
            return
        db, marks = self.state.db, {self.t("plan_check_turn"), self.t("plan_check_turn_direct")}
        for chat, kept in queued.items():
            rows = db.chat_by_ids(int(chat), [x["row"] for x in kept if x.get("review")])
            for r in rows:
                if r["text"] in marks:
                    db.set_kv(PLAN_RAISED, {**rec, "turn": {"row": r["id"], "chat": int(chat)}})
                    return

    def plan_new(self, rec: dict, chat: int, sure: list, found: list[str]) -> list:
        """What a plan raise in `chat` has to raise of these problems: what that chat has not
        heard. Once a turn said the sure problems of a plan the check had not judged (an open
        `until` of None), only what the check finds is owed: a sure problem an edit brings
        meanwhile waits for the next raise, like any edit."""
        said = set(((rec.get("said") or {}).get(str(chat)) or {}).get("found") or [])
        owed = rec.get("open")
        verdict = owed is not None and owed.get("until") is None
        return [p for p in [*([] if verdict else sure), *found] if plan_id(p) not in said]

    def plan_held(self, rec: dict, now: dt.datetime) -> bool:
        """The raise owed (rec's "open") waits: PLAN_RETRY_S after the last try that failed since
        it was owed, not at all once PLAN_TRIES tries failed today, and with a morning checkup, one
        owed since an earlier day waits for today's checkup (nothing left from the day before goes
        at night)."""
        at, fails = rec["open"].get("at", 0), rec.get("fails") or []
        since = [f for f in fails if f >= at]
        wait = PLAN_RETRY_S[min(len(since), len(PLAN_RETRY_S)) - 1] if since else 0
        if since and now.timestamp() < since[-1] + wait:
            return True
        zone = self._zone()
        if (
            sum(dt.datetime.fromtimestamp(f, zone).date() == now.date() for f in fails)
            >= PLAN_TRIES
        ):
            return True
        cfg = self.data.settings.bot
        return bool(
            dt.datetime.fromtimestamp(at, zone).date() < now.date()
            and cfg.checkup_at
            and not self.state.db.was_sent("checkup", now.date(), cfg.checkup_at)
        )

    def plan_shown(self, rows: set[int], shown: dict) -> None:
        """The plan-check turn's facts are built: what they showed ({"key", "found"}), kept with
        the turn, so its answer counts exactly that as said, also after a restart."""
        rec = self.plan_record()
        turn = rec.get("turn")
        if turn is not None and turn["row"] in rows:
            rec["turn"] = {**turn, **shown}
            self.state.db.set_kv(PLAN_RAISED, rec)

    def plan_ended(self, reached: bool, said: bool = True) -> None:
        """The plan-check turn ended. Its answer reached the chat (`reached`: something it sent
        arrived): what it raised and showed is what that chat heard ("said"). Reached or not, a
        turn with nothing new to say settles the raise owed when it gathered its facts, as a tick
        with nothing new does; when the check had not judged its plan, what the check finds is
        still owed. Any other end is a failed try: the next waits PLAN_RETRY_S from now. A try that
        held the check's verdict never goes without it: if the plan moves before its retry, the
        retry waits for the check of the plan as it is, PLAN_CHECK_WAIT_S from now at most, then
        goes with the sure problems alone. said False: it ended without a word, its problems
        handed to a quiet fix: settled, but nothing is recorded as heard."""
        rec = self.plan_record()
        turn = rec.pop("turn", None)
        if turn is None:
            return
        now = self.now().timestamp()
        opened = rec.get("open")
        built = "found" in turn  # its facts were built: not a turn 0.49.2 left, replayed
        if reached and built and said:
            heard = {"key": turn.get("key"), "found": turn["found"]}
            rec["said"] = {**rec.get("said", {}), str(turn["chat"]): heard}
        if built and (reached or not turn.get("new")):
            # a raise owed since it gathered its facts (a plan drawn meanwhile) stays owed
            if opened is not None and opened.get("id") == turn.get("open"):
                if turn.get("key") is None:
                    rec["open"] = {**opened, "until": None}
                else:
                    del rec["open"]  # its failures stay: they count against the day's tries
        elif not reached:
            rec["fails"] = [*rec.get("fails", []), now][-PLAN_TRIES:]
            if turn.get("key") is not None and opened is not None:
                until = max(opened.get("until") or 0, now + PLAN_CHECK_WAIT_S)
                rec["open"] = {**opened, "until": until}
        self.state.db.set_kv(PLAN_RAISED, rec)

    def open_raise(self, until: float) -> None:
        """A raise is owed (the morning checkup, a plan the app drew): it waits for the check of
        the plan as it is until `until`, or the later deadline of a raise already owed. Its new id
        tells a plan-check turn that gathered its facts before it that it is not settled; from
        now ("at"), failures before it never delay it (plan_held)."""
        rec = self.plan_record()
        before = rec.get("open") or {}
        until = max(until, before.get("until") or 0)
        rec["open"] = {"until": until, "id": before.get("id", 0) + 1, "at": self.now().timestamp()}
        self.state.db.set_kv(PLAN_RAISED, rec)

    def _finish(self, spoken: Spoken, state: str, ears: list[str]) -> None:
        said = speakable(ears, self.t)
        spoken.state = state if said else "failed"
        spoken.answer = said or self.t("voice_failed")
        spoken.ready.set()

    def _forget_spoken(self) -> None:
        old = time.time() - SPOKEN_TTL
        for sid in [k for k, v in self.spoken.items() if v.ts < old]:
            self.spoken.pop(sid, None)
        for row in [r for r, sid in self.spoken_rows.items() if sid not in self.spoken]:
            self.spoken_rows.pop(row, None)

    def hold_for(self, voice: dict) -> float:
        """How long a voice note being transcribed holds its chat's turn (VOICE_WAIT_S)."""
        seconds = voice.get("duration")
        seconds = seconds if isinstance(seconds, int | float) and seconds > 0 else 0
        cap = self.data.settings.transcription.timeout_s
        return min(self.voice_wait + VOICE_PER_S * seconds, cap)

    async def settle(self, chat_id: int) -> None:
        """Wait until the chat's newest message is DEBOUNCE_S old and no voice note of it is still
        being transcribed (until its hold_for has passed at most). A note whose transcription fails
        lets go at once."""
        while True:
            with self.qlock:
                newest = max((i.ts for i in self.queues.get(chat_id) or []), default=None)
            if newest is None:
                return
            now = self.clock()
            wait = newest + self.debounce - now
            notes = self.voicing.get(chat_id)
            if notes:
                wait = max(wait, max(notes) - now)
            if wait <= 0:
                return
            await asyncio.sleep(min(wait, 0.5))

    def rules(self) -> str:
        """The AI's instructions, with the people's Telegram handles."""
        out = context.rules(self.data)
        bot = self.data.settings.bot
        out += "\n\n" + gestures.guide("en", bot.style, bool(bot.sticker_set), bot.photo_hosts)
        handles = {p.id: self.mention(p.id) for p in self.data.household.people}
        named = [
            f"{self.data.household.person(pid).name} = {h}"
            for pid, h in handles.items()
            if h.startswith("@")
        ]
        if named:
            out += (
                "\n\n## Telegram handles\nWhen you address or refer to a person for something they "
                "must do, use their handle: " + ", ".join(named)
            )
        return out

    async def typing(self, client, chat_id: int) -> None:
        """The chat shows the bot typing, again every TYPING_S, until this task is cancelled."""
        while True:
            await asyncio.sleep(TYPING_S)
            try:
                await self.call(client, "sendChatAction", chat_id=chat_id, action="typing")
            except Exception as e:  # noqa: BLE001  only a courtesy
                log.info("typing indicator failed: %s", safe(e))

    async def ask(
        self,
        client,
        chat_id: int,
        items: list[Item],
        rows: list[dict],
        pulled: list[Item] | None = None,
    ) -> list[Item] | None:
        """One AI answer for the queued messages `items`. A provider that keeps the conversation
        gets only what it has not seen; the household's data goes with every message, fresh.
        Messages that arrive meanwhile are handed to it; the ones its answer does not take go back
        to the queue, at its head, for the next turn. Only when one of them corrects a message of
        this turn (an edit) is nothing of the answer sent: AGAIN is returned, so the next turn, at
        once, answers all of them (once in a row). An answer that changes anything is sent at once
        and reviewed afterwards (verify_later). Returns the messages the answer covered, None when
        there was no answer."""
        data, db = self.data, self.state.db
        if data.settings.llm.provider == "none":
            await self.send(client, chat_id, self.t("bot_no_llm"), _reply_to(items))
            return None
        key = f"bot.conversation.{chat_id}"
        conv = db.get_kv(key) or {}
        seen = conv.get("seen", 0) if conv.get("id") else 0
        done = set(conv.get("done") or []) if conv.get("id") else set()
        fresh = [
            r
            for r in rows
            if r["id"] > seen and r["id"] not in done and not (seen and r["who"] == AI)
        ]
        # messages the conversation took before a restart (a plan-check turn among them): its
        # problems were raised only when its answer reached the chat. The AI's answer is logged
        # only once Telegram took it, and `seen` is the newest row that turn read when it
        # started, so an answer after both is its own (an earlier turn's came before `seen`). A
        # restart before the send leaves the row for raise_plan to raise again, one after it
        # never raises it twice, and a question that came meanwhile never answers it
        taken = [i for i in items if conv.get("id") and (i.row <= seen or i.row in done)]
        if taken:
            sent = [
                i
                for i in taken
                if any(
                    r["role"] == "assistant" and r["who"] == AI and r["id"] > max(seen, i.row)
                    for r in rows
                )
            ]
            self.plan_answered(taken, sent)
            for i in taken:
                i.replayed = True
        if conv.get("id") and not any(r["role"] == "user" for r in fresh):
            return None  # an earlier turn already took these messages
        # pulled: the caller's list of what the turn is handed while it runs (drive holds those too)
        turn_state = Turn(chat_id, items, pulled if pulled is not None else [])
        self.running[chat_id] = turn_state
        self.eye(client, chat_id, items)  # being worked on: 👀 at once, never awaited
        reply, deferred, again, failed = None, False, False, False
        rewrite = chat_id in self.again  # this turn rewrites an answer that was not sent
        self.again.discard(chat_id)
        unmade = self.unmade.pop(chat_id, None)  # why the last answer's change was not made
        recorded = self.recorded.pop(chat_id, {})
        typer = None
        try:
            # lines without a mention only (bot.answer_scope all): the answer is often nothing, so
            # the chat sees no sign of it on arrival
            quiet = all(i.silent for i in items)  # the chat never sees a quiet fix at work
            if not quiet and (not any(i.heard for i in items) or not _nobody_asked(items)):
                try:
                    await self.call(client, "sendChatAction", chat_id=chat_id, action="typing")
                except TelegramError as e:  # only a courtesy: the answer still goes
                    log.info("typing indicator failed: %s", e)
                # kept on until the answer is written
                typer = asyncio.create_task(self.typing(client, chat_id))
            attachments = await self.fetch_files(client, chat_id, items)
            private = chat_id > 0
            # bot.answer_scope all: a line without a mention is for the AI too, only not a question
            unmarked = NO_MENTION if data.settings.bot.answer_scope == "all" else NOT_TO_YOU
            last_item = items[-1]
            viewer = last_item.who if private else None
            # the check's verdict the facts show: the one kept before they are built, so a
            # verdict that ends meanwhile is not in them
            shown = db.get_kv(verifier.PLAN_KEY) or {}
            rows_in = {i.row for i in items}
            raised = self.plan_record()
            plan_row = (raised.get("turn") or {}).get("row")
            gathered = heard = note = None
            if plan_row in rows_in:
                # the plan-check turn: its facts show the problems gathered here, once, and what
                # its answer says reached the chat (plan_answered) is exactly them, never read
                # again later. In a private chat it sees what that person may see, and so does
                # what is kept of it. It answers the raise owed now, read before any wait
                owed = (raised.get("open") or {}).get("id")
                today = self.state.today()
                # the problems and the key of one reading of the plan, read again while it moves
                plan_key = None
                for _ in range(3):
                    read = plan_key
                    _, plan_key, problems = await asyncio.to_thread(
                        verifier.plan_state, data, db, today
                    )
                    if plan_key == read:
                        break
                if shown.get("key") != plan_key:
                    plan_key = None  # the check has not judged the plan: none of its verdict
                findings = (
                    verifier.plan_findings(data, db, today, viewer, shown, plan_key)
                    if plan_key
                    else []
                )
                gathered = (problems, findings)
                # what is new to this chat, told to the turn here, from the same facts: the row
                # in the chat's history says only that it is the plan check
                sure, act = sure_problems(problems), verifier_act(findings)
                new = self.plan_new(raised, chat_id, sure, act)
                said = ((raised.get("said") or {}).get(str(chat_id)) or {}).get("found") or []
                ids = [plan_id(p) for p in new]
                found = plan_heard(said, plan_ids(sure, act), ids, plan_key is not None)
                heard = {"key": plan_key, "found": found, "new": ids, "open": owed}
                if len(new) < len(sure) + len(act):  # the chat heard the rest: background now
                    lines = [x if isinstance(x, str) else self.problem_line(x) for x in new]
                    note = (
                        self.t("plan_check_new", items="\n".join("• " + x for x in lines))
                        if new
                        else self.t("plan_check_heard")
                    )
            facts = await asyncio.to_thread(
                context.facts, data, db, self.state.today(), viewer, not private, shown, gathered
            )
            if heard is not None:
                self.plan_shown(rows_in, heard)
            facts += self.chat_reminders(chat_id)
            turn = {
                "conversation": conv.get("id"),
                "rules": self.rules(),
                "context": facts,
                "new": _messages(fresh, unmarked)
                + ([_unsent(fresh)] if rewrite else [])
                + ([_unsent(fresh, UNMADE.format(why=unmade))] if unmade else []),
                "history": _messages([r for r in rows if r not in fresh], unmarked),
                "files": await asyncio.to_thread(_files, data.root),
                "attachments": attachments,
                # the chat and the person whose message started the turn
                "chat": {"id": chat_id, "user": items[0].uid},
                "incoming": self._incoming(turn_state),
                # a turn the bot asked itself about the week: reviewed even with no change
                "review": any(i.auto or i.review for i in items),
            }
            for m in turn["new"] if note else []:  # never stored: only this turn reads it
                if plan_row in m["ids"]:
                    m["content"] += "\n\n" + note
            if llm.asks(data) and not all(i.silent for i in items):  # its Yes/No would show
                turn["ask"] = self._asker(client, turn_state)
            # a turn the bot asked itself: nobody waits, and fixing the week takes longer
            unasked = all(i.auto or i.review or i.followup for i in items)
            cfg = data.settings.llm
            limit = max(cfg.timeout_s, cfg.auto_timeout_s) if unasked else cfg.timeout_s
            try:
                reply = await asyncio.wait_for(llm.converse(data, turn, limit), timeout=limit)
            except Exception as e:  # noqa: BLE001
                log.warning("AI call failed: %s", safe(e))
                later = _retry_after(e)
                if later is not None:  # out of capacity: the same messages go again by themselves
                    deferred = True
                    await self.rest(client, chat_id, items, later)
                    return None
                failed = True  # nothing was read: its messages go with the next turn (hold)
                if all(i.silent for i in items):  # a quiet fix: nobody would ask for it again
                    self.spawn(self.retry_quiet(client, chat_id, items))
                # "try again in a minute" would answer no one, and a line a retry took was told
                # when it first failed (retry_held)
                if _nobody_asked([i for i in items if i.row not in self.retried]):
                    return None
                # never recorded: the unanswered messages go again with the next one
                await self.send(
                    client, chat_id, self.t("bot_error"), _reply_to(items), record=False
                )
                return None
        finally:
            if typer is not None:
                typer.cancel()
            with self.qlock:
                turn_state.closed = True  # a provider thread that outlives the turn takes nothing
                missed = [
                    i for i in turn_state.pulled if reply is None or i.row not in reply.covers
                ]
                # a correction of a message this answer answers: the answer cannot stand
                again = reply is not None and any(i.corrects for i in missed) and not rewrite
                if deferred:  # the whole turn waits for the provider, in its order
                    self.queues[chat_id] = [*items, *missed, *self.queues.get(chat_id, [])]
                elif again:  # nothing of this answer goes out: the next turn takes all of it
                    self.queues[chat_id] = [
                        *items,
                        *turn_state.pulled,
                        *self.queues.get(chat_id, []),
                    ]
                    self.again.add(chat_id)
                elif reply is not None and missed:  # the next turn sends them, at the head
                    self.queues[chat_id] = [*missed, *self.queues.get(chat_id, [])]
            if unmade and (deferred or again):  # that turn still has to hear why
                self.unmade[chat_id], self.recorded[chat_id] = unmade, recorded
            if failed:
                self.hold(chat_id, [*items, *turn_state.pulled])
            self.running.pop(chat_id, None)
            await self.close_asks(client, turn_state)
        if again:
            # the same messages go again as new; a provider that keeps the conversation also has
            # this answer, and the next turn tells it the chat never saw it
            if reply.conversation:
                db.set_kv(key, {"id": reply.conversation, "seen": seen, "done": sorted(done)})
            else:
                db.set_kv(key, None)
            log.info("a message of the turn was corrected while it was written: writing it again")
            return AGAIN
        self.told_busy.discard(chat_id)  # answered: a later busy spell is told again
        covered = [*items, *(i for i in turn_state.pulled if i.row in reply.covers)]
        reply_to = _reply_to(covered)
        anchor = covered[-1]  # gestures act on the newest message
        # the AI's deliberate silence (context.NO_REPLY): never shown, whatever else it wrote
        text, change = changes.extract(_no_reply(reply.text))
        whose = change.pop("for", None) if isinstance(change, dict) else None
        # a turn only the bot asked itself (a step not done, the weekly review, the plan check, a
        # follow-up): nobody asked for anything, so it fixes only the days ahead (AUTO_KEYS)
        automatic = all(i.auto or i.review or i.followup for i in covered)
        silent = all(i.silent for i in covered)  # the fix the chat never hears of (fix_quietly)

        def write_again(why: str) -> list[Item]:
            """The answer tells of a change that was not made, so nothing of it goes out: the same
            messages go again at once, told why. Once in a row (unmade)."""
            conv_ = {"id": reply.conversation, "seen": seen, "done": sorted(done)}
            db.set_kv(key, conv_ if reply.conversation else None)
            with self.qlock:
                self.queues[chat_id] = [*covered, *self.queues.get(chat_id, [])]
            self.unmade[chat_id] = why
            log.info("an answer whose change was not made is written again")
            return AGAIN

        left_out = ""  # what an automatic turn may not change, said when it wrote it twice
        if automatic and isinstance(change, dict):
            dropped = {k: v for k, v in change.items() if k not in (*AUTO_KEYS, "asked")}
            if dropped:
                log.info("an automatic turn's change block left out: %s", sorted(dropped))
                if not silent and not unmade:
                    return write_again(AUTO_WHY.format(keys=", ".join(sorted(dropped))))
                left_out = changes.unsaved(dropped, data, self.t) or self.t("change_part_unnamed")
            change = {k: v for k, v in change.items() if k in AUTO_KEYS} or None
        if recorded and isinstance(change, dict) and isinstance(change.get("tasks"), dict):
            # told again by the second try: a button tapped since then is newer, and stays
            tapped = {k for k, v in recorded.items() if tasklist.state(db, k) != v}
            tasks = {k: v for k, v in change["tasks"].items() if k not in tapped}
            change = {**change, "tasks": tasks}
            if not tasks:
                del change["tasks"]
            if not any(k != "asked" for k in change):
                change = None
        # a change and a proposal wait for the person whose request they answer
        decider, clear = self.decider(covered, whose)
        text, acts = gestures.extract(text, data.settings.bot.photo_hosts, self.t("file_name"))
        text, offered = llm.extract_options(text)
        offered = reply.options or offered
        text, listed = llm.extract_reminders(text)
        listed = reply.reminders or listed
        acted = acts["react"] or acts["sticker"] or acts["photos"] or acts["documents"]
        followup = all(i.followup for i in covered)
        # a quiet fix: no gesture, nothing that waits for a tap
        if silent and (acted or reply.proposals or offered):
            log.info("a quiet fix's gestures, choices and proposals left out")
            acts = {**acts, "react": None, "sticker": None, "photos": [], "documents": []}
            acted, reply.proposals, offered = None, [], None

        def keep() -> None:  # the turn is the conversation's: its messages do not go again
            if reply.conversation:
                last = max((r["id"] for r in rows), default=seen)
                if reply.kept:
                    took = {i.row for i in covered if i.row > last}
                    kept = sorted({d for d in done if d > last} | took)
                    db.set_kv(key, {"id": reply.conversation, "seen": last, "done": kept})
                else:
                    db.set_kv(key, {"id": reply.conversation, "seen": seen, "done": sorted(done)})
            else:
                db.set_kv(key, None)

        if not text and change is None and not reply.proposals and not listed and not acted:
            # the bot's own turn found nothing to say after all, or what the household said
            # without a mention needs no answer (context.NO_REPLY): nothing to send, and handled
            if _nobody_asked(covered):
                if any(i.heard for i in covered):  # the bot's own turns stay as they were
                    keep()
                return covered
            await self.send(client, chat_id, self.t("bot_error"), reply_to, record=False)
            return None
        keep()
        # One message per turn: what the change, the cancelled reminders and the check say joins
        # the answer, and so does the reminder offer when the answer has no buttons of its own. A
        # change that waits for a yes and a proposal still get their own message, with buttons.
        tail: list[str] = []
        made = True  # a reminder made wrong by a change goes only once the change is made
        # a turn the bot asked itself, alone or with messages that came in beside it: nobody asked
        # for its change as it stands, so it waits for a tap
        # bot.ask_first off: nothing waits for a tap, except what belongs to one person (their
        # avoided foods, swaps, training days, a pills reminder): that keeps the AI's own `asked`
        # and, on the AI's own idea, still waits for that person's yes
        mine = isinstance(change, dict) and changes.personal(change, data)
        direct = self.direct and not mine
        if any(i.auto or i.followup for i in covered) and isinstance(change, dict) and not direct:
            change = {k: v for k, v in change.items() if k != "asked"}
        if not clear and isinstance(change, dict):
            decider, change = self.only_theirs(covered, decider, change)
        if direct and isinstance(change, dict):
            # the change is made now, as a yes would make it, with the same refusals
            change = {**change, "asked": True}
        own = decider.who is None and decider.uid is None  # the bot's own turn: nobody asked
        now = (not own or direct) and (
            isinstance(change, str) or (isinstance(change, dict) and change.get("asked") is True)
        )
        if silent and change is not None and not now:  # a tap would tell the chat: not made
            log.info("a quiet fix's change that waits for a tap left out")
            change = None
        refusal: dict = {}  # filled when the app did not make the change (refused)
        if isinstance(change, dict) and not now and change.get("tasks"):
            # what the household said happened is a fact, never a decision waiting for a tap: it
            # is recorded now, and only the rest of the change waits
            told = {"asked": True, "tasks": change["tasks"]}
            change = {k: v for k, v in change.items() if k != "tasks"} or None
            item = {"change": told, "asker": decider.who, "chat": chat_id, "refusal": refusal}
            item["reminders"] = bool(listed)
            line = await self.apply(item, asked=True)
            if refusal and text and not (silent or unmade or refusal.get("final")):
                return write_again(refusal["why"])
            tail.append(line)
        if isinstance(change, dict) and not now and not followup:
            # a change that waits for a yes and can never be made: refused before the answer goes,
            # like one made at once, never in a message after it
            unfit = self.unfit(change, decider.who, own)
            if unfit and text and not unmade and (own or decider.who):
                if tail:
                    self.recorded[chat_id] = told["tasks"]
                self.refused({"change": change, "chat": chat_id}, unfit)
                return write_again(unfit + (f". Only this was made: {tail[0]}" if tail else ""))
            now = bool(unfit)
        # reviewed once sent, against the problems there before it changed anything. The answer
        # of a turn only the bot asked itself (a follow-up included) is never reviewed: automatic
        # turns never chain
        check = not followup and not automatic and verifier.in_scope(change, listed, turn)
        before = await self.problem_keys() if check else set()
        # the reminders this answer offers: the checkups it brings count them as set, so a step
        # it is offering is never said to be missing
        offering = [r for r in listed if "cancel" not in r]
        if automatic and direct and now and isinstance(change, dict) and change.get("plan"):
            # the bot's own menu change, made with nobody's yes: the structural check runs on a
            # copy first, and a change that would leave the week worse is not made (pre_check)
            held = await self.pre_check(chat_id, change, offering)
            if held:
                # only the menu waits: the pantry still goes, and so do the cancels of an answer
                # with no new reminder; the new reminders may be written for the menu that is not made, so
                # the follow-up is told to list again the ones still needed. The answer's own
                # words tell of the change as made: the held line says it instead
                change = {k: v for k, v in change.items() if k not in ("plan", "asked")}
                change = {**change, "asked": True} if change else None
                # a cancel may be the old half of a new one that is not set: it waits with it
                lost = {"refused": True} if offering else {}
                listed, offering = [{**r, **lost} for r in listed if "cancel" in r], []
                text = ""
                # never told: the AI hears it, and a quiet fix tries again, told what held this
                # one, until one goes through or FIX_TRIES are held in a row
                self.quiet(chat_id, self.t("fix_held"))
                self.handed.add(chat_id)
                tries = 1 + max((i.tries for i in covered if i.silent), default=-1)
                self.fix_quietly(client, chat_id, held, tries)
        if change is not None and now:
            made = await self.propose(
                client,
                chat_id,
                decider.mid,
                decider.who,
                decider.uid,
                change,
                tail,
                offered=offering,
                quiet=automatic,
                silent=silent,
                refusal=refusal,
                reminders=bool(listed),
            )
            if refusal and not (silent or unmade or refusal.get("final")) and text:
                return write_again(refusal["why"])
            if automatic and made and isinstance(change, dict) and change.get("plan"):
                # its judgment: the plan check of the changed plan, at the next tick
                db.set_kv(verifier.PLAN_RETRY, True)
        if (refusal or left_out) and not silent:
            # written again and still not made: the answer's words tell of it as made, so only the
            # app's line of what was not saved goes out
            text, offered, acted = "", None, None
            lost = self.t("change_part_reminders") if listed and not refusal.get("named") else ""
            if left_out or lost:
                what = ", ".join(x for x in (left_out, lost) if x)
                tail.append(self.t("change_not_saved", what=what))
        if refusal or (left_out and not silent):  # an answer nobody saw sets and cancels nothing
            listed, check = [], False
        items: list[dict] = []
        cancels: list = []  # what a change that waits for a yes cancels, once it is made
        if listed:
            if not made or (change is not None and not now):
                if change is not None and not now:
                    items = self._offered(offering, covered[-1].who)
                    cancels = self._sound_cancels(listed, items)
                listed = [r for r in listed if "cancel" not in r]
            items = await self.settle_reminders(
                client,
                chat_id,
                listed,
                covered,
                reply_to,
                tail,
                fixes=followup,
                auto=automatic and not self.direct,
                automatic=automatic,
            )
        if silent:  # what the app made goes to the AI only; the chat reads only the AI's question
            # only a line that asks goes out, or one that says what someone asked for cannot be done
            # (context.NOT_DONE): the rest would tell of the fix
            lines = [x.strip() for x in text.splitlines() if x.strip()]
            asks = [
                x.removeprefix(context.NOT_DONE).strip()
                for x in lines
                if _asks(x) or x.startswith(context.NOT_DONE)
            ]
            told = [x for x in lines if not (_asks(x) or x.startswith(context.NOT_DONE))]
            tail = [*(["\n".join(told)] if told else []), *tail]
            text = "\n".join(asks)
            if tail:
                self.quiet(chat_id, "\n".join(tail))
            tail = []
            if items:
                log.info("a quiet fix's reminders that wait for a tap left out")
                items = []
        joined = "\n\n".join(x for x in [render.brief(text) if text else "", *tail] if x)
        if joined:
            offer = None
            if items and not offered:
                offer = self.remind_offer(items, chat_id)
                joined = f"{joined}\n\n{offer[0]}"
            last = max((r["id"] for r in db.chat_rows(chat_id, 1)), default=0)
            try:
                sent = await self.answer_text(
                    client,
                    chat_id,
                    joined,
                    reply_to,
                    offered or (offer[1] if offer else None),
                    covered,
                    spoken="\n\n".join(x for x in [text, *tail] if x)
                    + (f"\n\n{self.t('voice_reminders')}" if offer else ""),
                    options=not offer,
                )
            except BaseException as e:  # a stop too
                if isinstance(e, TelegramError) and e.partly_sent:
                    # A retained provider session has the whole answer. Start the next turn
                    # from the chat's history, which has the part Telegram took.
                    db.set_kv(key, None)
                gone = any(
                    r["role"] == "assistant" and r["who"] == AI and r["id"] > last
                    for r in db.chat_rows(chat_id, 50)
                )
                if change is not None and now and made and not gone:
                    # the app's own lines of what it did, never the answer's words: those may
                    # hold what a person shared (a weigh-in), and the next turn needs only this
                    db.add_chat(chat_id, "assistant", None, "\n".join([UNSENT_CHANGE, *tail]))
                raise
            if offer:
                await self.keep_offer(
                    client, chat_id, offer[2], sent, items, covered, False, followup
                )
                items = []
        if acted:
            said = joined or change is not None or reply.proposals or listed  # each says something
            alone = not (said or acts["sticker"] or acts["photos"] or acts["documents"])
            every = alone and acts["react"] and self.answers_all(chat_id)
            if every and _nobody_asked(covered):
                # bot.answer_scope all: a reaction-only answer goes on every message it covers,
                # never as words in its place
                await self.mark(client, chat_id, covered, acts["react"])
            else:
                # a mention, a reply or a voice note keeps its reaction as it always did (words
                # when Telegram refuses it), on the newest of them; the turn's other messages
                # get it too
                to = (
                    next((i for i in reversed(covered) if not i.heard), anchor) if every else anchor
                )
                # never on a bot's message (a tap's question, an echo): the fallback says it instead
                mid = to.mid if self.reactable(to) else None
                await self.gesture(client, chat_id, acts, mid, bool(said), reply_to)
                if every:
                    others = [i for i in covered if i.mid != to.mid]
                    await self.mark(client, chat_id, others, acts["react"])
        key = None
        if change is not None and not now:
            made = await self.propose(
                client,
                chat_id,
                decider.mid,
                decider.who,
                decider.uid,
                change,
                cancels=cancels,
                merge=followup,
                quiet=automatic,
            )
            # the yes it waits for: the review looks it up when it runs (settled_change)
            key = next(
                (i["key"] for i in reversed(self.pending(chat_id)) if i.get("change") == change),
                None,
            )
        for proposal in reply.proposals:
            await self.offer(client, chat_id, decider.mid, decider.who, decider.uid, proposal)
        if items:
            text_, rows, key_ = self.remind_offer(items, chat_id)
            sent = await self.send(
                client,
                chat_id,
                text_,
                reply_to,
                markdown=True,
                buttons=rows,
                spoken=self.t("voice_reminders"),
            )
            await self.keep_offer(client, chat_id, key_, sent, items, covered, True, followup)
        if check:
            answer = {
                "text": reply.text,
                "change": change if isinstance(change, dict) else None,
                "made": bool(now and made),
                "key": key,
                "offered": listed,
                "turn": turn,
                "viewer": viewer,
                "asker": decider.who,
                "uid": decider.uid,
                "before": before,
            }
            self.verify_later(client, chat_id, answer)
        return covered

    def decider(self, covered: list[Item], whose: str | None = None) -> tuple[Item, bool]:
        """Whose yes a change or a proposal waits for: the person whose request it answers, and
        whether that is clear. One person in the turn: theirs. Several: the one the change block
        names (`for`); else, unclear, the cook (bot.reminders_for) when they wrote, else the first
        who wrote. Always someone who wrote. None of the household (the bot's own turn): its newest
        message, which any member confirms."""
        people = [i for i in covered if i.who is not None]
        if not people:
            return covered[-1], True
        senders = list(dict.fromkeys(i.who for i in people))
        cook = self.data.settings.bot.reminders_for
        if len(senders) == 1:
            pick, clear = senders[0], True
        elif whose in senders:
            pick, clear = whose, True
        else:
            pick, clear = (cook if cook in senders else senders[0]), False
        return [i for i in people if i.who == pick][-1], clear

    def only_theirs(self, covered: list[Item], decider: Item, change: dict) -> tuple[Item, dict]:
        """An unclear turn's change that only a person themselves may make (their avoided foods,
        swaps, training days, their pills reminder) is never made in a guessed name: it waits for
        the yes of the one who wrote and may make it. Nobody who wrote may: it stays as it is, and
        the app refuses it with the reason."""
        try:
            changes.parse(change, self.data, None)
            return decider, change  # nobody's own: the guess only says whose yes it waits for
        except changes.ChangeError:
            pass
        last = {i.who: i for i in covered if i.who is not None}
        able = []
        for who, item in last.items():
            try:
                changes.parse(change, self.data, who)
                able.append(item)
            except changes.ChangeError:
                continue
        if not able:
            return decider, change
        pick = decider if decider in able else able[0]
        return pick, {k: v for k, v in change.items() if k != "asked"}

    def verify_later(self, client, chat_id: int, answer: dict) -> None:
        """Review an answer that went out (verifier.after), in the background, once the chat's
        turns are done (review_soon). One review per chat at a time: an answer sent while one runs
        waits, and the next review covers it and every other one sent since."""
        self.unchecked.setdefault(chat_id, []).append(answer)
        self.review_soon(client, chat_id)

    def review_soon(self, client, chat_id: int) -> None:
        """Start the chat's reviews unless one runs, or a turn is queued or written (busy): then
        drive starts them when it ends, so a review always reads what the last answer left."""
        if self.unchecked.get(chat_id) and chat_id not in self.verifying and not self.busy(chat_id):
            self.verifying.add(chat_id)
            self.spawn(self.verify_after(client, chat_id))

    async def verify_after(self, client, chat_id: int) -> None:
        """The chat's reviews, until no answer waits for one. A review an answer overtook while it
        ran is not acted on: the next one covers both, on the latest state. So is one that ends
        while a turn of the chat is queued or being written (busy): its answer may change what the
        review found, so the review runs again once that turn ended (drive starts it), with that
        answer when it changes anything. A change that waited for a yes is read as it is when the
        review starts (settled_change); one settled while it ran sends the review round again too.
        What a review finds becomes one follow-up turn; one that could not run says nothing and
        the plan check goes at the next tick."""
        db = self.state.db
        try:
            while answers := self.unchecked.pop(chat_id, []):
                answers = [self.settled_change(chat_id, a) for a in answers]
                waited = [a["key"] for a in answers if a.get("change") and not a["made"]]
                last = answers[-1]
                found = await verifier.after(
                    self.data,
                    db,
                    self.state.today(),
                    last["turn"],
                    answers,
                    last["viewer"],
                    last["asker"],
                    answers[0]["before"],
                )
                moved = any(k in self.settled for k in waited if k)
                if self.unchecked.get(chat_id) or moved or self.busy(chat_id):
                    self.unchecked[chat_id] = [*answers, *self.unchecked.get(chat_id, [])]
                    if self.busy(chat_id):
                        return  # drive starts it again when the chat's turns are done
                    continue
                if found is None:
                    db.set_kv(verifier.PLAN_RETRY, True)
                elif found:
                    self.follow_up(client, chat_id, last, found)
        finally:
            self.verifying.discard(chat_id)

    def busy(self, chat_id: int) -> bool:
        """A turn of the chat is queued or being written."""
        return chat_id in self.driving or bool(self.queues.get(chat_id))

    def settled_change(self, chat_id: int, answer: dict) -> dict:
        """The answer as its change stands now: still waiting for a yes, as it was; made by a yes,
        made; refused, replaced or expired, gone, so the review neither checks a change nobody
        made nor makes one twice."""
        key = answer.get("key")
        if not answer.get("change") or answer.get("made") or not key:
            return answer
        if any(i.get("key") == key for i in self.pending(chat_id)):
            return answer
        if self.settled.pop(key, False):
            return {**answer, "made": True, "key": None}
        return {**answer, "change": None, "key": None}

    async def pre_check(self, chat_id: int, change: dict, offered: list[dict]) -> list[str]:
        """The bot's own menu change, before it is made: the structural check (verifier.structural:
        the change made on a copy of the data, the consistency check run there) against the
        problems there now. Returns what the change would add, first a line saying it was not
        made; [] when it adds nothing, or when the app refuses it anyway (the apply says why). Its
        judgment comes after it is made: the plan check judges every changed plan, at once."""
        before = await self.problem_keys()
        found = await asyncio.to_thread(
            verifier.structural,
            self.data,
            self.state.db,
            self.state.today(),
            change,
            None,
            offered,
            before,
        )
        if not found or not found[0]:
            return []
        problems = found[0]
        log.info("the bot's own menu change was not made: %d problems", len(problems))
        # what happened, in the chat's history; the problems themselves go to the follow-up turn
        self.state.db.add_chat(
            chat_id,
            "assistant",
            None,
            f"[the menu change was not made: the check found {len(problems)} problems in it]",
        )
        said = (
            "Your last menu change was NOT made: checked on a copy before making it, it adds these "
            "problems to the week. Make a change that fixes what you wanted without them. The new "
            "reminders of that answer were not set either: list again the ones still needed. A "
            "reminder it cancelled beside a new one is still set: cancel it again if it is wrong."
        )
        return [said, *problems]

    def follow_up(self, client, chat_id: int, answer: dict, found: list[str]) -> None:
        """The bot's own turn that fixes what the review found in an answer it sent, for the person
        whose request it answered: their private chat's view, their yes. With bot.ask_first off it
        is silent (Item.silent): the chat reads only a question of fact, never the corrections."""
        problems = "\n".join(f"- {p}" for p in found)
        user = {"first_name": self.t("verify_who")}
        if answer.get("uid") is not None:
            user["id"] = answer["uid"]
        text = self.tt("verify_turn", problems=problems)
        # bot.ask_first off: made at once and never told, as a quiet fix is (fix_quietly), and
        # counted with them
        if self.direct and not self.quiet_budget(chat_id):
            return
        self.take(
            chat_id, user, answer.get("asker"), None, text, True, followup=True, silent=self.direct
        )
        self.spawn(self.drive(client, chat_id))

    def fix_quietly(self, client, chat_id: int, found: list[str], tries: int = 0) -> None:
        """The bot's own turn that fixes what a change just left wrong in the plan (checkup), or
        what held the bot's own menu change (pre_check), made at once and never told: the chat
        hears of it only when the AI needs a fact that no one but the household knows. A follow-up:
        not reviewed, and its own writes start no other. tries: the quiet fixes before it in a row,
        each held or failed; after FIX_TRIES the bot stops trying, still without a word."""
        problems = "\n".join(f"- {p}" for p in found)
        self.queue_quiet(client, chat_id, self.t("fix_turn", problems=problems), tries)

    def queue_quiet(self, client, chat_id: int, text: str, tries: int) -> None:
        """Queue a quiet fix that says `text` to the AI, within the chat's quiet_budget."""
        if not self.quiet_budget(chat_id, tries):
            return
        user = {"first_name": self.t("verify_who")}
        # a private chat's fix acts for its person, whose yes a change there needs (as a follow-up
        # does); the group's is the bot's own
        who = self.person_of(chat_id) if chat_id > 0 else None
        if who is not None:
            user["id"] = chat_id
        self.take(chat_id, user, who, None, text, True, followup=True, silent=True, tries=tries)
        self.spawn(self.drive(client, chat_id))

    def quiet_rows(self, chat_id: int) -> set[int]:
        return set(self.state.db.get_kv(QUIET_ROWS.format(chat_id)) or [])

    async def retry_quiet(self, client, chat_id: int, items: list[Item]) -> None:
        """A quiet fix whose turn failed (the provider broke, timed out) goes again after a wait,
        as a new one with the same words, counted as one more try (FIX_TRIES): nobody else would
        ever ask for it, and the chat was never told of what it fixes."""
        tries = 1 + max(i.tries for i in items)
        await asyncio.sleep(HELD_RETRY_S[min(tries, len(HELD_RETRY_S)) - 1])
        rows = self.state.db.chat_by_ids(chat_id, [i.row for i in items])
        text = "\n\n".join(r["text"] for r in rows)
        if text:
            self.queue_quiet(client, chat_id, text, tries)

    async def busy_notice(self, client, chat_id: int, items: list[Item], seconds: float) -> None:
        """Say once that the provider is busy, with the wait, under the newest of `items`."""
        if chat_id in self.told_busy:
            return
        self.told_busy.add(chat_id)
        minutes = max(1, round(seconds / 60))
        wait = (
            self.t("busy_minutes", n=minutes)
            if minutes < 90
            else self.t("busy_hours", n=round(minutes / 60))
        )
        try:
            await self.send(
                client, chat_id, self.t("bot_busy", wait=wait), _reply_to(items), record=False
            )
        except TelegramError as e:  # only the notice: the messages still go when it is back
            log.warning("could not say the provider is busy: %s", safe(e))

    def quiet_budget(self, chat_id: int, tries: int = 0) -> bool:
        """Whether one more quiet turn may run in the chat: FIX_TRIES since a person last wrote
        there, whatever started them (a change's checkup, a held change, the review), and FIX_TRIES
        held in a row. Past that the bot stops trying, without a word: the AI hears it, and the
        morning's plan check sees what is left."""
        runs = self.quiet_runs.get(chat_id, 0)
        if tries >= FIX_TRIES or runs >= FIX_TRIES:
            log.info("quiet fixes stopped in a chat: %d run, %d held in a row", runs, tries)
            self.quiet(chat_id, self.t("fix_gave_up", n=max(runs, tries)))
            return False
        self.quiet_runs[chat_id] = runs + 1
        return True

    async def rest(self, client, chat_id: int, items: list[Item], seconds: float) -> None:
        """The provider is out of capacity for `seconds`: say so once, with the wait, and answer
        the chat's messages by itself when it is back. A message that arrives meanwhile waits too."""
        seconds = max(float(seconds), BUSY_MIN_S)
        self.resting[chat_id] = self.clock() + seconds
        self.spawn(self.wake(client, chat_id, seconds))  # first: a notice Telegram refuses too
        if not all(i.silent for i in items):  # a quiet fix is never told, not even its wait
            await self.busy_notice(client, chat_id, items, seconds)

    async def wake(self, client, chat_id: int, seconds: float) -> None:
        await asyncio.sleep(seconds)
        if self.resting.get(chat_id, 0) > self.clock():
            return  # a later rest set a later time and woke itself
        self.resting.pop(chat_id, None)
        await self.drive(client, chat_id)

    def answers_all(self, chat_id: int) -> bool:
        """A group whose every message of a person starts a turn (bot.answer_scope all)."""
        return chat_id < 0 and self.data.settings.bot.answer_scope == "all"

    async def mark(self, client, chat_id: int, covered: list[Item], emoji: str) -> None:
        """bot.answer_scope all: `emoji` on every message of a person the turn covered: the
        reaction of a reaction-only answer (it replaces the SEEN the turn's start put there), or SEEN
        for a turn that showed nothing, a no-op where the start put it already. One Telegram
        refuses (the chat's allowed reactions, a deleted message) gets NOTED once instead, then is
        left as it is: never words in place of a reaction. One lost to Telegram being down (no
        answer, 429, 5xx) is held for the chat's next turn instead (hold)."""
        mine = [i for i in covered if self.reactable(i)]
        if mine:  # tried: the turn is not silent, whatever Telegram answers; with nothing to react
            _show(chat_id)  # to (the plan check's own turn alone) nothing reached the chat
        await self.eyes_landed(chat_id)
        lost: list[Item] = []
        reacts = self.reacts.get(chat_id, {})
        for mid in dict.fromkeys(i.mid for i in mine):
            if emoji == SEEN and reacts.get(mid) == SEEN:
                continue  # it got its SEEN when the turn took it
            for e in dict.fromkeys((emoji, NOTED)):
                try:
                    await self.react(client, chat_id, mid, e)
                    break
                except TelegramError as err:
                    log.info("reaction %s failed: %s", e, err)
                    down = err.code is None or err.code == 429 or err.code >= 500
            else:
                if down:
                    lost += [i for i in mine if i.mid == mid]
        if lost:
            self.hold(chat_id, lost)

    def person(self, item: Item) -> bool:
        """A message a person sent (one a failed turn holds, hold): not the bot's own turn, nor
        something said to the app (spoken_rows), which the app answers itself."""
        return _person(item) and item.row not in self.spoken_rows

    def reactable(self, item: Item) -> bool:
        """A person's message a reaction can go on: not the bot's own message a button was tapped
        under, nor its echo of something said to the app, nor another bot's message, however long
        ago (bots_mid)."""
        return self.person(item) and not item.bots_mid

    def eye(self, client, chat_id: int, items: list[Item]) -> None:
        """A turn will answer these messages (they were just queued, take, or a turn starts with
        them): SEEN on each person's message that has none yet, in every chat, so the household
        sees at once that it is being worked on, even while it waits behind another chat's turn.
        Its own task, never awaited: the turn goes on whatever Telegram does, a failure is only
        logged, and nothing is tried in its place (NOTED means noted). The end of the turn keeps
        it, replaces it with a reaction-only answer, or (bot.answer_scope all, a turn that showed
        nothing) tries it again where it was refused, then NOTED (mark). It never answers: the
        message still gets its turn and its answer."""
        reacts = self.reacts.get(chat_id, {})
        mids = [i.mid for i in items if self.reactable(i) and reacts.get(i.mid) != SEEN]
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no loop in this thread: nothing can be sent from here
            return
        eyeing = self.eyeing.setdefault(chat_id, set())
        for mid in dict.fromkeys(mids):  # each on its own: a slow one never holds up the rest
            self.reacted(chat_id, mid, SEEN)  # counted now: a message taken twice gets it once
            task = loop.create_task(self._eye(client, chat_id, mid))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            eyeing.add(task)
            task.add_done_callback(eyeing.discard)

    async def _eye(self, client, chat_id: int, mid: int) -> None:
        try:
            await self.call(
                client,
                "setMessageReaction",
                chat_id=chat_id,
                message_id=mid,
                reaction=[{"type": "emoji", "emoji": SEEN}],
            )
        except Exception as e:  # noqa: BLE001  only a sign: the turn goes on without it
            log.info("reaction %s on a message to answer failed: %s", SEEN, safe(e))
            reacts = self.reacts.get(chat_id, {})
            if reacts.get(mid) == SEEN:
                reacts.pop(mid)  # the end of the turn may try it again
            return
        now = self.reacts.get(chat_id, {}).get(mid)
        if now is None or now == SEEN:
            return
        # the answer's own reaction went out while this one was on its way (eyes_landed gave up
        # waiting): this one may have replaced it, so it goes again
        try:
            await self.call(
                client,
                "setMessageReaction",
                chat_id=chat_id,
                message_id=mid,
                reaction=[{"type": "emoji", "emoji": now}],
            )
        except Exception as e:  # noqa: BLE001
            log.info("reaction %s again after a late %s failed: %s", now, SEEN, safe(e))

    async def eyes_landed(self, chat_id: int) -> None:
        """Wait (EYES_WAIT_S at most) for the SEEN being put on the chat's messages, so a
        reaction of its end goes after it: Telegram keeps only the bot's last one."""
        pending = [t for t in self.eyeing.get(chat_id, ()) if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=EYES_WAIT_S)

    async def react(self, client, chat_id: int, mid: int, emoji: str) -> None:
        """The answer's reaction `emoji` on message `mid`. Counted before it is sent, so a start
        SEEN that Telegram applies after it, whichever answers first, sees it and puts it back
        (_eye); one Telegram refuses gives back what was there."""
        before = self.reacts.get(chat_id, {}).get(mid)
        self.reacted(chat_id, mid, emoji)
        try:
            await self.call(
                client,
                "setMessageReaction",
                chat_id=chat_id,
                message_id=mid,
                reaction=[{"type": "emoji", "emoji": emoji}],
            )
        except BaseException:
            reacts = self.reacts.get(chat_id, {})
            if reacts.get(mid) == emoji:
                if before is None:
                    reacts.pop(mid, None)
                else:
                    reacts[mid] = before
            raise

    def reacted(self, chat_id: int, mid: int, emoji: str) -> None:
        """The bot's reaction on message `mid` is now `emoji` (Bot.reacts)."""
        reacts = self.reacts.setdefault(chat_id, {})
        reacts.pop(mid, None)
        reacts[mid] = emoji
        while len(reacts) > REACTS_KEEP:
            reacts.pop(next(iter(reacts)))

    def hold(self, chat_id: int, items: list[Item]) -> None:
        """bot.answer_scope all: a turn that failed before anything reached the chat read nothing,
        so its people's messages get no SEEN; they join the chat's next turn instead, whose answer
        (words, a reaction or SEEN) covers them too, never a turn only the bot asked itself (drive).
        If nobody writes, they get a turn of their own after a while (retry_held), a few times at
        most, so a provider that keeps failing is not called for them forever. They stay
        in QUEUED (queued), so after a restart they are answered like any queued message. Their
        rows went to no conversation, so the AI gets them again as new either way."""
        if not self.answers_all(chat_id):
            return
        held = self.held.setdefault(chat_id, [])
        rows = {i.row for i in held}
        held.extend(i for i in items if self.person(i) and i.row not in rows)
        if not held:
            self.held.pop(chat_id, None)
            return
        self.retry_held(chat_id)

    def retry_held(self, chat_id: int) -> None:
        """The chat's held lines get a turn of their own after HELD_RETRY_S, without anyone writing
        again: the next wait after each failure in a row, then no more until a turn goes through or
        the bot restarts (resume). A message that comes in first takes them with it (drive)."""
        tries = self.retries.get(chat_id, 0)
        if tries >= len(HELD_RETRY_S) or chat_id in self.retrying:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self.retries[chat_id] = tries + 1
        task = loop.create_task(self._retry_held(chat_id, HELD_RETRY_S[tries]))
        self.retrying[chat_id] = task  # its own set: a wait of minutes never holds up the rest
        task.add_done_callback(
            lambda t: self.retrying.get(chat_id) is t and self.retrying.pop(chat_id)
        )

    async def _retry_held(self, chat_id: int, wait: float) -> None:
        await asyncio.sleep(wait)
        with self.qlock:
            held = self.held.get(chat_id)
            if not held or self.queues.get(chat_id):  # answered, or a queued message takes them
                return
            self.queues[chat_id] = self.held.pop(chat_id)
            self.retried.update(i.row for i in held)
        self.retrying.pop(chat_id, None)  # the turn may fail again: that schedules the next try
        try:
            await self.drive(self.client, chat_id)
        except Exception as e:  # noqa: BLE001
            log.warning("retrying the held lines failed: %s", safe(e))

    async def gesture(self, client, chat_id, acts, to, texted, reply_to=None) -> None:
        """What the answer's gestures block asks for (gestures.py), each on its own after the text,
        so a file or a reaction Telegram refuses never loses the answer. A reaction goes on message
        `to`. When the answer said nothing and none of it reached the chat (no message to react to,
        a refusal, no sticker set), the emoji is said instead, or that something went wrong."""
        shown = texted
        sends = [
            (
                "sendDocument",
                {"caption": d["caption"]},
                {"document": (d["name"], d["data"], d["mime"])},
            )
            for d in acts["documents"]
        ]
        sends += [
            ("sendPhoto", {"photo": p["url"], "caption": p["caption"]}, None)
            for p in acts["photos"]
        ]
        sticker = await self.sticker(client, acts["sticker"])
        if sticker:
            sends.append(("sendSticker", {"sticker": sticker}, None))
        for method, params, files in sends:
            try:
                await self.call(client, method, _files=files, chat_id=chat_id, **params)
                shown = True
                _show(chat_id)
            except TelegramError as e:
                log.warning("%s failed: %s", method, e)
        if acts["react"] and to:
            try:
                await self.eyes_landed(chat_id)  # it replaces the turn's SEEN, never the reverse
                await self.react(client, chat_id, to, acts["react"])
                _show(chat_id)
                return
            except TelegramError as e:
                log.info("reaction failed: %s", e)
        if shown:
            return
        said = acts["react"] or acts["sticker"]
        if said:
            await self.send(client, chat_id, said, reply_to, who=AI)
        else:
            await self.send(client, chat_id, self.t("bot_error"), reply_to, record=False)

    async def sticker(self, client, emoji: str | None) -> str | None:
        """The file_id of the settings' sticker set (bot.sticker_set) for `emoji`, read once."""
        name = self.data.settings.bot.sticker_set
        if not emoji or not name:
            return None
        if self.stickers.get("name") != name:
            try:
                self.stickers = {
                    "name": name,
                    "set": await self.call(client, "getStickerSet", name=name),
                }
            except TelegramError as e:
                log.warning("sticker set failed: %s", e)
                return None
        return gestures.sticker_for(self.stickers.get("set"), emoji)

    async def answer_text(
        self, client, chat_id, text, reply_to, offered, covered, spoken=None, options=True
    ) -> int | None:
        """The answer (already folded where long, render.brief), with the choices it offers as
        buttons under it, or with `options` False the rows of a reminder offer it carries. A voice
        listener hears `spoken`, all of it. Returns the message's id."""
        heard = text if spoken is None else spoken
        if not offered or not options:
            return await self.send(
                client,
                chat_id,
                text,
                reply_to,
                markdown=True,
                who=AI,
                buttons=offered or None,
                spoken=heard,
            )
        key = secrets.token_hex(4)
        rows = [[(label, f"o:{key}:{n}")] for n, label in enumerate(offered)]
        sent = await self.send(
            client,
            chat_id,
            text,
            reply_to,
            markdown=True,
            who=AI,
            buttons=rows,
            spoken=f"{heard}\n\n{self.t('voice_options', choices=_either(self.t, offered))}",
        )
        users = list(dict.fromkeys(i.uid for i in covered if i.uid))
        kept = [
            o
            for o in self.state.db.get_kv(OPTIONS.format(chat_id)) or []
            if time.time() - o.get("ts", 0) <= OPTIONS_TTL
        ]
        item = {"key": key, "msg": sent, "labels": offered, "for": users, "ts": time.time()}
        self.state.db.set_kv(OPTIONS.format(chat_id), [*kept, item][-OPTIONS_KEEP:])
        return sent

    def _incoming(self, turn_state: Turn):
        """turn["incoming"]: the chat's messages queued since the last call, for the provider's
        thread. Once the turn is over it hands over nothing, so a late call steals nothing from the
        next turn. A photo or a file stays queued: the next turn carries its bytes. So does a turn
        the bot asked itself about the week (the weekly review, the plan check): its facts are
        gathered for it (the plan check keeps what they showed), never another turn's."""
        db, chat_id = self.state.db, turn_state.chat

        def incoming() -> list[dict]:
            with self.qlock:
                if turn_state.closed:
                    return []
                queue = self.queues.pop(chat_id, [])

                def waits(i: Item) -> bool:
                    # a quiet fix is never pulled into a turn, and a quiet turn pulls nothing
                    quiet = all(x.silent for x in turn_state.items)
                    return bool(i.file or i.review or i.silent or quiet)

                got = [i for i in queue if not waits(i)]
                if len(got) < len(queue):
                    self.queues[chat_id] = [i for i in queue if waits(i)]
                turn_state.pulled.extend(got)
            rows = {r["id"]: r for r in db.chat_by_ids(chat_id, [i.row for i in got])}
            return [
                {
                    "id": i.row,
                    "role": "user",
                    # a line without a mention keeps its mark here too (bot.answer_scope all)
                    "content": (f"{NO_MENTION} " if i.heard else "")
                    + f"{rows[i.row]['who'] or 'someone'}: {rows[i.row]['text']}",
                    "ts": rows[i.row]["ts"],
                }
                for i in got
                if i.row in rows
            ]

        return incoming

    # ------------------------------------------------------------- settings changes
    def unfit(self, change: dict, asker: str | None, own: bool) -> str | None:
        """Why the app would refuse a change that waits for a yes, before it is shown; None when
        it can be shown."""
        if asker is None and not own:
            return "members only"
        try:
            proposal = changes.parse(change, self.data, asker)
        except changes.ChangeError as e:
            return str(e)
        return UNREADABLE if self.describe(proposal, {"change": change}) is None else None

    async def propose(
        self,
        client,
        chat_id,
        reply_to,
        asker,
        user_id,
        change,
        tail: list[str] | None = None,
        cancels: list | None = None,
        merge: bool = False,
        offered: list[dict] | tuple = (),
        quiet: bool = False,
        silent: bool = False,
        refusal: dict | None = None,
        reminders: bool = False,
    ) -> bool:
        """Make a change the person asked for at once; show one the AI came up with on its own and
        wait for a yes from the person it answered. In the bot's own turn (the morning plan check:
        no person and no user) the change waits for a yes from anyone in the household. tail: where
        what a made change says goes, so it joins the answer's message instead of following it.
        cancels: the reminders the answer cancels with a change that waits: they go with its yes.
        merge: the change corrects the answer before it (a follow-up), so it joins the change of
        that answer still waiting for the same yes (changes.merge) instead of replacing it.
        offered: the reminders the same answer offers, which the checkup counts as set. quiet: the
        bot's own turn, whose change nobody asked for: one that cannot be made is told only to the
        AI, never to the chat. refusal: filled with why the app did not make it (refused), `final`
        when writing it again would not help. reminders: the answer sets or cancels some, which
        fall with a change that is not made (not_saved). True when the change is made now."""
        t = self.t
        own = asker is None and user_id is None and chat_id < 0
        if merge and isinstance(change, dict):
            waiting = [
                i for i in self.pending(chat_id) if "change" in i and i.get("asker") == asker
            ]
            if waiting and isinstance(waiting[-1]["change"], dict):
                change = changes.merge(waiting[-1]["change"], change)
                cancels = [*waiting[-1].get("cancels", []), *(cancels or [])]
        pending = {"change": change, "asker": asker, "chat": chat_id}
        if refusal is not None:
            pending |= {"refusal": refusal, "reminders": reminders}

        async def say(text: str) -> None:
            if tail is None:
                await self.send(client, chat_id, text, reply_to)
            else:
                tail.append(text)

        if isinstance(change, str):
            await say(self.refused(pending, change))
            return False
        if asker is None and not own:
            pending.get("refusal", {}).update(why="members only", final=True)
            await say(t("change_members_only"))
            return False
        try:
            proposal = changes.parse(change, self.data, asker)
        except changes.ChangeError as e:
            line = self.refused(pending, e)
            if not quiet:
                await say(line)
            return False
        name = self.data.household.person(asker).name if asker else t("plan_check_who")
        if proposal.asked and (not own or self.direct):
            # the bot's own change made at once: its snapshot says so, so it undoes only its own
            item = {**pending, "name": name, **({"author": "bot"} if quiet else {})}
            before = await self.problem_keys(offered)
            line = await self.apply(item, asked=True)
            # the bot's own turn making its change at once: a refusal is the AI's to hear only
            if item.get("applied") or item.get("half") or not (quiet and self.direct):
                await say(line)
            if item.get("applied"):
                # a change still waiting for a yes on what this one just set is outdated now,
                # and no tap may make it later over this one; a quiet fix leaves its message
                # alone (an edit there would tell the chat of the fix)
                gone = self.wait_for(chat_id, None, self.outdates(proposal))
                if not silent:
                    await self.unwait(client, chat_id, gone)
                await self.checkup(client, chat_id, before, reply_to, tail, offered, not quiet)
            return bool(item.get("applied"))
        if own:
            people = self.data.settings.bot.people
            members = [p.id for p in self.data.household.people if p.id in people]
            by = [people[p] for p in members]
            if not by:
                return False
            whom = ", ".join(self.mention(p) for p in members)
        else:
            by, whom = [user_id], self.mention(asker)
        lines = self.describe(proposal, pending)
        if lines is None:
            await say(self.refused(pending, UNREADABLE))
            return False
        msgs: list[int] = []
        sent = await self.send(
            client,
            chat_id,
            t("change_confirm", name=whom, lines="\n".join(lines)),
            reply_to,
            ids=msgs,
            buttons=self.yes_no(key := secrets.token_hex(4)),
            spoken=t("voice_change_confirm", lines="\n".join(lines)),
        )
        item = {
            "key": key,
            "change": change,
            "chat": chat_id,
            "by": by,
            "asker": asker,
            "name": name,
            "ts": time.time(),
            "msg": sent,
            "msgs": msgs,
        }
        if cancels:
            item["cancels"] = list(cancels)
        # a newer change from the same person replaces their earlier one ("no, better at 15:00"),
        # and so does one on the same things from anyone
        outdated = self.outdates(proposal)
        gone = self.wait_for(
            chat_id, item, lambda i: ("change" in i and i.get("asker") == asker) or outdated(i)
        )
        await self.unwait(client, chat_id, gone)
        return False

    def pending(self, chat_id: int) -> list[dict]:
        """What waits for a yes in this chat, oldest first, without what has expired. A change 0.3.x
        left under the old key moves to the new one."""
        db, key, old_key = self.state.db, WAITING.format(chat_id), LEGACY_PENDING.format(chat_id)
        raw = db.get_kv(key)
        items = list(raw) if isinstance(raw, list) else []
        old = db.get_kv(old_key)
        if old is not None:
            items += old if isinstance(old, list) else [old] if isinstance(old, dict) else []
            db.set_kv(old_key, None)
        live = [i for i in items if time.time() - i.get("ts", 0) <= PENDING_TTL]
        if live != raw and (raw is not None or live):
            db.set_kv(key, live or None)
        return live

    def wait_for(self, chat_id: int, item: dict | None, replaces) -> list[dict]:
        """Keep an item waiting next to the others (None: no new one); `replaces(other)` drops one
        it supersedes. Returns the ones dropped, whose buttons unwait() takes away."""
        items = self.pending(chat_id)
        gone = [i for i in items if replaces(i)]
        kept = [*(i for i in items if i not in gone), *([item] if item is not None else [])]
        if gone or item is not None:
            self.state.db.set_kv(WAITING.format(chat_id), kept or None)
        return gone

    async def unwait(self, client, chat_id: int, gone: list[dict]) -> None:
        """What a newer answer outdated no longer waits: its message says so instead of buttons,
        so nobody taps a change that no longer fits."""
        for i in gone:
            await self.unbutton(client, chat_id, i.get("msg"), self.t("change_replaced"))

    def outdates(self, proposal):
        """`replaces` for wait_for: a waiting change that sets any of what `proposal` sets."""
        new = changes.touches(proposal)

        def replaces(item: dict) -> bool:
            if "change" not in item:
                return False
            try:
                old = changes.parse(item["change"], self.data, item.get("asker"))
            except changes.ChangeError:
                return False
            return bool(new & changes.touches(old))

        return replaces

    def drop(self, chat_id: int, item: dict) -> None:
        items = [i for i in self.pending(chat_id) if i != item]
        self.state.db.set_kv(WAITING.format(chat_id), items or None)
        return False

    async def answer_pending(self, client, chat_id: int, user: dict, msg: dict, text: str) -> bool:
        """A yes or no from the person a change waits for. True when the message was that answer.
        With several waiting for the same person, the answer has to reply to the one it means."""
        mine = []
        for item in self.pending(chat_id):
            by = item.get("by")
            if user.get("id") in (by if isinstance(by, list) else [by]):
                mine.append(item)
        if not mine:
            return False
        # in the group, only an answer addressed to the bot: an "ok" replying to someone else is
        # their conversation, not a yes
        addressed = self.replied(msg) or self.mentioned(text) or SPOKEN in msg
        if msg["chat"].get("type") != "private" and not addressed:
            return False
        if self.username:  # "@chefbot sí" is the answer too
            text = re.sub(rf"@{re.escape(self.username)}\b", " ", text, flags=re.IGNORECASE)
        # only a message that is nothing but the answer: "sí", "vale, sí", "no". "si quieres..."
        # or "no sé qué cenar" are other messages and leave the change waiting
        words = re.sub(r"[^\w\s]", " ", text.lower()).split()
        yes = bool(words) and set(words) <= set(self.t.raw("change_yes_words") or [])
        no = bool(words) and set(words) <= set(self.t.raw("change_no_words") or [])
        if not (yes or no):
            return False
        to = (msg.get("reply_to_message") or {}).get("message_id") if self.replied(msg) else None
        meant = [i for i in mine if to is not None and to in (i.get("msgs") or [i.get("msg")])]
        if to is not None and not meant:
            # a change 0.3.x left waiting never kept the id of its message: any reply to the bot
            # may be the yes to it
            meant = [i for i in mine if i.get("msg") is None and not i.get("msgs")]
        if to is not None and not meant:
            # a yes to another of the bot's messages (someone else's offer, an answer) is not a
            # yes to what waits for this person: it settles nothing
            return False
        if not meant and len(mine) > 1:
            await self.send(client, chat_id, self.t("pending_which"), msg["message_id"])
            return True
        pending = (meant or mine)[0]
        who = self.person_of(user.get("id", 0)) or user.get("first_name")
        self.state.db.add_chat(
            chat_id, "user", who, text.strip(), mid=msg["message_id"], asked=True
        )
        await self.settle_pending(client, chat_id, pending, yes, msg["message_id"])
        return True

    async def settle_pending(
        self, client, chat_id: int, pending: dict, yes: bool, reply_to
    ) -> None:
        """Carry out the answer to what waited (typed or tapped): its buttons go first, so it is
        answered once."""
        self.drop(chat_id, pending)
        await self.unbutton(client, chat_id, pending.get("msg"))
        if yes and "proposal" in pending:
            await self.act(client, chat_id, reply_to, pending)
            return
        before = await self.problem_keys() if yes else set()
        reply = await self.apply(pending) if yes else self.t("change_cancelled")
        if pending.get("key"):  # what the review of the answer that offered it reads
            self.settled[pending["key"]] = bool(pending.get("applied"))
        if pending.get("applied") and pending.get("cancels"):  # what the change made wrong
            gone = self.cancel_reminders(chat_id, pending["cancels"], None, True)
            if gone:
                self.quiet(chat_id, "\n".join(gone))
        await self.send(client, chat_id, reply, reply_to)
        if pending.get("applied"):
            await self.checkup(client, chat_id, before, reply_to)

    # ------------------------------------------------------------- buttons
    def yes_no(self, key: str) -> list[list[tuple[str, str]]]:
        return [[(self.t("button_yes"), f"c:{key}:y"), (self.t("button_no"), f"c:{key}:n")]]

    async def unbutton(self, client, chat_id: int, message_id, label: str | None = None) -> None:
        """Take the buttons off a message (best effort); label: one inert button saying what was
        chosen instead."""
        if not message_id:
            return
        markup = keyboard([[(label, "x")]]) if label else {"inline_keyboard": []}
        try:
            await self.call(
                client,
                "editMessageReplyMarkup",
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=markup,
            )
        except TelegramError as e:
            log.info("could not take the buttons off a message: %s", e)

    async def toast(self, client, query: dict, text: str | None = None) -> None:
        params = {"callback_query_id": query["id"]}
        if text:
            params["text"] = text
        try:
            await self.call(client, "answerCallbackQuery", **params)
        except TelegramError as e:
            log.info("could not answer a tap: %s", e)

    async def tapped(self, client, query: dict) -> None:
        """A tap on one of the bot's buttons: a yes or no to a change or a proposal (c:), to an ask
        of the provider (a:), one of the choices under an answer (o:), where a reminder offered
        goes (r:), the cancel of a reminder set (k:), or done / not done of a task (d:). Only the
        person asked (or an admin, as the item says) may tap; anyone else gets a note and nothing
        changes."""
        user, message = query.get("from") or {}, query.get("message") or {}
        chat = message.get("chat") or {}
        kind, _, rest = str(query.get("data") or "").partition(":")
        key, _, choice = rest.partition(":")
        if (
            kind not in ("c", "a", "o", "r", "k", "d")
            or not chat
            or not self.allowed(chat, user.get("id", 0))
        ):
            await self.toast(client, query)
            return
        if kind == "c":
            await self.tapped_confirm(client, query, chat["id"], key, choice == "y")
        elif kind == "a":
            await self.tapped_ask(client, query, chat["id"], key, choice == "y")
        elif kind == "r":
            await self.tapped_remind(client, query, chat, key, choice)
        elif kind == "k":
            await self.tapped_cancel(client, query, chat["id"], key, choice)
        elif kind == "d":
            await self.tapped_task(client, query, chat["id"], key, choice)
        else:
            await self.tapped_option(client, query, chat, key, choice)

    async def tapped_confirm(self, client, query, chat_id: int, key: str, yes: bool) -> None:
        user = query.get("from") or {}
        mid = (query.get("message") or {}).get("message_id")
        item = next((i for i in self.pending(chat_id) if i.get("key") == key), None)
        if item is None:
            await self.toast(client, query, self.t("tap_gone"))
            await self.unbutton(client, chat_id, mid)
            return
        by = item.get("by")
        if user.get("id") not in (by if isinstance(by, list) else [by]):
            names = ", ".join(self.mention(p) for p in self._people(by))
            await self.toast(client, query, self.t("tap_not_yours", name=names))
            return
        self.drop(chat_id, item)  # before any await: a second tap finds nothing
        await self.toast(client, query)
        who = self.person_of(user.get("id", 0)) or user.get("first_name")
        word = self.t("button_yes" if yes else "button_no")
        self.state.db.add_chat(chat_id, "user", who, word, asked=True)  # as a typed answer is
        await self.settle_pending(client, chat_id, item, yes, mid)

    def _people(self, ids) -> list[str]:
        ids = ids if isinstance(ids, list) else [ids]
        return [pid for pid, uid in self.data.settings.bot.people.items() if uid in ids]

    async def tapped_option(self, client, query, chat: dict, key: str, choice: str) -> None:
        """A choice under an answer: that person's next message, as if typed. The buttons give way
        to the one chosen."""
        user = query.get("from") or {}
        mid = (query.get("message") or {}).get("message_id")
        db, kv = self.state.db, OPTIONS.format(chat["id"])
        offers = db.get_kv(kv) or []
        item = next((o for o in offers if o.get("key") == key), None)
        if item is None or time.time() - item.get("ts", 0) > OPTIONS_TTL:
            await self.toast(client, query, self.t("tap_gone"))
            await self.unbutton(client, chat["id"], mid)
            return
        if item.get("for") and user.get("id") not in item["for"]:
            names = ", ".join(self.mention(p) for p in self._people(item["for"]))
            await self.toast(client, query, self.t("tap_not_yours", name=names))
            return
        labels = item.get("labels") or []
        if not choice.isdigit() or int(choice) >= len(labels):
            await self.toast(client, query)
            return
        label = labels[int(choice)]
        db.set_kv(kv, [o for o in offers if o.get("key") != key] or None)  # chosen once
        await self.toast(client, query)
        await self.unbutton(client, chat["id"], mid, f"✓ {label}")
        who = self.person_of(user.get("id", 0))
        # the answer to it replies to the question the choice came from
        self.take(chat["id"], user, who, {"message_id": mid}, label, asked=True, tapped=True)
        await self.drive(client, chat["id"])

    # ------------------------------------------------------------- the provider's asks
    def _asker(self, client, turn_state: Turn):
        """turn["ask"]: the provider's thread asks a person for a yes; the bot posts it."""
        loop = asyncio.get_running_loop()

        def ask(request: dict) -> None:
            def post():
                task = asyncio.create_task(self.quietly(self.pose(client, turn_state, request)))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)

            loop.call_soon_threadsafe(post)

        return ask

    def _approvers(self, turn_state: Turn, confirm_by) -> list[int]:
        """Who may answer an ask: the person the turn answers when that person is in the household,
        or the admins when it is asked of them, when the turn carries several people's messages, or
        when the asker is a stranger let in by bot.group_open."""
        users = turn_state.users()
        if confirm_by == "asker" and len(users) == 1 and self.person_of(users[0]) is not None:
            return users
        cfg = self.data.settings.bot
        return [cfg.people[pid] for pid in cfg.admins if pid in cfg.people]

    async def pose(self, client, turn_state: Turn, request: dict) -> None:
        """Post an ask with Approve and Reject. One that nobody can answer is declined at once, so
        the provider never waits for nothing."""
        if not isinstance(request, dict) or not isinstance(request.get("id"), str):
            return
        chat_id, summary = turn_state.chat, str(request.get("summary") or "").strip()
        if any(a.get("request", {}).get("id") == request["id"] for a in self.asks.values()):
            return  # asked already
        expires = request.get("expires_at")
        expires = float(expires) if isinstance(expires, int | float) else time.time() + 300
        grant = next((g for g in turn_state.grants() if not g.get("used")), None)
        if grant is not None and not turn_state.closed and summary and expires > time.time():
            grant["used"] = True  # the turn's first ask uses it up, whatever that ask is
            when = request.get("when")
            if (
                request.get("action") == "add"
                and isinstance(when, int | float)
                and abs(when - grant["at"]) < 60
            ):
                await self.preapproved(client, turn_state, request, grant, summary)
                return
        ids = self._approvers(turn_state, request.get("confirm_by"))
        if turn_state.closed or not ids or not summary or expires <= time.time():
            await self.decline(request, "no one could be asked")
            return
        key = secrets.token_hex(4)
        names = ", ".join(self.mention(p) for p in self._people(ids))
        try:
            sent = await self.send(
                client,
                chat_id,
                self.t("ask_confirm", name=names, summary=summary),
                turn_state.items[-1].mid,
                record=False,
                spoken=self.t("voice_ask", summary=summary),
                buttons=[
                    [
                        (self.t("button_approve"), f"a:{key}:y"),
                        (self.t("button_reject"), f"a:{key}:n"),
                    ]
                ],
            )
        except TelegramError as e:
            log.warning("could not post an ask: %s", e)
            await self.decline(request, "no one could be asked")
            return
        self.asks[key] = {
            "request": request,
            "by": ids,
            "chat": chat_id,
            "msg": sent,
            "expires": expires,
        }
        if turn_state.closed:  # the turn ended while it was posted
            await self.close_asks(client, turn_state, [key])
        else:
            turn_state.asks.append(key)

    async def preapproved(self, client, turn_state: Turn, request, grant, summary) -> None:
        """The ask a reminder's "in the calendar" tap asked for: approved by that tap, and the
        chat sees what was approved and how it went."""
        try:
            out = await llm.answer(
                self.data,
                request,
                {
                    "approved": True,
                    "by": str(grant["by"]),
                    "note": "approved with the reminder's calendar button",
                },
            )
        except Exception as e:  # noqa: BLE001
            log.warning("a preapproved ask failed: %s", safe(e))
            out = {"ok": False, "error": type(e).__name__}
        said = (
            self.t("ask_done")
            if out.get("ok")
            else self.t("ask_failed", error=str(out.get("error") or "?")[:300])
        )
        await self.send(
            client,
            turn_state.chat,
            f"{self.t('ask_preapproved', summary=summary)}\n{said}",
            turn_state.items[-1].mid,
            record=False,
        )

    async def decline(self, request: dict, note: str, by: str = "bot") -> dict:
        try:
            return await llm.answer(self.data, request, {"approved": False, "by": by, "note": note})
        except Exception as e:  # noqa: BLE001  the ask expires on the provider's side anyway
            log.warning("could not decline an ask: %s", safe(e))
            return {"ok": None, "error": None}

    async def tapped_ask(self, client, query, chat_id: int, key: str, yes: bool) -> None:
        user = query.get("from") or {}
        item = self.asks.get(key)
        mid = (query.get("message") or {}).get("message_id")
        if item is None or item["expires"] <= time.time():
            self.asks.pop(key, None)
            await self.toast(client, query, self.t("tap_gone"))
            await self.unbutton(client, chat_id, mid)
            return
        if user.get("id") not in item["by"]:
            names = ", ".join(self.mention(p) for p in self._people(item["by"]))
            await self.toast(client, query, self.t("tap_not_yours", name=names))
            return
        self.asks.pop(key)  # answered once
        await self.toast(client, query)
        label = self.t("button_approve" if yes else "button_reject")
        await self.unbutton(client, chat_id, item["msg"], f"✓ {label}")
        try:
            out = await llm.answer(
                self.data,
                item["request"],
                {"approved": yes, "by": str(user.get("id")), "note": None},
            )
        except Exception as e:  # noqa: BLE001
            log.warning("an ask's answer failed: %s", safe(e))
            out = {"ok": False, "error": type(e).__name__}
        if not yes:
            return  # the turn's answer says what came of it
        said = (
            self.t("ask_done")
            if out.get("ok")
            else self.t("ask_failed", error=str(out.get("error") or "?")[:300])
        )
        await self.send(client, chat_id, said, item["msg"], record=False)

    async def close_asks(self, client, turn_state: Turn, keys=None, note=None) -> None:
        """The turn ended (or a message of it was edited): its open asks lose their buttons. With
        a note, each is declined with it first and the chat hears why."""
        for key in keys if keys is not None else list(turn_state.asks):
            item = self.asks.pop(key, None)
            if key in turn_state.asks:
                turn_state.asks.remove(key)
            if item is None:
                continue
            if note:
                await self.decline(item["request"], note)
            await self.unbutton(client, item["chat"], item["msg"])
            if note:
                await self.send(
                    client, item["chat"], self.t("ask_edited"), item["msg"], record=False
                )

    async def expire_asks(self, client) -> None:
        for key, item in list(self.asks.items()):
            if item["expires"] <= time.time():
                self.asks.pop(key, None)
                await self.unbutton(client, item["chat"], item["msg"])

    # ------------------------------------------------------------- edits
    async def edited(self, client, msg: dict) -> None:
        """An edited message, handled by where it is (see the module's docstring). It is never a
        yes or a no, and never runs a command."""
        chat, user = msg["chat"], msg.get("from", {})
        text = (msg.get("text") or "").strip()
        if not text or text.startswith("/") or not self.allowed(chat, user.get("id", 0)):
            return
        chat_id, db = chat["id"], self.state.db
        who = self.person_of(user.get("id", 0))
        name = self.data.household.person(who).name if who else user.get("first_name") or "?"
        calls = chat.get("type") == "private" or self.mentioned(text) or self.replied(msg)
        # bot.answer_scope all: a group message without a mention was answered too, so its edit
        # is handled as the edit of one that called the bot, still as a line without a mention
        hears = self.hears(chat, user)
        text = self.reply_tag(msg) + text  # as it was stored
        row = db.find_chat(chat_id, msg["message_id"])
        if row is None:  # never stored: a new message if it now calls the bot
            if calls or hears:
                self.take(chat_id, user, who, msg, text, asked=calls, heard=not calls)
                await self.drive(client, chat_id)
            return
        before, now = self.clean(row["text"]), self.clean(text)
        asked = bool(row["asked"]) if row["asked"] is not None else calls
        # its correction may get nothing at all, as the line itself could (context.NO_REPLY)
        heard = hears and not asked
        asked = asked or heard
        if before == now and (asked or not calls):
            return  # formatting only: nothing changes, not even who it calls
        turn_state = self.running.get(chat_id)
        with self.qlock:
            queued = next((i for i in self.queues.get(chat_id, []) if i.row == row["id"]), None)
            if queued is not None:  # still waiting: the new text goes, the debounce starts over
                queued.ts = self.clock()
        if queued is not None:
            db.edit_chat(row["id"], text)
            return
        if turn_state is not None and row["id"] in turn_state.rows():
            db.edit_chat(row["id"], text)
            note = (
                f"[{name} edited a message of this turn. Reconsider your answer with the new "
                f"wording.]\nBefore: {before}\nNow: {now}"
            )
            # queued before any await: the running turn takes it, or the chat's loop runs it next
            self.take(chat_id, user, who, None, note, asked=not heard, corrects=True, heard=heard)
            await self.close_asks(client, turn_state, note=f"editado: {now}")
            await self.drive(client, chat_id)  # the turn may have ended meanwhile
            return
        if not asked:
            if not calls:
                db.edit_chat(row["id"], text)
                return
            # the edit adds the mention: a new message to answer. Its row moves to now, so a turn
            # that already took the old wording as context does not count it as seen
            db.delete_chat(row["id"])
            self.take(chat_id, user, who, msg, text, asked=True)
            await self.drive(client, chat_id)
            return
        db.edit_chat(row["id"], text)
        said = (db.answer_after(chat_id, row["id"]) or "")[:1500]
        if heard:  # it may have had no answer at all, and its edit may need none either
            note = (
                f"[{name} edited a message without a mention. Check whether what you did or said "
                f"about it still holds with the new wording.]\nBefore: {before}\nNow: {now}"
            )
        else:
            note = (
                f"[{name} edited a message you already answered. Check whether your answer still "
                f"holds with the new wording, and say what changes.]\nBefore: {before}\nNow: {now}"
            )
        # a line without a mention may have had no answer (or been kept before the mode was on): what
        # the bot said next may be about something else, so only an answered line's answer goes
        if said and not heard:
            note += f"\nYour answer was: {said}"
        self.take(chat_id, user, who, msg, note, asked=not heard, log_mid=False, heard=heard)
        await self.drive(client, chat_id)

    def clean(self, text: str) -> str:
        """A message's words without the bot's @handle."""
        if self.username:
            text = re.sub(rf"@{re.escape(self.username)}\b", " ", text, flags=re.IGNORECASE)
        return " ".join(text.split())

    async def apply(self, pending: dict, asked: bool = False) -> str:
        """Make a change and say what came of it, in one line naming what it touched and the page
        that shows it (changes.summary), never the values. Settings and recipes are one git commit
        in the data repo; menu changes are written under state/. asked: nobody saw the change yet;
        the field by field lines go into the commit either way. One change at a time, from its
        first check to its last write: another one in between would make half of it wrong. A stop
        waits for it too: a commit goes on in its thread, so the rest of the change must follow."""
        work = asyncio.create_task(self._apply(pending, asked))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            await asyncio.wait([work])
            if pending.get("chat") is not None and not work.cancelled() and not work.exception():
                self.quiet(pending["chat"], work.result())  # nobody is left to say it
            raise

    async def _apply(self, pending: dict, asked: bool) -> str:
        async with self.writing:
            return await self._make(pending, asked)

    def _store(self, proposal: changes.Proposal, who: str | None) -> None:
        """The pantry and what was done of a step, in the database: all of it or none."""
        db = self.state.db
        with db.whole():
            if proposal.pantry:
                pantry.correct(self.data, db, proposal.pantry)
            # what someone said in words of a step, as its buttons would store it
            for key, state in proposal.tasks.items():
                db.mark_task(key, state, who)
        self.close_sessions(list(proposal.tasks), who)

    async def _make(self, pending: dict, asked: bool) -> str:
        t = self.t
        try:
            # the data may have moved on since the proposal
            proposal = changes.parse(pending["change"], self.data, pending.get("asker"))
        except changes.ChangeError as e:
            return self.refused(pending, e)
        lines = self.describe(proposal, pending)
        if lines is None:
            return self.refused(pending, UNREADABLE)
        if proposal.tasks:  # before anything is written: a task the list does not have
            today = self.state.today()
            known = {
                x.key
                for x in tasklist.tasks_for(
                    self.data,
                    self.state.db,
                    today - dt.timedelta(days=TASK_CHANGE_DAYS),
                    today + dt.timedelta(days=13),
                )
            }
            gone = sorted(set(proposal.tasks) - known)
            if gone:
                return self.refused(pending, f"no task {', '.join(gone)}; use the keys under Tasks")
        out, sha, fresh = [], None, True

        def half(made: changes.Proposal, *left: str) -> str:
            """Only part of the change was saved before the rest broke: says which part is in and
            which is not. Never tried again: a second try would make the first part twice."""
            pending.get("refusal", {}).update(why="only part was saved", final=True)
            pending["half"] = True
            rest = {k: v for k, v in pending["change"].items() if k in left}
            done = changes.summary(made, self.data, t)
            return "\n".join([done, *out, self.not_saved(pending, rest)])

        author = pending.get("author", "person")
        retired = changes.retired(proposal, self.data)
        if (
            proposal.edits
            or proposal.recipe is not None
            or proposal.recipes
            or proposal.notes
            or proposal.ingredients
        ):
            token = os.environ.get("SMP_GIT_WRITE_TOKEN", "")
            if not token:
                by_hand = t("change_manual") + "\n\n" + "\n".join(changes.manual(proposal))
                # nothing the AI writes again would save it: only the lines to copy go out
                pending.get("refusal", {}).update(why="no token to save files", final=True)
                # what is at home of a food the data does not have yet waits for that food: its
                # lot would belong to no ingredient
                later = [iid for iid in proposal.pantry if iid in proposal.ingredients]
                if later:
                    names = ", ".join(proposal.ingredients[i].get("name") or i for i in later)
                    by_hand += "\n\n" + t("change_manual_pantry", foods=names)
                    proposal.pantry = {k: v for k, v in proposal.pantry.items() if k not in later}
                # what is told as done below is only what the app can save without the token
                proposal = replace(
                    proposal, edits=[], recipe=None, recipes={}, notes=[], ingredients={}
                )
                if not (proposal.plan or proposal.pantry or proposal.tasks):
                    return by_hand
                out.append(by_hand)
            else:
                saved = lines[: len(lines) - len(proposal.plan) - len(proposal.pantry)]
                # the subject names what changed; the body has the steps too
                subject = "; ".join(
                    x.removeprefix("• ").rstrip(":") for x in saved if x.startswith("• ")
                )
                how = "" if asked else " and confirmed there"
                message = (
                    f"chat: {subject[:120]}\n\nAsked by {pending.get('name', '?')} in the chat"
                    f"{how}.\n\n" + "\n".join(saved) + "\n"
                )
                rehearsal = None
                if proposal.plan:  # all or nothing: the menu is written after the commit
                    rehearsal = partial(
                        changes.rehearse, self.data, proposal, self.state.today(), author
                    )
                try:
                    sha = await asyncio.to_thread(
                        changes.apply, self.data.root, proposal, message, token, rehearsal
                    )
                    try:
                        await asyncio.to_thread(self.state.reload)
                    except Exception as e:  # noqa: BLE001  saved all the same: the next sync loads it
                        log.warning("reload after a saved change failed: %s", safe(e))
                        fresh = False
                except changes.ChangeError as e:
                    log.warning("settings change failed: %s", e)
                    if isinstance(e, changes.GitError):  # no other change would go through either
                        pending.get("refusal", {})["final"] = True
                    return self.refused(pending, e, saving=True)
                except Exception as e:  # noqa: BLE001
                    log.warning("settings change failed: %s", safe(e))
                    pending.get("refusal", {})["final"] = True  # broken, not refused: no second try
                    return self.refused(pending, type(e).__name__, saving=True)
                log.info("change saved as %s", sha)
        if retired and sha:
            # the recipe left a meal: the days already planned from tomorrow on lose it too
            try:
                start = self.state.today() + dt.timedelta(days=1)
                # on data that could not be read again, the menu would be drawn as before the change
                n = (
                    await asyncio.to_thread(menu.retire, self.data, retired, start)
                    if fresh
                    else None
                )
            except Exception as e:  # noqa: BLE001  the recipe is saved; the plan keeps it for now
                log.warning("replacing a retired recipe failed: %s", safe(e))
                n = None
            if n is None:
                out.append(t("recipe_replan_failed"))
            elif n:
                out.append(t("recipe_replanned", n=n))
        if proposal.plan and not fresh:
            return half(replace(proposal, plan=[], pantry={}, tasks={}), *AUTO_KEYS)
        if proposal.plan:
            try:
                await asyncio.to_thread(
                    menu.apply, self.data, proposal.plan, self.state.today(), author
                )
            except Exception as e:  # noqa: BLE001
                known = isinstance(e, menu.MenuError)
                if not known:
                    log.warning("menu change failed: %s", safe(e))
                    pending.get("refusal", {})["final"] = True
                line = self.refused(pending, e if known else type(e).__name__, saving=not known)
                if sha:  # the files are saved all the same: say so, and what was not
                    return half(replace(proposal, plan=[], pantry={}, tasks={}), *AUTO_KEYS)
                return "\n".join([*out, line])
        try:
            if proposal.pantry or proposal.tasks:  # like the menu: no token needed
                await asyncio.to_thread(self._store, proposal, pending.get("asker"))
        except Exception as e:  # noqa: BLE001
            log.warning("saving the pantry or a step failed: %s", safe(e))
            pending.get("refusal", {})["final"] = True
            line = self.refused(pending, type(e).__name__, saving=True)
            if sha or proposal.plan:
                return half(replace(proposal, pantry={}, tasks={}), "pantry", "tasks")
            return "\n".join([*out, line])
        if sha or proposal.plan or proposal.pantry or proposal.tasks:
            done = changes.summary(proposal, self.data, t)
            link = self.change_link(proposal)
            out.insert(0, f"{done}\n{link}" if link else done)
        pending["applied"] = True  # every way it failed returned above
        return "\n".join(out)

    def change_link(self, proposal: changes.Proposal) -> str:
        """The page that shows what a made change touched: the recipe, the week or the list."""
        if not self.data.settings.base_url:
            return ""
        rids = [*([str(proposal.recipe.get("id"))] if proposal.recipe else []), *proposal.recipes]
        if rids:
            return self.link(self.t("link_recipe"), f"/recipe/{rids[0]}")
        if proposal.plan:
            return self.link(self.t("link_week"), "/week")
        if proposal.pantry or proposal.ingredients:
            return self.link(self.t("link_list"), "/list")
        return ""

    def describe(self, proposal: changes.Proposal, pending: dict) -> list[str] | None:
        """The change's lines in the household's words; None when the app cannot word it (a bug):
        that change is refused, and the turn and every other part of the answer go on."""
        try:
            return changes.describe(proposal, self.data, self.t)
        except Exception:
            log.exception("could not describe a change")
            return None

    def refused(self, pending: dict, error, saving: bool = False) -> str:
        """What the chat reads when a change could not be made: a plain line in the household's
        language, naming what was not saved. The reason (often the app's own words, in English)
        goes only to the AI, through the chat's record, so it can fix the change in the next
        answer."""
        chat = pending.get("chat")
        if chat is not None:
            also = "; nor were its reminders set or cancelled" if pending.get("reminders") else ""
            note = f"[the change was refused: {error}{also}]"
            self.state.db.add_chat(chat, "assistant", None, note)
        log.info("change refused: %s", error)
        if "refusal" in pending:
            pending["refusal"]["why"] = str(error)
        line = self.t("change_failed" if saving else "change_invalid")
        what = self.not_saved(pending, pending.get("change"))
        return f"{what} {line}" if what else line

    def not_saved(self, pending: dict, raw) -> str:
        """The line that names what was not saved of a change block; "" when nothing of it can be
        named. The answer's reminders fall with it: they were written for a change nobody made."""
        what = changes.unsaved(raw, self.data, self.t)
        if pending.get("reminders"):
            what = ", ".join(
                [what or self.t("change_part_unnamed"), self.t("change_part_reminders")]
            )
            pending.get("refusal", {})["named"] = True
        return self.t("change_not_saved", what=what) if what else ""

    # ------------------------------------------------------------- proposals
    async def offer(self, client, chat_id, reply_to, asker, user_id, proposal: dict) -> None:
        """Show something the plugin would do outside the chat and wait for the right yes: the
        asker's, or an admin's. A step that changes nothing runs at once, in the background."""
        t, cfg = self.t, self.data.settings.bot
        if user_id is None:  # the bot's own turn (the plan check): nobody asked it, nobody to tell
            log.info("a proposal of the bot's own turn was dropped")
            return
        if asker is None:
            await self.send(client, chat_id, t("proposal_members_only"), reply_to)
            return
        pending = {
            "proposal": proposal,
            "asker": asker,
            "user": user_id,
            "name": self.data.household.person(asker).name,
            "ts": time.time(),
        }
        if proposal["confirm_by"] == "none":
            await self.send(client, chat_id, proposal["summary"], reply_to)
            task = asyncio.create_task(self.act(client, chat_id, reply_to, pending))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return
        if proposal["confirm_by"] == "admins":
            admins = [pid for pid in cfg.admins if pid in cfg.people]
            ids = [cfg.people[pid] for pid in admins]
            names = ", ".join(self.mention(pid) for pid in admins)
        else:
            ids, names = [user_id], self.mention(asker)
        if not ids:
            await self.send(client, chat_id, t("proposal_no_admins"), reply_to)
            return
        where, answer_to = chat_id, reply_to
        if chat_id > 0 and user_id not in ids:
            # nobody else can write in this private chat: the admins answer in the group
            if self.chat_id is None:
                await self.send(client, chat_id, t("proposal_admins_no_group"), reply_to)
                return
            where, answer_to = self.chat_id, None
        msgs: list[int] = []
        key = secrets.token_hex(4)
        sent = await self.send(
            client,
            where,
            t("proposal_confirm", name=names, summary=proposal["summary"]),
            answer_to,
            ids=msgs,
            buttons=self.yes_no(key),
            spoken=t("voice_proposal_confirm", summary=proposal["summary"]),
        )
        if where != chat_id:
            await self.send(client, chat_id, t("proposal_in_group", name=names), reply_to)
        item = {**pending, "key": key, "by": ids, "msg": sent, "msgs": msgs}
        gone = self.wait_for(
            where, item, lambda i: (i.get("proposal") or {}).get("id") == proposal["id"]
        )
        await self.unwait(client, where, gone)

    async def act(self, client, chat_id: int, reply_to: int, pending: dict) -> None:
        """Have the plugin carry out a proposal and post what came of it. Follow-ups are offered on
        behalf of the same asker. While it runs it is written down, so a restart can say it was
        cut off instead of leaving the asker waiting."""
        mark = {"id": uuid.uuid4().hex, "chat": chat_id, "reply_to": reply_to, "ts": time.time()}
        db = self.state.db
        db.set_kv(RUNNING, [*(db.get_kv(RUNNING) or []), mark])
        try:
            await self._act(client, chat_id, reply_to, pending)
        except asyncio.CancelledError:
            raise  # the bot is stopping: the mark stays, and the next start says so
        except BaseException:
            self._unmark(mark)
            raise
        self._unmark(mark)

    def _unmark(self, mark: dict) -> None:
        db = self.state.db
        left = [m for m in db.get_kv(RUNNING) or [] if m.get("id") != mark["id"]]
        db.set_kv(RUNNING, left or None)

    async def interrupted(self, client) -> None:
        """Once at start: tell each chat whose proposal was running when the bot stopped that it
        was cut off, so the asker knows to ask again."""
        db = self.state.db
        for m in db.get_kv(RUNNING) or []:
            try:
                await self.send(
                    client,
                    m["chat"],
                    self.t("proposal_interrupted"),
                    m.get("reply_to"),
                    record=False,
                )
            except Exception as e:  # noqa: BLE001  best effort, like any other notice
                log.warning("could not report an interrupted proposal: %s", safe(e))
        db.set_kv(RUNNING, None)

    async def _act(self, client, chat_id: int, reply_to: int, pending: dict) -> None:
        try:
            out = await asyncio.wait_for(
                llm.act(self.data, pending["proposal"]), timeout=ACT_TIMEOUT
            )
            if out.text:
                try:  # a plugin's text may carry Markdown and run long: rendered and folded,
                    # never shown raw or cut (the plugin writes it for the household)
                    await self.send(
                        client, chat_id, render.brief(out.text), reply_to, markdown=True
                    )
                except TelegramError as e:  # what follows still runs: the work is already done
                    log.warning("could not say how a proposal went: %s", safe(e))
            for proposal in out.proposals:
                await self.offer(
                    client, chat_id, reply_to, pending["asker"], pending.get("user"), proposal
                )
        except Exception as e:  # noqa: BLE001
            log.warning("a proposal failed: %s", safe(e))
            said = (
                self.t("proposal_unsupported")
                if isinstance(e, llm.NoAct)
                else self.t("proposal_failed", error=safe(e))
            )
            try:
                await self.send(
                    client,
                    chat_id,
                    said,
                    reply_to,
                    record=False,
                )
            except Exception as e2:  # noqa: BLE001  the reply is best effort
                log.warning("could not report the failed proposal: %s", safe(e2))

    async def check_group(self, client, me: dict) -> None:
        """Say once at start when the group's mentions cannot reach the bot."""
        extra = self.data.settings.bot.model_extra or {}
        if extra.get("respond") == "all" or extra.get("wake_words"):
            log.warning(
                "bot.respond and bot.wake_words are gone: in a group the bot answers only its "
                "@handle and replies to it"
            )
        if self.chat_id is None or me.get("can_read_all_group_messages"):
            return
        try:
            m = await self.call(client, "getChatMember", chat_id=self.chat_id, user_id=me.get("id"))
        except TelegramError as e:
            log.info("could not check the bot's group rights: %s", e)
            return
        if m.get("status") not in ("administrator", "creator"):
            log.warning(
                "privacy mode is on and the bot is not an admin of group %s: it sees only commands "
                "and replies, not mentions (make it an admin, or BotFather /setprivacy)",
                self.chat_id,
            )

    # ------------------------------------------------------------- profile
    MENU = (
        "today",
        "tomorrow",
        "week",
        "list",
        "batch",
        "weight",
        "waist",
        "craving",
        "water",
        "pills",
        "about",
        "reminders",
        "pair",
        "devices",
        "new",
        "help",
    )

    async def sync_profile(self, client) -> None:
        """Command menu and descriptions in English (default) and in the household's language."""
        for locale in dict.fromkeys(("en", self.data.locale)):
            t = Translator(locale)
            lang = {} if locale == "en" else {"language_code": locale}
            names = t.raw("bot_commands") or {}
            calls = (
                (
                    "setMyCommands",
                    {
                        "commands": [
                            {"command": names.get(c, c), "description": t(f"bot_cmd_{c}")}
                            for c in self.MENU
                        ]
                    },
                ),
                ("setMyShortDescription", {"short_description": t("bot_short")}),
                ("setMyDescription", {"description": t("bot_about_intro")}),
            )
            for method, params in calls:  # each on its own: one failure never skips the rest
                try:
                    await self.call(client, method, **params, **lang)
                except TelegramError as e:  # the profile is nice to have; never stop the bot
                    log.warning("could not update the bot profile (%s %s): %s", locale, method, e)

    # ------------------------------------------------------------- commands
    async def cmd_about(self, who, arg, user, chat=None) -> str:
        return self.presentation()

    def presentation(self) -> str:
        """Everything the bot does for this household, from the real settings."""
        t, data = self.t, self.data
        cfg = data.settings
        menu = t("bot_about_menu")
        if data.household.calendar.ics_env:
            menu += " " + t("bot_about_calendar")
        lines = [
            t("bot_about_title"),
            "",
            menu,
            "",
            t("bot_about_daily"),
            "",
            t("bot_about_list"),
        ]
        reminders = [r for r in cfg.reminders if r.enabled]
        if reminders:
            lines += ["", t("bot_about_reminders")]
            for r in reminders:
                days = (
                    t("bot_about_daily_days")
                    if r.days == "daily"
                    else ", ".join(t.raw("days")[WEEKDAYS.index(d)] for d in r.days)
                )
                # plain names: describing a reminder must not notify the people it is for
                who = ", ".join(data.household.person(p).name for p in r.people) if r.people else ""
                everyone = who or ", ".join(p.name for p in data.household.people)
                if r.kind == "message":  # the text as it will be sent, up to its first ": "
                    sent = r.text.format(names=everyone, today=t.date(self.state.today()))
                    label = sent.split(": ")[0] if ": " in sent else sent
                elif r.kind == "meal":
                    label = t("bot_about_kind_meal", meal=t(f"meal_{r.meal}").lower())
                else:
                    label = t(f"bot_about_kind_{r.kind}")
                key = (
                    "bot_about_reminder_for"
                    if who and r.kind != "message"
                    else "bot_about_reminder"
                )
                lines.append(
                    t(key, label=label.strip(), times=", ".join(r.at), days=days, people=who)
                )
        lines += ["", t("bot_about_log"), "", t("bot_about_ask")]
        if cfg.bot.voice and cfg.transcription.provider != "none":
            lines.append(t("bot_about_voice"))
        if llm.sees_files(data):
            lines.append(t("bot_about_files"))
        if cfg.llm.provider == "none":
            lines.append(t("bot_no_llm"))
        else:
            lines += ["", self.tt("bot_about_changes"), "", self.tt("bot_about_once")]
        if cfg.bot.private_chats:
            lines += ["", t("bot_about_private")]
        if cfg.base_url:
            lines += ["", self.link(t("link_app"), "/")]
        return "\n".join(lines)

    async def cmd_help(self, who, arg, user, chat=None) -> str:
        return self.t("bot_help")

    async def cmd_new(self, who, arg, user, chat=None) -> str:
        """Start the chat's AI conversation over: the provider's session and the kept messages go."""
        chat_id = (chat or {}).get("id")
        if chat_id is None:
            return self.t("bot_new")
        async with self.ai:  # never in the middle of an answer for this chat
            conv = self.state.db.get_kv(f"bot.conversation.{chat_id}") or {}
            self.state.db.set_kv(f"bot.conversation.{chat_id}", None)
            self.state.db.set_kv(WAITING.format(chat_id), None)
            self.state.db.set_kv(LEGACY_PENDING.format(chat_id), None)
            self.state.db.clear_chat(chat_id)
            self.state.db.set_kv(OPTIONS.format(chat_id), None)
            self.held.pop(chat_id, None)
            self.retries.pop(chat_id, None)
            with self.qlock:
                self.queues.pop(chat_id, None)
                self.queued(chat_id)
            self.unmade.pop(chat_id, None)
            self.recorded.pop(chat_id, None)
            self.again.discard(chat_id)
        if conv.get("id"):
            try:
                await llm.forget(self.data, conv["id"])
            except Exception as e:  # noqa: BLE001  the new conversation starts either way
                log.warning("could not drop the old conversation: %s", safe(e))
        return self.t("bot_new")

    async def cmd_today(self, who, arg, user, chat=None) -> str:
        return self.day_text(self.state.today(), self._viewer(who, chat))

    async def cmd_tomorrow(self, who, arg, user, chat=None) -> str:
        return self.day_text(self.state.today() + dt.timedelta(days=1), self._viewer(who, chat))

    @staticmethod
    def _viewer(who, chat) -> str | None:
        """In a private chat, the person writing: only their own pills are shown."""
        return who if chat and chat.get("type") == "private" else None

    def day_text(self, day: dt.date, viewer: str | None = None) -> str:
        t = self.t
        plan = plan_for(self.data, day)
        if not plan or not plan.day(day):
            return t("paused_day" if day in paused_days(self.data) else "no_plan_day")
        pds = person_days(self.data, self.state.db, plan, day)
        # pills are household data: never for people outside it (bot.group_open)
        show_pills = not self.data.settings.bot.group_open
        lines = [t.date(day).capitalize()]
        menu_rows = day_menu(self.data, plan.day(day))
        for meal, rec in menu_rows:
            if meal == "nibble":
                continue
            lines.append(f"\n{ICONS[meal]} {t('meal_' + meal)}: {rec.name}")
            if meal != "side" and (away := away_text(self.data, t, day, meal)):  # lunch says it
                lines.append(f"  {away}")
            for pd in pds:
                pl = pd.plates.get(meal)
                if pl:
                    lines.append(f"  {pd.name}: " + "; ".join(pl.lines))
                pills = pd.pills.get(meal) if meal in ("breakfast", "lunch", "dinner") else None
                if pills and show_pills and viewer in (None, pd.person_id):
                    names = " · ".join(f"{x.name} {x.dose}".strip() for x in pills)
                    lines.append(f"  💊 {pd.name}: {names}")
        if show_pills:  # pills that go with no meal
            for pd in pds:
                if viewer not in (None, pd.person_id):
                    continue
                for slot in ("waking", "bedtime"):
                    if pd.pills.get(slot):
                        names = " · ".join(f"{x.name} {x.dose}".strip() for x in pd.pills[slot])
                        lines.append(f"💊 {pd.name}, {t('pills_' + slot).lower()}: {names}")
        picks = [rec for meal, rec in menu_rows if meal == "nibble"]
        if picks:
            lines.append("\n" + t("nibble", items=", ".join(r.name for r in picks)))
        lines.append("")
        for pd in pds:
            lines.append(
                t(
                    "kcal_protein",
                    kcal=round(pd.kcal),
                    kcal_target=pd.kcal_target,
                    protein=round(pd.protein),
                    protein_target=int(pd.protein_target),
                )
                + f" ({pd.name})"
            )
        lines.append(self.link(t("link_day"), f"/?d={day.isoformat()}"))
        return "\n".join(lines)

    async def cmd_week(self, who, arg, user, chat=None) -> str:
        t = self.t
        today = self.state.today()
        monday = today - dt.timedelta(days=today.weekday())
        plan = plan_for(self.data, today)
        if not plan:
            return t("no_plan_week")
        lines = [t("week_of", date=t.date(monday, False))]
        paused = paused_days(self.data)
        for i in range(7):
            d = plan.day(monday + dt.timedelta(days=i))
            if not d and monday + dt.timedelta(days=i) in paused:
                lines.append(f"{t.raw('days_short')[i]}: {t('paused_short')}")
            if d:
                dishes = " · ".join(
                    f"{ICONS[meal]} {rec.name}"
                    + (f" ({away})" if (away := away_text(self.data, t, d.date, meal)) else "")
                    for meal, rec in day_menu(self.data, d)
                    if meal not in ("side", "nibble")
                )
                lines.append(f"{t.raw('days_short')[i]}: {dishes}")
        lines.append(self.link(t("link_week"), f"/week?d={monday.isoformat()}"))
        return "\n".join(lines)

    async def cmd_list(self, who, arg, user, chat=None) -> str:
        t = self.t
        today = self.state.today()
        monday = today - dt.timedelta(days=today.weekday())
        plans = Plans(self.data)  # every plan: an opening session may cook in a week before its own
        if plans.plan(monday) is None and not plans.shops(monday):
            return t("no_plan_week")
        shop = shopping_list(self.data, self.state.db, plans, monday, t, today=today)
        lines = [t("shopping_title", date=t.date(monday, False))]
        for store in shop.stores:
            lines.append(f"\n{store.name}")
            for line in store.lines:  # the product and packs to take, as the web list shows
                need = f"{line.ingredient.name}: {line.amount}"
                lines.append(f"- {line.pick.text(t)} ({need})" if line.pick else f"- {need}")
            if store.total:
                lines.append(t("shopping_total", total=t.money(store.total)))
        lines.append(self.link(t("link_list"), f"/list?d={monday.isoformat()}"))
        return "\n".join(lines)

    async def cmd_batch(self, who, arg, user, chat=None) -> str:
        t = self.t
        today = self.state.today()
        monday = today - dt.timedelta(days=today.weekday())
        plans = Plans(self.data)
        blocks = []
        for s, sheet in (
            x
            for i in range(7)
            for x in session_sheets(self.data, self.state.db, plans, monday + dt.timedelta(days=i))
        ):
            dishes = self.sheet_text(sheet)
            if dishes:
                when = session_when(t, s.morning, session_at(self.data, s.date, s.morning))
                blocks.append(t("batch_cook", date=t.date(s.date), when=when) + "\n\n" + dishes)
        if not blocks:
            return t("batch_none")
        lines = [t("batch_title", date=t.date(monday, False)), *("\n" + b for b in blocks)]
        lines.append(self.link(t("link_sheet"), f"/batch?d={monday.isoformat()}"))
        return "\n".join(lines)

    def _need_person(self, who, user):
        if who is None:
            return self.t("bot_unknown_person", id=user.get("id"))
        return None

    def _number(self, arg: str) -> float | None:
        m = NUMBER.search(arg)
        return float(m.group(1).replace(",", ".")) if m else None

    async def cmd_weight(self, who, arg, user, chat=None) -> str:
        if err := self._need_person(who, user):
            return err
        kg = self._number(arg)
        if kg is None:
            return self.t("bot_bad_number")
        try:
            self.state.db.add_weight(who, self.state.today(), kg, source="bot")
        except ValueError:
            return self.t("bot_bad_number")
        return self.t("bot_logged_weight", kg=kg, name=self.data.household.person(who).name)

    async def cmd_waist(self, who, arg, user, chat=None) -> str:
        if err := self._need_person(who, user):
            return err
        cm = self._number(arg)
        if cm is None:
            return self.t("bot_bad_number")
        try:
            self.state.db.add_waist(who, self.state.today(), cm)
        except ValueError:
            return self.t("bot_bad_number")
        return self.t("bot_logged_waist", cm=cm, name=self.data.household.person(who).name)

    async def cmd_craving(self, who, arg, user, chat=None) -> str:
        if err := self._need_person(who, user):
            return err
        n = self._number(arg)
        if n is None:
            return self.t("bot_bad_number")
        n = int(max(0, min(10, n)))
        self.state.db.set_daily(who, self.state.today(), craving=n)
        return self.t("bot_logged_craving", n=n, name=self.data.household.person(who).name)

    async def cmd_water(self, who, arg, user, chat=None) -> str:
        if err := self._need_person(who, user):
            return err
        n = self.state.db.bump_water(who, self.state.today(), int(self._number(arg) or 1))
        return self.t("bot_logged_water", n=n, name=self.data.household.person(who).name)

    async def cmd_pair(self, who, arg, user, chat=None) -> str:
        """A code that pairs a phone app with this household, for ten minutes, once.

        Private chat only. A code is a credential: in the group everyone present would read it,
        guests included when bot.group_open is set.
        """
        if err := self._need_person(who, user):
            return err
        if (chat or {}).get("type") != "private":
            return self.t("bot_pair_private_only")
        from . import devices as dv

        code, ttl = dv.make_code(self.state.db, who)
        return self.t("bot_pair_code", code=dv.spaced(code), minutes=int(ttl // 60))

    async def cmd_devices(self, who, arg, user, chat=None) -> str:
        """The paired phones, and `/dispositivos quitar <n>` to take one away."""
        if err := self._need_person(who, user):
            return err
        if (chat or {}).get("type") != "private":
            return self.t("bot_pair_private_only")
        names = {p.id: p.name for p in self.data.household.people}
        word, _, rest = arg.strip().partition(" ")
        if word.lower() in {"quitar", "remove", "revoke", "borrar"}:
            n = self._number(rest)
            if n is None:
                return self.t("bot_bad_number")
            if not self.state.db.revoke_device(int(n)):
                return self.t("bot_devices_unknown", id=int(n))
            return self.t("bot_devices_revoked", id=int(n))
        rows = self.state.db.devices()
        if not rows:
            return self.t("bot_devices_none")
        lines = [
            self.t(
                "bot_devices_row",
                id=d["id"],
                name=d["name"],
                who=names.get(d.get("person") or "", "—"),
                seen=(d.get("last_seen") or "—")[:16].replace("T", " "),
            )
            for d in rows
        ]
        return self.t("bot_devices_head") + "\n" + "\n".join(lines)

    async def cmd_pills(self, who, arg, user, chat=None) -> str:
        if err := self._need_person(who, user):
            return err
        self.state.db.set_daily(who, self.state.today(), pills_lunch=1)
        return self.t("bot_pills_logged", name=self.data.household.person(who).name)

    # ------------------------------------------------------------- reminders
    def due(self, now: dt.datetime) -> list:
        """(reminder, at) pairs whose time is within the last 10 minutes today."""
        from .model import WEEKDAYS

        out = []
        for r in self.data.settings.reminders:
            if not r.enabled:
                continue
            if r.days != "daily" and WEEKDAYS[now.weekday()] not in r.days:
                continue
            for at in r.at:
                h, m = (int(x) for x in at.split(":"))
                when = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if when <= now < when + dt.timedelta(minutes=10):
                    out.append((r, at))
        return out

    def review(self, chat: int, day: dt.date) -> None:
        """The weekly review: a turn the bot asks itself, before the week's shopping, to check the
        coming week against everything the household said, fix what does not fit with menu
        changes, and tell the group what to do. It is answered like any message, so the AI uses
        the same changes and reminders; nobody has to ask."""
        monday = day + dt.timedelta(days=(7 - day.weekday()) % 7)
        text = self.t("review_turn", week=self.t.date(monday), d=monday.isoformat())
        self.take(chat, {"first_name": self.t("review_who")}, None, None, text, True, review=True)

    def reminder_text(self, r, day: dt.date) -> str | None:
        t, data, db = self.t, self.data, self.state.db
        people = [p for p in data.household.people if not r.people or p.id in r.people]
        names = ", ".join(self.mention(p.id) for p in people)
        if r.kind == "message":
            return r.text.format(names=names, today=t.date(day))
        if r.kind in ("shopping", "defrost"):  # the day's tasks (tasks.py), as the pages list them
            kind = "shop" if r.kind == "shopping" else "defrost"
            said = [
                x.text
                for x in tasklist.still_open(self.state.db, self.kitchen_tasks(day, day))
                if x.kind == kind
            ]
            return "\n".join(dict.fromkeys(said)) or None
        if r.kind == "batch":
            return self.batch_message(day)
        plan = plan_for(data, day)
        if not plan:
            return None
        if r.kind == "day":
            return self.menu_text(plan, day)
        if r.kind == "meal":
            d = plan.day(day)
            rid = getattr(d, r.meal) if d else None
            if not rid or rid not in data.recipes or data.household.nobody_at(day, r.meal):
                return None
            rec = data.recipes[rid]
            where, cook = "", ""
            if r.meal == "lunch":
                cook = tasklist.unconfirmed_cook(db, Plans(data), d)
            if r.meal == "lunch" and cook != tasklist.NOT_DONE and not rec.has("out"):
                gap = (day - d.lunch_cook).days
                where = (
                    t("lunch_ready")
                    if rec.has("ready")
                    else t("lunch_fresh")
                    if gap == 0
                    else t(
                        "lunch_fridge" if gap <= rec.fridge_days else "lunch_freezer",
                        date=t.date(d.lunch_cook),
                    )
                )
            text = t(
                "reminder_meal",
                meal=t("meal_" + r.meal),
                dish=self.recipe_url(rid, day, rec.name),
                where=where,
            )
            text = text.rstrip()  # no word of where it comes from: a dinner, a lunch not cooked
            if cook:
                text += "\n" + tasklist.cook_note(t, cook, d.lunch_cook)
            if away := away_text(data, t, day, r.meal):
                text += "\n" + away
            return text + (f"\n▶ {rec.video}" if rec.video else "")
        if r.kind == "pills_lunch":
            todo = []
            for p in people:
                if not p.pills_on(day).get("lunch"):
                    continue
                rows = db.daily(p.id, day)
                done = (
                    rows and rows[0]["day"] == day.isoformat() and rows[0].get("pills_lunch") == 1
                )
                if not done:
                    todo.append(t("reminder_pills_lunch", name=self.mention(p.id)))
            return "\n".join(todo) or None
        return None

    def kitchen_tasks(self, first: dt.date, last: dt.date) -> list[tasklist.Task]:
        """The task list (tasks.py) in this household's words: the chat's reminders and the pages
        say the same tasks."""
        return tasklist.tasks_for(self.data, self.state.db, first, last, bot=self)

    def batch_message(self, day: dt.date) -> str | None:
        """The evening batch reminder, from the day's tasks (batch_jobs: nothing already answered,
        nor a dish the chat's own reminders have someone cook): today's afternoon session and
        tomorrow morning's (a session cooked the morning a lunch is eaten is said the evening
        before, or nobody hears of it), the dried pulses to leave in water tonight and what to take out of the
        freezer for tomorrow, even when today is paused."""
        t = self.t
        tomorrow = day + dt.timedelta(days=1)
        jobs = self.batch_jobs(day)
        said = []
        for x in jobs:
            if x.key == f"cook:{day.isoformat()}:pm":
                url = self.link(t("link_sheet"), tasklist.session_path(day, False))
                said.append(t("reminder_batch", dishes=x.line, url=url))
            if x.key == f"cook:{tomorrow.isoformat()}:am":
                url = self.link(t("link_sheet"), tasklist.session_path(tomorrow, True))
                key = "reminder_batch_morning" if x.at == MORNING else "reminder_batch_from"
                said.append(t(key, time=x.at, dishes=x.line, url=url))
        tonight = [x for x in jobs if x.day == day and x.source == "auto"]
        soaks = [x.line for x in jobs if x.kind == "soak"]
        if soaks:
            url = self.link(t("link_sheet"), f"/batch?d={tomorrow.isoformat()}")
            said.append(t("reminder_soak", items="\n".join(soaks), url=url))
        thaws = [x.line for x in tonight if x.kind == "thaw"]
        if thaws:
            url = self.link(t("link_day"), f"/?d={tomorrow.isoformat()}")
            said.append(t("reminder_thaw", items="\n".join(thaws), url=url))
        return "\n\n".join(said) or None

    def batch_jobs(self, day: dt.date) -> list[tasklist.Task]:
        """The tasks the evening batch reminder says (batch_message), in its order, as they stand
        now: a session done, called off or already said by the chat's reminders is not said again,
        and nothing is soaked for it (still_open)."""
        tomorrow = day + dt.timedelta(days=1)
        jobs = tasklist.still_open(self.state.db, self.kitchen_tasks(day, tomorrow))
        cooks = [next((x for x in jobs if x.key == k), None) for k in self.evening_sessions(day)]
        out = [left for x in cooks if x and (left := self.left_to_say(x, day))]
        tonight = [x for x in jobs if x.day == day and x.source == "auto"]
        return out + [x for k in ("soak", "thaw") for x in tonight if x.kind == k]

    @staticmethod
    def evening_sessions(day: dt.date) -> tuple[str, str]:
        """The sessions the evening of `day` announces: its own and the next morning's."""
        return tasklist.session_key(day, False), tasklist.session_key(
            day + dt.timedelta(days=1), True
        )

    def left_to_say(self, cook: tasklist.Task, day: dt.date) -> tasklist.Task | None:
        """A session without the dishes the chat's own reminders of that afternoon or evening
        already have someone cook (tasks.told): moved to another hour in the chat, or started, it
        is not announced a second time. One marked not done has nobody cook it. Nor the dishes
        someone answered for already. None when nothing is left."""
        rows = self.chat_rows_of(day)
        said = self.state.db.task_states([f"r:{r['id']}" for r in rows])
        rows = [r for r in rows if said.get(f"r:{r['id']}") != tasklist.NOT_DONE]
        own = {rid: tasklist.dish_key(cook.key, rid) for rid, _ in cook.dishes}
        answered = self.state.db.task_states(own.values())
        gone = {rid for rid, k in own.items() if k in answered}
        return self.without(cook, gone | set(tasklist.told(cook, rows)))

    def without(self, cook: tasklist.Task, gone: set[str]) -> tasklist.Task | None:
        """A session without those dishes: its buttons answer only for the ones left, since the
        message says nothing of the others. None when none is left."""
        if not gone & {rid for rid, _ in cook.dishes}:
            return cook
        for s, sheet in session_sheets(self.data, self.state.db, Plans(self.data), cook.day):
            if tasklist.session_key(s.date, s.morning) == cook.key:
                cooks = {rid for rid, _ in cook.dishes} - gone
                left = [b for b in sheet if b.recipe.id in cooks]
                keys = dict.fromkeys(tasklist.dish_key(cook.key, b.recipe.id) for b in left)
                part = tasklist.cook_task(self.data, s, left, self)
                return replace(part, keys=tuple(keys)) if left else None
        return cook

    def chat_rows_of(self, day: dt.date) -> list[dict]:
        """The household chat's reminders of that afternoon and evening, sent or still to come:
        the ones that can take the place of what the evening message announces."""
        db, noon = self.state.db, dt.datetime.combine(day, dt.time(12, 0), self._zone())
        end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0, 0), self._zone())
        rows = [*db.reminders(self.chat_id), *db.reminders(self.chat_id, "sent")]
        return [r for r in rows if noon.timestamp() <= r["at"] < end.timestamp()]

    def close_sessions(self, keys: list[str], who) -> None:
        """What an answer about a dish (its chat reminder, or its part of a session) says of its
        session, when the evening message left it out for that reminder (left_to_say: that
        evening's session, or the next morning's): with every dish cooked the session is done; and
        one of them not done after all, or its answer taken back, takes that back, for that dish
        only, so the morning asks."""
        db, zone, days = self.state.db, self._zone(), set()
        for k in keys:
            if k.startswith("r:") and k[2:].isdigit() and (r := db.reminder(int(k[2:]))):
                days.add(dt.datetime.fromtimestamp(r["at"], zone).date())
            elif k.startswith("cook:") and k.count(":") == 3:
                _, day, when, _ = k.split(":")
                days.add(dt.date.fromisoformat(day) - dt.timedelta(days=when == "am"))
        try:
            for day in days:
                for x in self.kitchen_tasks(day, day + dt.timedelta(days=1)):
                    if x.key in self.evening_sessions(day):
                        self._close_session(x, self.chat_rows_of(day), keys, who)
        except Exception as e:  # noqa: BLE001  a broken plan: the answers themselves are stored
            log.warning("could not match a reminder to its session: %s", safe(e))

    def _close_session(self, x: tasklist.Task, rows: list[dict], keys: list[str], who) -> None:
        db = self.state.db
        told = tasklist.told(x, rows)
        mine = {rid: {tasklist.dish_key(x.key, rid)} for rid, _ in x.dishes}
        for rid, rs in told.items():
            mine[rid] |= {f"r:{r['id']}" for r in rs}
        touched = {rid for rid, ks in mine.items() if ks & set(keys)}
        if not touched:
            return
        states = tasklist.dish_states(db, x)
        back = set(keys) - set(db.task_states(keys))  # answers taken back
        undone = {r for r in touched if states[r] == tasklist.NOT_DONE or mine[r] & back}
        if undone and tasklist.state(db, x.key) == tasklist.DONE:
            own = db.task_states([tasklist.dish_key(x.key, rid) for rid in undone])
            with db.whole():
                db.mark_task(x.key, tasklist.UNKNOWN, who)  # with the answers for its single dishes
                for key, known in own.items():  # the answer just given stays
                    db.mark_task(key, known, who)
                for rid, known in states.items():  # the others stay as they were
                    if known == tasklist.DONE and rid not in undone:
                        db.mark_task(tasklist.dish_key(x.key, rid), known, who)
        elif not undone and set(states.values()) == {tasklist.DONE}:
            db.mark_task(x.key, tasklist.DONE, who)

    def reminder_tasks(self, r, day: dt.date) -> list[tasklist.Task]:
        """The tasks a reminder of the settings says on that day, each to be marked done. A message
        that says "only if the session was done" of a lunch carries that session's buttons too, so
        the warning can be cleared where it is read."""
        if r.kind == "batch":
            return self.batch_jobs(day)
        if r.kind in ("shopping", "defrost"):
            kind = "shop" if r.kind == "shopping" else "defrost"
            out = [x for x in self.kitchen_tasks(day, day) if x.kind == kind]
            if r.kind == "defrost" and out:
                out += self.if_cooked(day + dt.timedelta(days=1))
            return out
        if r.kind == "day" or (r.kind == "meal" and r.meal == "lunch"):
            return self.if_cooked(day)
        return []

    def if_cooked(self, day: dt.date) -> list[tasklist.Task]:
        """The sessions a lunch of `day` counts on when nobody said they were done (the "if" its
        messages say: tasks.unconfirmed_cook)."""
        plans = Plans(self.data)
        d = plans.day(day)
        if not tasklist.unconfirmed_cook(self.state.db, plans, d):
            return []
        keys = set(tasklist.session_keys(plans, d))
        found = [x for x in self.kitchen_tasks(d.lunch_cook, d.lunch_cook) if x.key in keys]
        return [y for x in found if (y := self.without(x, self.known_dishes(x) - {d.lunch}))]

    def known_dishes(self, cook: tasklist.Task) -> set[str]:
        """The dishes of a session someone answered for: nobody is asked about them again."""
        states = tasklist.dish_states(self.state.db, cook)
        return {rid for rid, known in states.items() if known != tasklist.UNKNOWN}

    def unanswered(self, day: dt.date) -> list[tasklist.Task]:
        """The tasks of the tasks.ASK_DAYS before `day` nobody marked and nobody was asked about
        yet (tasks.tracked: the chat's own reminders only from the household group, where the
        question goes, and nothing from before the buttons existed)."""
        db = self.state.db
        first = day - dt.timedelta(days=tasklist.ASK_DAYS)
        found = tasklist.tracked(self.data, db, first, day - dt.timedelta(days=1), bot=self)
        said = db.task_states([x.key for x in found])
        asked = db.get_kv(TASK_ASKED) or {}
        # a chat reminder to cook a dish of that day's session is the session: asked once
        sessions = [x for x in found if x.kind == "cook" and x.source == "auto"]
        cooks = {(x.day, *d) for x in sessions for d in x.dishes}
        left = [
            x
            for x in found
            if x.key not in said
            and x.key not in asked
            and not x.over
            and not (x.source == "chat" and x.kind == "cook" and (x.day, x.recipe, x.eat) in cooks)
        ]
        # of a session, only the dishes nobody answered for
        parts = [self.without(x, self.known_dishes(x)) if x in sessions else x for x in left]
        return [x for x in parts if x]

    def task_what(self, x: tasklist.Task) -> str:
        """A task in one line of plain words, for the list its buttons number. Whole: the app never
        cuts a message, the model writes it short (REMINDER_CHARS)."""
        text = x.text or x.line
        if x.kind == "cook":  # the session's sheet link says nothing of the task
            text = _TRAILING_LINK.sub(".", text).removesuffix(" " + self.t("link_sheet"))
        text = " ".join(_LINK.sub(r"\1", text).split())
        return text

    def task_buttons(
        self, found: list[tasklist.Task], together: dict[str, list[str]] | None = None
    ) -> tuple[list[str], list]:
        """One row of done / not done per task, and each task's line ("n. what" when there are
        several, so the numbers on the buttons say which is which). Each task is kept under a short
        id (TASK_BUTTONS): callback data holds 64 bytes, a key may not fit. together: a step of a
        rewritten slot (once_steps) that says several reminders' steps at once, by its key: its
        buttons mark every one of them. A session said without some of its dishes marks only the
        ones it says (Task.keys), under an id of its own."""
        if not found:
            return [], []
        t, db = self.t, self.state.db
        kept = db.get_kv(TASK_BUTTONS) or {}
        many = len(found) > 1
        lines, rows = [], []
        for n, x in enumerate(found, 1):
            sid = hashlib.sha256(" ".join([x.key, *x.keys]).encode()).hexdigest()[:12]
            what = self.task_what(x)
            kept.pop(sid, None)  # the newest last, so the oldest go first
            kept[sid] = {"key": x.key, "what": what, "kind": x.kind, "day": x.day.isoformat()}
            keys = (together or {}).get(x.key) or list(x.keys)
            if keys:
                kept[sid]["keys"] = keys
            # a reminder said in several steps is done when each of them is
            parts = {k: [s for s, ks in (together or {}).items() if k in ks] for k in keys}
            if parts := {k: v for k, v in parts.items() if len(v) > 1}:
                kept[sid]["parts"] = parts
            pre = f"{n}. " if many else ""
            lines.append(pre + what)
            rows.append(
                [(pre + t("task_done"), f"d:{sid}:y"), (pre + t("task_not_done"), f"d:{sid}:n")]
            )
        db.set_kv(TASK_BUTTONS, dict(list(kept.items())[-TASK_BUTTONS_KEEP:]))
        return lines, rows

    def reorganise(self, client, chat: int, who, text: str, uid: int | None = None) -> None:
        """A turn the bot asks itself to reorganise the rest of the week around a task. In the
        group it is the bot's own (who None), like the weekly review: any member confirms what it
        proposes. In a private chat it runs as that person (who and uid), so the facts are only
        what they may see and they confirm it themselves; either way a change it makes waits for
        that tap (Item.auto), even one marked asked."""
        if self.data.settings.llm.provider == "none":
            return
        user = {"first_name": self.t("task_who")} | ({"id": uid} if uid is not None else {})
        self.take(chat, user, who, None, text, True, auto=True)
        self.spawn(self.drive(client, chat))

    def batch_text(self, data, plan, day: dt.date, session) -> str:
        """The session's dishes, one block each: servings, cooking time, lunches, split by person."""
        ids = {x.recipe for x in session.dishes}
        sheet = batch_sheet(data, self.state.db, plan, day)
        return self.sheet_text([b for b in sheet if b.recipe.id in ids])

    def sheet_text(self, sheet) -> str:
        """A batch sheet's dishes for the chat, one block each, with each recipe's page."""
        names = {p.id: p.name for p in self.data.household.people}
        names["guests"] = self.t("guests_name")
        return "\n\n".join(
            batch_dish_text(self.t, b, names) + "\n" + self.sheet_url(b)
            if b.containers
            else batch_dish_text(self.t, b, names)
            for b in sheet
        )

    def sheet_url(self, b, label: str | None = None) -> str:
        """A session dish's place on the cooking sheet: the amounts for everything cooked that
        day with the steps under them. Its recipe page is sized for one meal, so from a session
        it showed other amounts than the sheet."""
        day = (b.cook or b.containers[0].eat).isoformat()
        return self.link(label or self.t("link_recipe"), f"/batch?d={day}#{b.anchor}")

    def recipe_url(self, recipe: str, eaten, label: str | None = None) -> str:
        """The recipe's page for the day the dish is eaten, as words to tap (the dish's name, or
        "Recipe"): every reminder about a dish carries it, so the cook has the recipe one tap away."""
        day = eaten.isoformat() if isinstance(eaten, dt.date) else str(eaten)
        return self.link(label or self.t("link_recipe"), f"/recipe/{recipe}?d={day}")

    def menu_text(self, plan, day: dt.date) -> str | None:
        """The whole day's menu in a few lines, with where lunch comes from and the day's page."""
        t, data = self.t, self.data
        d = plan.day(day)
        if not d:
            return None
        lines = [t("reminder_day", date=t.date(day))]
        picks = []
        for meal, rec in day_menu(data, d):
            if meal == "nibble":
                picks.append(rec.name)
                continue
            line = f"{ICONS[meal]} {t('meal_' + meal)}: {rec.name}"
            nobody = data.household.nobody_at(day, meal)
            away = away_text(data, t, day, meal) if meal != "side" else ""  # side: lunch says it
            if meal == "lunch" and not rec.has("out") and not nobody:
                from .portions import lunch_status

                plans = Plans(data)
                line += f" · {lunch_status(data, self.state.db, plans, d, t)[1]}"
                if away:
                    line, away = f"{line} · {away}", ""
                if cook := tasklist.unconfirmed_cook(self.state.db, plans, d):
                    line += "\n" + tasklist.cook_note(t, cook, d.lunch_cook)
            if away:
                line += f" · {away}"
            lines.append(line)
        if picks:
            lines.append(f"{ICONS['nibble']} {t('nibble_title')}: {', '.join(picks)}")
        missing = pantry.unbought(data, self.state.db, plan, day)
        if missing:
            lines.append(
                t(
                    "reminder_day_missing",
                    items=", ".join(f"{ing.name} ({rec.name})" for ing, rec in missing),
                    url=self.link(t("link_list"), f"/list?d={day.isoformat()}"),
                )
            )
        lines.append(self.link(t("link_day"), f"/?d={day.isoformat()}"))
        return "\n".join(lines)

    async def tick_reminders(self, client) -> None:
        chat = self.chat_id
        if chat is None:
            return
        now = dt.datetime.now(ZoneInfo(self.data.household.timezone))
        at_once: dict[str, list] = {}
        for r, at in self.due(now):
            if self.state.db.was_sent(r.id, now.date(), at):
                continue
            if r.kind == "review":
                self.review(chat, now.date())
                self.state.db.mark_sent(r.id, now.date(), at)
                self.spawn(self.drive(client, chat))
                continue
            at_once.setdefault(at, []).append(r)
        # a reminder of the chat due now brings forward the app's own of the next MERGE_S, so
        # the two go as one message at the earlier time
        due = [r for r in self.state.db.reminders(chat) if r["at"] <= now.timestamp()]
        first = due[0]["at"] if due else None
        for r, hm, start in self.app_times(now.date()) if first else []:
            if (
                now.timestamp() < start <= first + MERGE_S
                and r.kind != "review"
                and not self.state.db.was_sent(r.id, now.date(), hm)
                and self._says(r, now.date())
            ):
                at_once.setdefault(hm, []).append(r)
        for at, rs in at_once.items():  # reminders due at one time go as one message
            day = now.date()
            said, own = [], {}
            for r in rs:
                text = self.reminder_text(r, day)
                if text:
                    said.append(text)
                    own |= {x.key: x for x in self.reminder_tasks(r, day)}
            own = list(own.values())
            own = tasklist.still_open(self.state.db, own)
            # the chat's own reminders due within MERGE_S go in the same message
            h, m = (int(x) for x in at.split(":"))
            start = dt.datetime.combine(day, dt.time(h, m), now.tzinfo).timestamp()
            # brought forward: the window of the chat's reminder that brought it
            end = (start if start <= now.timestamp() else first) + MERGE_S
            once = [r for r in self.state.db.reminders(chat) if r["at"] <= end] if said else []
            once = await self.live_once(client, once)
            # the morning's day message asks about what nobody marked in the last days
            fresh = self.unanswered(day) if any(r.kind == "day" for r in rs) else []
            # each says its day: its words are of then («Tonight, leave to soak»)
            ask = [
                replace(x, text=self.t("task_ask_day", date=self.t.date(x.day), what=x.text))
                for x in fresh
                if x.key not in {y.key for y in own}
            ]
            steps, texts, together, dropped = self.once_steps(once, now.timestamp())
            lines, rows = self.task_buttons(own + steps + ask, together)
            # a lunch carries the buttons of its whole session: its other dishes are said too
            more = any(r.kind != "batch" for r in rs) and any(
                x.kind == "cook" and len({rid for rid, _ in x.dishes}) > 1 for x in own
            )
            if own and (len(lines) > 1 or more):
                said.append("\n".join(lines[: len(own)]))
            if once:
                names = self.once_names(once)
                if names:  # each person named once, at the top
                    said.insert(0, f"⏰ {names}")
                many = len(lines) > 1
                said.append(
                    "\n".join(
                        (f"{n}. " if many else "" if names else "⏰ ") + x
                        for n, x in enumerate(texts, len(own) + 1)
                    )
                )
            if ask:
                start = len(own) + len(steps)
                said.append(self.t("task_ask_title") + "\n" + "\n".join(lines[start:]))
            complete = True
            if said:
                more = {"buttons": rows} if rows else {}
                try:
                    keep = {"asked": [x.key for x in fresh], "day": day.isoformat()}
                    complete = await self._send_notice(
                        client, chat, "\n\n".join(said), keep=keep, **more
                    )
                except TelegramError as e:
                    if e.code in (400, 403):  # the folded ones fail with it, like on their own
                        for r in once:
                            self.state.db.settle_reminder(r["id"], "failed")
                    raise
            self.settle_slot(once, dropped)  # only after Telegram took it
            for r in rs:
                self.state.db.mark_sent(r.id, day, at)
            if fresh and complete:  # else once its rest arrives (send_rest)
                await self.asked(client, chat, fresh, day)

    async def asked(self, client, chat, fresh: list[tasklist.Task], day: dt.date) -> None:
        """The morning's question is in the chat, buttons and all."""
        self.mark_asked(fresh, day)
        await self.reorganise_unanswered(client, chat, fresh, day)

    async def reorganise_unanswered(self, client, chat, fresh: list[tasklist.Task], day) -> None:
        """A turn about the steps just asked about, only those a dish still to come counts on
        (doctor's unconfirmed): a session whose dishes were all eaten, or a defrost of a lunch
        already gone, changes nothing in the week and gets only its buttons."""
        try:
            found = await asyncio.to_thread(doctor.problems, self.data, self.state.db, day)
        except Exception as e:  # noqa: BLE001  the buttons are out; only the turn is lost
            log.warning("the consistency check failed: %s", safe(e))
            return
        hangs = {p.key.removeprefix("unconfirmed:") for p in found if p.kind == "unconfirmed"}
        steps = [x for x in fresh if x.key in hangs]
        if steps:
            what = "; ".join(f"{self.task_what(x)} ({x.key})" for x in steps)
            self.reorganise(client, chat, None, self.tt("task_unanswered_turn", tasks=what))

    def mark_asked(self, found: list[tasklist.Task], day: dt.date) -> None:
        """Remember that these tasks were asked about, for the ASK_DAYS they could be again."""
        db = self.state.db
        old = (day - dt.timedelta(days=2 * tasklist.ASK_DAYS)).isoformat()
        kept = {k: v for k, v in (db.get_kv(TASK_ASKED) or {}).items() if v >= old}
        kept |= {x.key: day.isoformat() for x in found}
        db.set_kv(TASK_ASKED, kept)

    def announcement(self, start: dt.date) -> str | None:
        """The new menu in a few lines: the links to each week's menu, list and batch sheet."""
        t = self.t
        plan = plan_for(self.data, start)
        if not plan:
            return None
        lines = [t("plan_ready", first=t.date(plan.start), last=t.date(plan.end - dt.timedelta(1)))]
        monday = plan.start
        while monday < plan.end:
            d = monday.isoformat()
            lines.append(
                t(
                    "plan_ready_week",
                    date=t.date(monday, False),
                    week=self.link(t("link_week"), f"/week?d={d}"),
                    list=self.link(t("link_list"), f"/list?d={d}"),
                    batch=self.link(t("link_sheet"), f"/batch?d={d}"),
                )
            )
            monday += dt.timedelta(days=7)
        return "\n".join(lines)

    async def tick_announce(self, client) -> None:
        """A plan the app drew is told to the chat once the plan check has judged the plan as it
        stands (tick_plan runs it at once); what it found is raised in the chat right after. A
        check that does not end within ANNOUNCE_WAIT_S lets the announcement go, saying so; its
        raise is owed all the same, and goes once the check judges the plan (raise_plan)."""
        from .scheduler import ANNOUNCE

        chat, db, data = self.chat_id, self.state.db, self.data
        raw = db.get_kv(ANNOUNCE)
        if chat is None or not raw:
            return
        late = checked = False
        if data.settings.llm.provider != "none":
            kept = db.get_kv(verifier.PLAN_KEY) or {}
            _, key = await asyncio.to_thread(verifier.plan_brief, data, db, self.state.today())
            checked = kept.get("key") == key
            if not checked:
                since = self.announce_since.setdefault(raw, self.clock())
                if self.clock() - since < ANNOUNCE_WAIT_S:
                    db.set_kv(verifier.PLAN_RETRY, True)  # the check goes at this tick
                    return
                late = True
        text = self.announcement(dt.date.fromisoformat(raw))
        if text:
            await self._send_notice(
                client, chat, text + (f"\n\n{self.t('review_failed')}" if late else "")
            )
        db.set_kv(ANNOUNCE, None)  # only after Telegram took it
        self.announce_since.pop(raw, None)
        await self.raise_plan(client, at_once=True)

    # ------------------------------------------------------------- one-off reminders
    def _zone(self) -> ZoneInfo:
        return ZoneInfo(self.data.household.timezone)

    def now(self) -> dt.datetime:
        """The household's local time now; the plan raise reads its clock here."""
        return dt.datetime.now(self._zone())

    def checkup_chat(self) -> int | None:
        """Where the plan's problems go: bot.checkup_chat, else the household group."""
        cfg = self.data.settings.bot
        return cfg.checkup_chat if cfg.checkup_chat is not None else self.chat_id

    def _when(self, at: float) -> str:
        """A reminder's time as the household reads it: "Sunday 18 Oct, 18:00"."""
        local = dt.datetime.fromtimestamp(at, self._zone())
        return self.t("reminder_when", date=self.t.date(local.date()), time=f"{local:%H:%M}")

    def _person(self, pid) -> str | None:
        return pid if pid in {p.id for p in self.data.household.people} else None

    def _remind_for(self, named, asker=None) -> str | None:
        """Who a reminder set from the chat is for: the person it names, else bot.reminders_for
        (the one who cooks) when set, whoever asked, else the one who asked."""
        cook = self.data.settings.bot.reminders_for
        return self._person(named) or self._person(cook) or self._person(asker)

    def _remind_to(self, r: dict, chat: int | None = None) -> str | None:
        """Who a reminder of the chat calls, stored or offered. One that names a person stays with
        them. The usual recipient (_remind_for) gives way to the first of bot.people who is at home
        when they are away (Person.away, out or packed): for the meal on the day the dish is eaten,
        for that day's dinner when the step comes on an earlier day (a soak or a thaw the evening
        before). Read when it is said, so a trip changed later moves it back. In a private chat it
        stays with the person: nobody else reads it there. chat: where an offered one is asked."""
        person = self._remind_for(r.get("person"))
        named = self._person(r.get("person")) and not (r.get("usual") or r.get("default"))
        reached = self.data.settings.bot.people
        if named or person is None or not r.get("recipe") or not r.get("date"):
            return person
        if r.get("chat", chat) in reached.values():
            return person
        on = dt.datetime.fromtimestamp(r["at"], self._zone()).date()
        meal = "dinner"
        if on.isoformat() == r["date"]:
            try:
                day = Plans(self.data).day(on)
            except Exception as e:  # noqa: BLE001  a broken plan must not hold a reminder back
                log.warning("could not look up a reminder's meal: %s", safe(e))
                return person
            meal = next((m for m in MEALS if day and getattr(day, m) == r["recipe"]), None)
        home = self.data.household
        if meal is None or not home.person(person).away_at(on, meal):
            return person
        return next(
            (p.id for p in home.people if p.id in reached and not p.away_at(on, meal)), person
        )

    def _offered(self, listed: list[dict], who) -> list[dict]:
        """The reminders an answer listed that can be kept: a time still to come, within
        REMIND_DAYS, for a person of the household (_remind_for; default: it named nobody)."""
        zone, now, out = self._zone(), time.time(), []
        for r in listed:
            try:
                at = dt.datetime.strptime(r["when"], "%Y-%m-%d %H:%M").replace(tzinfo=zone)
            except (KeyError, TypeError, ValueError):
                log.warning("a reminder of an answer was not kept: its time cannot be read")
                continue
            if not now + 60 <= at.timestamp() <= now + REMIND_DAYS * 86400:
                log.warning(
                    "a reminder of an answer was not kept: %s is past or too far", r["when"]
                )
                continue
            person = self._remind_for(r.get("person"), who)
            text = self._plain_ids(r["text"])
            item = {"at": at.timestamp(), "text": text, "person": person, "done": None}
            if not self._person(r.get("person")):
                item["default"] = True
            if r.get("set"):
                item["set"] = True
            if r.get("recipe") and self._links(r["recipe"], r.get("date")):
                item["recipe"], item["date"] = r["recipe"], r["date"]
                if r.get("kind"):
                    item["kind"] = r["kind"]
            out.append(item)
        return out

    def _plain_ids(self, text: str) -> str:
        """A reminder's words without the recipe ids the AI copied from its data: the household
        reads the dish's name. One in brackets goes, the words before it say the dish."""

        def name(m: re.Match) -> str:
            rec = self.data.recipes.get(m["id"])
            if rec is None:
                return m[0]
            return "" if m["open"] and m["close"] else m[0].replace(m["id"], rec.name)

        return _RECIPE_ID.sub(name, text).strip() or text

    def _sound_cancels(self, listed: list[dict], items: list[dict]) -> list[int]:
        """The ids of the reminders an answer cancels that may go. When one of its new reminders
        could not be read or kept (`items` are the ones that were), it may be the one that takes a
        cancelled one's place, and the step would be lost: then only a cancel whose step a kept one
        clearly says again goes (_again; each takes the place of one), and the rest stay."""
        cancels = [r for r in listed if "cancel" in r]
        ids = [int(r["cancel"]) for r in cancels]
        if len(items) == len(listed) - len(cancels) and not any(r.get("refused") for r in cancels):
            return ids
        sound, free = [], list(items)
        for rid in ids:
            old = self.state.db.reminder(rid)
            new = next((r for r in free if old and self._again(old, r, True)), None)
            if new is not None:
                free = [r for r in free if r is not new]
                sound.append(rid)
        if len(sound) < len(ids):
            log.warning(
                "reminders %s stay: a new reminder listed with their cancel was not kept",
                sorted(set(ids) - set(sound)),
            )
        return sound

    def _links(self, recipe: str, date) -> bool:
        """A dish link the menu backs: that recipe on that day. A wrong one is dropped, so the
        reminder is not cancelled the moment it is set."""
        try:
            day = dt.date.fromisoformat(str(date))
        except ValueError:
            return False
        if doctor.serves(self.data, recipe, day):
            return True
        log.info("a reminder's dish link is not on the menu: %s on %s", recipe, day)
        return False

    def _offers(self) -> list[dict]:
        return [o for o in self.state.db.get_kv(REMIND) or [] if isinstance(o, dict)]

    def _remind_rows(self, key: str, items: list[dict]) -> list[list[tuple[str, str]]]:
        """Each reminder's buttons (here, in the calendar, nothing), each on its own row and saying
        what it sets (_remind_label), or one inert button saying what became of it. Without the
        calendar only «here» is offered: an offer nobody taps does nothing anyway, and the offer
        says so."""
        rows = []
        calendar = self.data.settings.bot.reminder_calendar
        for n, r in enumerate(items):
            if r.get("done"):
                rows.append([("✓ " + self._remind_label(r, r["done"]), "x")])
                continue
            rows.append([(self._remind_label(r, "here"), f"r:{key}:{n}h")])
            if calendar:
                rows.append([(self._remind_label(r, "calendar"), f"r:{key}:{n}c")])
                rows.append([(self._remind_label(r, "nothing"), f"r:{key}:{n}x")])
        return rows

    def _remind_label(self, r: dict, choice: str) -> str:
        """A reminder button: "🔔 Mon 2, 21:30 · Soak the chickpeas", so two reminders' buttons
        never read the same. Short enough for a button on its own row (REMIND_WHAT)."""
        local = dt.datetime.fromtimestamp(r["at"], self._zone())
        when = f"{self.t.raw('days_short')[local.weekday()]} {local.day}, {local:%H:%M}"
        what = " ".join(str(r.get("text") or "").split())
        if len(what) > REMIND_WHAT:
            what = what[: REMIND_WHAT - 1].rsplit(" ", 1)[0].rstrip(" ,.;:") + "…"
        return self.t(f"remind_{choice}", when=when, what=what)

    def chat_reminders(self, chat_id: int) -> str:
        """The reminders set in this chat still to come, with their ids, so the AI can cancel the
        ones a change made wrong instead of asking the household to delete them."""
        rows = self.state.db.reminders(chat_id)[:20]
        out = []
        if rows:
            out.append("\n## Reminders set in this chat, still to come (id: when, for whom: text)")
        for r in rows:
            pid = self._remind_to(r) if self._person(r["person"]) else None
            who = f", {self.data.household.person(pid).name}" if pid else ""
            local = dt.datetime.fromtimestamp(r["at"], self._zone())
            step = f", {r['kind']}" if r.get("kind") else ""
            dish = f" (about {r['recipe']} on {r['date']}{step})" if r.get("recipe") else ""
            out.append(f"- {r['id']}: {local:%Y-%m-%d %H:%M}{who}: {r['text']}{dish}")
        live = [
            r
            for o in self._offers()
            if o.get("chat") == chat_id and time.time() - o.get("ts", 0) <= REMIND_TTL
            for r in o.get("items") or []
            if not r.get("done")
        ]
        if live:
            out.append(
                "\n## Reminders offered in this chat, nobody tapped them yet (a new reminders "
                "block replaces this offer: list again the ones that still hold, leave out the "
                "ones the chat has since made wrong)"
            )
        for r in live:
            local = dt.datetime.fromtimestamp(r["at"], self._zone())
            out.append(f"- {local:%Y-%m-%d %H:%M}: {r['text']}")
        return "\n".join(out)

    async def offer_reminders(self, client, chat_id, listed, covered, reply_to) -> None:
        """The reminders an answer listed, in one message with buttons for each (settle_reminders,
        then the offer). Nothing happens until a tap; untapped, the offer expires (REMIND_TTL) as
        nothing."""
        items = await self.settle_reminders(client, chat_id, listed, covered, reply_to)
        if items:
            text, rows, key = self.remind_offer(items, chat_id)
            sent = await self.send(
                client,
                chat_id,
                text,
                reply_to,
                markdown=True,
                buttons=rows,
                spoken=self.t("voice_reminders"),
            )
            await self.keep_offer(client, chat_id, key, sent, items, covered, alone=True)

    async def settle_reminders(
        self,
        client,
        chat_id,
        listed,
        covered,
        reply_to,
        tail: list[str] | None = None,
        fixes: bool = False,
        auto: bool = False,
        automatic: bool = False,
    ) -> list[dict]:
        """Cancel the ones the answer cancels (only this chat's) and set the ones the person asked
        for ("set") at once, saying both in one message, or in `tail` (the answer's message).
        fixes: the bot's follow-up, which cancels any of the chat's reminders its answer made wrong.
        A cancel stays undone when a new reminder of the answer could not be set (_sound_cancels).
        A cancelled reminder listed again at the same time for the same dish is the same step in
        other words: it keeps its place with the new words (reword), never cancelled and offered
        again. auto: a turn nobody asked for: the new words wait for a tap on the offer, and the
        reminder stays as it is until then (tapped_remind rewords it). Returns the reminders still
        to offer."""
        t, db = self.t, self.state.db
        done: list[str] = []
        offering = [r for r in listed if "cancel" not in r]
        before = await self.problem_keys(offering)
        uid = covered[-1].uid if covered else None
        # the bot's own turn (no one wrote it, uid None) in direct mode acts for the household, as
        # a member's tap would: it moves or cancels a step anyone set, never adds a second beside it
        member = fixes or (self.direct and uid is None) or self.person_of(uid or 0) is not None
        items = self._offered(offering, covered[-1].who if covered else None)
        open_: list[dict] = []
        # together or not at all: a cancelled step is never lost because its new one did not go in
        with db.whole():
            cancels = self._sound_cancels(listed, items)
            cancels, items, said = self.reword(chat_id, cancels, items, uid, member, auto)
            done += said
            mine = {r["id"]: r for r in db.reminders(chat_id)}
            old = [mine[rid] for rid in cancels if rid in mine]
            done += self.cancel_reminders(chat_id, cancels, uid, member)
            if self.direct:  # nothing is offered: each one is set now, as a tap on «here» sets it
                gone = [r for r in old if (db.reminder(r["id"]) or r)["state"] == "cancelled"]
                done += self.move_same_steps(chat_id, items, uid, member, gone)
                for r in items:
                    r["set"] = True
                # an offer still open in the chat is retired: nothing waits for a tap any more
                offers = self._offers()
                open_ = [o for o in offers if o.get("chat") == chat_id]
                if open_:
                    self.state.db.set_kv(REMIND, [o for o in offers if o not in open_] or None)
            for r in [r for r in items if r.get("set")] if uid or self.direct else []:
                met = self.near_reminder(chat_id, r["at"], r["text"], r["person"], r)
                if met and met[0] == "same":  # already set: not stored twice
                    done.append(t("remind_same", time=met[1], text=r["text"]))
                    continue
                db.add_reminder(
                    chat_id,
                    r["person"],
                    r["at"],
                    r["text"],
                    uid,
                    r.get("recipe"),
                    r.get("date"),
                    r.get("kind"),
                    bool(r.get("default")),
                )
                done.append(t("remind_set_log", when=self._when(r["at"]), text=r["text"]))
                if met:
                    done[-1] += " " + t("remind_joined", time=met[1])
        for o in open_:
            await self.retire_offer(client, o)
        if done:  # not said in the chat: only the AI's memory hears it
            self.quiet(chat_id, "\n".join(done))
            await self.checkup(client, chat_id, before, reply_to, tail, offering, not automatic)
        return [r for r in items if not ((uid or self.direct) and r.get("set"))]

    def move_same_steps(
        self, chat_id: int, items: list[dict], uid, member: bool, gone: list[dict] | tuple = ()
    ) -> list[str]:
        """bot.ask_first off: a listed reminder that is one the chat already has pending at
        another time (_moves) moves that one, the nearest in time, instead of a second one beside
        it; in doubt both stay. gone: the ones the same answer cancelled; a listed reminder that
        takes the place of one of those moves no other. Takes the moved ones out of `items`; what
        it says of each."""
        db, said, taken = self.state.db, [], set()
        cancelled = {o["id"] for o in gone}
        for r in list(items):
            found = [
                o
                for o in [*db.reminders(chat_id), *gone]
                if o["id"] not in taken
                and (member or uid == o["by"])
                and self._moves(o, r, o["id"] in cancelled)
            ]
            if not found:
                continue

            def rank(o: dict, r: dict = r) -> tuple:
                away = abs(o["at"] - r["at"])
                return away >= 60, o["id"] not in cancelled, away

            old = min(found, key=rank)
            taken.add(old["id"])
            if r.get("default") and self._person(old["person"]):
                r["person"] = old["person"]  # it says no one else: it stays theirs
            if old["id"] in cancelled:
                continue
            items.remove(r)
            same = _same_words(old["text"]) == _same_words(r["text"])
            if same and abs(old["at"] - r["at"]) < 60 and old["person"] == r["person"]:
                db.reword_reminder(old["id"], {"text": old["text"], "default": r.get("default")})
                at = dt.datetime.fromtimestamp(old["at"], self._zone())
                said.append(self.t("remind_same", time=f"{at:%H:%M}", text=r["text"]))
                continue
            if db.move_reminder(old["id"], r):
                db.reword_reminder(old["id"], r)  # the dish it names, when it names one
                said.append(self.t("remind_moved", when=self._when(r["at"]), text=r["text"]))
        return said

    def reword(
        self, chat_id: int, ids: list, items: list[dict], uid, member: bool, auto: bool = False
    ) -> tuple[list, list[dict], list[str]]:
        """The cancels an answer pairs with a new reminder at the same time, for the same person
        and the same dish (or none): the pending one gets the new words in place. auto: nobody
        asked, so it is not touched now; the new one is offered with the old one's id (replaces)
        and a yes rewords it. Returns the cancels and the offers left, and what it says of each
        one reworded."""
        db, left, said = self.state.db, [], []
        for rid in ids:
            old = db.reminder(int(rid)) if str(rid).isdigit() else None
            mine = old is not None and old["chat"] == chat_id and (member or uid == old["by"])
            new = next((r for r in items if mine and self._rewords(old, r)), None)
            if new is not None and auto and old["state"] == "pending":
                new["replaces"] = old["id"]  # the old one stays as it is until the tap
                continue
            if new is None or not db.reword_reminder(old["id"], new):
                left.append(rid)
                continue
            items = [r for r in items if r is not new]
            said.append(self.t("remind_reworded", when=self._when(old["at"]), text=new["text"]))
        return left, items, said

    @staticmethod
    def _rewords(old: dict, new: dict) -> bool:
        """A new reminder that is the old one in other words: the same time and person, and no
        other dish (a different dish at the same time is a different step)."""
        same_dish = not (new.get("recipe") and old.get("recipe")) or (
            new.get("recipe"),
            new.get("date"),
        ) == (old.get("recipe"), old.get("date"))
        theirs = new.get("default") or new["person"] == old["person"]
        return abs(new["at"] - old["at"]) < 60 and bool(theirs) and same_dish

    def cancel_reminders(self, chat_id: int, ids: list, uid, member: bool) -> list[str]:
        """Cancel these reminders of this chat; what it says of each one cancelled. The /reminders
        rule: a stranger let in by group_open (not a member) cancels only their own."""
        db, out = self.state.db, []
        for rid in ids:
            old = db.reminder(rid)
            mine = old is not None and (member or uid == old["by"])
            if mine and old["chat"] == chat_id and db.settle_reminder(old["id"], "cancelled"):
                out.append(self.t("remind_cancelled", when=self._when(old["at"]), text=old["text"]))
        return out

    def remind_offer(self, items: list[dict], chat: int) -> tuple[str, list, str]:
        """The offer's text (Markdown: with several reminders their full texts go in a fold, the
        buttons already name each one), its buttons and its key."""
        t = self.t
        many = len(items) > 1
        lines = [
            (f"{n + 1}. " if many else "") + f"{self._when(r['at'])}: {r['text']}"
            for n, r in enumerate(items)
        ]
        if self.data.settings.bot.reminder_calendar:  # what the two buttons' signs mean
            lines.append(t("remind_legend"))
        body = "```fold\n" + "\n".join(lines) + "\n```" if many else "\n".join(lines)
        persons = list(dict.fromkeys(p for r in items if (p := self._remind_to(r, chat))))
        names = ", ".join(self.mention(p) for p in persons)
        key = secrets.token_hex(4)
        text = t("remind_offer" if names else "remind_offer_nobody", name=names, lines=body)
        return text, self._remind_rows(key, items), key

    async def keep_offer(
        self, client, chat_id, key, sent, items, covered, alone, correction=False
    ) -> None:
        """Store an offer that went out in message `sent`. It is the chat's only live one: an
        older offer's buttons go (its message too when it was a message of its own), so two offers
        never say different things at once; the new answer lists again what still holds.
        correction: the offer of a follow-up, which lists only what it corrects. The older offers
        keep what nobody tapped yet; only a step it clearly lists again gives way (_again), and an
        older offer left with nothing open goes."""
        people = self.data.settings.bot.people
        persons = list(dict.fromkeys(p for r in items if (p := self._remind_to(r, chat_id))))
        users = [i.uid for i in covered if i.uid] + [people[p] for p in persons if p in people]
        offer = {
            "key": key,
            "chat": chat_id,
            "msg": sent,
            "alone": alone,
            "for": list(dict.fromkeys(users)),
            "items": items,
            "ts": time.time(),
        }
        live = [o for o in self._offers() if time.time() - o.get("ts", 0) <= REMIND_TTL]
        old = [o for o in live if o.get("chat") == chat_id]
        stay, edited = [], []
        if correction:
            given = []  # what each corrected step takes the place of: the nearest one, no other
            for n in items:
                open_ = [
                    r
                    for o in old
                    for r in o.get("items") or []
                    if not r.get("done") and not any(r is x for x in given) and self._again(r, n)
                ]
                if open_:
                    given.append(min(open_, key=lambda r, n=n: abs(r["at"] - n["at"])))
            for o in old:
                gone = [r for r in o.get("items") or [] if any(r is x for x in given)]
                for r in gone:
                    r["done"] = "replaced"
                if any(not r.get("done") for r in o.get("items") or []):
                    stay.append(o)
                    if gone:
                        edited.append(o)
        old = [o for o in old if o not in stay]
        self.state.db.set_kv(REMIND, [*(o for o in live if o not in old), offer])
        for o in old:
            await self.retire_offer(client, o)
        for o in edited:
            await self.rekey(
                client, o["chat"], o.get("msg"), self._remind_rows(o["key"], o["items"])
            )

    @staticmethod
    def _same_step(a: dict, b: dict) -> bool:
        """Two offered reminders for one step: the same dish, day and kind, or the same words."""
        if a.get("recipe") and a.get("kind") and b.get("recipe") and b.get("kind"):
            step = ("recipe", "date", "kind")
            return [a.get(k) for k in step] == [b.get(k) for k in step]

        def words(r: dict) -> str:
            return " ".join(str(r.get("text") or "").lower().split())

        return words(a) == words(b)

    @staticmethod
    def _again(old: dict, new: dict, cancelled: bool = False) -> bool:
        """Clearly one step listed again: the same words, whatever clock time they say, and no other
        dish, day or kind. One dish has several steps of a kind (boil the potatoes, brown the top),
        so other words are another step. At the very same minute other amounts are the same one
        corrected, when the answer cancelled the old one or both are a step of a dish: but never
        there in mg or ml, which can be another dose of a medicine, whatever it is linked to."""
        skip = _CLOCK
        if abs(old["at"] - new["at"]) < 60:
            food = old.get("kind") and new.get("kind")
            skip = _AMOUNT if cancelled else _FOOD if food else _CLOCK
        words = [_same_words(skip.sub(" ", str(r.get("text") or ""))) for r in (old, new)]
        return words[0] == words[1] and not _other_dish(old, new)

    def _moves(self, old: dict, new: dict, cancelled: bool) -> bool:
        """A new reminder that is an older one at another time: a pending one only when it is
        clearly listed again (_again); one the answer cancelled, when it is for the same dish, day
        and kind (_same_step). On the same day, but for a soak or a thaw, which happens once: a
        dish's tray is made ready the night before and baked the next day."""
        zone = self._zone()
        days = {dt.datetime.fromtimestamp(r["at"], zone).date() for r in (old, new)}
        once = new.get("recipe") and new.get("kind") in (*doctor.SOAKS, "thaw")
        same = self._again(old, new) or (cancelled and self._same_step(old, new))
        return same and bool(once or len(days) == 1)

    async def retire_offer(self, client, offer: dict) -> None:
        """A replaced offer leaves the chat: a message of its own is deleted, an answer that
        carried it keeps its text and loses the buttons."""
        if offer.get("alone", True) and offer.get("msg"):
            try:
                await self.call(
                    client, "deleteMessage", chat_id=offer["chat"], message_id=offer["msg"]
                )
                return
            except TelegramError as e:  # too old to delete, or gone: at least no buttons
                log.info("could not delete a replaced offer: %s", e)
        await self.unbutton(client, offer["chat"], offer.get("msg"))

    async def rekey(self, client, chat_id: int, message_id, rows) -> None:
        if not message_id:
            return
        try:
            await self.call(
                client,
                "editMessageReplyMarkup",
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=keyboard(rows),
            )
        except TelegramError as e:
            log.info("could not change the buttons of a message: %s", e)

    async def tapped_remind(self, client, query, chat: dict, key: str, choice: str) -> None:
        """Where an offered reminder goes: here (stored, posted at its time), in the calendar (a
        turn in which the provider adds it, approved by this tap) or nothing."""
        user, t = query.get("from") or {}, self.t
        mid = (query.get("message") or {}).get("message_id")
        offers = self._offers()
        offer = next(
            (o for o in offers if o.get("key") == key and o.get("chat") == chat["id"]), None
        )
        n, c = choice[:-1], choice[-1:]
        if offer is None or time.time() - offer.get("ts", 0) > REMIND_TTL:
            await self.toast(client, query, t("tap_gone"))
            if offer is None:
                await self.unbutton(client, chat["id"], mid)
            return
        if offer["for"] and user.get("id") not in offer["for"]:
            names = ", ".join(self.mention(p) for p in self._people(offer["for"]))
            await self.toast(client, query, t("tap_not_yours", name=names))
            return
        items = offer["items"]
        calendar = self.data.settings.bot.reminder_calendar
        if (
            not n.isdigit()
            or int(n) >= len(items)
            or c not in ("h", "c", "x")
            or (c == "c" and not calendar)
        ):
            await self.toast(client, query)
            return
        item = items[int(n)]
        if item.get("done"):
            await self.toast(client, query, t("tap_gone"))
            return
        item["done"] = {"h": "here", "c": "calendar", "x": "nothing"}[c]
        # saved before any await: a second tap finds it settled
        rest = [o for o in offers if o.get("key") != key]
        open_items = any(not i.get("done") for i in items)
        self.state.db.set_kv(REMIND, [*rest, offer] if open_items else rest or None)
        who = self.person_of(user.get("id", 0))
        when = self._when(item["at"])
        # the new words of a reminder already set (an automatic turn's reword): the yes puts them
        # on it in place, rather than a second reminder at its time
        if c == "h" and item.get("replaces"):
            old = self.state.db.reminder(int(item["replaces"]))
            if old and old["chat"] == chat["id"] and self.state.db.reword_reminder(old["id"], item):
                line = t("remind_reworded", when=when, text=item["text"])
                await self.toast(client, query, line[:200])
                await self.rekey(client, chat["id"], offer["msg"], self._remind_rows(key, items))
                self.state.db.add_chat(chat["id"], "assistant", None, line)  # the AI hears it
                return
        person = self._remind_for(item["person"], who)
        met = None
        if c == "h":
            met = self.near_reminder(chat["id"], item["at"], item["text"], person, item)
        said = t("remind_set", when=when) if c == "h" else None
        if met and met[0] == "same":
            said = t("remind_same", time=met[1], text=item["text"])
        elif met:
            said += " " + t("remind_joined", time=met[1])
        await self.toast(client, query, said and said[:200])  # Telegram's limit for a toast
        await self.rekey(client, chat["id"], offer["msg"], self._remind_rows(key, items))
        if met and met[0] == "same":  # already set: not stored twice, and the AI hears it
            self.state.db.add_chat(chat["id"], "assistant", None, said)
        elif c == "h":
            line = t("remind_set_log", when=when, text=item["text"])
            if met:
                line += " " + t("remind_joined", time=met[1])
            self.state.db.add_reminder(
                chat["id"],
                person,
                item["at"],
                item["text"],
                user.get("id"),
                item.get("recipe"),
                item.get("date"),
                item.get("kind"),
                bool(item.get("default")),
            )
            self.state.db.add_chat(chat["id"], "assistant", None, line)  # the AI hears it
        elif c == "c":
            local = dt.datetime.fromtimestamp(item["at"], self._zone())
            text = t("remind_calendar_turn", when=when, iso=local.isoformat(), text=item["text"])
            grant = {"by": user.get("id"), "at": item["at"], "used": False}
            self.take(
                chat["id"],
                user,
                who,
                {"message_id": offer["msg"]},
                text,
                True,
                grant=grant,
                tapped=True,
            )
            await self.drive(client, chat["id"])

    async def accept_waiting(self, client) -> None:
        """bot.ask_first off: what still waits for a tap from before is accepted by the bot itself,
        once (each item leaves the list before it is made): every change waiting for a yes is made
        through the same apply as a yes, one that no longer fits is dropped (its reason goes to the
        AI), and every reminder offered and not tapped is set as «here» would set it, one whose
        time has passed or whose dish the menu no longer has dropped. One message per chat says
        what it accepted, then the checkup runs there. What belongs to one person (changes.personal)
        keeps waiting for that person's yes, and so do a plugin's proposal and a provider's ask:
        they act outside the chat, for the person or admin named."""
        if not self.direct:
            return
        cfg, t, data = self.data.settings.bot, self.t, self.data
        chats = {c for c in (cfg.chat_id, cfg.checkup_chat, *cfg.people.values()) if c}
        waiting = {
            chat: [
                i
                for i in self.pending(chat)
                if "change" in i and not changes.personal(i["change"], data)
            ]
            for chat in chats
        }
        offers = self._offers()
        live = [o for o in offers if time.time() - o.get("ts", 0) <= REMIND_TTL]
        if not live and not any(waiting.values()):
            return
        before = await self.problem_keys()
        refusal = (t("change_invalid"), t("change_failed"))
        said: dict[int, list[str]] = {}
        # chats where only reminders were set: nothing to say there, still checked
        quiet: set[int] = set()
        for chat, items in waiting.items():
            for item in items:
                if item not in self.pending(chat):  # a newer change replaced it meanwhile
                    continue
                self.drop(chat, item)  # before any await: never made twice
                try:
                    line = await self.apply(item, asked=True)
                except Exception as e:  # noqa: BLE001  the tick goes on
                    log.warning("accepting a waiting change failed: %s", safe(e))
                    line = self.refused(item, type(e).__name__, saving=True)
                if item.get("key"):  # what the review of the answer that offered it reads
                    self.settled[item["key"]] = bool(item.get("applied"))
                if item.get("applied") and item.get("cancels"):
                    gone = self.cancel_reminders(chat, item["cancels"], None, True)
                    if gone:
                        self.quiet(chat, "\n".join(gone))
                elif not item.get("applied") and line.endswith(refusal):
                    line = t("auto_accept_dropped")
                label = t("auto_accept_label") if item.get("applied") else None
                await self.unbutton(client, chat, item.get("msg"), label)
                said.setdefault(chat, []).append(line)
        if live:
            # gone from the list before anything is set: a tap meanwhile finds nothing
            self.state.db.set_kv(REMIND, [o for o in offers if o not in live] or None)
        for o in live:
            chat = o["chat"]
            for r in o.get("items") or []:
                if r.get("done"):
                    continue
                try:
                    line = self.accept_reminder(chat, r)
                except Exception as e:  # noqa: BLE001
                    log.warning("accepting an offered reminder failed: %s", safe(e))
                    line = None
                r["done"] = "here" if line else "timeout"
                if line:  # not said in the chat: only the AI's memory hears it
                    self.quiet(chat, line)
                    quiet.add(chat)
            await self.rekey(client, chat, o.get("msg"), self._remind_rows(o["key"], o["items"]))
        for chat, lines in said.items():
            try:
                await self.send(client, chat, t("auto_accepted", lines="\n".join(lines)))
            except TelegramError as e:  # made either way; only the notice is lost
                log.warning("could not say what was accepted: %s", safe(e))
        for chat in [*said, *(c for c in quiet if c not in said)]:
            await self.checkup(client, chat, before)

    def accept_reminder(self, chat: int, r: dict) -> str | None:
        """An offered reminder set as a tap on «here» sets it, with the bot as the one who tapped;
        what it says of it. None: dropped, its time has passed or the menu no longer has its dish
        that day (a change it went with was dropped)."""
        if r["at"] < time.time() + 60:
            return None
        if r.get("recipe") and not self._links(r["recipe"], r.get("date")):
            return None
        when, db = self._when(r["at"]), self.state.db
        if r.get("replaces"):
            old = db.reminder(int(r["replaces"]))
            if old and old["chat"] == chat and db.reword_reminder(old["id"], r):
                return self.t("remind_reworded", when=when, text=r["text"])
        person = self._remind_for(r["person"])
        met = self.near_reminder(chat, r["at"], r["text"], person, r)
        if met and met[0] == "same":
            return self.t("remind_same", time=met[1], text=r["text"])
        db.add_reminder(
            chat,
            person,
            r["at"],
            r["text"],
            None,
            r.get("recipe"),
            r.get("date"),
            r.get("kind"),
            bool(r.get("default")),
        )
        line = self.t("remind_set_log", when=when, text=r["text"])
        return f"{line} {self.t('remind_joined', time=met[1])}" if met else line

    async def expire_offers(self, client) -> None:
        """Offers nobody settled in REMIND_TTL: nothing is done, and their buttons say so."""
        offers = self._offers()
        now = time.time()
        gone = [o for o in offers if now - o.get("ts", 0) > REMIND_TTL]
        if not gone:
            return
        self.state.db.set_kv(REMIND, [o for o in offers if o not in gone] or None)
        for o in gone:
            for r in o.get("items") or []:
                r["done"] = r.get("done") or "timeout"
            await self.rekey(
                client, o["chat"], o.get("msg"), self._remind_rows(o["key"], o["items"])
            )

    async def tick_once(self, client) -> None:
        """Post every one-off reminder whose time has come, naming the person it is for, then mark
        it sent. The chat's others due within MERGE_S go in the same message, early, each on its
        own numbered line with its own buttons, or as the slot's rewrite (once_steps) when one was
        made for exactly these reminders. One Telegram refuses for good (the chat is gone) is
        marked failed, with every reminder it carried."""
        now = time.time()
        for first, near in self.slot_groups(self.state.db.due_reminders(now)):
            rs = await self.live_once(client, near)
            if not rs:
                continue
            found, texts, together, dropped = self.once_steps(rs, now)
            _, rows = self.task_buttons(found, together)
            names = self.once_names(rs)
            if len(texts) == 1:
                text = f"⏰ {names}: {texts[0]}" if names else f"⏰ {texts[0]}"
            else:  # each person named once, at the top
                text = "\n".join(
                    [f"⏰ {names}".rstrip()] + [f"{n}. {x}" for n, x in enumerate(texts, 1)]
                )
            try:
                await self._send_notice(client, first["chat"], text, keep={}, buttons=rows)
            except TelegramError as e:
                if e.code in (400, 403):
                    log.warning("a reminder could not be posted: %s", safe(e))
                    for r in rs:
                        self.state.db.settle_reminder(r["id"], "failed")
                    continue
                raise
            self.settle_slot(rs, dropped)

    def slot_groups(self, due: list[dict]) -> list[tuple[dict, list[dict]]]:
        """The slots of these due reminders: each chat's first, with every pending reminder of
        that chat due within MERGE_S of it (they go out as one message)."""
        seen, out = set(), []
        for first in due:
            if first["id"] in seen:
                continue
            near = [
                r
                for r in self.state.db.reminders(first["chat"])
                if r["at"] <= first["at"] + MERGE_S and r["id"] not in seen
            ]
            seen |= {r["id"] for r in near} | {first["id"]}
            out.append((first, near))
        return out

    def settle_slot(self, rs: list[dict], dropped: list[dict]) -> None:
        """A slot Telegram took: its reminders sent, the ones its rewrite dropped (the state says
        their step no longer holds) cancelled, so no check counts on them."""
        gone = {r["id"] for r in dropped}
        for r in rs:
            self.state.db.settle_reminder(r["id"], "cancelled" if r["id"] in gone else "sent")

    def once_steps(
        self, rs: list[dict], now: float
    ) -> tuple[list[tasklist.Task], list[str], dict[str, list[str]], list[dict]]:
        """What a slot of the chat's reminders says: its steps as tasks (for the buttons), each
        step's line, the reminders each step marks (task_buttons' together) and the ones it drops.
        Without a rewrite made from exactly these reminders and the state as it is now (SLOTS,
        prepare_slots), one step each, as they were set."""
        kept = (self.state.db.get_kv(SLOTS) or {}).get(_slot_key(rs))
        made_from = self.slot_from(rs) if kept else ""
        if not made_from or kept.get("from") != made_from:
            return self.once_tasks(rs), [self.once_line(r, now) for r in rs], {}, []
        byid, slot = {r["id"]: r for r in rs}, _slot_key(rs)
        # a reminder said in several steps: its one dish may be any of theirs, so none takes it
        times = Counter(i for step in kept["steps"] for i in set(step["ids"]))
        found, texts, together = [], [], {}
        for n, step in enumerate(kept["steps"]):
            mine = [byid[i] for i in step["ids"] if i in byid]
            if not mine:
                continue
            # a key of its own: two steps may name the same reminder (one that said two things),
            # and a reminder's own key is what its buttons in another message are kept under
            key = f"slot:{slot}:{n}"
            x = replace(self.once_tasks(mine[:1])[0], key=key, text="⏰ " + step["text"])
            found.append(x)
            together[x.key] = [f"r:{r['id']}" for r in mine]
            text = step["text"]
            first = min(r["at"] for r in mine)
            if now - first > LATE_S:
                text += "\n" + self.t("reminder_late", when=self._when(first))
            tagged = [r for r in mine if r.get("recipe") and r.get("date")]
            kinds = {(r["recipe"], r["date"]): r.get("kind") for r in tagged}
            own = [(r["recipe"], r["date"]) for r in tagged if times[r["id"]] == 1]
            dishes = [tuple(x) for x in step.get("dishes", own)]  # []: about no dish
            dishes = [x for x in dict.fromkeys(dishes) if x[0] in self.data.recipes]
            for rid, day in dishes:  # by name when the step is about more than one
                name = self.data.recipes[rid].name if len(dishes) > 1 else None
                text += "\n" + self.dish_url(rid, day, mine[0]["at"], kinds.get((rid, day)), name)
            texts.append(text)
        if not found:  # a rewrite that says nothing of them: as they were set
            return self.once_tasks(rs), [self.once_line(r, now) for r in rs], {}, []
        dropped = [byid[i] for i in kept.get("dropped") or [] if i in byid]
        return found, texts, together, dropped

    def start_prepare(self) -> None:
        """prepare_slots in its own task, one at a time: its AI call never holds a reminder up."""
        if self.preparing or self.data.settings.llm.provider == "none":
            return
        self.preparing = True

        async def work():
            try:
                await self.prepare_slots()
            except Exception as e:  # noqa: BLE001  the slots go out as they were set
                log.warning("preparing the reminders failed: %s", safe(e))
            finally:
                self.preparing = False

        self.spawn(work())

    def upcoming_slots(self, until: float) -> list[tuple[float, list[dict]]]:
        """The messages the chat's reminders go out in up to `until`, as (when, reminders), put
        together the way they will be sent: the app's own message of a time (tick_reminders)
        takes in every pending one up to MERGE_S after it, and comes forward to a chat reminder
        due before it within MERGE_S; otherwise the chat's first goes with the ones up to MERGE_S
        after it (tick_once)."""
        db, now, zone = self.state.db, time.time(), self._zone()
        chats: dict[int, list[dict]] = {}
        for r in db.reminders():
            if r["at"] <= until + MERGE_S:
                chats.setdefault(r["chat"], []).append(r)
        out = []
        for chat, rs in chats.items():
            apps = []
            if chat == self.chat_id:
                days = {dt.datetime.fromtimestamp(x, zone).date() for x in (now, until)}
                apps = sorted(
                    {
                        start
                        for day in days
                        for r, hm, start in self.app_times(day)
                        if now < start <= until
                        and r.kind != "review"
                        and not db.was_sent(r.id, day, hm)
                        and self._says(r, day)
                    }
                )
            while rs:
                if apps and apps[0] < rs[0]["at"]:  # the app's own message goes first
                    at = apps.pop(0)
                else:  # the chat's first, with the app's own of its window brought forward
                    at = rs[0]["at"]
                    apps = [x for x in apps if x > at + MERGE_S]
                if at > until:
                    break
                took = [r for r in rs if r["at"] <= at + MERGE_S]
                rs = rs[len(took) :]
                if took:
                    out.append((at, took))
        return sorted(out, key=lambda x: x[0])

    async def prepare_slots(self) -> None:
        """Each message of the chat's reminders due within SLOT_AHEAD_S (upcoming_slots),
        rewritten as one consistent message from the state as it is now (rewrite_slot), when it
        needs it: more than one reminder (different answers wrote them, so they can repeat and
        contradict each other), or one the state puts in doubt (slot_doubts). Kept in SLOTS with
        what it was made from (slot_from): when a reminder's words, the menu, a task's answer or
        the pantry change after it, the slot is written again from the new state (SLOT_TRIES at
        most) with what is left of the time before it goes out, or goes out as it was set."""
        if self.data.settings.llm.provider == "none":
            return
        db = self.state.db
        for at, near in self.upcoming_slots(time.time() + SLOT_AHEAD_S):
            rs = [r for r in near if not self._stale(r)]
            if not rs:
                continue
            key, tried = _slot_key(rs), self.slot_tried.setdefault(_slot_key(rs), [])
            # read before the rewrite: a change while the AI writes makes it one of the old state
            made_from = await asyncio.to_thread(self.slot_from, rs)
            kept = (db.get_kv(SLOTS) or {}).get(key) or {}
            if made_from in (*tried, kept.get("from")) or len(tried) >= SLOT_TRIES:
                continue
            try:
                doubts = await asyncio.to_thread(self.slot_doubts, rs)
            except Exception as e:  # noqa: BLE001  this slot goes out as it was set; the rest go on
                log.warning("could not check a slot of reminders: %s", safe(e))
                tried.append(made_from)
                continue
            if len(rs) < 2 and not doubts:
                continue
            left = at - time.time() - SLOT_MARGIN_S
            if left < SLOT_MIN_S:  # it would not land before the message leaves
                continue
            tried.append(made_from)
            made = await self.rewrite_slot(rs, doubts, left)
            if made is None:
                continue
            now = time.time()
            kept = {
                k: v
                for k, v in (db.get_kv(SLOTS) or {}).items()
                if now - v.get("ts", 0) <= SLOT_KEEP_S
            }
            db.set_kv(SLOTS, kept | {key: made | {"ts": now, "from": made_from}})

    def _stale(self, r: dict) -> bool:
        try:
            return bool(doctor.stale(self.data, r))
        except Exception:  # noqa: BLE001  live_once decides at the time
            return False

    def slot_doubts(self, rs: list[dict]) -> list[str]:
        """What the state says against a slot's reminders, for the rewrite: a dish whose food the
        pantry says ran out, and a step it counts on (a soak, a thaw, a session of the same dish,
        whose time has passed) that nobody marked done."""
        data, db, zone = self.data, self.state.db, self._zone()
        linked = [r for r in rs if r.get("recipe") in data.recipes and r.get("date")]
        if not linked:
            return []
        now = dt.datetime.now(zone)
        out = []
        try:  # ran out: it came in lately (bought, or said to be at home) and the pantry has none
            since = now.date() - dt.timedelta(days=SLOT_RAN_OUT_DAYS)
            came = {
                x["ingredient"]
                for x in db.lots()
                if dt.datetime.fromisoformat(x["at"]).astimezone(zone).date() >= since
            }
            empty = came - {x.ingredient for x in pantry.now(data, db, now.date())}
        except Exception as e:  # noqa: BLE001  the rest still counts
            log.info("could not read the pantry for a slot: %s", safe(e))
            empty = set()
        days = [dt.datetime.fromtimestamp(r["at"], zone).date() for r in linked]
        steps = tasklist.tracked(
            data, db, min(days) - dt.timedelta(days=doctor.REMINDER_LEAD_DAYS), max(days)
        )
        said = db.task_states([x.key for x in steps])
        for r in linked:
            rec, dish = data.recipes[r["recipe"]], (r["recipe"], str(r["date"]))
            out_of = [
                data.ingredients[i.id].name
                for i in rec.ingredients
                if i.id in empty and i.id in data.ingredients
            ]
            if out_of:
                out.append(
                    f"Reminder {r['id']} is about {rec.name} [{rec.id}] for {r['date']}: the "
                    f"pantry says this ran out: {', '.join(out_of)}."
                )
            for x in steps:
                h, m = (int(v) for v in x.at.split(":"))
                when = dt.datetime.combine(x.day, dt.time(h, m), zone)
                mine = (x.recipe, x.eat and x.eat.isoformat()) == dish or any(
                    (rid, e.isoformat()) == dish for rid, e in x.dishes
                )
                if (
                    mine
                    and x.kind in SLOT_NEEDS
                    and x.key != f"r:{r['id']}"
                    and when < now
                    and when.timestamp() < r["at"]
                    and said.get(x.key) != tasklist.DONE
                ):
                    what = x.text.removeprefix("⏰ ") or x.ingredient or rec.name
                    out.append(
                        f"Reminder {r['id']} counts on step {x.key} ({x.kind}, "
                        f"{WEEKDAYS[x.day.weekday()]} {x.day.isoformat()} {x.at}: {what}), and "
                        "nobody marked it done: it may not have happened."
                    )
        return out

    async def rewrite_slot(self, rs: list[dict], doubts: list[str], left: float) -> dict | None:
        """One AI pass (llm.complete) that writes a slot again as one consistent message from the
        state now: {"steps": [{"text", "ids"}], "dropped": [ids]}, every reminder in a step or
        dropped. It may take what is left before the slot goes out, never more than one review
        (verifier.review_timeout) or SLOT_TIMEOUT_S; the provider is told that time, so a job of
        its own stops by then too. None when it fails, takes too long or answers anything else:
        the slot then goes out as it was set."""
        limit = min(left, verifier.review_timeout(self.data), SLOT_TIMEOUT_S or left)
        try:
            facts = await asyncio.to_thread(self.slot_facts, rs, doubts)
            raw = await asyncio.wait_for(
                llm.complete(
                    self.data,
                    SLOT_SYSTEM.format(locale=self.data.locale),
                    [{"role": "user", "content": facts}],
                    timeout=limit,
                ),
                limit,
            )
        except Exception as e:  # noqa: BLE001  TimeoutError too
            log.warning("rewriting a slot of reminders failed: %s", type(e).__name__)
            return None
        made = _slot_answer(raw, {r["id"] for r in rs})
        if made is None:
            log.warning("a slot's rewrite was not usable; it goes out as it was set")
        else:
            for step in made["steps"]:  # only dishes the menu has on that day
                if "dishes" in step:
                    step["dishes"] = [x for x in step["dishes"] if self._links(*x)]
            log.info("a slot of %d reminders rewritten as %d steps", len(rs), len(made["steps"]))
        return made

    def slot_facts(self, rs: list[dict], doubts: list[str]) -> str:
        """The slot and the state the rewrite reads: the reminders, what the app found against
        them, the menu, every task around it with its state, and the pantry."""
        zone = self._zone()
        now = dt.datetime.now(zone)
        out = [
            f"Now: {WEEKDAYS[now.weekday()]} {now:%Y-%m-%d %H:%M}.",
            "\n## The reminders that go out together (id, when, step, dish: text)",
        ]
        for r in rs:
            local = dt.datetime.fromtimestamp(r["at"], zone)
            step = f", {r['kind']}" if r.get("kind") else ""
            dish = f", {r['recipe']} for {r['date']}" if r.get("recipe") else ""
            out.append(f"- {r['id']}: {local:%Y-%m-%d %H:%M}{step}{dish}: {r['text']}")
        if doubts:
            out.append("\n## What the app found against them (certain)")
            out += [f"- {x}" for x in doubts]
        out += self.slot_chat(rs)
        out += self.slot_state(rs)
        return "\n".join(out)

    def slot_state(self, rs: list[dict]) -> list[str]:
        """The state a slot's rewrite reads: the menu, every task around it with its answer, and
        the pantry."""
        data, db, today = self.data, self.state.db, self.state.today()
        day = dt.datetime.fromtimestamp(rs[0]["at"], self._zone()).date()
        tasks = tasklist.tasks_now(
            data,
            db,
            day - dt.timedelta(days=doctor.REMINDER_LEAD_DAYS),
            day + dt.timedelta(1),
            said=False,  # slot_chat has the chat since the reminders were set
        )
        menu = verifier.doctor_menu(data, self.t, today)
        return [*menu, *tasks, *context.pantry_now(data, db, today)]

    def slot_from(self, rs: list[dict]) -> str:
        """What a slot's rewrite is made from, as a short hash: the reminders as they are set and
        the state (slot_state). "" when it cannot be read, which no rewrite counts as made from."""
        fields = ("id", "at", "text", "person", "recipe", "date", "kind")
        try:
            rows = [[r.get(k) for k in fields] for r in sorted(rs, key=lambda r: r["id"])]
            said = json.dumps([rows, self.slot_state(rs)], default=str)
        except Exception as e:  # noqa: BLE001  the slot goes out as it was set
            log.warning("could not read the state of a slot: %s", safe(e))
            return ""
        return hashlib.sha256(said.encode()).hexdigest()[:16]

    def slot_chat(self, rs: list[dict]) -> list[str]:
        """What the slot's chat said after its first reminder was set (the last SLOT_CHAT_N): a
        plan the household changed in words ("nothing gets frozen") lives only there."""
        made = [r["created"] for r in rs if r.get("created")]
        if not made:
            return []
        since = min(dt.datetime.fromisoformat(x) for x in made)
        zone = self._zone()
        rows = [
            x
            for x in self.state.db.chat_rows(rs[0]["chat"], SLOT_CHAT_N)
            if dt.datetime.fromisoformat(x["ts"]) > since
        ]
        if not rows:
            return []
        out = ["\n## What the chat said since these reminders were set (oldest first)"]
        for x in rows:
            local = dt.datetime.fromisoformat(x["ts"]).astimezone(zone)
            who = x["who"] or x["role"]
            text = " ".join(str(x["text"] or "").split())[:SLOT_CHAT_CHARS]
            out.append(f"- {local:%a %H:%M} {who}: {text}")
        return out

    async def live_once(self, client, rs: list[dict]) -> list[dict]:
        """The one-off reminders whose dish the menu still serves; one it dropped since the last
        check goes to the checkup instead (doctor.stale)."""
        live, gone = [], False
        for r in rs:
            try:
                stale = doctor.stale(self.data, r)
            except Exception as e:  # noqa: BLE001  a broken plan must not hold reminders back
                log.warning("could not check a reminder's dish: %s", safe(e))
                stale = False
            gone |= bool(stale)
            if not stale:
                live.append(r)
        if gone:
            await self.checkup(client)
        return live

    def once_tasks(self, rs: list[dict]) -> list[tasklist.Task]:
        zone = self._zone()
        return [
            tasklist._chat(f"r:{r['id']}", dt.datetime.fromtimestamp(r["at"], zone), r, r["id"])
            for r in rs
        ]

    def once_names(self, rs: list[dict]) -> str:
        pids = dict.fromkeys(p for r in rs if (p := self._remind_to(r)))
        return ", ".join(self.mention(p) for p in pids)

    def once_line(self, r: dict, now: float) -> str:
        """A one-off reminder's text, with the late note and the dish it is about."""
        text = r["text"]
        if now - r["at"] > LATE_S:
            text += "\n" + self.t("reminder_late", when=self._when(r["at"]))
        if r.get("recipe") in self.data.recipes and r.get("date"):
            text += "\n" + self.dish_url(
                r["recipe"], r["date"], r["at"], r.get("kind"), said=r["text"]
            )
        return text

    def dish_url(
        self, recipe: str, eaten: str, at: float, kind=None, label=None, said: str = ""
    ) -> str:
        """Where a chat reminder's dish opens: a soak or a cook of a dish a session cooks, on that
        session's sheet, which has the amounts for all of it (sheet_url); anything else, a thaw or
        the meal itself, on its recipe page, sized for that meal. said: the text of a reminder that
        may tell of the whole session: naming two of its dishes, it opens the session."""
        page = self.recipe_url(recipe, eaten, label)
        if kind not in (None, "note", "cook", *doctor.SOAKS):
            return page
        try:
            plans, eat = Plans(self.data), dt.date.fromisoformat(eaten)
            on, db = dt.datetime.fromtimestamp(at, self._zone()).date(), self.state.db
            for s, sheet in session_sheets(self.data, db, plans, on) if said else []:
                if len(tasklist.named(self.data, said, [b.recipe.id for b in sheet])) > 1:
                    path = tasklist.session_path(s.date, s.morning)
                    return self.link(self.t("link_sheet"), path)
            day = plans.day(eat)
            if day is None or day.lunch != recipe:
                return page
            if kind not in doctor.SOAKS and on >= eat and on != day.lunch_cook:
                return page
            for _, sheet in session_sheets(self.data, db, plans, day.lunch_cook):
                for b in sheet:
                    if b.recipe.id == recipe and eat in [c.eat for c in b.containers]:
                        return self.sheet_url(b, label)
        except Exception as e:  # noqa: BLE001  a broken plan must not hold a reminder back
            log.warning("could not find a reminder's dish on the sheet: %s", safe(e))
        return page

    def near_reminder(
        self,
        chat_id: int,
        at: float,
        text: str,
        person: str | None = None,
        dish: dict | None = None,
    ) -> tuple[str, str] | None:
        """What a reminder about to be set at `at` meets: ("same", HH:MM) when the chat already
        has one that says the same to the same person within MERGE_S, and not of another dish than
        `dish` (the new reminder with its link); that one becomes theirs when the new one names
        them and it named nobody (usual). ("join", HH:MM) when it goes out with another
        (one of the chat's, or the app's own message of that time), None when alone."""
        zone, key = self._zone(), _same_words(text)
        db = self.state.db
        near = [r for r in db.reminders(chat_id) if abs(r["at"] - at) <= MERGE_S]
        # one that went out early, with another, is said already though its time is to come
        early = [r for r in db.reminders(chat_id, "sent") if r["at"] > time.time()]
        for r in [*near, *(r for r in early if abs(r["at"] - at) <= MERGE_S)]:
            theirs = person in (None, self._remind_for(r["person"]))
            if _same_words(r["text"]) == key and theirs and not _other_dish(r, dish or {}):
                if dish and self._person(dish.get("person")) and not dish.get("default"):
                    db.reword_reminder(r["id"], {"text": r["text"]})
                return "same", f"{dt.datetime.fromtimestamp(r['at'], zone):%H:%M}"
        if near:
            r = min(near, key=lambda r: abs(r["at"] - at))
            return "join", f"{dt.datetime.fromtimestamp(r['at'], zone):%H:%M}"
        if chat_id != self.chat_id:
            return None
        day = dt.datetime.fromtimestamp(at, zone).date()
        for r, hm, start in self.app_times(day):
            if r.kind != "review" and abs(start - at) <= MERGE_S and self._says(r, day):
                return "join", hm
        return None

    def app_times(self, day: dt.date) -> list[tuple]:
        """The app's own reminders on `day`: (reminder, "HH:MM", epoch seconds), each time."""
        zone, out = self._zone(), []
        for r in self.data.settings.reminders:
            if not r.enabled or (r.days != "daily" and WEEKDAYS[day.weekday()] not in r.days):
                continue
            for hm in r.at:
                h, m = (int(x) for x in hm.split(":"))
                out.append((r, hm, dt.datetime.combine(day, dt.time(h, m), zone).timestamp()))
        return out

    def _says(self, r, day: dt.date) -> bool:
        try:
            return bool(self.reminder_text(r, day))
        except Exception as e:  # noqa: BLE001  a broken plan must not stop a reminder being set
            log.info("could not read a reminder's text: %s", safe(e))
            return False

    # ------------------------------------------------------------- the consistency check
    async def problems(self, offered: list[dict] | tuple = ()) -> list[doctor.Problem] | None:
        """What the consistency check finds now; None when it could not run (never in the way of
        the change or the reminder that called it). offered: reminders the answer offers for a
        tap, counted as set (doctor.problems), so a step it offers is not said to be missing."""
        try:
            return await asyncio.to_thread(
                doctor.problems, self.data, self.state.db, self.state.today(), list(offered)
            )
        except Exception as e:  # noqa: BLE001
            log.warning("the consistency check failed: %s", safe(e))
            return None

    async def problem_keys(self, offered: list[dict] | tuple = ()) -> set[str]:
        return {p.key for p in await self.problems(offered) or []}

    def problem_line(self, p: doctor.Problem) -> str:
        """A problem in a few words of the household's language."""
        t = self.t
        args = {k: t.date(v) if isinstance(v, dt.date) else v for k, v in p.args.items()}
        return t("problem_" + p.kind, **args)

    async def checkup(
        self,
        client,
        chat_id: int | None = None,
        before: set[str] | None = None,
        reply_to=None,
        tail: list[str] | None = None,
        offered: list[dict] | tuple = (),
        fixes: bool = True,
    ) -> list[doctor.Problem]:
        """Run the consistency check after a write (before: the problems it found just before it)
        or in the morning (before None). A linked reminder the menu no longer backs is cancelled
        here, with one line the AI hears and the chat does not. After a write, in chat_id: the
        problems the write left that were not there before are fixed by a turn the chat never hears
        of (fix_quietly), never told as a list. fixes False: the write was a turn the bot asked
        itself (that fix turn too), so no other starts: automatic turns never chain, and what is
        left goes to the AI's memory and to the morning's plan check. Only with nothing to fix them
        (no AI) or when a fix waits for a tap (bot.ask_first) does the chat get the one line. The morning says no list here: raise_plan says
        the plan's problems once, as a turn where the chef proposes the fixes or, when no turn can
        come, as one list. Food bought and on no dish is left to the AI: it can stay true for days once it
        is frozen. tail: where chat_id's lines go instead of a message of their own (the answer's
        message). offered: the reminders the same answer offers for a tap, counted as set."""
        db, t = self.state.db, self.t
        found = await self.problems(offered)
        if found is None:
            return []
        said: dict[int, list[str]] = {}
        for p in found:
            r = db.reminder(p.reminder) if p.reminder else None
            # read again: it may have got another dish or day while the check ran
            if r and doctor.stale(self.data, r) and db.settle_reminder(r["id"], "cancelled"):
                key = (
                    "doctor_reminder_nobody"
                    if p.args.get("nobody")
                    else "doctor_reminder_cancelled"
                )
                line = t(key, when=self._when(r["at"]), text=r["text"])
                # the AI hears it, the chat does not
                self.quiet(r["chat"], line)
        # a step nobody marked is asked about with buttons in the day message: not said twice
        rest = [p for p in found if p.kind not in ("stale_reminder", "unused", "unconfirmed")]
        new = [p for p in rest if p.key not in before] if before is not None else []
        if chat_id is not None and new:
            lines = [self.problem_line(p) for p in new]
            if self.data.settings.llm.provider != "none" and self.direct:
                if fixes:
                    self.fix_quietly(client, chat_id, lines)
                else:  # never another turn: the AI hears it, and the morning's check sees it
                    log.info("an automatic turn left %d problem(s) unfixed", len(new))
                    self.quiet(chat_id, t("doctor_left", items="; ".join(lines)))
            else:
                said.setdefault(chat_id, []).append(t("doctor_new", items="; ".join(lines)))
        if tail is not None and chat_id in said:
            tail.extend(said.pop(chat_id))
        for chat, lines in said.items():
            try:
                await self.send(
                    client, chat, "\n".join(lines), reply_to if chat == chat_id else None
                )
            except TelegramError as e:  # the fix is made; only the notice is lost
                log.warning("could not post what the checkup found: %s", safe(e))
        return rest

    async def tick_checkup(self, client) -> None:
        """Once each morning at bot.checkup_at: the check's safe fixes (a reminder the menu no
        longer backs, cancelled with one line in its chat). What is wrong in the plan reaches
        bot.checkup_chat (the group when unset) once, through raise_plan after it."""
        cfg = self.data.settings.bot
        chat = cfg.checkup_chat if cfg.checkup_chat is not None else self.chat_id
        if not cfg.checkup_at or chat is None:
            return
        now = dt.datetime.now(self._zone())
        h, m = (int(x) for x in cfg.checkup_at.split(":"))
        when = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if not when <= now < when + dt.timedelta(minutes=10):
            return
        if self.state.db.was_sent("checkup", now.date(), cfg.checkup_at):
            return
        await self.checkup(client, chat)
        self.state.db.mark_sent("checkup", now.date(), cfg.checkup_at)

    def tick_plan(self) -> None:
        """Every PLAN_EVERY_S, the checks of the plan as it stands (verifier.check_plan) in the
        background, never while a turn runs; the judgment runs only for a plan it has not seen."""
        if self.data.settings.llm.provider == "none" or self.running or self.checking:
            return
        db = self.state.db
        # a review that could not run, or a new plan waiting for its check: no ten-minute wait
        retry = db.get_kv(verifier.PLAN_RETRY)
        if (
            not retry
            and self.planned_at is not None
            and self.clock() - self.planned_at < PLAN_EVERY_S
        ):
            return
        if retry:
            db.set_kv(verifier.PLAN_RETRY, None)
        self.planned_at = self.clock()
        self.checking = True
        self.spawn(self._check_plan())

    async def _check_plan(self) -> None:
        try:
            await self.check_plan()
        finally:
            self.checking = False

    async def check_plan(self) -> None:
        try:
            await verifier.check_plan(self.data, self.state.db, self.state.today())
        except Exception as e:  # noqa: BLE001
            log.warning("plan check failed: %s", safe(e))

    async def raise_plan(self, client, at_once: bool = False) -> None:
        """What is wrong in the plan as it is reaches bot.checkup_chat (the group when unset), once,
        as a turn the bot asks itself there, so the chef proposes the fixes like any change. Only
        when no turn can come (no AI, or a private chat of no one in the household) do the sure
        problems go there as a list, one line each, once: otherwise the model words them.

        A raise is owed once each morning after the checkup (bot.checkup_at), and when the app drew
        a plan (at_once, after its announcement, with or without an AI). While one is owed and no
        plan-check turn is queued or running, each tick takes the plan's problems: the ones the
        consistency check is sure of and, once the check has judged this plan, its timeline,
        health and nonsense findings. What the chat already heard is never raised again (the turn
        is told which ones are new when its facts are built); with nothing new the raise is
        settled once the check has judged the plan. A plan the check has not judged waits for it
        until the raise's deadline (PLAN_RAISE_H after the checkup, PLAN_CHECK_WAIT_S after a plan
        drawn or a failed turn that held the check's verdict), then goes with the sure problems
        alone, and only what the check finds is owed after that (plan_new). A turn or list that
        reached the chat even in part settles the raise. If nothing reached it, the next try
        waits (plan_held)."""
        db, data, cfg = self.state.db, self.data, self.data.settings.bot
        no_ai = data.settings.llm.provider == "none"
        now = self.now()
        stamp = now.timestamp()
        if at_once:  # owed whatever words it: with no AI, the list
            self.open_raise(stamp + PLAN_CHECK_WAIT_S)
        chat = self.checkup_chat()
        if chat is None:
            return
        turn = self.plan_record().get("turn")
        if turn is not None:
            queued = (db.get_kv(QUEUED) or {}).get(str(turn["chat"])) or []
            running = self.running.get(turn["chat"])
            if turn["row"] in {x["row"] for x in queued} or (
                running is not None and turn["row"] in running.rows()
            ):
                return  # its answer decides (plan_answered), also after a restart (resume)
            self.plan_ended(False)  # it left the queue unanswered (the chat's queue was emptied)
        if cfg.checkup_at and self.plan_record().get("on") != now.date().isoformat():
            h, m = (int(x) for x in cfg.checkup_at.split(":"))
            when = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now >= when and db.was_sent("checkup", now.date(), cfg.checkup_at):
                self.open_raise((when + dt.timedelta(hours=PLAN_RAISE_H)).timestamp())
                db.set_kv(PLAN_RAISED, {**self.plan_record(), "on": now.date().isoformat()})
        rec = self.plan_record()
        if "open" not in rec or self.plan_held(rec, now):
            return
        today = self.state.today()
        # a private checkup chat: the turn is that person's, so it sees only what they may see
        who = self.person_of(chat) if chat > 0 else None
        talk = not (no_ai or (chat > 0 and who is None))  # a turn can come
        _, key = await asyncio.to_thread(verifier.plan_brief, data, db, today)
        listed = await self.problems()
        if listed is None:
            return  # the consistency check could not run: never "nothing found"
        kept = db.get_kv(verifier.PLAN_KEY) or {}
        judged = kept.get("key") == key
        found = []
        if judged and talk:
            found = verifier_act(verifier.plan_findings(data, db, today, who, kept, key))
        _, now_key = await asyncio.to_thread(verifier.plan_brief, data, db, today)
        if now_key != key:
            return  # it moved while its problems were gathered: decided on the next tick
        sure = sure_problems(listed)
        if self.now().date() != now.date():
            return  # the day changed while gathering: the next tick gathers the new day's inputs
        # as it is after the waits: another raise may have queued a turn, or ended one that failed
        rec = self.plan_record()
        if "open" not in rec or "turn" in rec or self.plan_held(rec, now):
            return
        new = self.plan_new(rec, chat, sure, found)
        if not new:
            if judged or not talk:  # the chat heard all of it
                del rec["open"]
                db.set_kv(PLAN_RAISED, rec)
            return
        if talk and not judged and (rec["open"]["until"] is None or stamp < rec["open"]["until"]):
            return  # the check may still judge it
        if not talk:  # nobody else can word it: one line each, never one paragraph
            items = "\n".join("• " + self.problem_line(p) for p in new)
            try:
                await self._send_notice(client, chat, self.t("doctor_morning", items=items))
            except TelegramError as e:  # nothing heard: tried again as a failed turn is
                log.warning("could not post the plan's problems: %s", safe(e))
                rec = self.plan_record()
                rec["fails"] = [*rec.get("fails", []), self.now().timestamp()][-PLAN_TRIES:]
                db.set_kv(PLAN_RAISED, rec)
                return
            rec = self.plan_record()  # heard only once Telegram took it
            said = ((rec.get("said") or {}).get(str(chat)) or {}).get("found") or []
            ids = plan_heard(said, plan_ids(sure, []), [plan_id(p) for p in new], False)
            rec["said"] = {**rec.get("said", {}), str(chat): {"key": None, "found": ids}}
            del rec["open"]
            db.set_kv(PLAN_RAISED, rec)
            return
        user = {"first_name": self.t("plan_check_who")}
        # the row says only that it is the plan check: what is new to the chat is told to the turn
        # once its facts are built (ask), never kept in the chat's history
        row = self.take(chat, user, who, None, self.tt("plan_check_turn"), True, review=True)
        db.set_kv(PLAN_RAISED, {**rec, "turn": {"row": row, "chat": chat}})
        self.spawn(self.drive(client, chat))

    async def cmd_reminders(self, who, arg, user, chat=None):
        """The chat's reminders still to come, each with a button to cancel it."""
        t = self.t
        rows = self.state.db.reminders((chat or {}).get("id"))[:20]
        if not rows:
            return t("reminders_none")
        lines, buttons = [t("reminders_title")], []
        for n, r in enumerate(rows, 1):
            pid = self._remind_to(r) if self._person(r["person"]) else None
            # plain names: listing a reminder must not notify the people it is for
            name = f" · {self.data.household.person(pid).name}" if pid else ""
            lines.append(f"{n}. {self._when(r['at'])}{name}: {r['text']}")
            buttons.append([(t("reminders_cancel", n=n), f"k:{r['id']}:{n}")])
        return "\n".join(lines), buttons

    async def tapped_cancel(self, client, query, chat_id: int, rid: str, n: str) -> None:
        """Cancel a reminder from the /reminders list; its button says so."""
        db, t = self.state.db, self.t
        r = db.reminder(int(rid)) if rid.isdigit() else None
        message = query.get("message") or {}
        if r is None or r["chat"] != chat_id:
            await self.toast(client, query, t("tap_gone"))
            return
        uid = (query.get("from") or {}).get("id")
        if self.person_of(uid or 0) is None and uid != r["by"]:  # a stranger under group_open
            await self.toast(client, query, t("reminder_not_yours"))
            return
        if not db.settle_reminder(r["id"], "cancelled"):
            await self.toast(client, query, t("tap_gone"))
            return
        await self.toast(client, query, t("reminder_cancelled"))
        db.add_chat(
            chat_id,
            "assistant",
            None,
            t("reminder_cancelled_log", when=self._when(r["at"]), text=r["text"]),
        )
        tapped = query.get("data")
        rows = [
            [
                (f"✓ {t('reminders_cancelled', n=n)}", "x")
                if b.get("callback_data") == tapped
                else (b.get("text", ""), b.get("callback_data", "x"))
                for b in row
            ]
            for row in (message.get("reply_markup") or {}).get("inline_keyboard") or []
        ]
        await self.rekey(client, chat_id, message.get("message_id"), rows)

    async def tapped_task(self, client, query, chat_id: int, sid: str, choice: str) -> None:
        """Done or not done, from a task's buttons. A later tap changes the answer (a reminder goes
        out before the step: "not done" often means "not yet"), and both buttons stay, the chosen
        one marked. The chat log has the answer as that person's. A new "not done" starts a turn
        that reorganises the rest of the week around it; a "done" after a "not done" starts one
        that checks what was moved for it still holds."""
        db, t = self.state.db, self.t
        item = (db.get_kv(TASK_BUTTONS) or {}).get(sid)
        message = query.get("message") or {}
        # a step of a rewritten slot marks every reminder it says; one cancelled since is left out
        keys = [
            k
            for k in (item or {}).get("keys") or [(item or {}).get("key", "")]
            if not (
                k.startswith("r:")
                and k[2:].isdigit()
                and (db.reminder(int(k[2:])) or {}).get("state") == "cancelled"
            )
        ]
        if item is None or choice not in ("y", "n") or not keys:
            await self.toast(client, query, t("tap_gone"))
            return
        uid = (query.get("from") or {}).get("id")
        who = self.person_of(uid or 0)
        if who is None:  # a stranger under group_open
            await self.toast(client, query, t("task_not_yours"))
            return
        state = tasklist.DONE if choice == "y" else tasklist.NOT_DONE
        parts = item.get("parts") or {}
        before = db.mark_task(item["key"], state, who) if parts else None
        for n, k in enumerate(keys):  # every reminder the step says
            whole = state
            if k in parts:  # said in other steps too: what they come to together
                said = db.task_states(parts[k])
                whole = tasklist.together(said, parts[k])
                if whole == tasklist.UNKNOWN and before != tasklist.NOT_DONE:
                    continue  # nothing to take back
            old = db.mark_task(k, whole, who)
            if not parts and n == 0:
                before = old
        label = t("task_marked_done" if state == tasklist.DONE else "task_marked_not_done")
        self.close_sessions(keys, who)
        await self.toast(client, query, label)
        rows = []
        for row in (message.get("reply_markup") or {}).get("inline_keyboard") or []:
            ours = any(str(b.get("callback_data", "")).startswith(f"d:{sid}:") for b in row)
            if ours:
                found = re.match(r"\d+\. ", row[0].get("text", "")) if row else None
                pre = found.group(0) if found else ""
                done = state == tasklist.DONE
                rows.append(
                    [
                        (pre + t("task_marked_done" if done else "task_done"), f"d:{sid}:y"),
                        (
                            pre + t("task_not_done" if done else "task_marked_not_done"),
                            f"d:{sid}:n",
                        ),
                    ]
                )
            else:
                rows.append([(b.get("text", ""), b.get("callback_data", "x")) for b in row])
        await self.rekey(client, chat_id, message.get("message_id"), rows)
        if before == state:
            return
        db.add_chat(chat_id, "user", who, f"{label}: {item['what']}", asked=True)
        if item.get("kind") == "note":
            return
        words = {
            "name": self.data.household.person(who).name,
            "task": item["what"],
            "step": ", ".join(keys),
            "date": t.date(dt.date.fromisoformat(item["day"])),
        }
        # in the group the bot's own turn, in a private chat the tapper's (reorganise)
        mine = (who, uid) if chat_id > 0 else (None, None)
        if state == tasklist.NOT_DONE:
            self.reorganise(
                client, chat_id, mine[0], self.tt("task_not_done_turn", **words), mine[1]
            )
        elif before == tasklist.NOT_DONE:
            text = self.tt("task_done_after_all_turn", **words)
            self.reorganise(client, chat_id, mine[0], text, mine[1])


def _for_handle(msg: dict) -> bool:
    """A message the bot handles: text, a voice note, a photo or a file of any kind."""
    return any(msg.get(k) for k in ("text", "voice", "audio", *FILE_KEYS))


def _media(kind: str, media: dict) -> tuple[str, str]:
    """A file's type and its name in inbox/. A document keeps its own name; a video, a GIF, a
    round video note or a sticker is named for what it is."""
    mime = str(media.get("mime_type") or "").lower()
    if kind == "document":
        mime = mime or "application/octet-stream"
        return mime, _file_name(media.get("file_name"), mime)
    if kind == "sticker":
        if media.get("is_animated"):
            return "application/x-tgsticker", "sticker.tgs"
        if media.get("is_video"):
            return "video/webm", "sticker.webm"
        return "image/webp", "sticker.webp"
    mime = mime or "video/mp4"
    return mime, kind.replace("_", "-") + (mimetypes.guess_extension(mime) or ".mp4")


def _file_name(name, mime: str) -> str:
    """A file's name as one plain path segment, keeping its extension; a name without one gets the
    extension its kind has, when it has one."""
    folded = unicodedata.normalize("NFKD", str(name or ""))
    plain = "".join(c for c in folded if not unicodedata.combining(c))
    stem, dot, ext = plain.rpartition(".")
    if not dot:
        stem, ext = plain, ""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-")[:60] or "file"
    ext = re.sub(r"[^A-Za-z0-9]+", "", ext)[:10].lower()
    if ext:
        return f"{stem}.{ext}"
    return stem + (mimetypes.guess_extension(mime) or "")


def _either(t: Translator, labels: list[str]) -> str:
    """'A, B or C', to be read out."""
    labels = [str(x) for x in labels]
    if len(labels) < 2:
        return "".join(labels)
    return ", ".join(labels[:-1]) + t("voice_or") + labels[-1]


# Capture the body of an expandable quote so it can be read aloud.
_FENCE = re.compile(
    r"```(?:[^\S\n]*fold[^\S\n]*\n(.*?)```|.*?(?:```|$))", re.DOTALL | re.IGNORECASE
)
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_TRAILING_LINK = re.compile(r"\.\s*\[[^\]]*\]\([^)]*\)\s*$")
_URL = re.compile(r"<?https?://\S+>?")
_SHA = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")
_BOLD = re.compile(r"(\*\*|__|~~)(.+?)\1")
_ITALIC = re.compile(r"(?<!\w)[*_](\S(?:.*?\S)?)[*_](?!\w)")
_BULLET = re.compile(r"^\s*(?:#{1,6}\s+|[-*•·]\s+|\d{1,2}[.)]\s+|>\s*)")
_END = ".!?…:;,"


def speakable(parts: list[str], t: Translator) -> str:
    """What the bot said in a chat, made to be read out: no Markdown, links, code, emojis or commit
    ids, each line a sentence. The chat keeps its own rendering; this is only what the app reads."""
    out = []
    for part in parts:
        part = _FENCE.sub(lambda m: f"\n{m[1]}\n" if m[1] else " ", part)
        part = _LINK.sub(r"\1", part)
        part = _URL.sub("", part)
        part = re.sub(r"\([^()]*" + _SHA.pattern + r"[^()]*\)", "", part)  # "(change 1a2b3c4)"
        part = _SHA.sub("", part)
        part = _BOLD.sub(r"\2", part)
        part = _ITALIC.sub(r"\1", part).replace("`", "")
        part = part.replace("→", t("voice_arrow"))
        for line in part.splitlines():
            line = _BULLET.sub("", line)
            line = "".join(
                ch
                for ch in line
                if unicodedata.category(ch) != "So" and ch not in "\u200d\ufe0f\u20e3"
            )
            line = " ".join(line.split()).strip()
            if not line:
                continue
            if not out or out[-1][-1] in ".!?…":  # a list item becomes a sentence of its own
                line = line[0].upper() + line[1:]
            out.append(line if line[-1] in _END else f"{line}.")
    said = " ".join(out)
    return re.sub(r"\s+([.,;:!?])", r"\1", said).strip()


def _retry_after(e: BaseException) -> float | None:
    """The seconds a busy provider asks to wait (its error's `retry_after`), or None."""
    later = getattr(e, "retry_after", None)
    if isinstance(later, bool) or not isinstance(later, (int, float)) or later <= 0:
        return None
    return float(later)


UNSENT = (
    "(bot) Your last answer was never sent: the messages above came while you wrote it. Nobody saw "
    "it, and nothing it proposed was shown. Answer all of them now, in one message."
)


# the same, for an answer whose change the app did not make
UNMADE = (
    "(bot) Your last answer was never sent: its change was not made ({why}). "
    "Nobody saw it. Answer again now, in one message. Send a change that fits that reason, "
    "or another way to do what they asked, or none. Nor was any reminder of that answer set or "
    "cancelled: list again every one that still applies. Say in plain words what could not be saved, and "
    "never that something is noted, saved or changed unless the change block of this answer does it."
)
AUTO_WHY = "nobody asked for this turn, so its change block takes only plan, pantry and tasks, never {keys}"


def _unsent(fresh: list[dict], text: str = UNSENT) -> dict:
    """The line that tells a turn it rewrites an answer the chat never saw."""
    return {"role": "user", "content": text, "ids": [], "ts": fresh[-1]["ts"] if fresh else None}


def _slot_key(rs: list[dict]) -> str:
    """A slot by its reminders: a rewrite is used only for exactly the reminders it was made for."""
    return ",".join(str(r["id"]) for r in sorted(rs, key=lambda r: r["id"]))


def _slot_ids(raw, ids: set[int]) -> list[int] | None:
    """The slot's reminder ids in one list of the rewrite's answer: none given is no ids, anything
    but a list is None (unusable), and true or false is never an id."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    return [i for i in raw if isinstance(i, int) and not isinstance(i, bool) and i in ids]


def _slot_answer(raw: str, ids: set[int]) -> dict | None:
    """The rewrite's JSON, when it is one: steps with text, each naming reminders of the slot,
    and every reminder in a step or dropped (never both)."""
    found = re.search(r"\{.*\}", str(raw or ""), re.DOTALL)
    try:
        got = json.loads(found.group(0)) if found else None
    except ValueError:
        return None
    if not isinstance(got, dict) or not isinstance(got.get("steps"), list):
        return None
    steps, said = [], set()
    for x in got["steps"]:
        if not isinstance(x, dict) or not str(x.get("text") or "").strip():
            return None
        mine = _slot_ids(x.get("ids"), ids)
        if not mine:
            return None
        step = {"text": str(x["text"]).strip(), "ids": mine}
        if isinstance(x.get("dishes"), list):
            found = (SLOT_DISH.fullmatch(str(d).strip()) for d in x["dishes"])
            step["dishes"] = [list(m.groups()) for m in found if m]
        steps.append(step)
        said |= set(mine)
    dropped = _slot_ids(got.get("dropped"), ids)
    if dropped is None:
        return None
    if not steps or said & set(dropped) or said | set(dropped) != ids:
        return None
    return {"steps": steps, "dropped": dropped}


_same_words = tasklist.plain  # a reminder's words, to tell a repeat
_CLOCK = re.compile(r"\b\d{1,2}:\d{2}\b")
_AMOUNT, _FOOD = (
    re.compile(rf"{_CLOCK.pattern}|\b\d+(?:[.,]\d+)?\s*(?:{units})\b", re.IGNORECASE)
    for units in ("mg|g|gr|kg|ml|cl|dl|l|oz|lb", "g|gr|kg|cl|dl|l|oz|lb")
)


def _other_dish(a: dict, b: dict) -> bool:
    """Two reminders linked to another dish, day or kind of step."""
    return any(a.get(k) and b.get(k) and a[k] != b[k] for k in ("recipe", "date", "kind"))


def _asks(line: str) -> bool:
    """A line of a quiet fix that asks the household something: a "?" outside its links (a link
    to the app's pages carries "?d=<date>")."""
    return "?" in re.sub(r"\]\([^)]*\)|<a\s[^>]*>|https?://\S+", " ", line)


def _rows_for(rows: list[dict], items: list[Item], later: list[int], quiet: set[int]) -> list[dict]:
    """The chat rows a turn reads, so a quiet turn and a person's turn never read each other's
    messages (a row a turn reads counts as taken, and the turn after it would answer nothing). A
    quiet turn reads up to its own last row; a person's turn stops before the next quiet fix
    still queued (`later`, its rows) and never reads a quiet fix's words (`quiet`, the rows of
    every quiet fix: one that failed or was dropped is not queued, and would be answered aloud)."""
    top = max((i.row for i in items), default=0)
    if items and all(i.silent for i in items):
        return [r for r in rows if r["id"] <= top]
    stop = min((n for n in later if n > top), default=None)
    return [r for r in rows if (stop is None or r["id"] < stop) and r["id"] not in quiet]


def _nobody_asked(items: list[Item]) -> bool:
    """No message of these asked the bot anything: the bot's own turns, and group lines without a
    mention (bot.answer_scope all). Nothing to say is then a fine answer, and a failure is not
    told to the chat ("try again" would answer no one)."""
    return all(i.auto or i.review or i.followup or i.heard for i in items)


def _person(item: Item) -> bool:
    """A message a person wrote in the chat (one a reaction can go on): not the bot's own turn."""
    return item.mid is not None and not (item.auto or item.review or item.followup)


def _show(chat_id: int) -> None:
    """Something of the running turn reached chat_id (SHOWN)."""
    for chat, shown in SHOWN.get():
        if chat == chat_id:
            shown.append(True)


def _no_reply(text: str) -> str:
    """The answer without the AI's no-reply marker (context.NO_REPLY), wherever it wrote it, so it
    never reaches the chat; an answer that was only the marker is empty: nothing is sent."""
    return NO_REPLY_RE.sub("", text or "").strip()


def _reply_to(items: list[Item]) -> int | None:
    """An answer replies to the message it answers only when it answers exactly one."""
    return items[0].mid if len(items) == 1 else None


def keyboard(rows: list[list[tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def _messages(rows: list[dict], unmarked: str = NOT_TO_YOU) -> list[dict]:
    """Chat log rows as model messages; who wrote a user message goes in front of it, and a group
    message that did not call the bot is marked `unmarked`: "[not to you]", or "[no mention]" when
    the bot answers those too (bot.answer_scope all). Each carries the ids of the rows merged into
    it and when the last of them was written."""
    out: list[dict] = []
    for h in rows:
        role = "assistant" if h["role"] == "assistant" else "user"
        content = h["text"] if role == "assistant" else f"{h['who'] or 'someone'}: {h['text']}"
        if role == "user" and h.get("asked") == 0:  # said in the group, not to the bot
            content = f"{unmarked} {content}"
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n" + content
            out[-1]["ids"].append(h.get("id"))
            out[-1]["ts"] = h.get("ts")
        else:
            out.append({"role": role, "content": content, "ids": [h.get("id")], "ts": h.get("ts")})
    return out


def _files(root: Path) -> dict[str, str]:
    """The recipe library, for a provider that can read files (to compare a video with a recipe)."""
    out = {}
    for path in [root / "ingredients.yaml", *sorted((root / "recipes").glob("*.yaml"))]:
        if path.is_file():
            out[str(path.relative_to(root))] = path.read_text(encoding="utf-8")
    return out


def _chunks(text: str, size: int = 3500):
    """Plain text in pieces Telegram accepts, cut at a line break when there is one. Nothing is
    added to what was written (Markdown is cut by render.split, which repairs its fences)."""
    while len(text) > size:
        cut = text.rfind("\n", 1, size)
        if cut <= 0:
            cut = size
        head, text = text[:cut], text[cut:].lstrip("\n")
        yield head
    if text:
        yield text


to_html = render.to_html  # the AI's Markdown as Telegram HTML (render.py)
