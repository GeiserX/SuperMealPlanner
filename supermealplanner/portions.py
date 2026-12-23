"""Plates per person, day totals, the weekly shopping list and batch sheets.

Everything here is computed at render time from the plan (which recipes, when) and the current
targets (how much). Changing a target never needs a new plan.
"""

from __future__ import annotations

import datetime as dt
import math
import threading
from dataclasses import dataclass, field, replace
from zoneinfo import ZoneInfo

from .db import DB
from .model import OUT, PACKED, WEEKDAYS, Data, Ingredient, Recipe
from .planner import MEALS, Plan, Plans, Session, served, swap_label
from .targets import current_kcal, day_factor

MEAL_ORDER = MEALS
EVENING = "20:00"  # an evening step on a day without the reminder that says it
MORNING = "10:00"  # a morning session, on a weekday without batch.start: cooked before lunch
NIGHT = "20:00"  # a session starting at this time or later is said to be at night


def times(data: Data, kind: str, day: dt.date) -> list[str]:
    """The times the household's reminders of that kind go on that day, earliest first."""
    out = []
    for r in data.settings.reminders:
        if (
            r.enabled
            and r.kind == kind
            and (r.days == "daily" or WEEKDAYS[day.weekday()] in r.days)
        ):
            out += r.at
    return sorted(out)


def lunch_status(data, db, plans, day, t):
    """Whether that day's lunch was cooked (tasks.cook_state), and it in words with its container."""
    from . import tasks

    answer = tasks.cook_state(db, plans, day)
    if (r := data.recipes.get(day.lunch)) is not None and r.has("ready"):
        return answer, t("lunch_ready")
    date = t.date(day.lunch_cook)
    if answer == tasks.DONE:
        where = t("lunch_" + day.storage(data), date=date)
    else:
        where = f"{date} · {t('storage_' + day.storage(data))}"
    return answer, f"{t('status_' + answer)} · {where}"


def session_at(data: Data, day: dt.date, morning: bool) -> str:
    """When a cooking session on `day` starts: a session cooked the day its lunch is eaten at
    the household's batch.start for that weekday (MORNING without one), any other at the
    first batch reminder of the day (EVENING without one)."""
    if morning:
        return data.household.batch.start.get(WEEKDAYS[day.weekday()], MORNING)
    return (times(data, "batch", day) or [EVENING])[0]


def session_when(t, morning: bool, at: str) -> str:
    """A session's time in words: "in the morning" at the default MORNING, "from 13:00" at a
    start the household set, "in the afternoon", or "at night" from NIGHT on."""
    if morning:
        return t("batch_morning") if at == MORNING else t("batch_from", time=at)
    return t("batch_night" if at >= NIGHT else "batch_afternoon")


def shared(r: Recipe) -> bool:
    """A batch recipe is cooked once, in one pot, for everyone who eats it: nobody's swaps apply
    to its ingredients (one bechamel cannot hold three milks). Swaps stay for the dishes plated
    per person (a breakfast, a salad)."""
    return r.kind == "batch"


def factors(
    data: Data,
    db: DB,
    day: dt.date,
    kcal: dict[str, float] | None = None,
    meal: str | None = None,
) -> dict[str, float]:
    """Each person's servings that day, at `meal` when given (targets.day_factor), where someone
    who does not eat it (Person.away `out`) has none. Food taken along (`packed`) counts like any
    other. kcal: their current targets, when the caller already read them (a walk over many days
    asks once)."""
    hh = data.household
    return {
        p.id: day_factor(hh, p, kcal[p.id] if kcal else current_kcal(db, p), day, meal)
        for p in hh.people
        if p.away_at(day, meal) != OUT
    }


AWAY_SEEN = "away.seen"  # kv: everyone's `away` as the app last read it, by person id
AWAY_LOG = "away.log"  # kv: each change of someone's `away` since, oldest first. All are
# kept: the pantry replays a pot for as long as food of its ingredients is good (DB.add_lot)
AWAY_LOCK = threading.Lock()  # one reading of the household compared at a time


