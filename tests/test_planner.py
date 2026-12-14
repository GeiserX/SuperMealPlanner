import datetime as dt

import pytest

from supermealplanner import menu
from supermealplanner.db import DB
from supermealplanner.doctor import problems
from supermealplanner.model import Ahead, DataError, load
from supermealplanner.planner import (
    Day,
    Dish,
    Plan,
    Session,
    ahead_session_dates,
    generate,
    load_plan,
    plans_dir,
    repair,
    validate,
)

from .conftest import MONDAY


def test_load_counts(data):
    assert len(data.household.people) == 2
    assert "legumbre-0" in data.recipes


def test_unknown_ingredient_fails(data_dir):
    p = data_dir / "recipes" / "legumbre-0.yaml"
    p.write_text(p.read_text().replace("garbanzo", "no-existe"))
    with pytest.raises(DataError, match="unknown ingredient no-existe"):
        load(data_dir)


def test_plan_is_valid_and_complete(data):
    plan = generate(data, MONDAY, 4)
    assert validate(data, plan) == []
    assert len(plan.days) == 28
    assert all(d.lunch and d.dinner and d.breakfast and d.snack for d in plan.days)


def test_plan_is_deterministic(data):
    a = generate(data, MONDAY, 4).to_dict()
    b = generate(data, MONDAY, 4).to_dict()
    assert a == b


