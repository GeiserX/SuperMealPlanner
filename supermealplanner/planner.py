"""Deterministic 4-week planner.

Shape of a week (research/README.md section 7):
- Two batch sessions on free afternoons (calendar), cooking the lunches. Each batch dish covers up to
  two lunches. A lunch eaten more than `fridge_days` after cooking comes from the freezer.
- Dinners are quick or assembled the same day. Light dishes early in the week after a GLP-1
  injection, heartier ones from Friday.
- Breakfast and the afternoon snack rotate through fixed staples; the weekend treat goes on Saturday.
- A side salad is added whenever neither lunch nor dinner is a salad.
The weekly rules (legumes, fish, oily fish) are checked after a greedy pass; a failing draft is redrawn
with another seed. Same inputs, same plan.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import random
import threading
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import yaml

from .model import WEEKDAYS, Data, Recipe

ATTEMPTS = 400
VARIETY_DAYS = 6  # the same recipe is not cooked again within this many days
AHEAD_KEEPS_DAYS = 3  # how long prep from a cooking session keeps
FIRST_SESSION_LOOKBACK = dt.timedelta(days=3)
LIKED = 0.5  # score per net 👍 a dish has (two at most): it beats a random draw more often
PLAN_LOCK = threading.Lock()  # one writer at a time for the plan files and the paused days

log = logging.getLogger(__name__)


@dataclass
class Dish:
    recipe: str
    cook: dt.date
    eat: list[dt.date]


@dataclass
class Session:
    date: dt.date
    morning: bool = False  # cooked the same morning (first days of a plan)
    busy: list[str] = field(default_factory=list)  # calendar events, if no free afternoon was left
    dishes: list[Dish] = field(default_factory=list)


@dataclass
class Swap:
    """One planned meal eats `use` instead of `out`, an ingredient its recipe lists: the plan's
    state, never the recipe. qty: per reference serving; None keeps the recipe's amount."""

    meal: str
    out: str
    use: str
    qty: float | None = None


@dataclass
class Day:
    date: dt.date
    breakfast: str
    lunch: str
    lunch_cook: dt.date
    dinner: str
    snack: str
    side: str | None = None
    busy: list[str] = field(default_factory=list)
    swaps: list[Swap] = field(default_factory=list)  # ingredient swaps of this day's meals
    auto_side: str | None = None  # recipe added to meet the daily salad rule

    def storage(self, data: Data) -> str:
        gap = (self.date - self.lunch_cook).days
        if gap == 0:
            return "fresh"
        r = data.recipes[self.lunch]
        return "fridge" if gap <= r.fridge_days else "freezer"