def note_away(db: DB, household, now: dt.datetime) -> None:
    """Log what changed of who is away since the app last read the household, with what it said
    before, so away_then can tell who a pot was made for. It compares what is read, so a change
    from the chat, one by hand and one taken back in git all count, from when the app reads it."""
    there = {p.id: dict(p.away) for p in household.people}
    with AWAY_LOCK:
        seen = db.get_kv(AWAY_SEEN)
        if seen == there:
            return
        log = db.get_kv(AWAY_LOG) or []
        for who, away in there.items():
            was = (seen or {}).get(who)
            if was is None:  # the first look at this person: nobody knows since when it says so
                continue
            for k in sorted({*was, *away}):
                if was.get(k) != away.get(k):
                    log.append(
                        {"at": now.isoformat(), "who": who, "occasion": k, "was": was.get(k)}
                    )
        with db.whole():
            db.set_kv(AWAY_LOG, log)
            db.set_kv(AWAY_SEEN, there)


def away_then(data: Data, db: DB, at: dt.datetime) -> Data:
    """The data with who is away as it was at `at`: the changes since then (note_away)
    taken back. What it said when the app first read it counts as always there."""
    since = [x for x in db.get_kv(AWAY_LOG) or [] if dt.datetime.fromisoformat(x["at"]) > at]
    if not since:
        return data
    there = data.model_copy(update={"household": data.household.model_copy(deep=True)})
    people = {p.id: p for p in there.household.people}
    for x in reversed(since):
        if x["who"] not in people:
            continue
        if x["was"] is None:
            people[x["who"]].away.pop(x["occasion"], None)
        else:
            people[x["who"]].away[x["occasion"]] = x["was"]
    return there


def session_start(data: Data, s: Session) -> dt.datetime:
    at = dt.time.fromisoformat(session_at(data, s.date, s.morning))
    return dt.datetime.combine(s.date, at, ZoneInfo(data.household.timezone))


def away_text(data: Data, t, day: dt.date, meal: str) -> str:
    """Who is not at the table for a meal, in words, for every page and message that shows it:
    "Ana is away · Luis takes it along", or that nobody eats at home; "" when everyone is there."""
    hh = data.household
    if hh.nobody_at(day, meal):
        return t("nobody_home")
    said = [(p.name, p.away_at(day, meal)) for p in hh.people]
    return " · ".join(t(f"away_{state}", name=name) for name, state in said if state)


def plural(name: str, n: float, locale: str = "en", explicit: str | None = None) -> str:
    """Plural of a kitchen unit on its first word ("clove of garlic" -> "cloves of garlic")."""
    if n <= 1:
        return name
    if explicit:
        return explicit
    head, _, tail = name.partition(" ")
    if locale == "es":
        if head.endswith(("s", "x")):
            pass
        elif head[-1:] in "aeiouáéó":
            head += "s"
        elif head.endswith("z"):
            head = head[:-1] + "ces"
        else:
            # limón -> limones: the stress mark goes once the word gains a syllable
            if len(head) > 1 and head[-2] in "áéíóú" and head[-1] in "ns":
                head = head[:-2] + "aeiou"["áéíóú".index(head[-2])] + head[-1]
            head += "es"
    else:
        if head.endswith(("s", "x", "ch", "sh")):
            head += "es"
        elif head.endswith("y") and head[-2:-1] not in "aeiou":
            head = head[:-1] + "ies"
        else:
            head += "s"
    return f"{head} {tail}".strip()


def _unit_plural(ing: Ingredient, n: float, locale: str) -> str:
    k = ing.kitchen
    return plural(k.name, n, locale, getattr(k, "plural", None)) if k else "ud"


def fmt_qty(ing: Ingredient, qty: float, locale: str = "en") -> str:
    if ing.unit == "ud":
        return f"{_nice(qty)} {_unit_plural(ing, qty, locale)}"
    unit = ing.unit
    s = f"{round(qty):d} {unit}" if qty >= 10 else f"{qty:.1f} {unit}".replace(".0 ", " ")
    if ing.kitchen and qty >= ing.kitchen.g * 0.4:
        k = qty / ing.kitchen.g
        s += f" (≈ {_nice(k)} {_unit_plural(ing, round(k * 2) / 2, locale)})"
    return s


