import datetime as dt

import pytest

from supermealplanner import tasks
from supermealplanner.db import DB
from supermealplanner.planner import (
    Day,
    Dish,
    Session,
    Swap,
    _draft,
    generate,
    plan_for,
    plans_dir,
    repair,
    save_paused,
    validate,
    without,
)
from supermealplanner.portions import servings_on

from .conftest import MONDAY


def test_opening_uses_saturday_when_the_previous_sunday_is_paused(data):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    start = MONDAY + dt.timedelta(weeks=1)
    saturday, sunday = (MONDAY + dt.timedelta(days=i) for i in (5, 6))
    generate(data, MONDAY, weeks=1).save(plans_dir(data) / f"{MONDAY}.yaml")
    save_paused(data, {sunday})
    previous = plan_for(data, sunday)
    assert previous.day(sunday) is None
    visible = generate(data, start, weeks=1, previous=previous, today=MONDAY)
    raw = generate(data, start, weeks=1, previous=plan_for(data, sunday, raw=True), today=MONDAY)
    for plan in (visible, raw):
        assert (plan.sessions[0].date, plan.sessions[0].morning) == (saturday, False)


@pytest.mark.parametrize("freezes", [False, True])
def test_opening_falls_back_to_monday_when_friday_lunches_would_spoil(data, freezes):
    data.household.batch.preferred_days = ["wednesday", "friday"]
    previous = generate(data, MONDAY, weeks=1)
    start = previous.end
    for r in data.recipes.values():
        if r.kind == "batch":
            r.fridge_days = 2
            r.freezes = freezes

    plan = generate(data, start, weeks=1, previous=previous, today=MONDAY)

    opening = (start - dt.timedelta(days=3), False) if freezes else (start, True)
    assert (plan.sessions[0].date, plan.sessions[0].morning) == opening
    assert len(plan.days) == 7
    assert validate(data, plan) == []


def test_missed_batch_waits_until_saturday_morning_when_friday_is_avoided(data):
    batch = data.household.batch
    batch.preferred_days = ["wednesday", "saturday"]
    batch.avoid_days = ["friday"]
    original = generate(data, MONDAY, weeks=1)
    friday, saturday = (MONDAY + dt.timedelta(days=i) for i in (4, 5))
    out = data.recipes["pollo-0"].model_copy(update={"id": "eat-out", "tags": ["out"]})
    data.recipes[out.id] = out

    plan = generate(
        data,
        MONDAY,
        weeks=1,
        today=friday,
        busy={saturday: ["Afternoon appointment"]},
        eaten={d.date: d for d in original.days if d.date < friday},
        out_days={friday: Day(friday, "", out.id, friday, "", "")},
    )

    assert plan.day(friday).lunch == out.id
    assert plan.day(saturday).lunch_cook == saturday
    assert not any(s.date == friday for s in plan.sessions)
    morning = next(s for s in plan.sessions if s.date == saturday)
    assert morning.morning and not morning.busy
    assert validate(data, plan) == []


@pytest.fixture
def fish_or_salad(data):
    rules = data.household.rules
    rules.legumes_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 99
    rules.salad_daily = False
    fish, salad = "merluza-cena-0", "ensalada-0"
    for r in data.recipes.values():
        if "dinner" in r.meals and r.id not in (fish, salad):
            r.meals.remove("dinner")
    return fish, salad


def test_dinner_selection_credits_monday_lunch_from_a_sunday_and_monday_pot(data, fish_or_salad):
    _, salad = fish_or_salad
    data.household.rules.fish_min = 1
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    saturday, sunday, monday = (MONDAY + dt.timedelta(days=i) for i in (5, 6, 7))
    eaten = {d: Day(d, "", "pollo-0", d, "ensalada-1", "") for d in (saturday, sunday)}
    eaten[sunday].lunch = "pescado-batch"
    eaten[sunday].lunch_cook = saturday
    monday_lunch = Day(monday, "", "pescado-batch", saturday, salad, "")
    session = Session(saturday, dishes=[Dish("pescado-batch", saturday, [sunday, monday])])

    plan = _draft(
        data,
        MONDAY,
        2,
        {},
        None,
        0,
        {salad: 2},
        set(),
        set(),
        monday,
        [(session, [eaten[sunday], monday_lunch])],
        eaten,
    )

    assert plan.day(monday).lunch == "pescado-batch"
    assert plan.day(monday).dinner == salad


