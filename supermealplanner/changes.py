"""Settings and menu changes the AI may make from the chat, for the person who asked.

The AI ends an answer with one fenced block:

    ```change
    asked: true     # the person asked for exactly this: applied at once. Without it, after a yes
    set:
      household.lunch_time: "14:30"
      settings.reminders.water: {at: ["11:00", "17:00"]}
      household.people.ana.away.2026-01-14_lunch: out     # or packed, home; null takes it back
    recipe: {id: lentil-stew, name: Lentil stew, ...}
    recipes:        # fields of recipes that exist; a meal taken away also leaves the planned days
      porridge: {meals: []}
    notes:          # facts about a person, kept in their chat_notes
      - add: {person: ana, text: Works 9 to 14 on Tuesdays}
      - remove: {person: ana, text: Works 9 to 14 on Tuesdays}
    plan:           # the menu itself, see menu.py
      - set: {date: 2026-01-14, meal: dinner, recipe: tuna-salad}
    ingredients:    # new ones only, so a recipe can use them and they land on the shopping list
      basmati: {name: Basmati rice, section: pantry, store: corner-shop, unit: g}
    tasks:          # what someone said in words of a step (tasks.py): done, not_done, unknown
      cook:2026-01-10:pm: done
    ```

Only the paths in ALLOWED can change; pills, calorie and protein targets and goals never can. Avoided
foods are often medical (a drug interaction, a kidney diet): a person may only add to their own list,
and only by hand can a food come off it. A pills reminder changes only for a person it names. A person's
`notes` are written by hand and are often medical: the chat only adds to and removes from the
separate `chat_notes` list. Applying
edits the files in the data folder (keeping their comments), runs the same validation as
`smp check` on a copy first, and makes one git commit that is pushed to the data repo, so every
change can be reverted. Without a git checkout and SMP_GIT_WRITE_TOKEN nothing is written: the bot
shows the change for a person to make.
"""

from __future__ import annotations

import datetime as dt
import difflib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import DoubleQuotedScalarString, LiteralScalarString
from ruamel.yaml.util import load_yaml_guess_indent

from . import menu
from .model import (
    GUEST_MEALS,
    HOME,
    OUT,
    PACKED,
    Data,
    DataError,
    Ingredient,
    check,
    check_occasion,
    load,
)
from .pantry import Part

log = logging.getLogger("supermealplanner")

# path pattern ("*" is one segment) -> label key in the locale files (change_<key>)
ALLOWED = {
    "household.lunch_time": "lunch_time",
    "household.shopping_day": "shopping_day",
    "household.guests.*": "guests",
    "household.batch.preferred_days": "batch_days",
    "household.batch.sessions_per_week": "batch_sessions",
    "household.batch.avoid_days": "batch_avoid_days",
    "household.batch.start.*": "batch_start",
    "household.rules.legumes_min": "rule",
    "household.rules.fish_min": "rule",
    "household.rules.oily_fish_min": "rule",
    "household.rules.salad_daily": "rule",
    "household.rules.max_repeats_per_4_weeks": "rule",
    "household.people.*.away.*": "away",
    "household.people.*.avoid_ingredients": "avoid",
    "household.people.*.swaps": "swaps",
    "household.people.*.training_days": "training_days",
    "settings.shopping.primary": "shopping_primary",
    "settings.shopping.alternatives": "shopping_alternatives",
    "settings.sections.*": "section",
    "settings.reminders.*": "reminder",
    "settings.llm.instructions": "instructions",
}
# what a change may set on a recipe that exists; id and kind, and how it keeps, stay by hand
RECIPE_FIELDS = (
    "name",
    "meals",
    "tags",
    "season",
    "serves_note",
    "video",
    "steps",
    "ingredients",
    "nutrition",
)
# what a new ingredient may carry; one that exists changes only by hand
INGREDIENT_FIELDS = (
    "name",
    "section",
    "store",
    "unit",
    "kitchen",
    "flags",
    "clean_label",
    "soak",
    "frozen",
    "keeps_days",
)
NOTES_MAX = 50  # chat notes per person
NOTE_MAX = 300  # characters in one
# characters of the assistant's own instructions a chat change may set: every turn reads them whole,
# so they stay a few pages. A longer text (written by hand) may still be edited, not made longer
INSTRUCTIONS_MAX = 12_000
LISTS_BY_ID = {"people", "reminders"}  # lists whose items are addressed by their id
BLOCK = re.compile(r"```change[ \t]*\n(.*?)```", re.DOTALL)
RECIPE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
# tasks.py keys: cook:<date>:pm, r:<id>, ...
TASK_KEY = re.compile(r"[a-z-]{1,16}:[A-Za-z0-9:._-]{1,120}")
TASK_STATES = ("done", "not_done", "unknown")
SEGMENT = re.compile(r"[A-Za-z0-9_-]{1,64}")
GIT_LOCK = threading.Lock()  # one git command sequence at a time in the data folder


class ChangeError(Exception):
    """A change that is not allowed, does not validate, or could not be saved. Safe to show."""


class GitError(ChangeError):
    """The data folder or its remote cannot take any change now: another one would fail too. Git's
    own words stay in the log."""


@dataclass
class Edit:
    file: str  # household.yaml or settings.yaml
    keys: list[str]  # the path inside that file
    value: object
    label: str  # key of ALLOWED
    arg: str = ""  # the "*" segment: a guest, a person id, a reminder id, a section


@dataclass
class Proposal:
    edits: list[Edit] = field(default_factory=list)
    recipe: dict | None = None
    recipes: dict[str, dict] = field(default_factory=dict)  # recipe id -> the fields that change
    notes: list[tuple[str, str, str]] = field(default_factory=list)  # (add|remove, person, text)
    plan: list[menu.Op] = field(default_factory=list)  # menu changes, written under state/
    pantry: dict[str, list[Part]] = field(default_factory=dict)  # ingredient -> what is at home now
    ingredients: dict[str, dict] = field(default_factory=dict)  # new ingredient id -> its fields
    tasks: dict[str, str] = field(default_factory=dict)  # task key -> done, not_done or unknown
    asked: bool = False  # the person asked for exactly this: no yes/no round
    raw: dict = field(default_factory=dict)  # JSON-safe, kept while the bot waits for a yes


