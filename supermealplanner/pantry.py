"""The virtual pantry: what is at home, worked out so that nobody has to keep it up to date.

Only what came in is stored (db.py, table pantry):
- a tick on a week's shopping list adds what that line buys: the packs the store's catalogue
  sells, or the line's amount without a catalogue. Unticking takes the entry away again;
- the chat saying how much there is ("there is 1 kg of rice", "the oil ran out") replaces what was
  there with that amount. Said before the household's lunch time it is what that day's cooking
  starts from; from lunch time on, what it left. It may come in parts (Part), each with its own
  use-by date (the label's last good day) or frozen: a frozen part keeps until its use-by, or
  FROZEN_DAYS without one. There is no thaw of its own: taking food out of the freezer is told as
  a new amount without frozen, so its keeps_days run from that day.

Everything else follows from the plan and the data, the same way every time:
- each day the plan cooks takes its dishes' ingredients out (planner.Plans and
  portions.servings_on: the lunches cooked that day and the other meals eaten that day, at each
  person's servings), first what goes off first and frozen food last. A dish is taken out at the
  end of its cook day;
- an ingredient with `keeps_days` (ingredients.yaml) goes off that many days after it came in. One
  without keeps until it is used up. A part said with a use-by or frozen follows that instead.

«I have it» (db.have) is at home in an amount nobody counted, never used up, and off the lists
while it holds (at_home): for good on an ingredient that keeps, for its `keeps_days` from the day
it was marked on a fresh one, and off a week's list only if it still holds on the last day that
week uses it. Fresh food marked once must not stay off every list after it was eaten: the list
asks for it again, and marking it again keeps it off again.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from .db import DB, FROZEN_DAYS
from .model import WEEKDAYS, Data, Ingredient, Recipe
from .planner import Plans
from .portions import fmt_qty, ingredients_of, needs, servings_on
from .targets import current_kcal

EPS = 1e-6


@dataclass
class Lot:
    ingredient: str
    qty: float
    day: dt.date  # the household's date it came in
    expires: dt.date | None  # the first day it is no longer good
    source: str  # tick | purchase (earlier tick) | set
    week: dt.date | None  # the list's week, for a tick
    late: bool = False  # said from lunch time on: what is left after that day's cooking
    frozen: bool = False
    at: str = ""  # when it was stored: the parts of one thing the chat said share it


@dataclass
class Part:
    """Some of an ingredient the chat says is at home: its amount, the last day its label says it
    is good (None: its keeps_days decide), and whether it is in the freezer."""

    qty: float
    use_by: dt.date | None = None
    frozen: bool = False


@dataclass
class Item:
    """One ingredient in the pantry now: every entry of it together."""

    ingredient: str
    name: str
    qty: float
    amount: str
    since: dt.date
    expires: dt.date | None
    frozen: float = 0  # how much of it is in the freezer
    frozen_amount: str = ""  # the same, as the page writes it


def at_home(data: Data, db: DB, today: dt.date, last: dict[str, dt.date] | None = None) -> set[str]:
    """What «I have it» keeps off the lists today. An ingredient without `keeps_days` stays until
    someone puts it back; a fresh one, `keeps_days` from the day it was marked. A fresh mark with
    no day (kept from before the day was stored) no longer holds.

    last: the last day a week's list uses each ingredient (portions.last_use). A fresh mark then
    keeps it off that list only if it still holds on that day: a mark that goes off on Wednesday
    does not cover Saturday's dish."""
    out = set()
    for iid, day in db.have_marks().items():
        ing = data.ingredients.get(iid)
        if ing is None:
            continue
        if ing.keeps_days is None:
            out.add(iid)
        elif day:
            ends = dt.date.fromisoformat(day) + dt.timedelta(days=ing.keeps_days)
            if today < ends and (last or {}).get(iid, today) < ends:
                out.add(iid)
    return out


def _lots(data: Data, db: DB, skip_from: dt.date | None = None, *, rounding=None) -> list[Lot]:
    """The stored entries as lots. skip_from: leave out the ticks of that week's list and later."""
    zone = ZoneInfo(data.household.timezone)
    out = []
    for r in db.lots():
        ing = data.ingredients.get(r["ingredient"])
        if ing is None:
            continue
        week = dt.date.fromisoformat(r["week"]) if r["week"] else None
        if skip_from and r["source"] in ("tick", "purchase") and week and week >= skip_from:
            continue
        when = dt.datetime.fromisoformat(r["at"]).astimezone(zone)
        day, keeps = when.date(), ing.keeps_days
        frozen = bool(r.get("frozen"))
        if r.get("use_by"):  # the label's last good day
            expires = dt.date.fromisoformat(r["use_by"]) + dt.timedelta(days=1)
        elif frozen:
            expires = day + dt.timedelta(days=FROZEN_DAYS)
        else:
            expires = day + dt.timedelta(days=keeps) if keeps else None
        late = r["source"] == "set" and f"{when:%H:%M}" >= data.household.lunch_time
        out.append(
            Lot(
                r["ingredient"],
                float(r["qty"]) + (rounding or {}).get(str(r["id"]), 0),
                day,
                expires,
                r["source"],
                week,
                late,
                frozen,
                r["at"],
            )
        )
    return out


