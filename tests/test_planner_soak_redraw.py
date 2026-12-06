"""A redraw on a day whose evening before is gone: dishes that needed soaking, and what the
planner may still use when nothing else meets the rules."""

import datetime as dt
from dataclasses import replace

import pytest

from supermealplanner import doctor, tasks
from supermealplanner.db import DB
from supermealplanner.model import Ahead
from supermealplanner.planner import Dish, Session, generate, plans_dir, validate

from .conftest import MONDAY

MONTH_END_WEEK = dt.date(2026, 10, 26)
SATURDAY = dt.date(2026, 10, 31)
SUNDAY = dt.date(2026, 11, 1)


def _rules(data, *, limit=4):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = limit


def _dinner(data, rid, *, months, ingredients, protein="mixed", kind="quick"):
    data.recipes[rid] = data.recipes["crema-legumbre-0"].model_copy(
        update={
            "id": rid,
            "season": months,
            "ingredients": ingredients,
            "protein": protein,
            "kind": kind,
            "tags": ["light"],
        }
    )
    return rid


def _redraw(data, original, today, **options):
    cooked = [
        (session, [original.day(date) for dish in session.dishes for date in dish.eat])
        for session in original.sessions
        if session.date < today
    ]
    return generate(
        data,
        original.start,
        weeks=original.weeks,
        today=today,
        eaten={d.date: d for d in original.days if d.date < today},
        cooked=cooked,
        **options,
    )


def _add_dry_pulse(data):
    pulse = data.recipes["legumbre-0"].ingredients[0]
    data.ingredients["review-dry-pulse"] = data.ingredients[pulse.id].model_copy(
        update={"soak": True}
    )
    return pulse.model_copy(update={"id": "review-dry-pulse"})


def test_fresh_draw_with_today_keeps_its_dinner_rotation(data):
    _rules(data, limit=8)
    dry = _dinner(data, "dry-dinner", months=[10], ingredients=[_add_dry_pulse(data)])
    ratings = {dry: 2}
    undated = generate(data, MONDAY, weeks=1, ratings=ratings)
    assert undated.day(MONDAY).dinner == dry

    dated = generate(data, MONDAY, weeks=1, ratings=ratings, today=MONDAY)

    assert validate(data, dated) == []
    assert dated.day(MONDAY).dinner == undated.day(MONDAY).dinner


def test_redraw_dinner_leaves_the_only_november_recipe_within_its_repeat_limit(data):
    _rules(data, limit=1)
    original = generate(data, MONTH_END_WEEK, weeks=1)
    october_dinners = {d.dinner for d in original.days if d.date < SATURDAY}
    assert len(october_dinners) == 5
    for r in data.recipes.values():
        if "dinner" in r.meals and not r.has("side"):
            r.season = [10] if r.id in october_dinners else [9]

    ready = _dinner(
        data,
        "only-november-dinner",
        months=[10, 11],
        ingredients=data.recipes["pollo-0"].ingredients,
    )
    dry = _dinner(data, "october-dry-dinner", months=[10], ingredients=[_add_dry_pulse(data)])
    witness = replace(
        original,
        days=[
            replace(d, dinner=dry if d.date == SATURDAY else ready) if d.date >= SATURDAY else d
            for d in original.days
        ],
    )
    assert validate(data, witness) == []

    plan = _redraw(data, original, SATURDAY, ratings={ready: -1})

    assert plan.day(SUNDAY).dinner == ready
    assert plan.day(SATURDAY).dinner == dry
    assert validate(data, plan) == []