def extract(text: str) -> tuple[str, dict | str | None]:
    """The answer without its change block, and the block parsed (a dict), its parse error (a str)
    or None when there is no block."""
    blocks = list(BLOCK.finditer(text))
    if not blocks:
        return text.strip(), None
    clean = BLOCK.sub("", text).strip()
    try:
        raw = yaml.safe_load(blocks[-1].group(1))
    except yaml.YAMLError as e:
        return clean, f"not valid YAML ({str(e).splitlines()[0]})"
    if not isinstance(raw, dict):
        return clean, "the block is not a mapping"
    return clean, json.loads(json.dumps(raw, default=str))  # dates and the like become text


def _match(path: str) -> tuple[str, str] | None:
    parts = path.split(".")
    for pattern, label in ALLOWED.items():
        pat = pattern.split(".")
        if len(pat) == len(parts) and all(p in ("*", s) for p, s in zip(pat, parts, strict=True)):
            star = next((s for p, s in zip(pat, parts, strict=True) if p == "*"), "")
            return label, star
    return None


PILLS_REMINDER_KINDS = {"pills_lunch"}  # changed or dropped from the chat only by a person it names
# a person's own: only they may change these from the chat
OWN = {"avoid", "swaps", "training_days"}


def personal(raw, data: Data) -> bool:
    """The change touches what belongs to one person (their avoided foods, swaps, training days,
    a pills reminder): with bot.ask_first off it still is made only when they asked for it, or after
    their yes, never on the AI's own idea."""
    sets = raw.get("set") if isinstance(raw, dict) else None
    for path, value in (sets if isinstance(sets, dict) else {}).items():
        hit = _match(str(path))
        if hit is None:
            continue
        label, arg = hit
        if label in OWN:
            return True
        if label == "reminder":
            now = next((r for r in data.settings.reminders if r.id == arg), None)
            new = value.get("kind") if isinstance(value, dict) else None
            if {now.kind if now else None, new} & PILLS_REMINDER_KINDS:
                return True
    return False


def parse(raw: dict, data: Data, asker: str | None = None) -> Proposal:
    """Check a proposed change against the allow-list, for the household member who asked. Raises
    ChangeError with the reason."""
    known = {"set", "recipe", "recipes", "notes", "plan", "pantry", "ingredients", "tasks", "asked"}
    if set(raw) - known:
        raise ChangeError(
            f"unknown keys {sorted(set(raw) - known)}; use {', '.join(sorted(known))}"
        )
    out = Proposal(raw=raw, asked=raw.get("asked") is True)
    sets = raw.get("set") or {}
    if not isinstance(sets, dict):
        raise ChangeError("set must map a path to its new value")
    people = {p.id for p in data.household.people}
    for path, value in sets.items():
        path = str(path)
        if not all(SEGMENT.fullmatch(s) for s in path.split(".")):
            raise ChangeError(f"{path} is not a settings path")
        hit = _match(path)
        if not hit:
            raise ChangeError(f"{path} cannot be changed from the chat")
        label, arg = hit
        top, *keys = path.split(".")
        if label in OWN:
            if arg not in people:
                raise ChangeError(f"no person {arg}")
            if arg != asker:
                raise ChangeError(
                    "only the person themselves can change their avoided foods, swaps or "
                    "training days"
                )
        if label == "away":  # anyone of the household may say it for another
            if arg not in people:
                raise ChangeError(f"no person {arg}")
            if value not in (OUT, PACKED, HOME, None):
                raise ChangeError(f"{path} is {OUT}, {PACKED}, {HOME}, or null to take it back")
            try:
                check_occasion("away", keys[-1])
            except ValueError as e:
                raise ChangeError(str(e)) from None
        if label == "swaps" and not (
            isinstance(value, dict) and all(isinstance(v, str) for v in value.values())
        ):
            raise ChangeError(f"{path} must be the whole new map of ingredient id to ingredient id")
        if label in ("training_days", "batch_avoid_days") and not isinstance(value, list):
            raise ChangeError(f"{path} must be the whole new list of weekdays")
        if label == "avoid":
            if not isinstance(value, list):
                raise ChangeError(f"{path} must be the whole new list")
            dropped = [
                x for x in data.household.person(arg).avoid_ingredients if x not in map(str, value)
            ]
            if dropped:
                raise ChangeError(
                    f"{', '.join(dropped)} can only come off the avoided foods by hand; "
                    "from the chat foods can only be added"
                )
        if label == "reminder":
            now = next((r for r in data.settings.reminders if r.id == arg), None)
            kinds = {
                now.kind if now else None,
                value.get("kind") if isinstance(value, dict) else None,
            }
            if kinds & PILLS_REMINDER_KINDS:
                # A pills reminder belongs to the people it names: each of them may change it or
                # drop it from the chat (the person who stops taking a pill at lunch, for example),
                # nobody may set one for someone else, and the pills themselves stay by hand.
                named = set(now.people) if now is not None else set()
                if (
                    now is not None
                    and now.kind in PILLS_REMINDER_KINDS
                    and named
                    and asker not in named
                ):
                    raise ChangeError(
                        "someone else's pills reminder can only be changed by that person or by hand"
                    )
                if isinstance(value, dict) and "people" in value:
                    extra = set(map(str, value["people"] or [])) - named - {asker}
                    if extra:
                        raise ChangeError("a pills reminder can only name the person who asks")
                if (now is None or now.kind not in PILLS_REMINDER_KINDS) and (
                    not isinstance(value, dict)
                    or list(map(str, value.get("people") or [])) != [asker]
                ):
                    raise ChangeError(
                        "a new pills reminder can only be set for the person who asks"
                    )
        if label == "instructions":
            most = max(INSTRUCTIONS_MAX, len(data.settings.llm.instructions or ""))
            if not (isinstance(value, str) and len(value) <= most):
                raise ChangeError(f"{path} must be the whole new text, at most {most} characters")
        if label == "reminder" and value is not None and not isinstance(value, dict):
            raise ChangeError(f"{path} must be the reminder's fields, or null to remove it")
        if label == "reminder" and isinstance(value, dict) and "id" in value and value["id"] != arg:
            raise ChangeError(f"{path} cannot rename the reminder")
        out.edits.append(Edit(f"{top}.yaml", keys, value, label, arg))
    recipe = raw.get("recipe")
    if recipe is not None:
        if not isinstance(recipe, dict):
            raise ChangeError("recipe must be one recipe in the data format")
        rid = str(recipe.get("id", ""))
        if not RECIPE_ID.fullmatch(rid):
            raise ChangeError("the new recipe needs an id of lowercase letters, digits and dashes")
        if rid in data.recipes or (data.root / "recipes" / f"{rid}.yaml").exists():
            raise ChangeError(f"a recipe {rid} already exists; only new recipes can be added")
        out.recipe = recipe
    out.recipes = _recipe_edits(raw.get("recipes"), data)
    out.notes = _notes(raw.get("notes"), data)
    if raw.get("plan") is not None:
        try:
            out.plan = menu.parse(
                raw["plan"], data, (out.recipe or {}).get("id"), raw.get("ingredients")
            )
        except menu.MenuError as e:
            raise ChangeError(str(e)) from None
    out.ingredients = _ingredients(raw.get("ingredients"), data)
    out.pantry = _pantry(raw.get("pantry"), data, out.ingredients)
    out.tasks = _tasks(raw.get("tasks"))
    if not (
        out.edits
        or out.recipe is not None
        or out.recipes
        or out.notes
        or out.plan
        or out.pantry
        or out.ingredients
        or out.tasks
    ):
        raise ChangeError("the change is empty")
    return out