def _first(lot: Lot) -> tuple[bool, dt.date]:
    """The order the cooking takes lots in: out of the freezer last, what goes off first first."""
    return lot.frozen, lot.expires or dt.date.max


class Walk:
    """The pantry day by day, from its oldest entry. uses(d) is what the plan cooks on day d."""

    def __init__(self, data: Data, db: DB, plans: Plans | None = None):
        self.data, self.db = data, db
        self.plans = plans or Plans(data)
        self.kcal = {p.id: current_kcal(db, p) for p in data.household.people}
        self._uses: dict[dt.date, dict[str, float]] = {}

    def uses(self, d: dt.date) -> dict[str, float]:
        if d not in self._uses:
            # every plan's sessions that day, one before its own plan starts too
            servings = servings_on(self.data, self.db, self.plans, {d}, self.kcal)
            self._uses[d] = ingredients_of(self.data, servings)
        return self._uses[d]

    def run(
        self, until: dt.date, skip_from: dt.date | None = None, *, shortages=None, start=dt.date.min
    ) -> tuple[dict[str, list[Lot]], list[tuple[Lot, dt.date]]]:
        """The lots left on day `until` (everything that came in up to that day, the cooking of the
        days before it taken out) and the lots that went off on the way with food left, with the
        day they went off."""
        # The catalogue may intentionally round down a pack. Only the shortage
        # calculation credits that difference. Stock always reports actual purchases.
        rounding = self.db.get_kv("shop.rounding") if shortages is not None else None
        lots = _lots(self.data, self.db, skip_from, rounding=rounding)
        if shortages is not None:
            # A tick records a purchase for the week. It may be frozen at home,
            # so estimated expiry changes the pantry but never undoes that purchase.
            monday = start - dt.timedelta(days=start.weekday())
            for lot in lots:
                if lot.week == monday and lot.source != "set":
                    lot.expires = None
        stock: dict[str, list[Lot]] = {}
        gone: list[tuple[Lot, dt.date]] = []
        if not lots:
            return stock, gone
        i, d = 0, min(x.day for x in lots)
        while d <= until:
            for iid, kept in stock.items():
                for lot in kept:
                    if lot.expires and lot.expires <= d and lot.qty > EPS:
                        gone.append((lot, d))
                stock[iid] = [x for x in kept if not (x.expires and x.expires <= d)]
            today = []
            while i < len(lots) and lots[i].day <= d:
                today.append(lots[i])
                i += 1
            # a tick comes in before the day's cooking; what the chat said is there from lunch time
            # on is what that cooking left
            for lot in [x for x in today if not x.late or d == until]:
                self._put(stock, lot)
            if d < until:
                for iid, q in self.uses(d).items():
                    # what goes off first is cooked first; the freezer waits
                    for lot in sorted(stock.get(iid, []), key=_first):
                        # An early shop is for its own list, even if this week uses the same food:
                        # the pantry and the list both keep it for that week.
                        if lot.week and d < lot.week:
                            continue
                        take = min(lot.qty, q)
                        lot.qty -= take
                        q -= take
                        if q <= EPS:
                            break
                    if shortages is not None and d >= start and q > EPS:
                        shortages[iid] = shortages.get(iid, 0) + q
                for lot in [x for x in today if x.late]:
                    self._put(stock, lot)
            stock = {k: [x for x in v if x.qty > EPS] for k, v in stock.items()}
            d += dt.timedelta(days=1)
        return {k: v for k, v in stock.items() if v}, gone

    @staticmethod
    def _put(stock: dict[str, list[Lot]], lot: Lot) -> None:
        lot = Lot(**vars(lot))  # a walk never changes the lots another walk reads
        kept = stock.get(lot.ingredient, [])
        # what the chat says is there replaces what was, all its parts together
        if lot.source == "set" and not any(x.source == "set" and x.at == lot.at for x in kept):
            # A post-lunch correction is applied after cooking, by which time
            # purchases from later that evening are already in the walk.
            stock[lot.ingredient] = [x for x in kept if x.at > lot.at]
        stock.setdefault(lot.ingredient, []).append(lot)