def test_four_week_redraw_does_not_spend_the_last_november_dinner_in_october(data):
    _rules(data, limit=2)
    data.household.rules.salad_daily = False
    start = SUNDAY - dt.timedelta(days=27)
    original = generate(data, start, weeks=4)
    past = sorted({d.dinner for d in original.days})
    assert len(past) >= 13
    capped = past[:12]
    for r in data.recipes.values():
        if "dinner" in r.meals and not r.has("side"):
            r.season = [10] if r.id in capped else [9]
    ready = _dinner(
        data,
        "only-november-dinner",
        months=[10, 11],
        ingredients=data.recipes["pollo-0"].ingredients,
    )
    dry = _dinner(data, "october-dry-dinner", months=[10], ingredients=[_add_dry_pulse(data)])
    served = [rid for rid in capped for _ in range(2)] + [past[12], ready]
    for day, rid in zip(original.days, served + [dry, ready], strict=True):
        day.dinner = rid
    assert validate(data, original) == []

    plan = _redraw(data, original, SATURDAY, ratings={dry: 2})

    assert plan.day(SUNDAY).dinner == ready
    assert plan.day(SATURDAY).dinner == dry
    assert validate(data, plan) == []


@pytest.mark.parametrize(("kind", "problem"), [("quick", "no_soak"), ("assemble", "no_cook")])
def test_redraw_prefers_ready_fish_when_both_dinners_meet_the_weekly_minimum(
    data, tmp_path, kind, problem
):
    _rules(data)
    for r in data.recipes.values():
        if r.has("fish"):
            r.meals = []
    original = generate(data, MONTH_END_WEEK, weeks=1)
    for r in data.recipes.values():
        if "dinner" in r.meals and not r.has("side"):
            r.season = [10]
    data.household.rules.fish_min = 1
    fish = data.recipes["merluza-cena-0"].ingredients
    dry = _dinner(
        data,
        "dry-fish",
        months=[11],
        ingredients=[*fish, _add_dry_pulse(data)],
        protein="fish",
        kind=kind,
    )
    ready = _dinner(data, "ready-fish", months=[11], ingredients=fish, protein="fish")

    db = DB(tmp_path / "review.db")
    path = plans_dir(data) / f"{original.start}.yaml"
    control = _redraw(data, original, SUNDAY, ratings={ready: 2, dry: -1})
    assert control.day(SUNDAY).dinner == ready
    assert validate(data, control) == []
    control.save(path)
    assert not any(p.kind in {"no_soak", "no_cook"} for p in doctor.problems(data, db, SUNDAY))

    plan = _redraw(data, original, SUNDAY, ratings={dry: 2})
    assert validate(data, plan) == []
    plan.save(path)

    problems = {p.key for p in doctor.problems(data, db, SUNDAY)}
    assert f"{problem}:{dry}:{SUNDAY}" not in problems, (plan.day(SUNDAY).dinner, problems)


@pytest.mark.parametrize("protein", ["fish", "oily-fish"])
def test_sole_soaked_fish_can_still_cover_the_weekly_minimum(data, protein):
    _rules(data)
    for r in data.recipes.values():
        if r.has("fish"):
            r.meals = []
    original = generate(data, MONTH_END_WEEK, weeks=1)
    for r in data.recipes.values():
        if "dinner" in r.meals and not r.has("side"):
            r.season = [10]
    rules = data.household.rules
    rules.fish_min = 1
    rules.oily_fish_min = int(protein == "oily-fish")
    fish = data.recipes["merluza-cena-0"].ingredients
    dry = _dinner(
        data, "only-fish", months=[11], ingredients=[*fish, _add_dry_pulse(data)], protein=protein
    )
    _dinner(data, "ready-dinner", months=[11], ingredients=data.recipes["pollo-0"].ingredients)

    plan = _redraw(data, original, SUNDAY)

    assert plan.day(SUNDAY).dinner == dry
    assert validate(data, plan) == []