PANTRY_MAX = 100_000  # g, ml or units of one ingredient: more is a typo


def _ingredients(raw, data: Data) -> dict[str, dict]:
    """`ingredients: {<new id>: {name, section, store, unit, ...}}`: ingredients the data lacks, so
    a recipe can use them and the shopping list buys them. The section and the store must be ones
    the data already has; an ingredient that exists changes only by hand."""
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise ChangeError("ingredients must map a new ingredient id to its fields")
    sections = set(data.settings.sections) | {i.section for i in data.ingredients.values()}
    stores = set(data.settings.stores) | {i.store for i in data.ingredients.values()}
    out = {}
    for iid, fields in raw.items():
        iid = str(iid)
        if not RECIPE_ID.fullmatch(iid):
            raise ChangeError(f"{iid}: an ingredient id is lowercase letters, digits and dashes")
        if iid in data.ingredients:
            raise ChangeError(f"an ingredient {iid} already exists; only new ones can be added")
        if not isinstance(fields, dict) or not str(fields.get("name") or "").strip():
            raise ChangeError(f"ingredients.{iid} needs at least a name, a section and a store")
        bad = set(fields) - set(INGREDIENT_FIELDS)
        if bad:
            raise ChangeError(
                f"ingredients.{iid}: {', '.join(sorted(map(str, bad)))} is not an ingredient "
                f"field; use {', '.join(INGREDIENT_FIELDS)}"
            )
        if fields.get("section") not in sections:
            raise ChangeError(f"ingredients.{iid}.section is one of {', '.join(sorted(sections))}")
        if fields.get("store") not in stores:
            raise ChangeError(f"ingredients.{iid}.store is one of {', '.join(sorted(stores))}")
        try:  # what the data would refuse when it is saved, refused now
            Ingredient.model_validate({**fields, "id": iid})
        except ValidationError as e:
            err = e.errors()[0]
            where = ".".join(map(str, err["loc"]))
            raise ChangeError(f"ingredients.{iid}.{where}: {err['msg'][:200]}") from None
        out[iid] = fields
    return out