def _nice(x: float) -> str:
    """Round to the nearest half for kitchen counts."""
    h = round(x * 2) / 2
    if h == 0:
        h = 0.5
    return f"{int(h)}" if h == int(h) else f"{int(h)}½" if h > 1 else "½"


@dataclass
class Plate:
    recipe: Recipe
    factor: float
    lines: list[str]
    kcal: float
    protein: float


def amounts(data: Data, r: Recipe, servings: dict[str, float]) -> dict[str, float]:
    """Ingredient quantities of a recipe for some eaters (person id, or any other key such as
    "guests", who eat the recipe as written), each with their servings. A person's swaps replace
    an ingredient in their share only, never in a batch recipe (shared). Ordered as the recipe
    lists them, a swap next to the ingredient it replaces."""
    people = {} if shared(r) else {p.id: p.swaps for p in data.household.people}
    out: dict[str, float] = {}
    for item in r.ingredients:
        for eater, n in servings.items():
            iid = people.get(eater, {}).get(item.id, item.id)
            out[iid] = out.get(iid, 0) + item.qty * n
    return out


def _lines(data: Data, qty: dict[str, float]) -> list[str]:
    out = []
    for iid, q in qty.items():
        ing = data.ingredients[iid]
        out.append(f"{ing.name}: {fmt_qty(ing, q, data.locale)}")
    return out


def plate(data: Data, r: Recipe, factor: float, swaps: dict[str, str] | None = None) -> Plate:
    """One plate: the recipe at `factor` reference servings, with the eater's swaps (none in a
    batch recipe: the plate comes out of the shared pot)."""
    if shared(r):
        swaps = None
    qty: dict[str, float] = {}
    for item in r.ingredients:
        iid = (swaps or {}).get(item.id, item.id)
        qty[iid] = qty.get(iid, 0) + item.qty * factor
    lines = _lines(data, qty)
    return Plate(
        recipe=r,
        factor=factor,
        lines=lines,
        kcal=r.nutrition.kcal * factor,
        protein=r.nutrition.protein_g * factor,
    )


def together(data: Data, r: Recipe, servings: dict[str, float], *, guests: float = 0) -> Plate:
    """The cook's total: each person's servings with their swaps, plus the guests' servings."""
    if guests:
        servings = {**servings, "guests": guests}
    n = sum(servings.values())
    return Plate(
        recipe=r,
        factor=n,
        lines=_lines(data, amounts(data, r, servings)),
        kcal=r.nutrition.kcal * n,
        protein=r.nutrition.protein_g * n,
    )


@dataclass
class PersonDay:
    person_id: str
    name: str
    factor: float  # the day's; a meal's own is plates[meal].factor (Person.meal_factors)
    kcal_target: float
    protein_target: float
    plates: dict[str, Plate] = field(default_factory=dict)
    pills: dict[str, list] = field(default_factory=dict)
    toppers: list[str] = field(default_factory=list)
    days_since_injection: int | None = None
    # planned meal -> `out` (no plate) or `packed` (a plate, eaten somewhere else)
    away: dict[str, str] = field(default_factory=dict)

    @property
    def kcal(self) -> float:
        return sum(p.kcal for p in self.plates.values())

    @property
    def protein(self) -> float:
        return sum(p.protein for p in self.plates.values())


