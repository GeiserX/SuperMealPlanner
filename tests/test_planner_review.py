import datetime as dt

import pytest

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

    dishes = [dish for s in plan.sessions for dish in s.dishes]
    assert len(dishes) == 4
    assert dishes[-1].eat == [saturday, sunday]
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


def test_month_boundary_cooks_a_shared_dish_nobody_dislikes_once_not_twice(data):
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

    plan = generate(data, start, weeks=1)

    dishes = [dish for s in plan.sessions for dish in s.dishes]
    assert len(dishes) == 4
    assert dishes[-1].eat == [saturday, sunday]
    assert validate(data, plan) == []