def test_soaked_fish_in_a_sunday_monday_pot_can_cover_mondays_week(data):
    _rules(data, limit=8)
    data.household.rules.salad_daily = False
    for r in data.recipes.values():
        if r.has("fish"):
            r.meals = []
    original = generate(data, MONTH_END_WEEK, weeks=2)
    original.day(MONTH_END_WEEK).dinner = "merluza-cena-0"
    monday = SUNDAY + dt.timedelta(days=1)

    # Everything after Monday is already in the freezer, and no dinner can bring fish.
    ready = "pollo-0"
    frozen_days = [d for d in original.days if d.date > monday]
    friday = SATURDAY - dt.timedelta(days=1)
    for d in frozen_days:
        d.lunch, d.lunch_cook = ready, friday
    original.sessions.append(
        Session(friday, dishes=[Dish(ready, friday, [d.date for d in frozen_days])])
    )

    dry = data.recipes["pescado-batch"]
    dry.meals = ["lunch"]
    dry.ingredients.append(_add_dry_pulse(data))
    data.household.rules.fish_min = 1

    pulse = data.ingredients["review-dry-pulse"]
    pulse.soak = False
    control = _redraw(data, original, SATURDAY, ratings={dry.id: 2})
    pulse.soak = True
    assert control.day(monday).lunch == dry.id
    assert control.day(monday).lunch_cook == SATURDAY
    assert validate(data, control) == []

    plan = _redraw(data, original, SATURDAY, ratings={dry.id: 2})

    assert plan.day(monday).lunch == dry.id
    assert validate(data, plan) == []


def test_redraw_dinner_still_requires_a_session_for_ahead_prep(data):
    _rules(data, limit=8)
    original = generate(data, MONDAY, weeks=1)
    needs_session = _dinner(
        data, "needs-session", months=[10], ingredients=data.recipes["pollo-0"].ingredients
    )
    control = _redraw(data, original, MONDAY, ratings={needs_session: 2})
    assert control.day(MONDAY).dinner == needs_session
    data.recipes[needs_session].ahead = [Ahead(step="Cook the chicken.", session=True)]

    plan = _redraw(data, original, MONDAY, ratings={needs_session: 2})

    assert plan.day(MONDAY).dinner != needs_session
    assert validate(data, plan) == []


def _lunch_rules(data, *, limit):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    data.household.batch.avoid_days = []
    data.household.batch.sessions_per_week = 2
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = limit


def _only_batch_lunches(data, seasons):
    for r in data.recipes.values():
        if r.kind == "batch":
            r.meals = ["lunch"] if r.id in seasons else []
            if r.id in seasons:
                r.season = seasons[r.id]


def test_a_redraw_pot_across_a_week_end_still_soaks_what_the_next_week_needs(data):
    start = dt.date(2026, 11, 23)  # Mon Nov 23 -> Sun W1 = Nov 29, Mon W2 = Nov 30, Tue W2 = Dec 1
    sat_w1 = dt.date(2026, 11, 28)
    sun_w1 = dt.date(2026, 11, 29)
    mon_w2 = dt.date(2026, 11, 30)

    _lunch_rules(data, limit=8)
    data.household.rules.legumes_min = 1
    data.household.people[0].avoid_tags_at_dinner.append("legume")
    data.ingredients["garbanzo"].soak = True
    _only_batch_lunches(data, {"legumbre-0": [11], "pollo-0": [11, 12]})
    for r in data.recipes.values():
        if r.kind in ("quick", "assemble") and "dinner" in r.meals:
            r.season = [11, 12]
        if r.kind == "quick":
            r.meals = [m for m in r.meals if m != "lunch"]

    # Build a valid baseline plan before redrawing on Sat Nov 28.
    original = generate(data, start, weeks=2)
    assert validate(data, original) == []

    # Ensure Week 1 (Mon-Fri eaten) already has 1 legume lunch so Week 1 lacks nothing.
    non_legume_dinner = next(
        r.id for r in data.recipes.values() if "dinner" in r.meals and not r.has("legume")
    )
    eaten = {}
    for d in original.days:
        if d.date < sat_w1:
            d.lunch = "legumbre-0" if d.date == start else "pollo-0"
            d.dinner = non_legume_dinner
            eaten[d.date] = d

    # Witness: Sat Nov 28 cooks legumbre-0 for [Sun Nov 29, Mon Nov 30] so Week 2 gets its legume.
    witness = replace(
        original,
        days=[
            eaten[d.date]
            if d.date in eaten
            else (
                replace(d, lunch="legumbre-0", lunch_cook=sat_w1)
                if d.date in (sun_w1, mon_w2)
                else replace(d, lunch="pollo-0")
            )
            for d in original.days
        ],
    )
    assert validate(data, witness) == []

    plan = generate(data, start, weeks=2, today=sat_w1, eaten=eaten)
    assert plan.day(mon_w2).lunch == "legumbre-0"
    assert validate(data, plan) == []