def person_days(data: Data, db: DB, plan: Plan, day: dt.date) -> list[PersonDay]:
    from .targets import days_since_injection

    d = plan.day(day)
    out = []
    if d is None:
        return out
    for p in data.household.people:
        kcal = current_kcal(db, p)
        f = day_factor(data.household, p, kcal, day)
        pd = PersonDay(
            person_id=p.id,
            name=p.name,
            factor=f,
            kcal_target=round(f * data.household.reference_kcal),
            protein_target=p.protein_g.target,
            pills=p.pills_on(day),
            days_since_injection=days_since_injection(p, day),
        )
        elsewhere = 0.0  # protein of the plates they do not eat: they eat something else then
        for meal in MEALS:
            r = served(data, d, meal)
            if r is not None:
                pl = plate(data, r, day_factor(data.household, p, kcal, day, meal), p.swaps)
                if state := p.away_at(day, meal):
                    pd.away[meal] = state
                if state == OUT:
                    elsewhere += pl.protein
                else:
                    pd.plates[meal] = pl
        short = p.protein_g.target - pd.protein - elsewhere
        for top in data.settings.toppers:
            if short <= 5:
                break
            pd.toppers.append(top.label)
            short -= top.protein_g
        out.append(pd)
    return out


# ---------------------------------------------------------------- shopping


@dataclass
class ShopLine:
    ingredient: Ingredient
    qty: float
    locale: str = "en"
    pick: object | None = None  # stores.Pick for the store being shown
    alternative: object | None = None  # stores.Pick at the alternative store

    @property
    def amount(self) -> str:
        ing = self.ingredient
        if ing.unit == "ud":
            n = math.ceil(self.qty)
            return f"{n} {_unit_plural(ing, n, self.locale)}"
        if self.qty >= 1000:
            s = f"{self.qty / 1000:.2f} {'kg' if ing.unit == 'g' else 'l'}".replace(".00", "")
        else:
            s = f"{int(math.ceil(self.qty / 10) * 10)} {ing.unit}"
        if ing.kitchen:
            n = math.ceil(self.qty / ing.kitchen.g)
            s += f" (≈ {n} {_unit_plural(ing, n, self.locale)})"
        return s


@dataclass
class StoreList:
    id: str
    name: str
    sections: dict[str, list[ShopLine]]
    total: float = 0.0
    unpriced: int = 0

    @property
    def lines(self) -> list[ShopLine]:
        return [x for v in self.sections.values() for x in v]


@dataclass
class Shopping:
    view: str | None  # the store the list is written for, or None for by-ingredient
    stores: list[StoreList]
    views: list[tuple[str, str]]  # (store id, label) the user can switch to
    labels: dict[str, str] = field(default_factory=dict)
    have: list[Ingredient] = field(default_factory=list)  # needed, but already at home
    reopened: set[str] = field(default_factory=set)
    stocked: list[Ingredient] = field(default_factory=list)  # needed, the pantry has enough


def servings_by_eater(
    data: Data, db: DB, plan: Plan | Plans, monday: dt.date
) -> dict[str, dict[str, float]]:
    """Reference servings to buy per recipe and eater (person id, or "guests") for the week
    starting `monday`.

    Lunch dishes are bought for the week they are cooked in; everything else for the day it is eaten.
    Each meal adds the household's guest servings for it (Household.guests_at), on the day it is
    eaten.
    """
    return servings_on(data, db, plan, {monday + dt.timedelta(days=i) for i in range(7)})


class Served(str):
    """The key of a recipe as some planned meals serve it with ingredient swaps (planner.served):
    its id plus the swaps, so those servings are counted apart from the recipe as written, and the
    recipe they use goes with the key (recipe_of)."""

    recipe: Recipe

    @classmethod
    def of(cls, r: Recipe, plain: Recipe) -> str:
        if r is plain:
            return r.id
        swapped = [f"{i.id}:{i.qty!r}" for i in r.ingredients]
        key = cls(f"{r.id}~{','.join(swapped)}")
        key.recipe = r
        return key


def recipe_of(data: Data, key: str) -> Recipe | None:
    """The recipe a key of servings_on stands for: the recipe as written, or as served."""
    return getattr(key, "recipe", None) or data.recipes.get(key)


def guests_at(data: Data, day, date: dt.date, meal: str | None, rid: str) -> float:
    """Guest servings for one planned meal: what the list buys and the web and app totals show. A
    recipe tagged `out` adds none; a side salad follows lunch's guests, and adds none when lunch
    or the side itself is tagged `out`; a dish that is not planned that day (meal None) has none."""
    if meal is None:
        return 0
    mains = [rid, day.lunch if day else None] if meal == "side" else [rid]
    if any((r := data.recipes.get(m or "")) is not None and r.has("out") for m in mains):
        return 0
    return data.household.guests_at(date, "lunch" if meal == "side" else meal)