def _pantry(raw, data: Data, new: dict | None = None) -> dict[str, list[Part]]:
    """`pantry: {<ingredient id>: <amount at home now, in its unit>}`; 0 means it ran out. Instead
    of the amount, `{qty, use_by, frozen}` (use_by: the label's last good day; frozen: true when it
    is in the freezer), or a list of those for the parts of it kept apart (some frozen, some not)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise ChangeError("pantry must map an ingredient id to the amount at home now")
    new = new or {}
    out = {}
    for iid, said in raw.items():
        if iid not in data.ingredients and iid not in new:
            raise ChangeError(
                f"no ingredient {iid}; one the data lacks goes under `ingredients` in this change. "
                "A new change replaces the one still waiting for a yes, so repeat what that one adds"
            )
        unit = data.ingredients[iid].unit if iid in data.ingredients else new[iid].get("unit")
        items = said if isinstance(said, list) else [said]
        if not items:
            raise ChangeError(f"pantry.{iid} is an amount, a {{qty, use_by, frozen}} or a list")
        parts = []
        for x in items:
            fields = x if isinstance(x, dict) else {"qty": x}
            if set(fields) - {"qty", "use_by", "frozen"}:
                raise ChangeError(f"pantry.{iid} takes qty, use_by and frozen")
            qty = fields.get("qty")
            if (
                isinstance(qty, bool)
                or not isinstance(qty, int | float)
                or not 0 <= qty <= PANTRY_MAX
            ):
                raise ChangeError(f"pantry.{iid} is an amount in {unit}, 0 to {PANTRY_MAX}")
            use_by = fields.get("use_by")
            if use_by is not None:
                try:
                    use_by = dt.date.fromisoformat(str(use_by))
                except ValueError:
                    raise ChangeError(f"pantry.{iid}.use_by is a date, YYYY-MM-DD") from None
            frozen = fields.get("frozen", False)
            if not isinstance(frozen, bool):
                raise ChangeError(f"pantry.{iid}.frozen is true or false")
            parts.append(Part(float(qty), use_by, frozen))
        out[str(iid)] = parts
    return out


def _tasks(raw) -> dict[str, str]:
    """`tasks: {<task key>: done|not_done|unknown}`: what someone said in words of a step, as its
    buttons would store it. The keys are the ones the facts list under Tasks; the bot checks the
    task exists when it applies the change."""
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise ChangeError("tasks must map a task key to done, not_done or unknown")
    out = {}
    for key, state in raw.items():
        key = str(key)
        if not TASK_KEY.fullmatch(key):
            raise ChangeError(f"{key} is not a task key; use one of the keys under Tasks")
        if state not in TASK_STATES:
            raise ChangeError(f"tasks.{key} is done, not_done or unknown")
        out[key] = str(state)
    return out


def _recipe_edits(raw, data: Data) -> dict[str, dict]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise ChangeError("recipes must map a recipe id to the fields that change")
    for rid, fields in raw.items():
        if rid not in data.recipes:
            raise ChangeError(f"no recipe {rid}; a new one goes under recipe")
        if not isinstance(fields, dict) or not fields:
            raise ChangeError(f"recipes.{rid} must be the fields that change")
        bad = set(fields) - set(RECIPE_FIELDS)
        if bad:
            raise ChangeError(
                f"recipes.{rid}: {', '.join(sorted(map(str, bad)))} cannot be changed from the "
                f"chat; only {', '.join(RECIPE_FIELDS)}"
            )
    return raw


def _notes(raw, data: Data) -> list[tuple[str, str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not raw:
        raise ChangeError("notes must be a list of add and remove")
    out = []
    have = {p.id: list(p.chat_notes) for p in data.household.people}
    for item in raw:
        if (
            not isinstance(item, dict)
            or len(item) != 1
            or next(iter(item)) not in ("add", "remove")
        ):
            raise ChangeError("each note change is add or remove, with person and text")
        op, args = next(iter(item.items()))
        if not isinstance(args, dict) or set(args) != {"person", "text"}:
            raise ChangeError(f"{op} needs person and text")
        pid, text = str(args["person"]), " ".join(str(args["text"]).split())
        if pid not in have:
            raise ChangeError(f"no person {pid}")
        if op == "remove":
            if text not in have[pid]:
                raise ChangeError(
                    "only a note the chat added can be removed, by its exact text; "
                    "notes written by hand are changed by hand"
                )
            have[pid].remove(text)
        else:
            if not text or len(text) > NOTE_MAX:
                raise ChangeError(f"a note is 1 to {NOTE_MAX} characters")
            if text in have[pid]:
                raise ChangeError("that note is already there")
            if len(have[pid]) >= NOTES_MAX:
                raise ChangeError(f"at most {NOTES_MAX} chat notes per person; remove one first")
            have[pid].append(text)
        out.append((op, pid, text))
    return out


def retired(p: Proposal, data: Data) -> set[tuple[str, str]]:
    """(recipe id, meal) pairs a recipe edit takes away: the planned days must lose them too."""
    out = set()
    for rid, fields in p.recipes.items():
        if isinstance(fields.get("meals"), list) and rid in data.recipes:
            out |= {(rid, m) for m in data.recipes[rid].meals if m not in fields["meals"]}
    return out


# ---------------------------------------------------------------- describe


def _show(value, t) -> str:
    if value is None:
        return t("change_none")
    if isinstance(value, bool):
        return t("change_yes") if value else t("change_no")
    if isinstance(value, list):
        return ", ".join(_show(v, t) for v in value) or t("change_none")
    if isinstance(value, dict):
        return "; ".join(
            f"{t(f'change_field_{k}')} {_field(k, v, t)}" for k, v in value.items() if k != "id"
        )
    return str(value)


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _field(key: str, value, t) -> str:
    """A reminder field in the household's language: weekdays and "daily" are words, not codes."""
    if key == "days":
        if value == "daily":
            return t("change_daily")
        if isinstance(value, list):
            short = t.raw("days_short")
            return ", ".join(short[WEEKDAYS.index(v)] if v in WEEKDAYS else str(v) for v in value)
    return _show(value, t)


def _current(data: Data, edit: Edit):
    node = (data.household if edit.file == "household.yaml" else data.settings).model_dump()
    for k in edit.keys:
        if isinstance(node, list):
            node = next((x for x in node if isinstance(x, dict) and x.get("id") == k), None)
        elif isinstance(node, dict):
            node = node.get(k)
        else:
            return None
    return node


def describe(p: Proposal, data: Data, t) -> list[str]:
    """One plain line per change, with the value it has now and the one it would get."""
    lines = [f"• {x}" for x in _away(p, data, t)]
    for e in p.edits:
        if e.label == "away":
            continue
        name = e.arg
        if e.label in OWN:
            name = data.household.person(e.arg).name
        if e.label == "batch_start":
            name = _field("days", [e.arg], t)
        what = t(f"change_{e.label}", name=name)
        old = _current(data, e)
        if e.label == "swaps":
            lines.append(f"• {what}: {_swaps(old, data, t)} → {_swaps(e.value, data, t)}")
            continue
        if e.label in ("training_days", "batch_avoid_days"):
            days = [_field("days", v, t) if v else t("change_none") for v in (old, e.value)]
            lines.append(f"• {what}: {days[0]} → {days[1]}")
            continue
        if e.label == "instructions":  # a whole text: how much changes, never a diff
            n = _changed_lines(old if isinstance(old, str) else "", str(e.value or ""))
            lines.append(f"• {what}: {t('change_lines_one' if n == 1 else 'change_lines_n', n=n)}")
            continue
        if e.label == "reminder" and old is not None and isinstance(e.value, dict):
            new = {**old, **e.value}  # only the fields that change are sent
            old = {k: old.get(k) for k in e.value}
            new = {k: new.get(k) for k in e.value}
        else:
            new = e.value
        lines.append(f"• {what}: {_show(old, t)} → {_show(new, t)}")
    if p.recipe is not None:
        lines.append(
            "• "
            + t(
                "change_recipe",
                name=p.recipe.get("name", p.recipe.get("id")),
                n=len(p.recipe.get("ingredients") or []),
            )
        )
    for rid, fields in p.recipes.items():
        r = data.recipes[rid]
        for key, value in fields.items():
            old = getattr(r, key, None)
            what = "• " + t(
                "change_recipe_edit", name=r.name, field=t(f"change_recipe_field_{key}")
            )
            if key == "steps" and isinstance(value, list):  # how many change: the answer says what
                n = _changed_steps(_plain(old) or [], value)
                lines.append(
                    f"{what}: {t('change_steps_one' if n == 1 else 'change_steps_n', n=n) if n else t('change_steps_same')}"
                )
                continue
            if key == "ingredients" and isinstance(value, list):  # by name, what goes and comes
                lines.append(f"{what}: {_ingredients_change(_plain(old) or [], value, data, t)}")
                continue
            lines.append(
                "• "
                + t("change_recipe_edit", name=r.name, field=t(f"change_recipe_field_{key}"))
                + f": {_recipe_value(key, _plain(old), t)} → {_recipe_value(key, value, t)}"
            )
    for op, pid, text in p.notes:
        name = data.household.person(pid).name
        lines.append("• " + t(f"change_note_{op}", name=name, text=text))
    for fields in p.ingredients.values():
        lines.append("• " + t("change_ingredient", name=fields["name"]))
    new = {p.recipe["id"]: p.recipe.get("name")} if p.recipe else {}
    new |= {iid: fields.get("name") for iid, fields in p.ingredients.items()}
    lines += menu.describe(p.plan, data, t, new or None)
    from .portions import fmt_qty

    for iid, parts in p.pantry.items():  # last: these, like the menu, are not part of a commit
        ing = data.ingredients.get(iid) or _new_ingredient(iid, p.ingredients[iid])
        said = []
        for x in parts:
            if not x.qty:
                continue
            part = fmt_qty(ing, x.qty, data.locale)
            if x.frozen:
                part = t("pantry_part_frozen", amount=part)
            if x.use_by:
                part = t("pantry_part_until", amount=part, date=t.date(x.use_by))
            said.append(part)
        if said:
            line = t("change_pantry", name=ing.name, amount="; ".join(said))
        else:
            line = t("change_pantry_out", name=ing.name)
        lines.append(f"• {line}")
    for key, state in p.tasks.items():
        lines.append("• " + task_line(key, state, t))
    return lines