def test_month_boundary_uses_one_shared_dish_to_stay_within_repeat_limit(data):
    start = dt.date(2026, 10, 26)
    saturday, sunday = dt.date(2026, 10, 31), dt.date(2026, 11, 1)
    data.household.batch.preferred_days = ["wednesday", "friday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 4
    for r in data.recipes.values():
        if r.kind == "batch":
            r.meals = []
    shared = data.recipes["pollo-0"]
    shared.meals = ["lunch"]
    shared.season = [10, 11]

    plan = generate(data, start, weeks=1, ratings={shared.id: -1})

    assert [dish.eat for dish in plan.sessions[-1].dishes] == [[saturday, sunday]]
    assert validate(data, plan) == []


def test_month_boundary_splits_when_the_shared_dish_has_reached_the_repeat_limit(data):
    start = dt.date(2026, 10, 26)
    saturday, sunday = dt.date(2026, 10, 31), dt.date(2026, 11, 1)
    data.household.batch.preferred_days = ["wednesday", "friday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 1
    for r in data.recipes.values():
        if r.kind == "batch":
            r.season = [10]
    shared, november = "pollo-0", "pollo-2"
    data.recipes[shared].season = [10, 11]
    data.recipes[november].season = [11]

    plan = generate(data, start, weeks=1, ratings={shared: 2})

    assert plan.day(start).lunch == shared
    assert plan.day(saturday).lunch not in (shared, november)
    assert plan.day(sunday).lunch == november
    assert validate(data, plan) == []


def test_repair_removes_automatic_side_and_swaps_after_a_main_gains_salad(data):
    plan = generate(data, MONDAY, weeks=1)
    automatic, manual = [d for d in plan.days if d.auto_side][:2]
    manual.auto_side = None
    manual_side = manual.side
    swap = Swap(meal="side", out="lechuga", use="tomate")
    for day in (automatic, manual):
        day.swaps.append(swap)
        data.recipes[day.dinner].tags.append("salad")
    path = plans_dir(data) / f"{MONDAY}.yaml"
    plan.save(path)
    plan = plan_for(data, MONDAY, raw=True)

    changed, _ = repair(data, plan, MONDAY)

    assert changed >= 1
    day = plan.day(automatic.date)
    assert (day.side, day.auto_side, day.swaps) == (None, None, [])
    day = plan.day(manual.date)
    assert (day.side, day.auto_side, day.swaps) == (manual_side, None, [swap])


def test_weekly_validation_credits_an_out_fish_main_once(data, fish_or_salad):
    fish, salad = fish_or_salad
    plan = generate(data, MONDAY, weeks=1)
    out = data.recipes[fish].model_copy(update={"id": "eat-out", "tags": ["out", "fish"]})
    data.recipes[out.id] = out
    for day in plan.days:
        day.lunch, day.dinner = "pollo-0", salad
    plan.days[0].dinner = out.id
    plan.days[1].dinner = fish
    data.household.rules.fish_min = 3

    assert validate(data, plan, repeats=False) == ["week 1: fish 1 < 2"]


def test_dinner_selection_credits_an_out_fish_lunch_once(data, fish_or_salad):
    fish, salad = fish_or_salad
    data.household.rules.fish_min = 2
    out = data.recipes[fish].model_copy(update={"id": "eat-out", "tags": ["out", "fish"]})
    data.recipes[out.id] = out

    plan = _draft(
        data,
        MONDAY,
        1,
        {},
        None,
        0,
        {salad: 2},
        set(),
        set(),
        None,
        [],
        out_days={MONDAY: Day(MONDAY, "", out.id, MONDAY, "", "")},
    )

    assert plan.day(MONDAY).lunch == out.id
    assert plan.day(MONDAY).dinner == fish


def test_month_boundary_splits_when_the_first_day_has_a_dish_cooked_this_week(data):
    start = dt.date(2026, 10, 26)
    saturday, sunday = dt.date(2026, 10, 31), dt.date(2026, 11, 1)
    data.household.batch.preferred_days = ["wednesday", "friday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 4
    for r in data.recipes.values():
        if r.kind == "batch":
            r.meals = []
    shared, oct_dish, nov_dish = "pollo-0", "pollo-1", "pollo-2"
    data.recipes[shared].meals = ["lunch"]
    data.recipes[shared].season = [10, 11]
    data.recipes[oct_dish].meals = ["lunch"]
    data.recipes[oct_dish].season = [10]
    data.recipes[nov_dish].meals = ["lunch"]
    data.recipes[nov_dish].season = [11]

    plan = generate(data, start, weeks=1, ratings={shared: -1})

    assert plan.day(saturday).lunch == oct_dish
    assert plan.day(sunday).lunch == nov_dish
    assert validate(data, plan) == []


def test_month_boundary_splits_when_only_the_second_day_has_a_dish_nobody_dislikes(data):
    start = dt.date(2026, 10, 26)
    saturday, sunday = dt.date(2026, 10, 31), dt.date(2026, 11, 1)
    data.household.batch.preferred_days = ["wednesday", "friday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 4
    for r in data.recipes.values():
        if r.kind == "batch":
            r.meals = []
    shared, nov_dish = "pollo-0", "pollo-2"
    data.recipes[shared].meals = ["lunch"]
    data.recipes[shared].season = [10, 11]
    data.recipes[nov_dish].meals = ["lunch"]
    data.recipes[nov_dish].season = [11]

    plan = generate(data, start, weeks=1, ratings={shared: -1, nov_dish: 2})

    assert plan.day(saturday).lunch == shared
    assert plan.day(sunday).lunch == nov_dish
    assert validate(data, plan) == []


def test_missed_batch_cooks_that_morning_when_the_redraw_day_is_avoided(data):
    batch = data.household.batch
    batch.preferred_days = ["wednesday", "saturday"]
    batch.avoid_days = ["friday"]
    original = generate(data, MONDAY, weeks=1)
    friday = MONDAY + dt.timedelta(days=4)

    plan = generate(
        data,
        MONDAY,
        weeks=1,
        today=friday,
        eaten={d.date: d for d in original.days if d.date < friday},
    )

    assert plan.day(friday).lunch_cook == friday
    assert validate(data, plan) == []


def test_missed_batch_skips_a_paused_day_that_would_move_the_cook_onto_an_avoided_day(data):
    batch = data.household.batch
    batch.preferred_days = ["wednesday", "saturday"]
    batch.avoid_days = ["friday"]
    original = generate(data, MONDAY, weeks=1)
    thursday, friday, saturday = (MONDAY + dt.timedelta(days=i) for i in (3, 4, 5))
    out = data.recipes["pollo-0"].model_copy(update={"id": "eat-out", "tags": ["out"]})
    data.recipes[out.id] = out

    plan = generate(
        data,
        MONDAY,
        weeks=1,
        today=thursday,
        paused={thursday},
        eaten={d.date: d for d in original.days if d.date < thursday},
        out_days={
            thursday: Day(thursday, "", out.id, thursday, "", ""),
            friday: Day(friday, "", out.id, friday, "", ""),
        },
    )

    visible = without(plan, {thursday})
    assert not any(s.date == friday for s in visible.sessions)
    assert visible.day(saturday).lunch_cook == saturday
    assert validate(data, visible) == []


def test_repair_keeps_the_automatic_side_of_a_day_already_eaten(data):
    plan = generate(data, MONDAY, weeks=1)
    past = next(d for d in plan.days if d.auto_side and d.date == MONDAY)
    swap = Swap(meal="side", out="lechuga", use="tomate")
    past.swaps.append(swap)
    old_side = past.side
    data.recipes[past.dinner].tags.append("salad")
    path = plans_dir(data) / f"{MONDAY}.yaml"
    plan.save(path)
    plan = plan_for(data, MONDAY, raw=True)

    today = MONDAY + dt.timedelta(days=3)
    repair(data, plan, today)

    day = plan.day(past.date)
    assert day.side == old_side
    assert day.auto_side == old_side
    assert day.swaps == [swap]


def test_month_boundary_cooks_one_pot_of_a_shared_dish_nobody_dislikes(data):
    start = dt.date(2026, 10, 26)
    saturday, sunday = dt.date(2026, 10, 31), dt.date(2026, 11, 1)
    data.household.batch.preferred_days = ["wednesday", "friday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 4
    for r in data.recipes.values():
        if r.kind == "batch":
            r.meals = []
    for rid in ("pollo-0", "pollo-1"):
        data.recipes[rid].meals = ["lunch"]
        data.recipes[rid].season = [10, 11]

    for seed in range(10):
        plan = generate(data, start, weeks=1, seed=seed)
        assert [dish.eat for dish in plan.sessions[-1].dishes] == [[saturday, sunday]], seed
        assert validate(data, plan) == []


def _batch_rules(data, preferred, avoid=(), limit=4):
    data.household.batch.preferred_days = list(preferred)
    data.household.batch.avoid_days = list(avoid)
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = limit


def _only_batch_lunches(data, seasons):
    for r in data.recipes.values():
        if r.kind == "batch":
            r.meals = ["lunch"] if r.id in seasons else []
            if r.id in seasons:
                r.season = seasons[r.id]


def _redraw(data, original, today, **options):
    eaten = {d.date: d for d in original.days if d.date < today}
    return generate(data, MONDAY, weeks=1, today=today, eaten=eaten, **options)


def test_a_month_split_keeps_a_dish_at_the_repeat_limit_out_of_both_halves(data):
    _batch_rules(data, ["wednesday", "friday"], limit=2)
    capped, disliked, november = "pollo-0", "pollo-1", "pollo-2"
    _only_batch_lunches(data, {capped: [10, 11], disliked: [10, 11], november: [11]})

    plan = generate(data, dt.date(2026, 10, 26), weeks=1, ratings={disliked: -1})

    assert plan.day(dt.date(2026, 10, 31)).lunch == disliked
    assert validate(data, plan) == []


def test_a_session_cooks_one_pot_when_two_of_its_lunches_get_the_same_dish(data, tmp_path):
    start = dt.date(2026, 10, 26)
    _batch_rules(data, ["wednesday", "friday"], limit=6)
    shared = "pollo-0"
    _only_batch_lunches(data, {shared: [10, 11]})
    data.ingredients["garbanzo"].soak = True
    data.recipes[shared].ingredients.append(data.recipes["legumbre-0"].ingredients[0])

    plan = generate(data, start, weeks=1)
    plan.save(plans_dir(data) / f"{start}.yaml")
    eve = start - dt.timedelta(days=1)
    soaks = [x.key for x in tasks.tasks_for(data, DB(tmp_path / "t.db"), eve, eve)]

    assert [[x.recipe for x in s.dishes] for s in plan.sessions] == [[shared]] * 3
    assert plan.sessions[0].dishes[0].eat == [start + dt.timedelta(days=i) for i in range(3)]
    assert soaks.count(f"soak:{start}:{shared}:garbanzo") == 1, soaks
    assert validate(data, plan) == []


def test_a_redraw_never_cooks_today_a_dish_that_needed_soaking_last_night(data, tmp_path):
    _batch_rules(data, ["wednesday", "saturday"], ["friday"], limit=8)
    thursday, friday = MONDAY + dt.timedelta(days=3), MONDAY + dt.timedelta(days=4)
    dry, ready = "legumbre-0", "pollo-1"
    data.ingredients["garbanzo"].soak = True
    original = generate(data, MONDAY, weeks=1)
    db = DB(tmp_path / "t.db")
    path = plans_dir(data) / f"{MONDAY}.yaml"
    original.save(path)
    assert not [x for x in tasks.tasks_for(data, db, thursday, thursday) if x.kind == "soak"]
    _only_batch_lunches(data, {dry: [10], ready: [10]})

    plan = _redraw(data, original, friday, ratings={dry: 2})
    plan.save(path)

    assert validate(data, plan) == []
    assert not [x.key for x in tasks.tasks_for(data, db, thursday, thursday) if x.kind == "soak"]
    assert plan.day(friday).lunch == ready


def test_the_morning_fallback_shops_and_defrosts_for_its_own_cook_day(data, tmp_path):
    _batch_rules(data, ["wednesday", "saturday"], ["friday"])
    friday, saturday = MONDAY + dt.timedelta(days=4), MONDAY + dt.timedelta(days=5)
    original = generate(data, MONDAY, weeks=1)
    for r in data.recipes.values():
        if r.kind == "batch":
            r.fridge_days = 0
            r.freezes = True
    plan = _redraw(data, original, friday, busy={friday: ["Afternoon appointment"]})
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    db = DB(tmp_path / "t.db")
    cook = next(s for s in plan.sessions if s.date == friday)

    assert cook.morning and not cook.busy
    assert plan.day(friday).storage(data) == "fresh"
    assert plan.day(saturday).storage(data) == "freezer"
    assert plan.day(saturday).lunch == plan.day(friday).lunch
    assert plan.day(friday).lunch in servings_on(data, db, plan, {friday})
    assert plan.day(friday).lunch not in servings_on(data, db, plan, {saturday})
    assert any(
        x.kind == "defrost" and x.eat == saturday for x in tasks.tasks_for(data, db, friday, friday)
    )
    assert validate(data, plan) == []


def test_repair_drops_the_automatic_side_from_today_on_and_keeps_manual_sides(data):
    _batch_rules(data, ["wednesday", "saturday"])
    plan = generate(data, MONDAY, weeks=1)
    past, current, future, manual = plan.days[:4]
    dinner, side = "merluza-cena-0", "guarnicion-0"
    swap = Swap(meal="side", out="lechuga", use="tomate")
    for day in (past, current, future, manual):
        day.dinner, day.side, day.swaps = dinner, side, [swap]
        day.auto_side = side if day is not manual else None
    data.recipes[dinner].tags.append("salad")
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    plan = plan_for(data, MONDAY, raw=True)

    repair(data, plan, current.date)

    assert (plan.day(past.date).side, plan.day(past.date).auto_side) == (side, side)
    assert plan.day(past.date).swaps == [swap]
    for date in (current.date, future.date):
        day = plan.day(date)
        assert (day.side, day.auto_side, day.swaps) == (None, None, [])
    assert (plan.day(manual.date).side, plan.day(manual.date).swaps) == (side, [swap])


def test_a_paused_redraw_day_never_moves_a_missed_batch_onto_an_avoided_afternoon(data, tmp_path):
    _batch_rules(data, ["wednesday", "saturday"], ["thursday", "friday"])
    thursday, friday, saturday = (MONDAY + dt.timedelta(days=i) for i in (3, 4, 5))
    original = generate(data, MONDAY, weeks=1)

    plan = _redraw(
        data, original, thursday, paused={thursday}, busy={friday: ["Afternoon appointment"]}
    )
    visible = without(plan, {thursday})
    save_paused(data, {thursday})
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    db = DB(tmp_path / "t.db")

    assert validate(data, plan) == [] and validate(data, visible) == []
    assert [(s.date, s.morning) for s in visible.sessions if s.date < saturday] == [(friday, True)]
    keys = [x.key for x in tasks.tasks_for(data, db, friday, saturday)]
    assert tasks.session_key(friday, False) not in keys, keys


def test_a_paused_redraw_day_cooks_the_first_lunch_back_that_morning(data):
    _batch_rules(data, ["wednesday", "saturday"], ["friday"])
    thursday, friday, saturday = (MONDAY + dt.timedelta(days=i) for i in (3, 4, 5))
    original = generate(data, MONDAY, weeks=1)
    out = data.recipes["pollo-0"].model_copy(update={"id": "eat-out", "tags": ["out"]})
    data.recipes[out.id] = out

    plan = _redraw(
        data,
        original,
        thursday,
        paused={thursday},
        out_days={friday: Day(friday, "", out.id, friday, "", "")},
    )
    visible = without(plan, {thursday})

    assert not any(s.date == friday for s in visible.sessions)
    assert visible.day(saturday).lunch_cook == saturday
    assert validate(data, plan) == [] and validate(data, visible) == []


def test_a_redraw_day_pot_still_soaks_a_legume_the_week_needs(data):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    rules = data.household.rules
    rules.legumes_min, rules.fish_min, rules.oily_fish_min = 2, 0, 0
    data.household.people[0].avoid_tags_at_dinner.append("legume")
    data.ingredients["garbanzo"].soak = data.ingredients["lenteja"].soak = True
    wednesday = MONDAY + dt.timedelta(days=2)
    original = generate(data, MONDAY, weeks=1)
    dinner = next(
        r.id for r in data.recipes.values() if "dinner" in r.meals and not r.has("legume")
    )
    eaten = {}
    for d in original.days:
        if d.date < wednesday:
            d.lunch, d.dinner = "pollo-0", dinner
            eaten[d.date] = d

    plan = generate(data, MONDAY, weeks=1, today=wednesday, eaten=eaten)

    assert validate(data, plan) == []


def test_a_redraw_day_pot_soaks_rather_than_pass_the_repeat_limit(data):
    _batch_rules(data, ["wednesday", "saturday"], ["friday"], limit=1)
    tuesday, friday, sunday = (MONDAY + dt.timedelta(days=i) for i in (1, 4, 6))
    original = generate(data, MONDAY, weeks=1)
    out = data.recipes["pollo-0"].model_copy(update={"id": "eat-out", "tags": ["out"]})
    data.recipes[out.id] = out
    data.ingredients["garbanzo"].soak = True
    _only_batch_lunches(data, {"pollo-0": [10], "legumbre-0": [10]})
    for r in data.recipes.values():
        if r.kind == "quick":
            r.meals = [m for m in r.meals if m != "lunch"]
    opening = next(s for s in original.sessions if s.date == MONDAY)
    opening.dishes = [Dish(recipe="pollo-0", cook=MONDAY, eat=[MONDAY, tuesday])]
    eaten = {d.date: d for d in original.days if d.date < friday}
    for d in eaten.values():
        d.lunch, d.lunch_cook = "pollo-0", MONDAY

    plan = generate(
        data,
        MONDAY,
        weeks=1,
        today=friday,
        cooked=[(opening, [eaten[MONDAY], eaten[tuesday]])],
        eaten=eaten,
        out_days={sunday: Day(sunday, "", out.id, sunday, "", "")},
    )

    assert plan.day(friday).lunch == "legumbre-0"
    assert validate(data, plan) == []


def test_a_second_lunch_joins_its_sessions_pot_before_a_disliked_dish(data):
    start = dt.date(2026, 10, 26)
    saturday, sunday = dt.date(2026, 10, 31), dt.date(2026, 11, 1)
    _batch_rules(data, ["wednesday", "friday"], limit=2)
    shared, disliked = "pollo-0", "pollo-2"
    _only_batch_lunches(
        data, {shared: [10, 11], "pollo-1": [10], "pescado-batch": [10], disliked: [10, 11]}
    )

    for seed in range(40):
        plan = generate(data, start, weeks=1, seed=seed, ratings={disliked: -1})
        assert validate(data, plan) == []
        pair = (plan.day(saturday).lunch, plan.day(sunday).lunch)
        assert pair != (shared, disliked), seed


def test_a_pot_shared_by_two_lunches_counts_as_one_cook(data):
    _batch_rules(data, ["wednesday", "friday"], limit=3)
    neutral, disliked, november = "pollo-0", "pollo-1", "pollo-2"
    _only_batch_lunches(data, {neutral: [10, 11], disliked: [10, 11], november: [11]})

    plan = generate(data, dt.date(2026, 10, 26), weeks=1, ratings={disliked: -1})

    assert plan.sessions[0].dishes[0].eat == [dt.date(2026, 10, 26 + i) for i in range(3)]
    assert plan.day(dt.date(2026, 10, 31)).lunch == neutral
    assert validate(data, plan) == []


def test_a_redraw_never_serves_tonight_a_dinner_that_needed_soaking_last_night(data):
    _batch_rules(data, ["wednesday", "saturday"])
    start, sunday = dt.date(2026, 10, 26), dt.date(2026, 11, 1)
    original = generate(data, start, weeks=1)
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
    eaten = {d.date: d for d in original.days if d.date < sunday}

    plan = generate(data, start, weeks=1, today=sunday, eaten=eaten, ratings={dry: 2})

    assert plan.day(sunday).dinner == ready
    assert validate(data, plan) == []