def test_a_redraw_pot_prefers_a_ready_legume_to_one_that_needed_soaking(data, tmp_path):
    _lunch_rules(data, limit=8)
    data.household.rules.legumes_min = 2
    data.household.people[0].avoid_tags_at_dinner.append("legume")
    data.ingredients["garbanzo"].soak = True
    data.ingredients["lenteja"].soak = False

    dry, ready = "legumbre-0", "legumbre-1"
    _only_batch_lunches(data, {dry: [10], ready: [10], "pollo-0": [10]})
    tuesday, wednesday, thursday = (MONDAY + dt.timedelta(days=i) for i in (1, 2, 3))

    original = generate(data, MONDAY, weeks=1)
    non_legume_dinner = next(
        r.id for r in data.recipes.values() if "dinner" in r.meals and not r.has("legume")
    )
    eaten = {}
    for d in original.days:
        if d.date < wednesday:
            d.lunch = "pollo-0"
            d.dinner = non_legume_dinner
            eaten[d.date] = d

    plan = generate(data, MONDAY, weeks=1, today=wednesday, eaten=eaten, ratings={dry: 2})
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    db = DB(tmp_path / "t.db")

    assert validate(data, plan) == []
    assert plan.day(thursday).lunch == ready
    assert not [x for x in tasks.tasks_for(data, db, tuesday, tuesday) if x.kind == "soak"]
    assert not [p for p in doctor.problems(data, db, wednesday) if p.kind == "no_soak"]


def test_a_redraw_dinner_prefers_a_ready_legume_to_one_that_needed_soaking(data, tmp_path):
    _lunch_rules(data, limit=4)
    data.household.rules.legumes_min = 4  # default rule
    start, sunday = dt.date(2026, 10, 26), dt.date(2026, 11, 1)
    dry, ready = "dry-dinner", "ready-dinner"
    data.recipes[dry] = data.recipes["crema-legumbre-0"].model_copy(
        update={"id": dry, "season": [11], "ingredients": data.recipes["legumbre-0"].ingredients}
    )
    data.recipes[ready] = data.recipes["crema-legumbre-1"].model_copy(
        update={"id": ready, "season": [11], "ingredients": data.recipes["pollo-0"].ingredients}
    )
    data.ingredients["garbanzo"].soak = True
    for r in data.recipes.values():
        if r.id not in (dry, ready) and "dinner" in r.meals and not r.has("side"):
            r.season = [10]

    original = generate(data, start, weeks=1)
    non_legume_dinners = [
        r.id
        for r in data.recipes.values()
        if r.id not in (dry, ready)
        and "dinner" in r.meals
        and not r.has("side")
        and not r.has("legume")
    ]
    # Give Mon-Sat only 2 legumes (Mon-Tue lunches) so even after Sunday lunch,
    # Sunday dinner still lacks legumes (< 4).
    eaten = {}
    for idx, d in enumerate(original.days):
        if d.date < sunday:
            d.lunch = "legumbre-0" if idx < 2 else "pollo-0"
            d.dinner = non_legume_dinners[idx % len(non_legume_dinners)]
            if not d.side:
                d.side = "guarnicion-1"
            eaten[d.date] = d

    plan = generate(data, start, weeks=1, today=sunday, eaten=eaten, ratings={dry: 2})
    plan.save(plans_dir(data) / f"{start}.yaml")
    db = DB(tmp_path / "t.db")

    assert validate(data, plan) == []
    assert plan.day(sunday).dinner == ready
    problems = [p.key for p in doctor.problems(data, db, sunday)]
    assert f"no_soak:{dry}:{sunday}" not in problems, (plan.day(sunday).dinner, problems)