def servings_on(
    data: Data,
    db: DB,
    plan: Plan | Plans,
    days: set[dt.date],
    kcal: dict[str, float] | None = None,
) -> dict[str, dict[str, float]]:
    """servings_by_eater for any set of days: the lunch dishes cooked on them, every other meal
    eaten on them. One day's is what is cooked that day, which the pantry takes its food from. A
    meal with ingredient swaps counts under its own key (Served; recipe_of reads it).

    Every plan counts (Plans.cooking): a session before its own plan starts is bought in the week
    it is cooked, and a dish only for the days its plan still covers. A Plan given is read as
    given in place of the one on disk that starts the same day.

    A pot counts who it was made for: someone who goes away after it was cooked (away_then) does
    not put its food back in the pantry."""
    plans = Plans.of(data, plan)
    plan = plans.cooking(days, everyday=True)
    hh = data.household
    kcal = kcal or {p.id: current_kcal(db, p) for p in hh.people}  # read once, not per meal
    total: dict[str, dict[str, float]] = {}

    def add(rid: str, eaters: dict[str, float]):
        row = total.setdefault(rid, {})
        for eater, n in eaters.items():
            if n:
                row[eater] = row.get(eater, 0) + n

    def key(day, meal: str, rid: str) -> str:
        plain = data.recipes.get(rid)
        if plain is None or day is None or getattr(day, meal) != rid:
            return rid
        return Served.of(served(data, day, meal), plain)

    for s in plan.sessions:
        made = away_then(data, db, session_start(data, s))
        for x in s.dishes:
            if x.cook in days:
                for e in x.eat:
                    if made.household.nobody_at(e, "lunch"):
                        continue
                    day = plan.day(e)
                    k = key(day, "lunch", x.recipe)
                    add(k, factors(made, db, e, kcal, "lunch"))
                    add(k, {"guests": guests_at(data, day, e, "lunch", x.recipe)})
    for d in plan.days:
        if d.date in days:
            for meal in ("breakfast", "dinner", "snack", "side"):
                rid = getattr(d, meal)
                if rid:
                    k = key(d, meal, rid)
                    add(k, factors(data, db, d.date, kcal, meal))
                    add(k, {"guests": guests_at(data, d, d.date, meal, rid)})
    return total


def servings_for_week(data: Data, db: DB, plan: Plan, monday: dt.date) -> dict[str, float]:
    """Reference servings to buy per recipe for the week starting `monday`, everyone together."""
    return {
        rid: sum(row.values()) for rid, row in servings_by_eater(data, db, plan, monday).items()
    }


def needs(data: Data, db: DB, plan: Plan | Plans, monday: dt.date) -> dict[str, float]:
    """Ingredient quantities for the week, in each ingredient's unit, with each person's swaps."""
    return ingredients_of(data, servings_by_eater(data, db, plan, monday))


def last_use(data: Data, db: DB, plan: Plan | Plans, monday: dt.date) -> dict[str, dt.date]:
    """The last day of the week starting `monday` that uses each ingredient the week's list buys:
    the day a lunch is cooked, the day any other meal is eaten (servings_on, one day at a time)."""
    plans = Plans.of(data, plan)
    kcal = {p.id: current_kcal(db, p) for p in data.household.people}
    out: dict[str, dt.date] = {}
    for i in range(7):
        d = monday + dt.timedelta(days=i)
        for iid in ingredients_of(data, servings_on(data, db, plans, {d}, kcal)):
            out[iid] = d
    return out


def ingredients_of(data: Data, servings: dict[str, dict[str, float]]) -> dict[str, float]:
    """The ingredient quantities of some servings (recipe -> eater -> servings)."""
    need: dict[str, float] = {}
    for rid, row in servings.items():
        r = recipe_of(data, rid)
        if r is None:
            continue
        for iid, q in amounts(data, r, row).items():
            need[iid] = need.get(iid, 0) + q
    return need