@dataclass
class Plan:
    start: dt.date
    weeks: int
    seed: int
    days: list[Day]
    sessions: list[Session]

    def day(self, d: dt.date) -> Day | None:
        for x in self.days:
            if x.date == d:
                return x
        return None

    @property
    def end(self) -> dt.date:
        return self.start + dt.timedelta(days=7 * self.weeks)

    # ---- yaml ----
    def to_dict(self) -> dict:
        def conv(o):
            if isinstance(o, dt.date):
                return o.isoformat()
            if isinstance(o, list):
                return [conv(x) for x in o]
            if isinstance(o, dict):
                return {k: conv(v) for k, v in o.items()}
            return o

        return conv(
            {
                "start": self.start,
                "weeks": self.weeks,
                "seed": self.seed,
                "sessions": [asdict(s) for s in self.sessions],
                "days": [
                    {k: v for k, v in asdict(d).items() if k not in ("swaps", "auto_side") or v}
                    for d in self.days
                ],
            }
        )

    @classmethod
    def from_dict(cls, raw: dict) -> Plan:
        D = dt.date.fromisoformat
        sessions = [
            Session(
                date=D(s["date"]),
                morning=s.get("morning", False),
                busy=s.get("busy", []),
                dishes=[
                    Dish(recipe=x["recipe"], cook=D(x["cook"]), eat=[D(e) for e in x["eat"]])
                    for x in s["dishes"]
                ],
            )
            for s in raw["sessions"]
        ]
        days = [
            Day(
                date=D(d["date"]),
                breakfast=d["breakfast"],
                lunch=d["lunch"],
                lunch_cook=D(d["lunch_cook"]),
                dinner=d["dinner"],
                snack=d["snack"],
                side=d.get("side"),
                busy=d.get("busy", []),
                swaps=[Swap(**x) for x in d.get("swaps") or []],
                auto_side=d.get("auto_side"),
            )
            for d in raw["days"]
        ]
        return cls(
            start=D(raw["start"]),
            weeks=raw["weeks"],
            seed=raw["seed"],
            days=days,
            sessions=sessions,
        )

    def save(self, path: Path) -> None:
        """Write atomically: a reader never sees half a plan."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".yaml.tmp")
        tmp.write_text(
            yaml.safe_dump(self.to_dict(), allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        os.replace(tmp, path)


def load_plan(path: Path) -> Plan:
    return Plan.from_dict(yaml.safe_load(path.read_text(encoding="utf-8")))


def plans_dir(data: Data) -> Path:
    return data.state / "plans"


def plan_for(data: Data, day: dt.date, raw: bool = False) -> Plan | None:
    """The newest plan that covers `day`, without the days the household paused. raw: the plan as
    it is on disk, for code that changes it."""
    best = None
    for p in sorted(plans_dir(data).glob("*.yaml")):
        plan = load_plan(p)
        if plan.start <= day < plan.end:
            best = plan
    return best if raw or best is None else without(best, paused_days(data))


# ---------------------------------------------------------------- paused days


def paused_days(data: Data) -> set[dt.date]:
    """The days the household said it eats off the plan (state/paused.yaml, one date per line).
    A pause ends by itself: the days after it are planned as before."""
    try:
        raw = yaml.safe_load((data.state / "paused.yaml").read_text(encoding="utf-8")) or []
    except (OSError, yaml.YAMLError):
        return set()
    out = set()
    for x in raw if isinstance(raw, list) else []:
        try:
            out.add(x if isinstance(x, dt.date) else dt.date.fromisoformat(str(x)))
        except ValueError:
            continue
    return out


def save_paused(data: Data, days: set[dt.date]) -> None:
    path = data.state / "paused.yaml"
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(sorted(d.isoformat() for d in days)), encoding="utf-8")
    os.replace(tmp, path)


def without(plan: Plan, hidden: set[dt.date]) -> Plan:
    """The plan as the household sees it while `hidden` days are paused: those days have no dishes,
    and nothing is cooked on them. A lunch for a later day that a paused day would have cooked is
    cooked on the first day back instead (that morning when it is eaten the same day). The plan on
    disk is untouched, so taking the pause away brings everything back."""
    if not hidden:
        return plan
    days = [
        replace(d, lunch_cook=_cook_after_pause(d.lunch_cook, d.date, hidden))
        for d in plan.days
        if d.date not in hidden
    ]
    sessions: dict[tuple[dt.date, bool], Session] = {}
    for s in plan.sessions:
        for x in s.dishes:
            eat = [e for e in x.eat if e not in hidden]
            if not eat:
                continue
            cook = _cook_after_pause(x.cook, eat[0], hidden)
            key = (s.date, s.morning) if cook == x.cook else (cook, cook == eat[0])
            if key not in sessions:
                busy = list(s.busy) if cook == x.cook else []
                sessions[key] = Session(date=key[0], morning=key[1], busy=busy)
            sessions[key].dishes.append(Dish(recipe=x.recipe, cook=cook, eat=eat))
    ordered = sorted(sessions.values(), key=lambda s: (s.date, not s.morning))
    return Plan(start=plan.start, weeks=plan.weeks, seed=plan.seed, days=days, sessions=ordered)


def _cook_after_pause(cook: dt.date, eat: dt.date, hidden: set[dt.date]) -> dt.date:
    while cook in hidden and cook < eat:
        cook += dt.timedelta(days=1)
    return cook


class Plans:
    """The plans on disk, read once, and each day as the household sees it (paused days hidden)."""

    def __init__(self, data: Data, plan: Plan | None = None):
        """plan: a caller's own copy of one plan (as on disk, paused days hidden, or not saved
        yet), read as given in place of the plan on disk that starts the same day."""
        self.data = data
        self.paused = paused_days(data)
        self.raw = [load_plan(p) for p in sorted(plans_dir(data).glob("*.yaml"))]
        self._seen: dict[int, Plan] = {}
        if plan is not None:
            self.raw = sorted(
                [p for p in self.raw if p.start != plan.start] + [plan], key=lambda p: p.start
            )
            self._seen[next(i for i, p in enumerate(self.raw) if p is plan)] = plan

    @classmethod
    def of(cls, data: Data, plan: Plan | Plans | None) -> Plans:
        """A view already in hand as it is, else the plans on disk with `plan` read as given."""
        return plan if isinstance(plan, Plans) else cls(data, plan)

    def _best(self, day: dt.date) -> int | None:
        best = None
        for i, p in enumerate(self.raw):
            if p.start <= day < p.end:
                best = i
        return best

    def _view(self, i: int) -> Plan:
        if i not in self._seen:
            self._seen[i] = without(self.raw[i], self.paused)
        return self._seen[i]

    def plan(self, day: dt.date, raw: bool = False) -> Plan | None:
        """The newest plan that covers `day` (plan_for, without reading the files again)."""
        best = self._best(day)
        if best is None:
            return None
        return self.raw[best] if raw else self._view(best)

    def sessions_on(
        self, day: dt.date, everyday: bool = False, uncooked: bool = False
    ) -> list[tuple[Plan, Session]]:
        """Every cooking session on `day`, morning first, each with a plan to read its sheet from.
        A session may come before its own plan starts (a Saturday that cooks a lunch of the next
        plan's Tuesday), so the plan covering `day` alone misses it: every plan is read. A dish
        counts only for the days its plan still covers (a newer plan over them replaces it) and
        somebody eats it (Household.nobody_at; everyday: those nobody eats now too), and two
        plans' sessions at the same time are one session. A dish nobody cooks (Recipe.to_cook)
        makes no session; uncooked: it counts too, for what its servings take."""
        nobody = self.data.household.nobody_at
        recipes = self.data.recipes
        found: dict[bool, tuple[Plan, Session]] = {}
        for i in range(len(self.raw)):
            view = self._view(i)
            for s in view.sessions:
                if s.date != day:
                    continue
                dishes = [
                    replace(x, eat=eat)
                    for x in s.dishes
                    if (uncooked or (r := recipes.get(x.recipe)) is None or r.to_cook)
                    and (
                        eat := [
                            e
                            for e in x.eat
                            if self._best(e) == i and (everyday or not nobody(e, "lunch"))
                        ]
                    )
                ]
                if not dishes:
                    continue
                if s.morning in found:
                    # each dish's days as its own plan has them, so its swaps stay
                    plan, old = found[s.morning]
                    eat = {e for x in dishes for e in x.eat}
                    plan = replace(plan, days=[d for d in view.days if d.date in eat] + plan.days)
                    found[s.morning] = (plan, replace(old, dishes=old.dishes + dishes))
                else:
                    found[s.morning] = (view, replace(s, dishes=dishes))
        return [found[m] for m in (True, False) if m in found]

    def day(self, day: dt.date) -> Day | None:
        plan = self.plan(day)
        return plan.day(day) if plan else None

    def sessions_before(self, day: dt.date) -> list[dt.date]:
        """The batch sessions in the AHEAD_KEEPS_DAYS before `day` that happen (not paused, and
        cooking for days their plan still covers), earliest first: what a dish's session step
        can count on."""
        return [x for x in ahead_session_dates(day) if x not in self.paused and self.sessions_on(x)]

    def shops(self, monday: dt.date) -> bool:
        """Whether the week starting `monday` has anything to buy: a day on the menu, or a session
        that cooks that week. A plan's opening session on the Saturday before its Monday makes a
        list of its own week even when no plan covers that week's Monday."""
        week = {monday + dt.timedelta(days=i) for i in range(7)}
        cooked = self.cooking(week)
        return bool(cooked.sessions) or any(d.date in week for d in cooked.days)

    def cooking(self, days: set[dt.date], everyday: bool = False) -> Plan:
        """What some days cook and eat, from every plan, as one plan: every session on them
        (sessions_on: one before its own plan starts too, each dish only for the days its plan
        still covers) and each day they cook for or eat on as the newest plan covering it has it,
        so each dish keeps its own plan's swaps. The shopping list and the pantry read this
        (portions.servings_on). Its start and weeks only frame those days. everyday: as in
        sessions_on."""
        sessions = [
            s for d in sorted(days) for _, s in self.sessions_on(d, everyday, uncooked=True)
        ]
        dates = sorted(set(days) | {e for s in sessions for x in s.dishes for e in x.eat})
        start = dates[0] if dates else dt.date.min
        return Plan(
            start=start,
            weeks=(dates[-1] - start).days // 7 + 1 if dates else 0,
            seed=0,
            days=[d for x in dates if (d := self.day(x))],
            sessions=sessions,
        )


MEALS = ("breakfast", "lunch", "side", "snack", "dinner")  # in eating order
# When each meal is the one to show: from, until (local time). The today page and the app open the
# meal whose hours hold the clock and fold the rest.
MEAL_HOURS = {
    "breakfast": ("00:00", "12:00"),
    "lunch": ("12:00", "16:00"),
    "side": ("12:00", "16:00"),
    "snack": ("16:00", "19:00"),
    "dinner": ("19:00", "24:00"),
}


def meals_now(at: dt.time) -> set[str]:
    """The meals that are open at this time of day; every other one starts folded."""
    hm = at.strftime("%H:%M")
    return {m for m, (start, end) in MEAL_HOURS.items() if start <= hm < end}


ICONS = {
    "breakfast": "☕",
    "lunch": "🍲",
    "side": "🥗",
    "snack": "🍎",
    "dinner": "🌙",
    "nibble": "🥜",
}


def live_swaps(data: Data, day: Day, meal: str) -> list[Swap]:
    """The day's swaps of that meal that apply: its recipe lists the ingredient replaced, the one
    used is in the data, and the amount is a number (a plan file edited by hand may hold a bad
    one: that swap does nothing)."""
    r = data.recipes.get(getattr(day, meal) or "")
    listed = {i.id for i in r.ingredients} if r else set()
    return [
        s
        for s in day.swaps
        if s.meal == meal
        and s.out in listed
        and s.use in data.ingredients
        and (s.qty is None or (type(s.qty) in (int, float) and s.qty > 0))
    ]


WEEKLY_FLAGS = ("legume", "fish", "oily-fish")  # what the weekly rules count, as ingredient flags


def swap_breaks(data: Data, day: Day, x: Swap) -> str | None:
    """Why a swap of that day breaks a hard rule, or None: at dinner it brings in a flag someone
    avoids at dinner; it takes out of its meal a legume, fish or oily fish the recipe is counted
    for in the weekly rules (the flag the ingredient replaced has and the one used lacks); or it
    takes out a flag a person keeps eating (`keep_flags`, such as one a doctor asks for).
    An avoided food is the dish's own check (validate, repair)."""
    use, out = data.ingredients.get(x.use), data.ingredients.get(x.out)
    if use is None:
        return f"unknown ingredient {x.use}"
    hh = data.household
    if x.meal == "dinner":
        for p in hh.people:
            bad = sorted(set(use.flags) & set(p.avoid_flags_at_dinner))
            if bad:
                return f"{x.use} is {bad}, {p.name} avoids it at dinner"
    lost = set(out.flags if out else ()) - set(use.flags)
    r = data.recipes.get(getattr(day, x.meal) or "")
    for flag in WEEKLY_FLAGS:
        if flag in lost and r is not None and r.has(flag):
            return f"{x.use} instead of {x.out} takes the {flag} out of {r.id}"
    for p in hh.people:
        kept = sorted(lost & set(p.keep_flags))
        if kept:
            return f"{x.use} instead of {x.out} takes {kept} out, which {p.name} keeps eating"
    return None


def swap_label(data: Data, day: Day, meal: str) -> str:
    swaps = {s.out: s.use for s in live_swaps(data, day, meal)}
    return " · ".join(
        f"{data.ingredients[old].name} → {data.ingredients[new].name}" for old, new in swaps.items()
    )


def served(data: Data, day: Day | None, meal: str) -> Recipe | None:
    """The recipe of one planned meal as that day serves it: with the day's ingredient swaps for
    that meal (Day.swaps), the recipe file untouched. Everything that reads what a planned meal
    uses (plates, the list, the batch sheet, soaks, thaws, the checks) reads it here. A swap whose
    ingredient the recipe no longer lists, or whose ingredient left the data, does nothing."""
    if day is None:
        return None
    r = data.recipes.get(getattr(day, meal) or "")
    if r is None:
        return None
    mine = {s.out: s for s in live_swaps(data, day, meal)}
    if not mine or not any(i.id in mine for i in r.ingredients):
        return r
    items = [
        i.model_copy(update={"id": s.use, "qty": i.qty if s.qty is None else s.qty})
        if (s := mine.get(i.id))
        else i
        for i in r.ingredients
    ]
    return r.model_copy(
        update={"ingredients": items, "name": f"{r.name} ({swap_label(data, day, meal)})"}
    )


def meal_of(day: Day | None, rid: str) -> str | None:
    """The first of `day`'s meals that serves the recipe, or None when the day does not have it."""
    if day is None:
        return None
    return next((meal for meal in MEALS if getattr(day, meal) == rid), None)


def served_as(data: Data, day: Day | None, rid: str) -> Recipe | None:
    """A recipe as `day` serves it, in the first of its meals that has it (meal_of: a recipe page
    opened for that day); the recipe as written when the day does not have it."""
    meal = meal_of(day, rid)
    return served(data, day, meal) if meal else data.recipes.get(rid)


def day_menu(data: Data, day: Day) -> list[tuple[str, Recipe]]:
    """The whole day in eating order: (meal, recipe) for breakfast, lunch, its side salad, the
    afternoon snack and dinner, then each snack to nibble on as ("nibble", recipe). The one list the
    web pages, the bot and the daily reminder all read, so none of them leaves a meal out. Each
    recipe as the day serves it (served)."""
    out = [(meal, r) for meal in MEALS if (r := served(data, day, meal)) is not None]
    return out + [("nibble", r) for r in nibbles(data, day)]


def nibbles(data: Data, day: Day, n: int = 3) -> list[Recipe]:
    """Up to `n` other snacks to pick at between meals that day: never a treat, never with an
    avoided ingredient, never the day's own snack. The same day always gets the same list."""
    ids = sorted(
        r.id
        for r in data.recipes.values()
        if "snack" in r.meals
        and not r.has("treat")
        and r.id != day.snack
        and _eligible(data, r, "snack", day.date.month)
    )
    if not ids:
        return []
    k = day.date.toordinal() % len(ids)
    return [data.recipes[i] for i in (ids[k:] + ids[:k])[:n]]


# ---------------------------------------------------------------- selection helpers


def ahead_session_dates(day: dt.date) -> list[dt.date]:
    """Dates on which a cooking session could prepare food for this day, earliest first."""
    return [day - dt.timedelta(days=i) for i in range(AHEAD_KEEPS_DAYS, 0, -1)]


def _eligible(data: Data, r: Recipe, meal: str, month: int | None) -> bool:
    if meal not in r.meals or not r.to_cook or (month is not None and not r.in_season(month)):
        return False
    avoided = data.household.avoided()
    if any(i.id in avoided for i in r.ingredients):
        return False
    if meal == "dinner":
        for p in data.household.people:
            if any(r.has(t) for t in p.avoid_tags_at_dinner):
                return False
            flags = {f for i in r.ingredients for f in data.ingredients[i.id].flags}
            if flags & set(p.avoid_flags_at_dinner):
                return False
    return True


def _avoided_in(data: Data, r: Recipe) -> list[str]:
    avoided = data.household.avoided()
    return sorted({i.id for i in r.ingredients if i.id in avoided})


def fixed_conflicts(data: Data) -> list[str]:
    """One line per fixed breakfast or snack (treats included) that uses an avoided ingredient.
    The planner leaves those out of the rotation instead of failing the plan."""
    out = []
    for r in sorted(data.recipes.values(), key=lambda r: r.id):
        for meal in ("breakfast", "snack"):
            if meal not in r.meals or not (
                r.kind == "fixed" or (meal == "snack" and r.has("treat"))
            ):
                continue
            bad = _avoided_in(data, r)
            if bad:
                out.append(
                    f"fixed {meal} {r.id} uses avoided {', '.join(bad)}: left out of the plan"
                )
    return out


def _glp1_phase(data: Data, d: dt.date) -> str:
    """early (1-3 days after an injection), late (4-6), injection day, or none."""
    for p in data.household.people:
        if p.glp1:
            since = (d.weekday() - WEEKDAYS.index(p.glp1.day)) % 7
            return "inj" if since == 0 else ("early" if since <= 3 else "late")
    return "none"


def _choose_sessions(data: Data, monday: dt.date, busy: dict[dt.date, list[str]]) -> list[Session]:
    """The week's batch afternoons: a preferred day that is free, else the next free one. A day in
    batch.avoid_days is never picked, not even when every other day is busy. A half of the week
    (Monday to Wednesday, Thursday to Sunday) whose every day is avoided gets no session; a week
    left with none cooks on the first day the rest of the week allows."""
    batch = data.household.batch
    avoid = {WEEKDAYS.index(d) for d in batch.avoid_days}
    pref = [WEEKDAYS.index(d) for d in batch.preferred_days]
    first = [w for w in pref if w <= 2] + [0, 1, 2]
    second = [w for w in pref if w >= 3] + [4, 5, 6, 3]

    def choose(cands: list[int]) -> Session | None:
        allowed = list(dict.fromkeys(w for w in cands if w not in avoid))
        if not allowed:
            return None
        for w in allowed:
            d = monday + dt.timedelta(days=w)
            if d not in busy:
                return Session(date=d)
        d = monday + dt.timedelta(days=allowed[0])
        return Session(date=d, busy=busy.get(d, []))

    out = [s for c in (first, second)[: batch.sessions_per_week] if (s := choose(c))]
    if not out:  # never empty: avoid_days always leaves a day (model.Batch)
        out = [choose(first + second)]
    return out


@dataclass
class _Slot:
    meal: str  # lunch (a batch dish) or dinner
    dates: list[dt.date]  # lunches covered, or the dinner date
    cook: dt.date
    session: Session | None = None
    recipe: str | None = None


def _week_of(d: dt.date, start: dt.date) -> int:
    return (d - start).days // 7


def _repeat_limit(data: Data, weeks: int) -> int:
    return data.household.rules.max_repeats_per_4_weeks * max(1, weeks // 4)


def _missed_soaks(data: Data, plan: Plan, day: dt.date, soaked: set[str]) -> int:
    """How many cooks on a redraw's first day use a food that needed soaking the evening before
    and was not soaked: each dish of that day's sessions, a lunch cooked that morning outside them,
    and the dinner."""
    cooks = [x for s in plan.sessions if s.date == day for x in s.dishes]
    recipes = [x.recipe for x in cooks]
    d = plan.day(day)
    if d is not None:
        if d.lunch_cook == day and not any(day in x.eat for x in cooks):
            recipes.append(d.lunch)
        recipes.append(d.dinner)
    return sum(
        1 for rid in recipes if (r := data.recipes.get(rid)) is not None and _soaks(data, r, soaked)
    )


def _soaks(data: Data, r: Recipe, soaked: set[str]) -> bool:
    """Whether a dish needs a soak the evening before it is cooked that it did not get: it has a
    food marked `soak`, and it is not among the dishes already soaked."""
    return r.id not in soaked and any(
        (ing := data.ingredients.get(i.id)) is not None and ing.soak for i in r.ingredients
    )


def generate(
    data: Data,
    start: dt.date,
    weeks: int = 4,
    busy: dict[dt.date, list[str]] | None = None,
    previous: Plan | None = None,
    seed: int | None = None,
    ratings: dict[str, int] | None = None,
    paused: set[dt.date] | None = None,
    today: dt.date | None = None,
    cooked: list[tuple[Session, list[Day]]] | None = None,
    eaten: dict[dt.date, Day] | None = None,
    known_errors: list[RuleBreak] | None = None,
    out_days: dict[dt.date, Day] | None = None,
    soaked: set[str] | None = None,
) -> Plan:
    """ratings: recipe -> the household's summed 👍/👎 votes. A liked dish comes up more often; a
    disliked one only fills a slot nothing else can. paused: the paused days, when a change not
    yet saved has new ones (read from disk otherwise). With a preceding plan and a household date,
    the first session can use a batch afternoon that is still ahead of today.
    cooked: sessions and their lunches to keep when redrawing a plan. eaten: days to keep as served.
    known_errors: rule breaks the redraw may keep. out_days: old days whose out meals stay set.
    soaked: the dishes a redraw's first day may cook without a new soak (the saved plan cooks
    them that day)."""
    if start.weekday() != 0:
        raise ValueError(f"{start} is not a Monday")
    busy = busy or {}
    paused = paused_days(data) if paused is None else paused
    cooked = cooked or []
    eaten_dates = eaten or {}
    known_errors = known_errors or []
    missing = {
        x.recipe
        for s, _ in cooked
        for x in s.dishes
        if x.recipe not in data.recipes and any(e not in eaten_dates for e in x.eat)
    }
    if missing:
        raise PlanError(f"unknown cooked lunch recipes: {', '.join(sorted(missing))}")
    base_seed = seed if seed is not None else int(start.strftime("%Y%m%d"))
    for warning in fixed_conflicts(data):
        log.warning(warning)
    last_err: list[str] = []
    # a pot already cooked on the redraw day cannot change, so it is no missed soak of the draw
    done = {x.recipe for s, _ in cooked if s.date == today for x in s.dishes}
    best: tuple[int, Plan, set[tuple[str, int]]] | None = None
    # A redraw first tries every seed with no food that needed soaking the evening before its
    # first day, where another dish fits. Unless a plan then misses no soak, it tries every seed
    # again with each pot and dinner of that day skipping such a food by chance. It keeps the plan
    # with the fewest missed soaks. A fresh draw has no such evening and keeps its first plan.
    for soak_skip in (1.0, 0.5) if eaten is not None else (0.0,):
        for attempt in range(ATTEMPTS):
            season_fallbacks: set[tuple[str, int]] = set()
            plan = _draft(
                data,
                start,
                weeks,
                busy,
                previous,
                base_seed + attempt,
                ratings or {},
                paused,
                season_fallbacks,
                today,
                cooked,
                eaten,
                out_days,
                soak_skip=soak_skip,
                soaked=soaked,
            )
            errs = new_rule_breaks(rule_breaks(data, plan), known_errors)
            if errs:
                last_err = errs
                continue
            missed = (
                _missed_soaks(data, plan, today, (soaked or set()) | done)
                if eaten is not None
                else 0
            )
            if best is None or missed < best[0]:
                best = (missed, plan, season_fallbacks)
            if missed == 0:
                break
        if best is not None and best[0] == 0:
            break
    if best is None:
        raise PlanError("no plan satisfies the rules:\n" + "\n".join(last_err))
    _, plan, season_fallbacks = best
    for meal, month in sorted(season_fallbacks):
        log.warning(
            "no eligible %s recipes in season for month %d: using the full rotation", meal, month
        )
    return plan


class PlanError(Exception):
    pass


def _draft(
    data,
    start,
    weeks,
    busy,
    previous,
    seed,
    ratings,
    paused,
    season_fallbacks,
    today,
    cooked,
    eaten=None,
    out_days=None,
    soak_skip: float = 0.0,
    soaked: set[str] | None = None,
) -> Plan:
    rng = random.Random(seed)
    hh = data.household
    rules = hh.rules
    end = start + dt.timedelta(days=7 * weeks)
    dates = [start + dt.timedelta(days=i) for i in range(7 * weeks)]
    redraw_from = today if eaten is not None else None
    eaten = eaten or {}
    soaked = soaked or set()
    out_days = out_days or {}
    out_meals = {
        (date, meal): recipe.id
        for date, day in out_days.items()
        for meal in MEALS
        if (recipe := data.recipes.get(getattr(day, meal))) is not None and recipe.has("out")
    }
    if redraw_from is not None:
        dates = [d for d in dates if d >= redraw_from or d in eaten]

    def meal_recipes(
        meal: str, kinds: set[str], serving_dates: list[dt.date], cook: dt.date
    ) -> list[Recipe]:
        months = {d.month for d in serving_dates}
        gap = (serving_dates[-1] - cook).days
        return [
            r
            for r in data.recipes.values()
            if r.kind in kinds
            and not r.has("side")
            and all(r.in_season(month) for month in months)
            and (meal != "lunch" or gap <= r.fridge_days or r.freezes)
            and _eligible(data, r, meal, None)
        ]

    # sessions and the lunches each covers
    sessions: list[Session] = []
    for w in range(weeks):
        sessions += _choose_sessions(data, start + dt.timedelta(days=7 * w), busy)
    first = Session(date=start, morning=True)
    prior_day = start - dt.timedelta(days=1)
    if previous is not None and previous.start <= prior_day < previous.end and today is not None:
        for offset in range(1, FIRST_SESSION_LOOKBACK.days + 1):
            cook = start - dt.timedelta(days=offset)
            if cook <= today:
                break
            weekday = WEEKDAYS[cook.weekday()]
            if (
                weekday in hh.batch.preferred_days
                and weekday not in hh.batch.avoid_days
                and cook not in busy
                and cook not in paused
            ):
                first = Session(date=cook)
                break
    sessions.insert(0, first)
    lunch_swaps = {
        day.date: [x for x in day.swaps if x.meal == "lunch"] for _, days in cooked for day in days
    }
    slots = [
        _Slot("lunch", dish.eat, dish.cook, session, dish.recipe)
        for session, _ in cooked
        for dish in session.dishes
    ]
    away_sessions: list[Session] = []
    for i, s in enumerate(sessions):
        nxt = sessions[i + 1].date if i + 1 < len(sessions) else end - dt.timedelta(days=1)
        if s.morning:
            covered = [d for d in dates if s.date <= d <= nxt]
        else:
            covered = [d for d in dates if s.date < d <= nxt]
        if i + 1 == len(sessions):
            covered = [d for d in dates if d > s.date]
        covered = [
            d
            for d in covered
            if d not in lunch_swaps and d not in eaten and (d, "lunch") not in out_meals
        ]
        if s.date < start and any(
            not meal_recipes("lunch", {"batch"}, [d], s.date) for d in covered
        ):
            # Test each serving because a pot can split at a month boundary.
            s = sessions[i] = Session(date=start, morning=True)
        if covered and redraw_from is not None and s.date < redraw_from:
            # The lunches on paused days before the first one at home get their own pot, cooked
            # that first morning. The plan on disk needs it, and the paused view hides it.
            back = next((k for k, d in enumerate(covered) if d not in paused), len(covered))
            if 0 < back < len(covered):
                away = Session(date=covered[0], morning=True)
                away_sessions.append(away)
                slots.extend(
                    _Slot("lunch", covered[j : min(j + 2, back)], away.date, away)
                    for j in range(0, back, 2)
                )
                covered = covered[back:]
            first_lunch = covered[0]
            allowed = [
                d
                for d in dates
                if redraw_from <= d <= first_lunch
                and WEEKDAYS[d.weekday()] not in hh.batch.avoid_days
            ]
            # Skip paused days. With no allowed day left, the first lunch is cooked that morning,
            # as an opening session is.
            cook_dates = [d for d in allowed if d not in paused] or [first_lunch]
            cook = next((d for d in cook_dates if d == first_lunch or d not in busy), cook_dates[0])
            morning = cook == first_lunch
            s = sessions[i] = Session(
                date=cook, morning=morning, busy=[] if morning else busy.get(cook, [])
            )
        slots.extend(
            _Slot("lunch", covered[j : j + 2], s.date, s) for j in range(0, len(covered), 2)
        )
    sessions += away_sessions
    # Count only sessions that cook a lunch. Pauses can move a cook to the first day back.
    session_dates = set()
    for slot in slots:
        if eat := next((d for d in slot.dates if d not in paused), None):
            session_dates.add(_cook_after_pause(slot.cook, eat, paused))
    if previous:
        session_dates.update(
            s.date
            for s in without(previous, paused).sessions
            if s.date < start and any(e < start for dish in s.dishes for e in dish.eat)
        )
    prep_days = {d for d in dates if session_dates.intersection(ahead_session_dates(d))}

    def can_prepare(r: Recipe, day: dt.date) -> bool:
        return day in prep_days or not any(step.session for step in r.ahead)

    for d in dates:
        if d not in eaten:
            if lunch := out_meals.get((d, "lunch")):
                slots.append(_Slot("lunch", [d], d, recipe=lunch))
            slots.append(_Slot("dinner", [d], d, recipe=out_meals.get((d, "dinner"))))
            continue
        day = eaten[d]
        if day.lunch in data.recipes and d not in lunch_swaps:
            slots.append(_Slot("lunch", [d], day.lunch_cook, recipe=day.lunch))
        if day.dinner in data.recipes:
            slots.append(_Slot("dinner", [d], d, recipe=day.dinner))
    slots.sort(key=lambda s: (s.dates[0], 0 if s.meal == "lunch" else 1))

    # Track recent use and count cooks the same way as _repeat_breaks.
    last_cooked: dict[str, dt.date] = {}
    count: dict[str, int] = {}
    repeat_limit = _repeat_limit(data, weeks)
    if previous:
        for d in previous.days:
            last_cooked[d.lunch] = max(last_cooked.get(d.lunch, d.date), d.lunch_cook)
            last_cooked[d.dinner] = d.date
    for slot in slots:
        if slot.recipe:
            if slot.meal == "dinner" or slot.session is not None:
                count[slot.recipe] = count.get(slot.recipe, 0) + 1
            last_cooked[slot.recipe] = max(last_cooked.get(slot.recipe, slot.cook), slot.cook)

    def weekly_need(week: int, tag: str, minimum: int) -> float:
        have = 0
        for s in slots:
            if s.recipe and (r := data.recipes.get(s.recipe)) and (r.has("out") or r.has(tag)):
                have += sum(1 for x in s.dates if _week_of(x, start) == week)
        remaining = sum(
            1 for s in slots if s.recipe is None and _week_of(s.dates[0], start) == week
        )
        missing = minimum - have
        if missing <= 0:
            return 0.0
        return 1.0 + missing / max(1, remaining)

    pots: dict[int, set[str]] = {}  # the dishes each new session already cooks, by id(session)

    def fits(r: Recipe, slot: _Slot) -> bool:
        """Whether r stays within the repeat limit here. A dish already in the slot's session
        joins that pot and adds no cook."""
        joins = slot.session is not None and r.id in pots.get(id(slot.session), set())
        return joins or count.get(r.id, 0) < repeat_limit

    def candidates(
        slot: _Slot, kinds: set[str], skip: bool = False
    ) -> tuple[list[Recipe], list[Recipe]]:
        eligible = [
            r
            for r in meal_recipes(slot.meal, kinds, slot.dates, slot.cook)
            if slot.session is not None or can_prepare(r, slot.dates[0])
        ]
        if skip:  # a dish that had its soak for that day may stay
            eligible = [r for r in eligible if not _soaks(data, r, soaked)] or eligible
        preferred = [
            r
            for r in eligible
            if ratings.get(r.id, 0) >= 0
            and count.get(r.id, 0) < rules.max_repeats_per_4_weeks
            and (r.id not in last_cooked or (slot.cook - last_cooked[r.id]).days >= VARIETY_DAYS)
        ]
        return eligible, preferred

    for i, slot in enumerate(slots):
        if slot.recipe is not None:  # this meal is kept
            continue
        d0 = slot.dates[0]
        month = d0.month
        week = _week_of(d0, start)
        need_kind = {"batch"} if slot.meal == "lunch" else {"quick", "assemble"}
        if slot.meal == "lunch" and slot.session and slot.session.morning:
            need_kind = {"batch", "quick"}
        # The evening before a redraw is gone, so a pot or a dinner cooked that day skips a food
        # that needed soaking then (in the second pass, by chance), when another dish fits.
        skip = slot.cook == redraw_from and (soak_skip >= 1 or rng.random() < soak_skip)
        eligible, preferred = candidates(slot, need_kind, skip)
        if not preferred and len(slot.dates) == 2 and slot.dates[1].month != month:
            # Give each month its own dish when either day has one that nobody dislikes and that
            # fits the repeat limit. Otherwise one shared dish within the limit, even a disliked
            # one, is cooked once rather than twice.
            shared = [r for r in eligible if fits(r, slot)]
            spans = {r.id for r in eligible}
            own_dish = any(
                r.id not in spans and ratings.get(r.id, 0) >= 0 and fits(r, slot)
                for day in slot.dates
                for r in candidates(
                    _Slot(slot.meal, [day], slot.cook, slot.session), need_kind, skip
                )[0]
            )
            if shared and not own_dish:
                eligible = shared
            else:
                second = slot.dates[1]
                slot.dates = [d0]
                pos = bisect_left(slots, second, lo=i + 1, key=lambda s: s.dates[0])
                slots.insert(pos, _Slot("lunch", [second], slot.cook, slot.session))
                eligible, preferred = candidates(slot, need_kind, skip)
        cands = []
        if preferred:
            legume_bonus = 3 * weekly_need(week, "legume", rules.legumes_min)
            fish_bonus = 3 * weekly_need(week, "fish", rules.fish_min)
            oily_fish_bonus = 3 * weekly_need(week, "oily-fish", rules.oily_fish_min)
            phase = _glp1_phase(data, d0)
            # a guest dish on Sundays, and wherever the household has guests at this meal
            guests = any(x.weekday() == 6 or hh.guests_at(x, slot.meal) for x in slot.dates)
            for r in preferred:
                score = rng.random()
                score += legume_bonus * r.has("legume")
                score += fish_bonus * r.has("fish")
                score += oily_fish_bonus * r.has("oily-fish")
                if phase == "early":
                    score += 0.8 * r.has("light") - 0.8 * r.has("hearty")
                elif phase == "late":
                    score += 0.4 * r.has("hearty")
                if guests:
                    score += 0.6 * r.has("guests")
                score += LIKED * min(ratings.get(r.id, 0), 2)
                cands.append((score, r.id))
        else:
            # relax variety for this slot rather than fail the whole plan: within the repeat limit
            # when a dish can be, and a disliked dish last
            within = [r for r in eligible if fits(r, slot)] or eligible
            cands = [(rng.random() - (ratings.get(r.id, 0) < 0), r.id) for r in within]
        if not cands:
            raise PlanError(
                f"no {slot.meal} recipe fits {d0} (kinds {sorted(need_kind)}, month {month}): "
                "add recipes for this meal or season"
            )
        cands.sort(reverse=True)
        pick = cands[0][1]
        slot.recipe = pick
        pot = pots.setdefault(id(slot.session), set()) if slot.session is not None else set()
        if pick not in pot:  # a dish that joins its session's pot is cooked once
            count[pick] = count.get(pick, 0) + 1
        pot.add(pick)
        last_cooked[pick] = slot.cook

    # fixed meals
    def rotation(meal: str, exclude_tag: str | None = None) -> list[Recipe]:
        recipes = [
            r
            for r in data.recipes.values()
            if meal in r.meals
            and r.kind == "fixed"
            and not r.has("out")
            and not (exclude_tag and r.has(exclude_tag))
            and not _avoided_in(data, r)
        ]
        rng.shuffle(recipes)
        return recipes

    def pick_rotation(recipes: list[Recipe], meal: str, day: dt.date, index: int) -> str:
        # Keep the usual rotation when prep is missing for every recipe, so the check can flag it.
        available = [r for r in recipes if can_prepare(r, day)] or recipes
        if not available:
            return ""
        seasonal = [r for r in available if r.in_season(day.month)]
        if not seasonal:
            season_fallbacks.add((meal, day.month))
        pool = seasonal or available
        return pool[index % len(pool)].id

    breakfasts = rotation("breakfast")
    snacks = rotation("snack", "treat")
    treats = [
        r
        for r in data.recipes.values()
        if "snack" in r.meals and r.has("treat") and not r.has("out") and not _avoided_in(data, r)
    ]
    sides = [
        r
        for r in data.recipes.values()
        if r.has("side") and r.has("salad") and _eligible(data, r, "lunch", None)
    ]
    rng.shuffle(sides)

    days: list[Day] = []
    lunch_of: dict[dt.date, _Slot] = {}
    for s in slots:
        if s.meal == "lunch":
            for d in s.dates:
                lunch_of[d] = s
    dinner_of = {s.dates[0]: s for s in slots if s.meal == "dinner"}
    for i, d in enumerate(dates):
        if d in eaten:
            days.append(eaten[d])
            continue
        ls, ds = lunch_of[d], dinner_of[d]
        treat = ""
        if d.weekday() == 5 and (
            any(can_prepare(r, d) for r in treats) or not any(can_prepare(r, d) for r in snacks)
        ):
            treat = pick_rotation(treats, "treat", d, i // 7)
        day = Day(
            date=d,
            breakfast=out_meals.get((d, "breakfast"))
            or pick_rotation(breakfasts, "breakfast", d, i),
            lunch=ls.recipe,
            lunch_cook=ls.cook,
            dinner=ds.recipe,
            snack=out_meals.get((d, "snack")) or treat or pick_rotation(snacks, "snack", d, i),
            side=out_meals.get((d, "side")),
            busy=busy.get(d, []),
            swaps=lunch_swaps.get(d, []),
        )
        if d in out_days:
            day.swaps = day.swaps + [x for x in out_days[d].swaps if (d, x.meal) in out_meals]
        if rules.salad_daily and not day.side and not has_main_salad(data, day):
            day.side = day.auto_side = pick_rotation(sides, "side salad", d, i) or None
        days.append(day)

    for s in sessions:
        pots: dict[str, Dish] = {}  # two lunches of a session with the same dish share one pot
        for x in slots:
            if x.meal == "lunch" and x.session is s and x.recipe:
                if x.recipe in pots:
                    pots[x.recipe].eat += x.dates
                else:
                    pots[x.recipe] = Dish(recipe=x.recipe, cook=x.cook, eat=list(x.dates))
        s.dishes = list(pots.values())
    sessions = sorted(
        [s for s, _ in cooked] + [s for s in sessions if s.dishes],
        key=lambda s: (s.date, not s.morning),
    )
    return Plan(start=start, weeks=weeks, seed=seed, days=days, sessions=sessions)


# ---------------------------------------------------------------- repair


def has_main_salad(data: Data, day: Day) -> bool:
    return any(
        (recipe := data.recipes.get(rid)) is not None and recipe.has("salad")
        for rid in (day.lunch, day.dinner)
    )


def unknown_recipes(data: Data, plan: Plan) -> set[str]:
    ids = {
        getattr(d, m) for d in plan.days for m in ("breakfast", "lunch", "dinner", "snack", "side")
    }
    ids |= {x.recipe for s in plan.sessions for x in s.dishes}
    return {i for i in ids if i and i not in data.recipes}


def _breaks_household(data: Data, rid: str, meal: str) -> bool:
    """True when the recipe is gone, uses an avoided ingredient, or is avoided at dinner."""
    r = data.recipes.get(rid)
    if r is None:
        return True
    if any(i.id in data.household.avoided() for i in r.ingredients):
        return True
    if meal == "dinner":
        flags = {f for i in r.ingredients for f in data.ingredients[i.id].flags}
        for p in data.household.people:
            if any(r.has(t) for t in p.avoid_tags_at_dinner) or flags & set(
                p.avoid_flags_at_dinner
            ):
                return True
    return False


def repair(
    data: Data,
    plan: Plan,
    today: dt.date,
    retired: set[tuple[str, str]] | None = None,
    plans: Plans | None = None,
) -> int:
    """Fix a plan in place after the data changed, touching only the slots that must change.

    A plan is never redone, because lunches may already be cooked. A slot gets a substitute when its
    recipe was deleted or renamed (any date, so old weeks still display), or, from today on, when it
    now breaks the household's avoided ingredients or dinner rules. A lunch cooked before today stays
    as it is (it is in the fridge); the caller is told about it. retired: (recipe, meal) pairs
    the household just took away ("no porridge at breakfast"), replaced from today on as well.
    A substitute that needs a step done in a batch session goes first to a day a session comes
    before, as the plans on disk have them (the consistency check's own reading, so a substitute
    it would call late is a last resort; when it is the only one, the check reports it). A side
    salad with no substitute goes: it is optional. plans: the plans on disk, read once by a caller
    that repairs several (repairs change dishes, never when sessions are); read here when needed.
    Returns (slots changed, cooked lunches that now break a rule).
    """
    retired = retired or set()
    view = [plans] if plans else []
    prepped: dict[dt.date, bool] = {}

    def ready(r: Recipe, day: dt.date | None) -> bool:
        if day is None or not any(step.session for step in r.ahead):
            return True
        if day not in prepped:
            if not view:
                view.append(Plans(data))
            prepped[day] = bool(view[0].sessions_before(day))
        return prepped[day]

    uses: dict[str, int] = {}
    last: dict[str, dt.date] = {}
    for d in plan.days:
        for rid, when in ((d.dinner, d.date), (d.lunch, d.lunch_cook)):
            uses[rid] = uses.get(rid, 0) + 1
            last[rid] = max(last.get(rid, when), when)

    def pick(meal, kinds, when, old=None, gap=0, tag=None, day=None, months=None):
        want = None
        if old in data.recipes:  # keep the protein of the dish it replaces
            want = data.recipes[old].protein
        months = months or {when.month}
        cands = []
        for r in data.recipes.values():
            if (
                r.id == old
                or r.kind not in kinds
                or not all(r.in_season(month) for month in months)
                or not _eligible(data, r, meal, None)
            ):
                continue  # a substitute is never the dish it replaces
            wants_side = tag == "side"
            if r.has("side") != wants_side:  # side salads replace side salads only
                continue
            if meal == "lunch" and gap > r.fridge_days and not r.freezes:
                continue
            if meal == "snack" and r.has("treat") != (
                old in data.recipes and data.recipes[old].has("treat")
            ):
                continue  # a treat replaces a treat only
            if meal in ("lunch", "dinner") and _breaks_household(data, r.id, meal):
                continue
            recent = r.id in last and abs((when - last[r.id]).days) < VARIETY_DAYS
            cands.append((not ready(r, day), r.protein != want, recent, uses.get(r.id, 0), r.id))
        if not cands:
            return None
        best = min(cands)[-1]
        uses[best] = uses.get(best, 0) + 1
        last[best] = max(last.get(best, when), when)
        return best

    changed, cooked_bad = 0, 0
    # an ingredient swap that now brings in an avoided food or breaks a swap rule goes, from today
    # on, so the meal eats its recipe again (whose own check follows); a lunch already cooked keeps
    # what is in its pot, so only a swap of a food served at the meal (frozen) goes there
    avoided = data.household.avoided()
    for d in plan.days:
        if d.date < today:
            continue
        keep = []
        for x in d.swaps:
            served_at_meal = x.out in data.ingredients and data.ingredients[x.out].frozen
            cooked = x.meal == "lunch" and d.lunch_cook < today and not served_at_meal
            live = x in live_swaps(data, d, x.meal)
            if live and not cooked and (x.use in avoided or swap_breaks(data, d, x)):
                changed += 1
                continue
            keep.append(x)
        d.swaps = keep
    # lunches: one container group = (recipe, cook date), shared by its days and its session dish
    groups: dict[tuple[str, dt.date], list[Day]] = {}
    for d in plan.days:
        groups.setdefault((d.lunch, d.lunch_cook), []).append(d)
    for (rid, cook), days in groups.items():
        gone = rid not in data.recipes
        bad = gone or (
            cook >= today and (_breaks_household(data, rid, "lunch") or (rid, "lunch") in retired)
        )
        if not bad:
            if cook < today and _breaks_household(data, rid, "lunch") and days[-1].date >= today:
                cooked_bad += 1
            continue
        months = {d.date.month for d in days}
        gap = max((d.date - cook).days for d in days)
        new = pick("lunch", {"batch", "quick"}, cook, rid, gap, months=months)
        replacements = dict.fromkeys((d.date for d in days), new) if new else {}
        if not new and len(months) > 1:
            # Keep one dish if it is in season for every container. Split only when necessary.
            for month in sorted(months):
                eat = [d.date for d in days if d.date.month == month]
                gap = max((d - cook).days for d in eat)
                if new := pick("lunch", {"batch", "quick"}, cook, rid, gap, months={month}):
                    replacements.update(dict.fromkeys(eat, new))
        if not replacements:
            continue
        for d in days:
            d.lunch = replacements.get(d.date, rid)
        for s in plan.sessions:
            dishes = []
            for x in s.dishes:
                if x.recipe != rid or x.cook != cook:
                    dishes.append(x)
                    continue
                containers: dict[str, list[dt.date]] = {}
                for e in x.eat:
                    containers.setdefault(replacements.get(e, rid), []).append(e)
                dishes.extend(
                    replace(x, recipe=recipe, eat=eat) for recipe, eat in containers.items()
                )
            s.dishes = dishes
        changed += 1
    for d in plan.days:
        for meal, kinds, tag in (
            ("dinner", {"quick", "assemble"}, None),
            ("breakfast", {"fixed"}, None),
            ("snack", {"fixed"}, None),
            ("side", {"assemble"}, "side"),
        ):
            rid = getattr(d, meal)
            if not rid:
                continue
            if (
                meal == "side"
                and d.date >= today
                and rid == d.auto_side
                and has_main_salad(data, d)
            ):
                d.side = d.auto_side = None
                d.swaps = [x for x in d.swaps if x.meal != "side"]
                changed += 1
                continue
            gone = rid not in data.recipes
            taken = (rid, "lunch" if meal == "side" else meal) in retired  # a side goes with lunch
            if gone or (d.date >= today and (_breaks_household(data, rid, meal) or taken)):
                new = pick(
                    "lunch" if meal == "side" else meal, kinds, d.date, rid, tag=tag, day=d.date
                )
                if new or meal == "side":
                    setattr(d, meal, new)
                    if meal == "side":
                        d.auto_side = new if d.auto_side == rid else None
                    changed += 1
    return changed, cooked_bad


# ---------------------------------------------------------------- validation


@dataclass(frozen=True)
class RuleBreak:
    message: str
    # Daily message, (week index, minimum label), or (recipe ID,).
    key: str | tuple[int, str] | tuple[str]
    amount: int = 1  # weekly shortfall or number of times a dish was cooked


def new_rule_breaks(errors: Iterable[RuleBreak], known: Iterable[RuleBreak]) -> list[str]:
    """Messages for rules that are newly broken or broken by more than before."""
    limits = {}
    for error in known:
        limits[error.key] = max(limits.get(error.key, 0), error.amount)
    return [error.message for error in errors if error.amount > limits.get(error.key, 0)]


def validate(data: Data, plan: Plan, repeats: bool = True) -> list[str]:
    """Every hard rule a plan must meet. Empty list = valid. repeats: also the limit on how often
    a dish is cooked, which is for a draw; a dish someone asked for by name may go over it."""
    return [error.message for error in rule_breaks(data, plan, repeats)]


def rule_breaks(
    data: Data, plan: Plan, repeats: bool = True, *, minimums: bool = True
) -> list[RuleBreak]:
    errors = [RuleBreak(e, e) for e in _daily_breaks(data, plan.days)]
    if minimums:
        errors.extend(weekly_minimum_breaks(data, plan))
    if repeats:
        errors.extend(_repeat_breaks(data, plan))
    return errors


def _daily_breaks(data: Data, days: list[Day]) -> list[str]:
    errs: list[str] = []
    hh = data.household
    rules = hh.rules
    avoided = hh.avoided()
    for d in days:
        for meal in ("breakfast", "lunch", "dinner", "snack", "side"):
            rid = getattr(d, meal)
            if not rid:
                continue
            r = served(data, d, meal)
            if r is None:
                errs.append(f"{d.date} {meal}: unknown recipe {rid}")
                continue
            if any(i.id in avoided for i in r.ingredients):
                errs.append(f"{d.date} {meal}: {rid} uses an avoided ingredient")
        for x in d.swaps:
            if x.use not in data.ingredients:
                errs.append(f"{d.date} {x.meal}: unknown ingredient {x.use}")
        for meal in MEALS:  # a swap never breaks what a person may or must have at that meal
            for x in live_swaps(data, d, meal):
                why = swap_breaks(data, d, x)
                if why:
                    errs.append(f"{d.date} {meal}: {why}")
        # An unknown main is reported above. The other main is still checked on its own.
        lunch, dinner = data.recipes.get(d.lunch), data.recipes.get(d.dinner)
        for meal, r in (("lunch", lunch), ("dinner", dinner)):
            if r is not None and r.has("side"):
                errs.append(f"{d.date} {meal}: a side salad is not a main dish")
        for p in hh.people:
            bad = [t for t in p.avoid_tags_at_dinner if dinner is not None and dinner.has(t)]
            if bad:
                errs.append(f"{d.date} dinner {d.dinner}: {p.name} avoids {bad} at dinner")
        gap = (d.date - d.lunch_cook).days
        if gap < 0:
            errs.append(f"{d.date} lunch cooked after it is eaten")
        elif lunch is not None and gap > lunch.fridge_days and not lunch.freezes:
            errs.append(f"{d.date} lunch {d.lunch}: {gap} days old and does not freeze")
        if lunch is None or dinner is None:
            continue
        if rules.salad_daily and not (lunch.has("salad") or dinner.has("salad") or d.side):
            errs.append(f"{d.date}: no salad")

    return errs


def weekly_minimum_breaks(data: Data, plan: Plan) -> list[RuleBreak]:
    errors = []
    rules = data.household.rules
    for w in range(plan.weeks):
        week = [d for d in plan.days if _week_of(d.date, plan.start) == w]
        if len(week) < 7:
            continue

        # A main whose recipe was deleted is a daily break of its own. The week's minimums still
        # count the mains that resolve: skipping the week would let a redraw save it short. A
        # redraw compares against the same count taken before it, so the unknown main alone does
        # not block one.
        mains = [r for d in week for rid in (d.lunch, d.dinner) if (r := data.recipes.get(rid))]
        at_home = [r for r in mains if not r.has("out")]
        out_meals = len(mains) - len(at_home)
        for tag, minimum, label in (
            ("legume", rules.legumes_min, "legumes"),
            ("fish", rules.fish_min, "fish"),
            ("oily-fish", rules.oily_fish_min, "oily fish"),
        ):
            need = max(0, minimum - out_meals)
            count = sum(r.has(tag) for r in at_home)
            if count < need:
                errors.append(
                    RuleBreak(f"week {w + 1}: {label} {count} < {need}", (w, label), need - count)
                )
    return errors


def _repeat_breaks(data: Data, plan: Plan) -> list[RuleBreak]:
    fresh: dict[str, int] = {}
    for s in plan.sessions:
        for x in s.dishes:
            fresh[x.recipe] = fresh.get(x.recipe, 0) + 1
    for d in plan.days:
        fresh[d.dinner] = fresh.get(d.dinner, 0) + 1
    limit = _repeat_limit(data, plan.weeks)
    errors = []
    for rid, k in fresh.items():
        if (r := data.recipes.get(rid)) is not None and r.has("out"):
            continue
        if k > limit:
            errors.append(RuleBreak(f"{rid} cooked {k} times (limit {limit})", (rid,), k))
    return errors