def now(data: Data, db: DB, today: dt.date, walk: Walk | None = None) -> list[Item]:
    """What is in the pantry today, by ingredient name."""
    stock, _ = (walk or Walk(data, db)).run(today)
    out = []
    for iid, lots in stock.items():
        ing = data.ingredients[iid]
        qty = sum(x.qty for x in lots)
        ends = [x.expires for x in lots if x.expires]
        cold = sum(x.qty for x in lots if x.frozen)
        out.append(
            Item(
                iid,
                ing.name,
                qty,
                fmt_qty(ing, qty, data.locale),
                min(x.day for x in lots),
                min(ends) if ends else None,
                cold,
                fmt_qty(ing, cold, data.locale) if cold > EPS else "",
            )
        )
    return sorted(out, key=lambda x: x.name)


def covered(
    data: Data, db: DB, monday: dt.date, today: dt.date, walk: Walk | None = None
) -> set[str]:
    """The ingredients a week's list need not ask for: the pantry, without what that week's list
    (or a later one) bought, holds enough of each for the cooking of that week still to come, in
    lots that are still good on the last day it is used."""
    start, end = max(monday, today), monday + dt.timedelta(days=7)
    if start >= end:
        return set()
    walk = walk or Walk(data, db)
    stock, _ = walk.run(start, skip_from=monday)
    need: dict[str, float] = {}
    last: dict[str, dt.date] = {}
    d = start
    while d < end:
        for iid, q in walk.uses(d).items():
            need[iid] = need.get(iid, 0) + q
            last[iid] = d
        d += dt.timedelta(days=1)
    out = set()
    for iid, q in need.items():
        good = sum(x.qty for x in stock.get(iid, []) if not x.expires or x.expires > last[iid])
        if q > EPS and good + EPS >= q:
            out.add(iid)
    return out


def shortfalls(data, db, monday, today, walk=None) -> dict[str, float]:
    """Reopen only the unmet balance of a purchase or a newer stock correction.
    A tick alone, without a quantity or a later count, stays checked."""
    start, end = max(monday, today), monday + dt.timedelta(days=7)
    ticked = db.ticked(monday)
    if start >= end or not ticked:
        return {}
    # A later stock count replaces the purchase lot in the database. It is
    # still a known quantity, even when the household said nothing was left.
    times = db.tick_times(monday)
    known = set()
    for lot in db.lots():
        iid = lot["ingredient"]
        if (lot["week"] == str(monday) and lot["source"] in ("tick", "purchase")) or (
            lot["source"] == "set" and iid in times and lot["at"] > times[iid]
        ):
            known.add(iid)
    if not known:
        return {}
    missing = {}
    (walk or Walk(data, db)).run(end, skip_from=end, shortages=missing, start=start)
    return {i: missing[i] for i in ticked & known & missing.keys()}


def unbought(data: Data, db: DB, plan, day: dt.date) -> list[tuple[Ingredient, Recipe]]:
    """What a dish of `day` needs that its week's list still asks for, unticked, once that week's
    shopping day has passed, and that the pantry does not hold enough of for that day's cooking:
    the shop came and went without it. With the recipe it is for, the first one that day that uses
    it. A fresh «I have it» mark still good that day covers it: the list asks for it only for a
    later day of the week, after the mark ends."""
    from .portions import amounts, recipe_of, shopping_list

    monday = day - dt.timedelta(days=day.weekday())
    shop_day = monday + dt.timedelta(days=WEEKDAYS.index(data.household.shopping_day))
    if day <= shop_day:
        return []
    plans = Plans.of(data, plan)
    shop = shopping_list(data, db, plans, monday, today=day)
    asked = {x.ingredient.id for s in shop.stores for x in s.lines} - (
        db.ticked(monday) - shop.reopened
    )
    asked -= at_home(data, db, day)
    walk = Walk(data, db, plans)
    stock, _ = walk.run(day)
    need = walk.uses(day)
    # an early shop for a later week does not cover this one (Walk.run)
    held = {i: sum(x.qty for x in lots if not x.week or x.week <= day) for i, lots in stock.items()}
    asked = {iid for iid in asked if held.get(iid, 0) + EPS < need.get(iid, 0)}
    out: dict[str, tuple[Ingredient, Recipe]] = {}
    for rid, row in servings_on(data, db, plans, {day}).items():
        rec = recipe_of(data, rid)
        if rec is None:
            continue
        for iid in amounts(data, rec, row):
            if iid in asked and iid not in out:
                out[iid] = (data.ingredients[iid], rec)
    return sorted(out.values(), key=lambda x: x[0].name)