def shopping_list(
    data: Data,
    db: DB,
    plan: Plan | Plans,
    monday: dt.date,
    t=None,
    view: str | None = None,
    today: dt.date | None = None,
):
    """The week's list, grouped by store and section, with the product to buy where a catalogue has one.

    view: a store id to write the whole list for that store (e.g. an online order); by default the
    configured primary store, with each ingredient under the store its entry names.
    today: leave off what the pantry already holds enough of (pantry.covered); without it, the
    list asks for everything the week cooks.
    """
    from .i18n import Translator
    from .stores import catalogs, pick

    t = t or Translator(data.locale)
    cats = catalogs(data)
    cfg = data.settings.shopping
    labels = {sid: s.name for sid, s in data.settings.stores.items()}
    for sid, c in cats.items():
        labels.setdefault(sid, c.name or sid)
    primary = view or cfg.primary
    alt_ids = [a for a in cfg.alternatives if a != primary and a in cats]

    groups: dict[str, dict[str, list[ShopLine]]] = {}
    from .pantry import at_home as holding

    plans = Plans.of(data, plan)  # one reading of the plans for the list and the pantry
    at_home = holding(data, db, today or monday, last_use(data, db, plans, monday))
    have: list[Ingredient] = []
    stocked: list[Ingredient] = []
    missing = {}
    if today is not None:
        from .pantry import Walk, covered, shortfalls

        replay = Walk(data, db, plans)
        in_pantry = covered(data, db, monday, today, replay)
        missing = shortfalls(data, db, monday, today, replay)
    else:
        in_pantry = set()
    for iid, q in sorted(
        needs(data, db, plans, monday).items(), key=lambda kv: data.ingredients[kv[0]].name
    ):
        ing = data.ingredients[iid]
        if iid in at_home:
            have.append(ing)
            continue
        if iid in in_pantry:
            stocked.append(ing)
            continue
        q = missing.get(iid, q)
        store = view or ing.store
        line = ShopLine(ing, q, data.locale)
        if store in cats:
            line.pick = pick(cats[store], iid, q, ing.unit)
        for a in alt_ids:
            if a != store and (alt := pick(cats[a], iid, q, ing.unit)):
                line.alternative = alt
                break
        groups.setdefault(store, {}).setdefault(ing.section, []).append(line)

    walk = {sec: i for i, sec in enumerate(data.settings.section_order)}
    stores = []
    order = sorted(groups, key=lambda s: (s != primary, labels.get(s, s)))
    for sid in order:
        sl = StoreList(
            sid,
            labels.get(sid, sid),
            dict(sorted(groups[sid].items(), key=lambda kv: (walk.get(kv[0], len(walk)), kv[0]))),
        )
        for line in sl.lines:
            if line.pick and line.pick.cost is not None:
                sl.total += line.pick.cost
            else:
                sl.unpriced += 1
        sl.total = round(sl.total, 2)
        stores.append(sl)
    views = [(sid, labels.get(sid, sid)) for sid in cats]
    return Shopping(
        view=view,
        stores=stores,
        reopened=set(missing),
        views=views,
        labels=labels,
        have=have,
        stocked=stocked,
    )


def ticked_last(lines: list, ticked: list[str]) -> list:
    """A section's lines: what is still to buy in its usual order, then the ticked ones as ticked."""
    order = {item: n for n, item in enumerate(ticked)}
    left = [x for x in lines if x.ingredient.id not in order]
    done = sorted(
        (x for x in lines if x.ingredient.id in order), key=lambda x: order[x.ingredient.id]
    )
    return left + done


# ---------------------------------------------------------------- batch sheets

# A recipe's `minutes` are for a small pot: up to this many reference servings.
BASE_SERVINGS = 2
# The share of a recipe's time that grows with the quantity (peeling, chopping, browning in
# batches); the rest (simmering, the oven) takes about the same for a bigger pot.
PREP_SHARE = 0.5