def _away(p: Proposal, data: Data, t) -> list[str]:
    """Who is away and when, one sentence per person and answer: days in a row with the same meals
    read as one span, so a trip is one line ("Ana does not eat at home: from ... to ...")."""
    said: dict[tuple[str, str], dict[str, list[str]]] = {}
    for e in p.edits:
        if e.label == "away":
            day, _, meal = e.keys[-1].rpartition("_")
            said.setdefault((e.arg, e.value or "none"), {}).setdefault(day, []).append(meal)
    out = []
    for (pid, value), days in said.items():
        spans: list[tuple[str, str, list[str]]] = []  # first day, last day, meals
        for day in sorted(days, key=lambda d: (d not in WEEKDAYS, _weekday(d), d)):
            meals = [m for m in GUEST_MEALS if m in days[day]]
            if spans and day not in WEEKDAYS and spans[-1][1] not in WEEKDAYS:
                first, last, same = spans[-1]
                gap = dt.date.fromisoformat(day) - dt.date.fromisoformat(last)
                if gap.days == 1 and same == meals:
                    spans[-1] = (first, day, meals)
                    continue
            spans.append((day, day, meals))
        when = []
        for first, last, meals in spans:
            if first in WEEKDAYS:
                on = t("change_away_weekly", day=t.raw("days")[WEEKDAYS.index(first)])
            else:
                a, b = (t.date(dt.date.fromisoformat(x)) for x in (first, last))
                on = a if first == last else t("change_plan_days", first=a, last=b)
            what = (
                t("change_away_every_meal")
                if len(meals) == len(GUEST_MEALS)
                else ", ".join(t(f"meal_{m}").lower() for m in meals)
            )
            when.append(f"{on} ({what})")
        name = data.household.person(pid).name
        out.append(t(f"change_away_{value}", name=name, when="; ".join(when)))
    return out


def _weekday(day: str) -> int:
    return WEEKDAYS.index(day) if day in WEEKDAYS else 0


def _new_ingredient(iid: str, fields: dict) -> Ingredient:
    """An ingredient the same change adds, as it will be once saved: its name and unit are what
    a pantry line about it shows."""
    try:
        return Ingredient.model_validate({"id": iid, **fields})
    except Exception:  # noqa: BLE001  only the words are at stake here; parse checked the fields
        unit = fields.get("unit")
        return Ingredient(
            id=iid, name=str(fields["name"]), unit=unit if unit in ("ml", "ud") else "g"
        )