@pytest.mark.parametrize("shared_recipe", [False, True])
def test_draw_uses_season_of_every_batch_lunch_serving(data, shared_recipe):
    start = dt.date(2026, 10, 26)
    saturday = dt.date(2026, 10, 31)
    sunday = dt.date(2026, 11, 1)
    data.household.batch.preferred_days = ["wednesday", "friday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    for r in data.recipes.values():
        if "lunch" in r.meals and r.kind == "batch":
            r.season = [10]
    data.recipes["pollo-2"].season = [10, 11] if shared_recipe else [11]
    # Prefer other October dishes before the pair so the shared recipe passes the variety filter.
    ratings = {rid: 2 for rid in data.recipes if rid != "pollo-2"}

    plan = generate(data, start, weeks=1, ratings=ratings)

    for d in plan.days:
        assert data.recipes[d.lunch].in_season(d.date.month), (d.date, d.lunch)
    assert plan.day(sunday).lunch_cook == plan.day(saturday).lunch_cook
    assert (plan.day(sunday).lunch == plan.day(saturday).lunch) == shared_recipe


def test_plan_roundtrips_yaml(data, tmp_path):
    from supermealplanner.planner import load_plan

    plan = generate(data, MONDAY, 4)
    plan.save(tmp_path / "p.yaml")
    assert load_plan(tmp_path / "p.yaml").to_dict() == plan.to_dict()


def test_avoided_ingredients_and_dinner_tags(data):
    plan = generate(data, MONDAY, 4)
    used = {getattr(d, m) for d in plan.days for m in ("lunch", "dinner", "side")}
    assert "espinacas-con-garbanzos" not in used
    assert not {d.dinner for d in plan.days} & {"gazpacho", "fritura"}


def _add_recipe(data_dir, r):
    import yaml

    (data_dir / "recipes" / f"{r['id']}.yaml").write_text(yaml.safe_dump(r, allow_unicode=True))


def test_breakfast_and_snack_rotation_skips_avoided_ingredients(data_dir, caplog):
    from .conftest import recipe

    spinach = [{"id": "espinaca", "qty": 50}, {"id": "egg", "qty": 2}]
    _add_recipe(data_dir, recipe("desayuno-verde", ["breakfast"], "fixed", "egg", [], spinach))
    _add_recipe(data_dir, recipe("merienda-verde", ["snack"], "fixed", "egg", [], spinach))
    data = load(data_dir)
    with caplog.at_level("WARNING", logger="supermealplanner.planner"):
        plan = generate(data, MONDAY, 4)
    assert validate(data, plan) == []
    assert "desayuno-verde" not in {d.breakfast for d in plan.days}
    assert "merienda-verde" not in {d.snack for d in plan.days}
    assert all(d.breakfast and d.snack for d in plan.days)
    assert "fixed breakfast desayuno-verde uses avoided espinaca" in caplog.text
    assert "fixed snack merienda-verde uses avoided espinaca" in caplog.text


def test_only_fixed_snack_with_avoided_ingredient_still_plans(data_dir, caplog):
    p = data_dir / "recipes" / "merienda-a.yaml"
    p.write_text(p.read_text().replace("id: yogur", "id: espinaca"))
    data = load(data_dir)
    with caplog.at_level("WARNING", logger="supermealplanner.planner"):
        plan = generate(data, MONDAY, 4)
    assert validate(data, plan) == []
    assert "merienda-a" not in {d.snack for d in plan.days}
    assert {d.snack for d in plan.days if d.date.weekday() == 5} == {"treat"}
    assert "fixed snack merienda-a uses avoided espinaca" in caplog.text


def test_fixed_meals_and_sides_follow_the_serving_month(data, caplog):
    data.recipes["merienda-b"] = data.recipes["merienda-a"].model_copy(update={"id": "merienda-b"})
    data.recipes["treat-b"] = data.recipes["treat"].model_copy(update={"id": "treat-b"})
    recipes_by_month = {
        10: ("desayuno-a", "merienda-a", "treat", "guarnicion-0"),
        11: ("desayuno-b", "merienda-b", "treat-b", "guarnicion-1"),
    }
    for month, recipes in recipes_by_month.items():
        for rid in recipes:
            data.recipes[rid].season = [month]

    plan = generate(data, MONDAY, 4)
    for day in plan.days:
        breakfast, snack, treat, side = recipes_by_month[day.date.month]
        assert day.breakfast == breakfast, day.date
        assert day.snack == (treat if day.date.weekday() == 5 else snack), day.date
        if day.side:
            assert day.side == side, day.date
    assert {d.side for d in plan.days if d.side} == {"guarnicion-0", "guarnicion-1"}
    assert plan == generate(data, MONDAY, 4)
    assert not caplog.records

    for rid in recipes_by_month[11]:
        data.recipes[rid].season = [10]

    plan = generate(data, MONDAY, 4)
    november = [d for d in plan.days if d.date.month == 11]
    assert all(d.breakfast and d.snack for d in november)
    assert any(d.side for d in november)
    for meal in ("breakfast", "snack", "treat", "side salad"):
        assert f"no eligible {meal} recipes in season for month 11" in caplog.text


@pytest.mark.parametrize("ready_candidate", [False, True])
def test_fixed_meals_prefer_ready_recipes_and_keep_the_rotation_as_a_fallback(
    data, ready_candidate
):
    prep = [Ahead(step="Roast a pepper.", session=True)]
    for rid in ("desayuno-a", "merienda-a"):
        recipe = data.recipes[rid]
        recipe.ahead = prep
        recipe.season = [MONDAY.month]
        other = rid.removesuffix("-a") + "-b"
        data.recipes[other] = recipe.model_copy(
            update={"id": other, "season": [11], "ahead": [] if ready_candidate else prep}
        )

    plan = generate(data, MONDAY, 1)
    suffix = "b" if ready_candidate else "a"
    first = plan.day(MONDAY)
    assert (first.breakfast, first.snack) == (f"desayuno-{suffix}", f"merienda-{suffix}")

    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    db = DB(data.state / "supermealplanner.db")
    late = {
        p.key
        for p in problems(data, db, MONDAY)
        if p.kind == "prep_late" and p.args["date"] == MONDAY
    }
    assert late == (
        set()
        if ready_candidate
        else {f"prep_late:{rid}:{MONDAY}" for rid in (first.breakfast, first.snack)}
    )


def test_a_ready_snack_takes_the_place_of_a_treat_without_a_prep_session(data):
    data.household.batch.preferred_days = ["monday", "sunday"]
    data.recipes["treat"].ahead = [Ahead(step="Roast a pepper.", session=True)]
    plan = generate(data, MONDAY, 1)
    assert plan.day(MONDAY + dt.timedelta(days=5)).snack == "merienda-a"


def test_session_prep_uses_only_recent_sessions_before_the_meal(data):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 14
    previous = generate(data, MONDAY, 1)

    fallback = "ensalada-0"
    for r in data.recipes.values():
        if "dinner" in r.meals and r.id != fallback:
            r.ahead = [Ahead(step="Roast a pepper.", session=True)]

    start = previous.end
    ratings = {fallback: -1}  # only relax ratings when the other dinners cannot be drawn
    first_plan = generate(data, start, 2, ratings=ratings)
    assert first_plan.day(start).dinner == fallback

    plan = generate(data, start, 2, previous=previous, ratings=ratings)
    assert plan.day(start).dinner != fallback  # the previous Saturday counts
    wednesday = start + dt.timedelta(days=9)
    assert plan.day(wednesday).dinner == fallback  # the same day is too late, Saturday too old
    session_dates = {s.date for s in previous.sessions + plan.sessions}
    for day in plan.days:
        if day.dinner != fallback:
            assert any(1 <= (day.date - s).days <= 3 for s in session_dates), day.date


def test_repair_gives_session_prep_only_to_days_after_a_session(data, tmp_path):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 14
    ready = {"ensalada-0", "merluza-cena-0"}  # need nothing from a session
    for r in data.recipes.values():
        if "dinner" in r.meals and r.id not in ready:
            r.ahead = [Ahead(step="Roast a pepper.", session=True)]
    plan = generate(data, MONDAY, 2, ratings={"merluza-cena-0": -1})
    gone = [d.date for d in plan.days if d.dinner == "ensalada-0"]
    assert gone  # drawn on a day no session comes before
    # the other salads keep its protein but need a session, so they may not take its place there
    path = plans_dir(data) / f"{MONDAY}.yaml"
    plan.save(path)

    changed, _ = repair(data, plan, MONDAY, retired={("ensalada-0", "dinner")})
    assert changed == len(gone)
    plan.save(path)
    sessions = {s.date for s in plan.sessions}
    for day in plan.days:
        assert day.dinner != "ensalada-0", day.date
        if any(step.session for step in data.recipes[day.dinner].ahead):
            assert sessions.intersection(ahead_session_dates(day.date)), (day.date, day.dinner)
    # the consistency check reads the sessions the same way: nothing it calls late
    late = [p.text for p in problems(data, DB(tmp_path / "d.db"), MONDAY) if p.kind == "prep_late"]
    assert not late


def test_repair_counts_only_sessions_the_check_counts(data, tmp_path):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 14
    for r in data.recipes.values():
        if "dinner" in r.meals and r.id not in ("ensalada-0", "merluza-cena-0"):
            r.ahead = [Ahead(step="Roast a pepper.", session=True)]
    old = generate(data, MONDAY, 2)
    saturday, sunday, monday = (MONDAY + dt.timedelta(days=i) for i in (5, 6, 7))
    # Sunday's lunch is cooked that day, so the Saturday session cooks only for next week
    session = next(s for s in old.sessions if s.date == saturday and not s.morning)
    for x in session.dishes:
        x.eat = [e for e in x.eat if e != sunday]
    session.dishes = [x for x in session.dishes if x.eat]
    assert session.dishes
    old.day(sunday).lunch_cook = sunday
    old.day(sunday).dinner = "ensalada-0"
    old.save(plans_dir(data) / f"{MONDAY}.yaml")
    # a newer plan takes those days over, so the Saturday session is gone
    generate(data, monday, 2, previous=old).save(plans_dir(data) / f"{monday}.yaml")

    repair(data, old, MONDAY, retired={("ensalada-0", "dinner")})
    assert old.day(sunday).dinner == "merluza-cena-0"


def test_a_side_salad_taken_out_of_lunch_leaves_the_planned_days(data):
    plan = generate(data, MONDAY, 2)
    side = next(d.side for d in plan.days if d.side)
    repair(data, plan, MONDAY, retired={(side, "lunch")})
    assert side not in {d.side for d in plan.days}


def test_a_side_salad_with_no_substitute_goes(data):
    plan = generate(data, MONDAY, 2)
    side = next(d.side for d in plan.days if d.side)
    for r in data.recipes.values():
        if r.has("side") and r.id != side:
            r.season = [1]  # no other side salad in October
    had = [d.date for d in plan.days if d.side == side]
    changed, _ = repair(data, plan, MONDAY, retired={(side, "lunch")})
    assert changed == len(had)
    assert all(plan.day(x).side is None for x in had)


@pytest.mark.parametrize("manual_side", [False, True])
def test_repair_drops_the_side_when_the_new_dinner_is_a_salad(data, manual_side):
    plan = generate(data, MONDAY)
    date = next(d.date for d in plan.days if d.side and d.dinner == "merluza-cena-0")
    side = plan.day(date).side
    path = plans_dir(data) / f"{MONDAY}.yaml"
    plan.save(path)
    if manual_side:
        menu.apply(data, [menu.Op("set", {"date": date, "meal": "side", "recipe": side})], MONDAY)
    plan = load_plan(path)

    for r in data.recipes.values():
        if "dinner" in r.meals and not r.has("salad"):
            r.season = [1]
    repair(data, plan, MONDAY, retired={("merluza-cena-0", "dinner")})

    day = plan.day(date)
    assert data.recipes[day.dinner].has("salad")
    assert day.side == (side if manual_side else None)


@pytest.mark.parametrize("straddles_month", [False, True])
def test_repair_uses_the_lunch_eat_month_at_a_month_boundary(data, straddles_month):
    cook = dt.date(2026, 10, 31)
    november = dt.date(2026, 11, 1)
    dates = [cook, november] if straddles_month else [november]
    days = [Day(d, "", "pollo-0", cook, "", "") for d in dates]
    session = Session(cook, morning=straddles_month, dishes=[Dish("pollo-0", cook, dates)])
    plan = Plan(cook - dt.timedelta(days=5), 1, 0, days, [session])
    for r in data.recipes.values():
        if "lunch" in r.meals:
            r.season = [1]
    data.recipes["pollo-1"].season = [10]
    data.recipes["pollo-2"].season = [11]

    repair(data, plan, cook, retired={("pollo-0", "lunch")})

    expected = {november: "pollo-2"}
    if straddles_month:
        expected[cook] = "pollo-1"
    assert {d.date: d.lunch for d in plan.days} == expected
    assert {e: x.recipe for x in session.dishes for e in x.eat} == expected
    assert {x.cook for x in session.dishes} == {cook}


def test_weekly_minimums(data):
    plan = generate(data, MONDAY, 4)
    for w in range(4):
        week = plan.days[7 * w : 7 * w + 7]
        legumes = sum(
            data.recipes[d.lunch].has("legume") + data.recipes[d.dinner].has("legume") for d in week
        )
        oily = sum(
            data.recipes[d.lunch].has("oily-fish") + data.recipes[d.dinner].has("oily-fish")
            for d in week
        )
        assert legumes >= 4 and oily >= 2


def test_salad_every_day(data):
    plan = generate(data, MONDAY, 4)
    for d in plan.days:
        assert d.side or data.recipes[d.lunch].has("salad") or data.recipes[d.dinner].has("salad")


def test_freezer_only_for_freezable(data):
    plan = generate(data, MONDAY, 4)
    for d in plan.days:
        r = data.recipes[d.lunch]
        if (d.date - d.lunch_cook).days > r.fridge_days:
            assert r.freezes, d


def test_lunch_never_before_cooking(data):
    plan = generate(data, MONDAY, 4)
    assert all(d.lunch_cook <= d.date for d in plan.days)


def test_busy_afternoon_moves_the_session(data):
    busy = {MONDAY: ["Reunión"], MONDAY + dt.timedelta(days=4): ["Cena fuera"]}
    plan = generate(data, MONDAY, 1, busy=busy)
    dates = {s.date for s in plan.sessions if not s.morning}
    assert MONDAY not in dates and MONDAY + dt.timedelta(days=4) not in dates
    assert MONDAY + dt.timedelta(days=1) in dates  # Tuesday instead of Monday
    assert MONDAY + dt.timedelta(days=5) in dates  # Saturday instead of Friday


def test_validator_catches_a_broken_plan(data):
    """Positive control: the validator must be able to fail."""
    plan = generate(data, MONDAY, 4)
    raw = plan.to_dict()
    raw["days"][2]["dinner"] = "gazpacho"
    raw["days"][3]["lunch"] = "espinacas-con-garbanzos"
    for d in raw["days"][7:14]:
        if data.recipes[d["lunch"]].has("legume"):
            d["lunch"] = "pollo-1"
        if data.recipes[d["dinner"]].has("legume"):
            d["dinner"] = "ensalada-0"
    errs = validate(data, Plan.from_dict(raw))
    assert any("avoids" in e and "cold-soup" in e for e in errs)
    assert any("avoided ingredient" in e for e in errs)
    assert any("week 2: legumes" in e for e in errs)


def test_side_salads_never_main(data):
    plan = generate(data, MONDAY, 4)
    for d in plan.days:
        assert not data.recipes[d.dinner].has("side")
        assert not data.recipes[d.lunch].has("side")


def test_rejects_non_monday(data):
    with pytest.raises(ValueError):
        generate(data, MONDAY + dt.timedelta(days=1))


def test_weekly_minimums_still_count_a_week_with_a_deleted_recipe(data):
    """A recipe deleted after the plan was drawn is reported once, as a daily break. The week's
    minimums still count the mains that resolve, so a shortfall cannot hide behind it."""
    from supermealplanner.planner import rule_breaks, weekly_minimum_breaks

    plan = generate(data, MONDAY, 4)
    week = plan.days[:7]
    gone = next(d for d in week if data.recipes[d.lunch].has("legume"))
    gone.lunch = "deleted-dish"
    left = sum(
        r.has("legume")
        for d in week
        for r in (data.recipes.get(d.lunch), data.recipes.get(d.dinner))
        if r is not None
    )
    data.household.rules.legumes_min = left + 1

    breaks = weekly_minimum_breaks(data, plan)
    assert [(b.key, b.amount) for b in breaks if b.key[0] == 0] == [((0, "legumes"), 1)]
    assert breaks[0].message == f"week 1: legumes {left} < {left + 1}"
    assert f"{gone.date} lunch: unknown recipe deleted-dish" in [
        b.message for b in rule_breaks(data, plan)
    ]


@pytest.mark.parametrize("weekday", [3, 6])
def test_redraw_keeps_working_after_a_kept_recipe_is_deleted(data_dir, weekday):
    """An eaten lunch whose recipe was deleted stays a known break: a redraw that does not make
    the week's minimums worse still saves, even when the days left cannot make up the legume
    the deleted lunch was."""
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    plan = load_plan(path)
    week = plan.days[:7]
    data.household.rules.legumes_min = sum(
        data.recipes[rid].has("legume") for d in week for rid in (d.lunch, d.dinner)
    )
    plan.days[0].lunch = "deleted-dish"
    plan.save(path)
    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], MONDAY + dt.timedelta(weekday))
    assert load_plan(path).days[0].lunch == "deleted-dish"