@dataclass
class Container:
    eat: dt.date
    servings: dict[str, float]
    storage: str
    defrost_on: dt.date | None
    swap: str = ""
    packed: tuple[str, ...] = ()  # names of who takes their portion along (Person.away)


@dataclass
class BatchDish:
    recipe: Recipe
    total: float
    containers: list[Container]
    lines: list[str]
    cook: dt.date | None = None
    morning: bool = False
    eaters: dict[str, float] = field(default_factory=dict)
    at: str = MORNING  # when its session starts (session_at)
    # what the whole dish takes, each container's day's ingredient swaps in (planner.served)
    need: dict[str, float] = field(default_factory=dict)

    @property
    def servings(self) -> int:
        """The dish's total as a whole number of servings (at least one)."""
        return max(1, math.floor(self.total + 0.5))

    @property
    def anchor(self) -> str:
        """Its place on the cooking sheet (`/batch?d=<cook>#<anchor>`): the recipe, the cook day
        and the first day it is eaten. One recipe can be two entries cooked on one day (a morning
        and an afternoon session, or two plans' dishes in one session); a day's lunch is one
        dish, so they never share a day eaten and each link opens its own entry."""
        first = self.containers[0].eat if self.containers else None
        return "-".join(str(x) for x in (self.recipe.id, self.cook, first) if x)

    def when(self, t) -> str:
        """When its session starts, in words (session_when)."""
        return session_when(t, self.morning, self.at)

    @property
    def minutes(self) -> int:
        """What cooking this much takes, estimated: the recipe's minutes for BASE_SERVINGS, plus
        PREP_SHARE of them again for each further BASE_SERVINGS, rounded up to 5 minutes."""
        base = self.recipe.minutes
        extra = max(0.0, self.total / BASE_SERVINGS - 1) * PREP_SHARE * base
        return 5 * math.ceil(round(base + extra, 3) / 5)


def session_minutes(dishes: list[BatchDish]) -> int:
    """A whole session's estimated time: its dishes one after another."""
    return sum(b.minutes for b in dishes)


def duration_text(t, minutes: int) -> str:
    """ "45 min", "2 h", "2 h 15 min"."""
    h, m = divmod(minutes, 60)
    if not h:
        return t("recipe_minutes", n=m)
    return t("duration_hours", h=h) if not m else t("duration_hours_minutes", h=h, m=m)


def batch_sheet(data: Data, db: DB, plan: Plan, session_date: dt.date) -> list[BatchDish]:
    out = []
    for s in plan.sessions:
        if s.date != session_date:
            continue
        for x in s.dishes:
            r = data.recipes.get(x.recipe)
            if r is None:  # repaired within the hour
                continue
            conts, total, eaters, need = [], 0.0, {}, {}
            for e in x.eat:
                if data.household.nobody_at(e, "lunch"):  # no container: nothing to cook for it
                    continue
                f = factors(data, db, e, meal="lunch")
                day = plan.day(e)
                if guests := guests_at(data, day, e, "lunch", r.id):
                    f["guests"] = guests
                r_e = served(data, day, "lunch") if day and day.lunch == r.id else r
                for iid, q in amounts(data, r_e, f).items():
                    need[iid] = need.get(iid, 0) + q
                gap = (e - x.cook).days
                storage = "fresh" if gap == 0 else "fridge" if gap <= r.fridge_days else "freezer"
                conts.append(
                    Container(
                        eat=e,
                        servings=f,
                        storage=storage,
                        swap=swap_label(data, day, "lunch") if day and day.lunch == r.id else "",
                        defrost_on=e - dt.timedelta(days=1) if storage == "freezer" else None,
                        packed=tuple(
                            p.name for p in data.household.people if p.away_at(e, "lunch") == PACKED
                        ),
                    )
                )
                total += sum(f.values())
                for eater, n in f.items():
                    eaters[eater] = eaters.get(eater, 0) + n
            if x.eat and not conts:
                continue
            out.append(
                BatchDish(
                    recipe=r,
                    total=total,
                    containers=conts,
                    lines=_lines(data, need),
                    cook=s.date,
                    morning=s.morning,
                    eaters=eaters,
                    at=session_at(data, s.date, s.morning),
                    need=need,
                )
            )
    return out