def task_line(key: str, state: str, t) -> str:
    """A task's answer in plain words: what kind of step, its day, and what was said."""
    kind, _, rest = key.partition(":")
    day = next((x for x in rest.split(":") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", x)), None)
    kind = kind if kind in ("cook", "soak", "thaw", "defrost", "shop") else "other"
    what = t(f"change_task_{kind}")
    try:
        what += " " + t.date(dt.date.fromisoformat(day)) if day else ""
    except ValueError:  # not a real day: the key alone says it
        what += f" {key}"
    return t("change_task", task=what, state=t(f"change_task_{state}"))


def summary(p: Proposal, data: Data, t) -> str:
    """What a made change touched, in one plain line, never the values it set: the field by field
    lines are for the commit and for a change that waits for a yes. `data` is the data after the
    change, so a renamed recipe shows its new name."""
    parts = []
    if p.recipe is not None:
        rid = str(p.recipe.get("id"))
        name = data.recipes[rid].name if rid in data.recipes else p.recipe.get("name", rid)
        parts.append(t("change_part_recipe_new", name=name))
    for rid in p.recipes:
        name = data.recipes[rid].name if rid in data.recipes else rid
        parts.append(t("change_part_recipe", name=name))
    if any(op.kind in ("set", "swap") for op in p.plan):
        parts.append(t("change_part_menu"))
    # a pause, a shift or a new draw is one sentence with its days, which the chat needs
    for line in menu.describe([op for op in p.plan if op.kind not in ("set", "swap")], data, t):
        line = line.removeprefix("• ")
        parts.append(line[:1].lower() + line[1:])
    parts += _away(p, data, t)
    for e in p.edits:
        if e.label != "away":
            parts.append(_setting(e.label, e.arg, data, t))
    people = dict.fromkeys(data.household.person(pid).name for _op, pid, _text in p.notes)
    if people:
        parts.append(t("change_part_notes", names=", ".join(people)))
    for fields in p.ingredients.values():
        parts.append(t("change_part_ingredient", name=fields["name"]))
    if p.pantry:
        parts.append(t("change_part_pantry"))
    if p.tasks:
        parts.append(t("change_part_tasks"))
    return t("change_done", what=", ".join(dict.fromkeys(parts)))


def _setting(label: str, arg: str, data: Data, t) -> str:
    """A setting's name inside a sentence: whose it is, and an occasion as a day and a meal."""
    name = arg
    if label in OWN or label == "away":
        name = next((p.name for p in data.household.people if p.id == arg), arg)
    elif label == "guests":
        day, _, meal = arg.rpartition("_")
        try:
            when = (
                _field("days", [day], t) if day in WEEKDAYS else t.date(dt.date.fromisoformat(day))
            )
            name = f"{when}, {t(f'meal_{meal}').lower()}" if meal in MEALS else arg
        except ValueError:  # not a day: the key as it came
            pass
    elif label == "batch_start":
        name = _field("days", [arg], t)
    what = t(f"change_{label}", name=name)
    return what[:1].lower() + what[1:]


def unsaved(raw, data: Data, t) -> str:
    """What a refused change would have touched, in the household's words, for the line that says
    it was not saved. It reads the block as the AI wrote it, since a refused one may not parse:
    what it cannot name is left out, and "" means nothing could be named."""
    if not isinstance(raw, dict):
        return ""

    def part(key: str) -> dict:
        return raw[key] if isinstance(raw.get(key), dict) else {}

    people = {p.id: p.name for p in data.household.people}
    parts = []
    recipe = part("recipe")
    if recipe:
        name = recipe.get("name") or recipe.get("id")
        parts.append(
            t("change_part_recipe_new", name=name) if name else t("change_part_recipe_unnamed")
        )
    for rid in part("recipes"):
        name = data.recipes[rid].name if rid in data.recipes else rid
        parts.append(t("change_part_recipe", name=name))
    if raw.get("plan"):
        parts.append(t("change_part_menu"))
    for path in part("set"):
        label, arg = _match(str(path)) or ("", "")
        if label:
            parts.append(_setting(label, arg, data, t))
    notes = raw["notes"] if isinstance(raw.get("notes"), list) else []
    told = [a for n in notes if isinstance(n, dict) for a in n.values() if isinstance(a, dict)]
    names = dict.fromkeys(people[str(a["person"])] for a in told if str(a.get("person")) in people)
    if names:
        parts.append(t("change_part_notes", names=", ".join(names)))
    for iid, fields in part("ingredients").items():
        name = fields.get("name") if isinstance(fields, dict) else None
        parts.append(t("change_part_ingredient", name=name or iid))
    if raw.get("pantry"):
        parts.append(t("change_part_pantry"))
    if raw.get("tasks"):
        parts.append(t("change_part_tasks"))
    return ", ".join(dict.fromkeys(parts))


def _swaps(value, data: Data, t) -> str:
    """A person's swaps as "Apple → Pear", with the ingredients' names."""
    if not value:
        return t("change_none")

    def name(iid) -> str:
        ing = data.ingredients.get(str(iid))
        return ing.name if ing else str(iid)

    return ", ".join(f"{name(a)} → {name(b)}" for a, b in value.items())


def _plain(value):
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value.model_dump() if hasattr(value, "model_dump") else value


def _recipe_value(key: str, value, t) -> str:
    """A recipe field in a line of chat (the steps have their own lines, _steps_diff)."""
    if value is None or value in ("", []):
        return t("change_none")
    if key == "meals" and isinstance(value, list):
        return ", ".join(t(f"meal_{m}").lower() if m in MEALS else str(m) for m in value)
    if key == "ingredients" and isinstance(value, list):
        return ", ".join(
            f"{i.get('id')} {i.get('qty'):g}" if isinstance(i.get("qty"), int | float) else str(i)
            for i in value
            if isinstance(i, dict)
        )
    if key == "nutrition" and isinstance(value, dict):
        return ", ".join(f"{k} {v}" for k, v in value.items() if v not in (None, "", 0))
    return _show(value, t)


MEALS = ("breakfast", "lunch", "dinner", "snack")


def _changed_steps(old: list, new: list) -> int:
    """How many steps a recipe change removes, adds or rewrites."""
    old, new = [str(x) for x in old], [str(x) for x in new]
    return sum(
        max(i2 - i1, j2 - j1)
        for op, i1, i2, j1, j2 in difflib.SequenceMatcher(
            a=old, b=new, autojunk=False
        ).get_opcodes()
        if op != "equal"
    )


def _ingredients_change(old: list, new: list, data: Data, t) -> str:
    """A recipe's new ingredients in words: what it drops, what it adds, whose amount changes."""

    def qty(items):
        return {
            str(i.get("id")): i.get("qty") for i in items if isinstance(i, dict) and i.get("id")
        }

    def names(ids):
        return ", ".join(
            (data.ingredients[i].name if i in data.ingredients else i) for i in sorted(ids)
        )

    a, b = qty(old), qty(new)
    parts = []
    if gone := set(a) - set(b):
        parts.append(t("change_ing_out", names=names(gone)))
    if added := set(b) - set(a):
        parts.append(t("change_ing_in", names=names(added)))
    if other := {i for i in set(a) & set(b) if a[i] != b[i]}:
        parts.append(t("change_ing_qty", names=names(other)))
    return "; ".join(parts) or t("change_steps_same")


def merge(old: dict, new: dict) -> dict:
    """A correction's change on top of the change it corrects, as one change: a section both set
    keeps the old entries and the new ones (a new key wins over the old one), a list adds the new
    items, anything else is the new one's."""
    out = dict(old)
    for k, v in new.items():
        was = out.get(k)
        if isinstance(v, dict) and isinstance(was, dict):
            out[k] = {**was, **v}
        elif isinstance(v, list) and isinstance(was, list):
            out[k] = [*was, *(x for x in v if x not in was)]
        else:
            out[k] = v
    return out


def touches(p: Proposal) -> set[tuple]:
    """What a change sets, so a newer change can tell which waiting one it outdates."""
    out: set[tuple] = {("set", e.file, *e.keys) for e in p.edits}
    if p.recipe is not None:
        out.add(("recipe", str(p.recipe.get("id"))))
    out |= {("recipe", rid) for rid in p.recipes}
    out |= {("note", pid, text) for _op, pid, text in p.notes}
    for op in p.plan:
        if op.kind == "set":
            out.add(("plan", str(op.args["date"]), op.args["meal"]))
        else:
            out.add(("plan", op.kind, *sorted(f"{k}={v}" for k, v in op.args.items())))
    out |= {("pantry", iid) for iid in p.pantry}
    out |= {("ingredient", iid) for iid in p.ingredients}
    out |= {("task", key) for key in p.tasks}
    return out


def _changed_lines(old: str, new: str) -> int:
    """How many lines a new text removes, adds or rewrites."""
    a, b = old.splitlines(), new.splitlines()
    return sum(
        max(i2 - i1, j2 - j1)
        for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes()
        if op != "equal"
    )


def manual(p: Proposal) -> list[str]:
    """The change as a person would make it by hand: file, path, value."""
    lines = []
    for e in p.edits:
        lines.append(f"{e.file}: {'.'.join(e.keys)} = {json.dumps(e.value, ensure_ascii=False)}")
    if p.recipe is not None:
        lines.append(f"recipes/{p.recipe['id']}.yaml:")
        lines.append(yaml.safe_dump(p.recipe, allow_unicode=True, sort_keys=False).strip())
    for rid, fields in p.recipes.items():
        for key, value in fields.items():
            lines.append(f"recipe {rid}: {key} = {json.dumps(value, ensure_ascii=False)}")
    for op, pid, text in p.notes:
        lines.append(
            f"household.yaml: people.{pid}.chat_notes {op} {json.dumps(text, ensure_ascii=False)}"
        )
    for iid, fields in p.ingredients.items():
        lines.append(f"ingredients.yaml: {iid} = {json.dumps(fields, ensure_ascii=False)}")
    return lines


# ---------------------------------------------------------------- apply


def _yaml(text: str) -> tuple[YAML, object]:
    _, indent, offset = load_yaml_guess_indent(text) if text.strip() else (None, 2, 0)
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=indent or 2, offset=offset or 0)
    doc = y.load(text) if text.strip() else None
    return y, doc if doc is not None else CommentedMap()


def _child(node, key: str, create_list: bool):
    if isinstance(node, list):
        for item in node:
            if isinstance(item, dict) and str(item.get("id")) == key:
                return item
        raise ChangeError(f"no entry {key}")
    if not isinstance(node, dict):
        raise ChangeError(f"{key} is not inside a mapping")
    if node.get(key) is None:
        node[key] = CommentedSeq() if create_list else CommentedMap()
    return node[key]


def _set(doc, keys: list[str], value) -> None:
    node = doc
    for k in keys[:-1]:
        node = _child(node, k, k in LISTS_BY_ID)
    last = keys[-1]
    if isinstance(node, list):  # an item addressed by id: merge its fields, null removes it
        idx = next(
            (i for i, x in enumerate(node) if isinstance(x, dict) and str(x.get("id")) == last),
            None,
        )
        if value is None:
            if idx is not None:
                del node[idx]
            return
        if idx is None:
            item = CommentedMap(id=last)
            node.append(item)
        else:
            item = node[idx]
        for k, v in value.items():
            if v is None:
                item.pop(k, None)
            else:
                _assign(item, k, v)
        return
    if value is None:
        node.pop(last, None)
    else:
        _assign(node, last, value)


def _quote(value):
    """Quote every string the app's own YAML reader would take for something else ("14:30" is a
    number to it, "yes" a boolean), so the value reads back exactly as proposed."""
    if isinstance(value, list):
        return [_quote(v) for v in value]
    if isinstance(value, dict):
        return {k: _quote(v) for k, v in value.items()}
    if isinstance(value, str) and "\n" in value.strip("\n"):
        # several lines stay a readable block; ruamel falls back to quotes when a block cannot
        # carry the text exactly
        return LiteralScalarString(value)
    if isinstance(value, str):
        try:
            same = yaml.safe_load(value) == value
        except yaml.YAMLError:
            same = False
        return value if same else DoubleQuotedScalarString(value)
    return value


def _assign(node, key, value) -> None:
    value = _quote(value)
    old = node.get(key)
    if isinstance(old, list) and isinstance(value, list):  # in place: keeps flow style and comments
        del old[:]
        old.extend(value)
    else:
        node[key] = value


def render(root: Path, p: Proposal) -> dict[str, str]:
    """The new text of every file the change touches, comments kept."""
    out: dict[str, str] = {}
    names = [e.file for e in p.edits] + (["household.yaml"] if p.notes else [])
    for name in dict.fromkeys(names):
        path = root / name
        y, doc = _yaml(path.read_text(encoding="utf-8") if path.exists() else "")
        for e in p.edits:
            if e.file == name:
                _set(doc, e.keys, e.value)
        for op, pid, text in p.notes if name == "household.yaml" else ():
            person = _child(_child(doc, "people", True), pid, False)
            if person.get("chat_notes") is None:
                person["chat_notes"] = CommentedSeq()
            if op == "add":
                person["chat_notes"].append(_quote(text))
            else:
                person["chat_notes"].remove(text)
        buf = io.StringIO()
        y.dump(doc, buf)
        out[name] = buf.getvalue()
    if p.ingredients:
        path = root / "ingredients.yaml"
        y, doc = _yaml(path.read_text(encoding="utf-8") if path.exists() else "")
        for iid, fields in p.ingredients.items():
            _assign(doc, iid, fields)
        buf = io.StringIO()
        y.dump(doc, buf)
        out["ingredients.yaml"] = buf.getvalue()
    if p.recipe is not None:
        out[f"recipes/{p.recipe['id']}.yaml"] = yaml.safe_dump(
            p.recipe, allow_unicode=True, sort_keys=False
        )
    for rid, fields in p.recipes.items():
        path = _recipe_file(root, rid)
        y, doc = _yaml(path.read_text(encoding="utf-8"))
        for key, value in fields.items():
            if value is None:
                doc.pop(key, None)
            else:
                _assign(doc, key, value)
        buf = io.StringIO()
        y.dump(doc, buf)
        out[str(path.relative_to(root))] = buf.getvalue()
    return out


def _recipe_file(root: Path, rid: str) -> Path:
    """The file that holds a recipe: named after its id, or whichever says `id: <rid>`."""
    named = root / "recipes" / f"{rid}.yaml"
    for path in [named, *sorted((root / "recipes").glob("*.yaml"))]:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(raw, dict) and raw.get("id") == rid:
            return path
    raise ChangeError(f"no file for recipe {rid}")


def validate(root: Path, texts: dict[str, str]) -> None:
    """Run `smp check` on a copy of the data folder with the new texts. Raises ChangeError."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "data"
        shutil.copytree(root, copy, ignore=shutil.ignore_patterns(".git", "state"))
        for name, text in texts.items():
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            (copy / name).write_text(text, encoding="utf-8")
        try:
            check(copy, health=False)  # pills never change from the chat
        except DataError as e:
            raise ChangeError(f"the data would not validate: {str(e)[:500]}") from None


def stage(root: Path, copy: Path) -> None:
    """A copy of the data folder to try a change on: the files, and of the state the menu and a
    link to the database."""
    shutil.copytree(root, copy, ignore=shutil.ignore_patterns(".git", "state"))
    for name in ("plans", "menu-undo", "paused.yaml"):
        src = root / "state" / name
        if src.is_dir():
            shutil.copytree(src, copy / "state" / name)
        elif src.exists():
            (copy / "state").mkdir(exist_ok=True)
            shutil.copy2(src, copy / "state" / name)
    if (db := root / "state" / "supermealplanner.db").exists():
        # a redraw reads there what was cooked; the menu never writes to it
        (copy / "state").mkdir(exist_ok=True)
        (copy / "state" / db.name).symlink_to(db.resolve())


def rehearse(data: Data, p: Proposal, today: dt.date, by: str) -> None:
    """Make a change of files and menu together on a copy first. The files are committed before the
    menu is written, so a menu the rules refuse would leave half of the change made. Raises
    ChangeError with the menu's reason."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "data"
        stage(data.root, copy)
        for name, text in render(copy, p).items():
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            (copy / name).write_text(text, encoding="utf-8")
        try:
            sim = load(copy, health=False)
            if gone := retired(p, data):
                menu.retire(sim, gone, today + dt.timedelta(days=1))
            menu.apply(sim, p.plan, today, by)
        except (DataError, menu.MenuError) as e:
            raise ChangeError(str(e)[:500]) from None


def git_env(token: str = "") -> dict[str, str] | None:
    """The environment for one git call that sends the token. It goes in the environment, never
    on the command line, where any process could read it, nor in the checkout's config."""
    if not token:
        return None
    env = dict(os.environ)
    n = int(env.get("GIT_CONFIG_COUNT") or 0)
    env["GIT_CONFIG_COUNT"] = str(n + 1)
    env[f"GIT_CONFIG_KEY_{n}"] = "http.extraHeader"
    env[f"GIT_CONFIG_VALUE_{n}"] = f"Authorization: token {token}"
    return env


def _git(root: Path, *args: str, token: str = "") -> subprocess.CompletedProcess:
    cmd = ["git", "-C", str(root)]
    cmd += [
        "-c",
        "user.name=SuperMealPlanner",
        "-c",
        "user.email=supermealplanner@localhost",
        *args,
    ]
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=120, check=False, env=git_env(token)
    )