def going_off(
    data: Data, db: DB, today: dt.date, end: dt.date, walk: Walk | None = None
) -> list[tuple[Lot, dt.date]]:
    """Lots that go off after today and up to `end` with food left, the plan cooking as planned:
    no planned dish uses them up in time. The lots of one food that go off on the same day count
    as one, their food together, and that must be at least half a serving of the recipe that uses
    the least of it: less is what a pack or a rounding leaves over once the dishes took theirs."""
    _, gone = (walk or Walk(data, db)).run(end + dt.timedelta(days=1))
    left: dict[tuple[str, dt.date], Lot] = {}
    for lot, d in gone:
        if today < d <= end + dt.timedelta(days=1):
            k = (lot.ingredient, d)
            left[k] = Lot(**{**vars(left[k]), "qty": left[k].qty + lot.qty}) if k in left else lot
    serving: dict[str, float] = {}
    for r in data.recipes.values():
        for x in r.ingredients:
            serving[x.id] = min(serving.get(x.id, x.qty), x.qty)
    return [(lot, d) for (iid, d), lot in left.items() if lot.qty + EPS >= serving.get(iid, 0) / 2]


def bought(
    data: Data, db: DB, monday: dt.date, iid: str, need=None, store: str | None = None
) -> float | None:
    """What a tick on a week's list line brings in: the packs (or kilos) the store's catalogue
    sells for it, else the line's amount as the list rounds it. None when the week's list does not
    have that ingredient."""
    from .stores import catalogs, pick

    if need is None:
        need = needs(data, db, Plans(data), monday).get(iid)  # every plan's cooking that week
    if not need:
        return None
    ing = data.ingredients[iid]
    cats = catalogs(data)
    store = store or ing.store
    p = pick(cats[store], iid, need, ing.unit) if store in cats else None
    if p is not None and p.product.pack.unit == ing.unit:
        return p.packs * 1000 if p.product.loose else p.packs * p.product.pack.qty
    return float(math.ceil(need)) if ing.unit == "ud" else float(math.ceil(need / 10) * 10)


def tick(
    data: Data,
    db: DB,
    monday: dt.date,
    iid: str,
    on: bool,
    at: dt.datetime | None = None,
    *,
    store: str | None = None,
) -> None:
    """A tick on a week's list, from the web page or a phone: the list keeps it, and the pantry
    gets what it bought. Unticking takes it out of the pantry again. A tick that changes nothing (a
    phone retrying) leaves both alone, so the purchase keeps its day and what cooking took from it."""
    with db.tick_transaction() as transaction:
        _tick(data, transaction, monday, iid, on, at or dt.datetime.now(dt.UTC), store)


def _tick(data, db, monday, iid, on, at, store):
    today = at.astimezone(ZoneInfo(data.household.timezone)).date()
    ticked = iid in db.ticked(monday)
    missing = shortfalls(data, db, monday, today).get(iid) if ticked else None
    if on:
        if ticked and not missing:
            return
        need = missing or needs(data, db, Plans(data), monday).get(iid, 0)
        qty = bought(data, db, monday, iid, need, store)
        if qty:
            row = db.add_lot(iid, qty, at, "tick", monday, append=bool(missing))
            if need > qty + EPS:
                # Bound metadata to surviving lots. IDs are never reused.
                rounding = db.get_kv("shop.rounding") or {}
                rounding[str(row)] = need - qty
                ids = {str(x["id"]) for x in db.lots()}
                db.set_kv("shop.rounding", {k: v for k, v in rounding.items() if k in ids})
        db.tick(monday, iid, True, at)
    else:
        # A reopened line is already unchecked. A retry must keep older purchases.
        if not ticked or missing:
            return
        previous = db.drop_tick_lot(monday, iid)
        db.tick(monday, iid, previous is not None, previous)


def correct(
    data: Data,
    db: DB,
    amounts: dict[str, float | list[Part]],
    at: dt.datetime | None = None,
) -> None:
    """What the chat says is at home now, by ingredient, in its unit: an amount, or its parts with
    their use-by or frozen. Nothing (0): it ran out, which also takes it off «I have it», so the
    list asks for it again."""
    at = at or dt.datetime.now(dt.UTC)
    for iid, said in amounts.items():
        parts = said if isinstance(said, list) else [Part(float(said))]
        db.drop_set_at(iid, at)
        for p in parts:
            db.add_lot(iid, float(p.qty), at, "set", use_by=p.use_by, frozen=p.frozen)
        if not sum(p.qty for p in parts):
            db.set_have(iid, False)