def session_sheets(
    data: Data, db: DB, plans, day: dt.date
) -> list[tuple[Session, list[BatchDish]]]:
    """Each cooking session on `day` with its sheet, from every plan (Plans.sessions_on): the
    Cook page, the batch reminder and the soaking all read this, so none misses a session dated
    before its own plan starts."""
    return [
        (s, batch_sheet(data, db, replace(plan, sessions=[s]), day))
        for plan, s in plans.sessions_on(day)
    ]


@dataclass
class Soak:
    recipe: Recipe
    ingredient: Ingredient
    qty: float
    amount: str


def soak_for(data: Data, db: DB, plan: Plan, session_date: dt.date) -> list[Soak]:
    """What to leave in water the night before a batch session: each dish's ingredients marked
    `soak`, in the quantity the whole dish needs."""
    return soaks_in(data, batch_sheet(data, db, plan, session_date))


def soaks_in(data: Data, sheet: list[BatchDish]) -> list[Soak]:
    """The ingredients marked `soak` in a batch sheet's dishes, in the quantity each dish needs."""
    out = []
    for b in sheet:
        for iid, qty in (b.need or amounts(data, b.recipe, b.eaters)).items():
            ing = data.ingredients[iid]
            if ing.soak:
                out.append(Soak(b.recipe, ing, qty, fmt_qty(ing, qty, data.locale)))
    return out


@dataclass
class Thaw:
    recipe: Recipe
    meal: str
    ingredient: Ingredient
    qty: float
    amount: str


def thaw_for(data: Data, db: DB, plan: Plan, day: dt.date) -> list[Thaw]:
    """What to take out of the freezer the evening before `day`: the ingredients marked `frozen`
    in each of that day's meals, in the quantity everyone eating it needs (that meal's guests
    too)."""
    d = plan.day(day)
    if d is None:
        return []
    out = []
    for meal in MEALS:
        r = served(data, d, meal)
        if r is None:
            continue
        eaters = factors(data, db, day, meal=meal)
        if guests := guests_at(data, d, day, meal, r.id):
            eaters["guests"] = guests
        for iid, qty in amounts(data, r, eaters).items():
            ing = data.ingredients[iid]
            if ing.frozen:
                out.append(Thaw(r, meal, ing, qty, fmt_qty(ing, qty, data.locale)))
    return out


def batch_dish_text(t, b: BatchDish, names: dict[str, str]) -> str:
    """A batch dish for the chat: whole servings, when it is cooked, which lunches it is for, and
    the split by person (the only place with decimals)."""
    total = t("servings_one") if b.servings == 1 else t("servings", n=b.servings)
    return "\n".join(
        [
            f"• {b.recipe.name}: {total}",
            *(f"{t.date(c.eat)} · {c.swap}" for c in b.containers if c.swap),
            *batch_packed(t, b),
            t("batch_cook", date=t.date(b.cook), when=b.when(t)),
            batch_for_text(t, [c.eat for c in b.containers]),
            t("batch_per_person", split=batch_split_text(b, names)),
        ]
    )


def batch_packed(t, b: BatchDish) -> list[str]:
    """Each lunch of a batch dish somebody takes along, so the cook puts that portion apart."""
    return [
        f"{t.date(c.eat)} · " + " · ".join(t("away_packed", name=name) for name in c.packed)
        for c in b.containers
        if c.packed
    ]


def batch_split_text(b: BatchDish, names: dict[str, str]) -> str:
    return " · ".join(f"{names.get(who, who)} {n:.2f}" for who, n in b.eaters.items())


def batch_for_text(t, days: list[dt.date]) -> str:
    """ "For the lunch of Tuesday and Wednesday"."""
    items = [t("batch_day_item", weekday=t.raw("days")[d.weekday()].lower()) for d in days]
    joined = items[0] if len(items) == 1 else ", ".join(items[:-1]) + t("batch_and") + items[-1]
    return t("batch_for", days=joined)