def apply(
    root: Path,
    p: Proposal,
    message: str,
    token: str,
    rehearsal: Callable[[], None] | None = None,
) -> str:
    """Pull, edit, validate, commit and push one change. Returns the commit's short id. On any
    failure the files it wrote are left as they were, somebody's own edits are kept, and the error
    says why: GitError when no other change would go through either. rehearsal: tries the menu of
    the same change on the files as pulled, before any is written (rehearse)."""
    if not (root / ".git").exists():
        raise GitError("the data folder is not a git checkout")
    with GIT_LOCK:
        if _git(root, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise GitError("the data folder has local edits; nothing was changed")
        r = _git(root, "pull", "--ff-only", "--quiet", token=token)
        if r.returncode != 0:
            log.warning("git pull failed: %s", r.stderr.strip()[:300])
            raise GitError("could not update the data repo")
        before = _git(root, "rev-parse", "HEAD").stdout.strip()
        if rehearsal:
            rehearsal()
        texts = render(root, p)
        validate(root, texts)
        paths = [root / name for name in texts]
        old = {path: path.read_bytes() if path.exists() else None for path in paths}
        if all(
            raw == text.encode() for raw, text in zip(old.values(), texts.values(), strict=True)
        ):
            raise ChangeError("the data already says exactly that: there is nothing to save")
        steps = (
            ("add", "--", *texts),
            ("commit", "--quiet", "-m", message),
            ("push", "--quiet"),
        )
        try:
            for name, text in texts.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text, encoding="utf-8")
            for step in steps:
                r = _git(root, *step, token=token if step[0] == "push" else "")
                if r.returncode != 0:
                    log.warning("git %s failed: %s", step[0], r.stderr.strip()[:300])
                    raise GitError(f"git {step[0]} failed")
        except BaseException:
            _put_back(root, old, before)
            raise
        return _git(root, "rev-parse", "--short", "HEAD").stdout.strip()


def _put_back(root: Path, old: dict[Path, bytes | None], before: str) -> None:
    """Undo a change that failed half way: only the files it wrote (None: it was new), and the
    commit. Never `reset --hard`, which would also take what somebody was editing by hand."""
    for path, raw in old.items():
        try:
            if raw is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(raw)
        except OSError as e:  # the others still go back
            log.warning("could not put %s back: %s", path.name, type(e).__name__)
    _git(root, "reset", "--quiet", before)