def _legumes_in_week(data, plan):
    return sum(
        r.has("legume")
        for d in plan.days[:7]
        for r in (data.recipes.get(d.lunch), data.recipes.get(d.dinner))
        if r is not None
    )


def test_an_edit_cannot_drop_a_minimum_in_a_week_with_a_deleted_recipe(data_dir):
    """A deleted recipe no longer hides the week from the minimums: an edit that takes away one
    of its legumes is refused."""
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    plan = load_plan(path)
    plan.days[0].lunch = "deleted-dish"
    plan.save(path)
    data.household.rules.legumes_min = _legumes_in_week(data, plan)
    day = next(d for d in plan.days[1:7] if data.recipes[d.dinner].has("legume"))
    other = next(
        d.dinner
        for d in plan.days
        if not data.recipes[d.dinner].has("legume") and not data.recipes[d.dinner].has("out")
    )
    with pytest.raises(menu.MenuError, match="legumes"):
        menu.apply(
            data, [menu.Op("set", {"date": day.date, "meal": "dinner", "recipe": other})], MONDAY
        )


def test_a_deleted_main_the_redraw_replaces_does_not_lower_the_minimums(data_dir):
    """Before a redraw, a main still to come whose recipe was deleted counts as meeting every
    minimum: the draw fills that slot, so the week may not come out short because of it. A kept
    main whose recipe was deleted counts for nothing, as the draw cannot change it."""
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    plan = generate(data, MONDAY)
    plan.save(path)
    data.household.rules.legumes_min = _legumes_in_week(data, plan)
    thursday = MONDAY + dt.timedelta(days=3)
    day, meal = next(
        (d, m)
        for d in plan.days[3:7]
        for m in ("lunch", "dinner")
        if data.recipes[getattr(d, m)].has("legume")
    )
    setattr(day, meal, "deleted-dish")
    plans = {path: plan}
    assert menu._redraw_minimums(data, plans, MONDAY, thursday, {}) == []
    kept = {day.date: {meal: "deleted-dish"}}
    breaks = menu._redraw_minimums(data, plans, MONDAY, thursday, kept)
    assert [(b.key, b.amount) for b in breaks] == [((0, "legumes"), 1)]
