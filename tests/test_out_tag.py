"""Tests for the canonical `out` planner tag (meals eaten out or brought by guests)."""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
import yaml

from supermealplanner import context, menu, pantry, verifier
from supermealplanner.db import DB
from supermealplanner.i18n import Translator
from supermealplanner.model import load
from supermealplanner.planner import (
    _draft,
    day_menu,
    generate,
    load_plan,
    nibbles,
    plans_dir,
    repair,
    validate,
)
from supermealplanner.portions import (
    batch_sheet,
    factors,
    needs,
    servings_by_eater,
    thaw_for,
)

from .conftest import HOUSEHOLD, INGREDIENTS, MONDAY, recipe


def _add_recipe(data_dir, r):
    (data_dir / "recipes" / f"{r['id']}.yaml").write_text(yaml.safe_dump(r, allow_unicode=True))


def _set_settings(data_dir, settings):
    (data_dir / "settings.yaml").write_text(yaml.safe_dump(settings, allow_unicode=True))


def test_out_recipe_never_drawn_direct(data_dir):
    # High-scoring quick dish + side salad + fixed snack, all tagged `out`.
    _add_recipe(
        data_dir,
        recipe(
            "aaa-eat-out",
            ["lunch", "dinner"],
            "quick",
            "oily-fish",
            ["out", "oily-fish", "legume", "light", "guests"],
            [{"id": "aceite", "qty": 10}],
        ),
    )
    _add_recipe(
        data_dir,
        recipe(
            "aaa-out-side",
            ["lunch", "dinner"],
            "assemble",
            "mixed",
            ["out", "salad", "side"],
            [{"id": "lechuga", "qty": 60}],
        ),
    )
    _add_recipe(
        data_dir,
        recipe(
            "aaa-out-snack",
            ["snack"],
            "fixed",
            "dairy",
            ["out"],
            [{"id": "yogur", "qty": 100}],
        ),
    )
    data = load(data_dir)
    ratings = {"aaa-eat-out": 2}
    out_ids = {"aaa-eat-out", "aaa-out-side", "aaa-out-snack"}

    for seed in range(25):
        plan = _draft(data, MONDAY, 4, {}, None, seed, ratings, set(), set(), None, [])
        for d in plan.days:
            used = {d.breakfast, d.lunch, d.dinner, d.snack, d.side}
            assert not (used & out_ids), f"seed {seed} drew {used & out_ids} on {d.date}"
            assert not ({r.id for r in nibbles(data, d)} & out_ids)

    for w in range(6):
        start = MONDAY + dt.timedelta(days=7 * w)
        plan = generate(data, start, 4, ratings=ratings)
        for d in plan.days:
            used = {d.breakfast, d.lunch, d.dinner, d.snack, d.side}
            assert not (used & out_ids), f"plan {start} drew {used & out_ids} on {d.date}"


def test_out_recipe_never_drawn_via_settings_tags(data_dir):
    _set_settings(data_dir, {"tags": {"fuera": "out"}})
    _add_recipe(
        data_dir,
        recipe(
            "aaa-comida-fuera",
            ["lunch", "dinner"],
            "quick",
            "oily-fish",
            ["fuera", "oily-fish", "legume", "light", "guests"],
            [{"id": "aceite", "qty": 10}],
        ),
    )
    data = load(data_dir)
    assert data.recipes["aaa-comida-fuera"].has("out")

    for seed in range(20):
        plan = _draft(
            data, MONDAY, 4, {}, None, seed, {"aaa-comida-fuera": 2}, set(), set(), None, [], None
        )
        for d in plan.days:
            assert d.lunch != "aaa-comida-fuera"
            assert d.dinner != "aaa-comida-fuera"


def test_repair_never_picks_out_recipe(data_dir):
    # First generate a valid plan, then delete a dinner recipe and add an `out` recipe that
    # matches its protein and sorts first alphabetically so `repair` would otherwise pick it.
    data0 = load(data_dir)
    plan = generate(data0, MONDAY, 4)
    target_day = next(d for d in plan.days if d.dinner.startswith("salmon-cena-"))
    deleted_id = target_day.dinner
    (data_dir / "recipes" / f"{deleted_id}.yaml").unlink()
    _add_recipe(
        data_dir,
        recipe(
            "aaa-eat-out",
            ["lunch", "dinner"],
            "quick",
            "oily-fish",
            ["out"],
            [{"id": "aceite", "qty": 10}],
        ),
    )
    data = load(data_dir)

    changed, _ = repair(data, plan, MONDAY)
    assert changed >= 1
    for d in plan.days:
        assert d.dinner != "aaa-eat-out"
        assert d.lunch != "aaa-eat-out"


def test_out_recipe_set_by_hand_is_accepted_and_shown(data_dir):
    _set_settings(data_dir, {"tags": {"fuera": "out"}})
    _add_recipe(
        data_dir,
        recipe(
            "eat-out",
            ["lunch", "dinner"],
            "quick",
            "mixed",
            ["fuera"],
            [{"id": "aceite", "qty": 10}],
        ),
    )
    data = load(data_dir)
    plan = generate(data, MONDAY, 4)
    p = plans_dir(data) / f"{MONDAY.isoformat()}.yaml"
    plan.save(p)

    # Pick a day whose dinner is not needed for weekly minimums (e.g. a salad dinner).
    target = next(d for d in plan.days if d.dinner.startswith("ensalada-"))
    ops = menu.parse(
        [{"set": {"date": str(target.date), "meal": "dinner", "recipe": "eat-out"}}], data
    )
    menu.apply(data, ops, MONDAY)

    updated = load_plan(p)
    assert validate(data, updated, repeats=False) == []
    day = updated.day(target.date)
    assert day is not None and day.dinner == "eat-out"
    assert ("dinner", data.recipes["eat-out"]) in day_menu(data, day)
    recipe_lines = context.menu_now(data, Translator("en"), MONDAY)
    assert any(
        "eat-out:" in line
        and "only when the household asks for it; never suggest it as a dish" in line
        for line in recipe_lines
    )
    assert any(
        "Eat out [eat-out] (eaten out or brought by guests)" in line for line in recipe_lines
    )


def test_guests_at_out_meal_add_nothing(data_dir):
    hh = {**HOUSEHOLD, "guests": {"sunday_lunch": 6}}
    (data_dir / "household.yaml").write_text(yaml.safe_dump(hh, allow_unicode=True))
    ings = {
        **INGREDIENTS,
        "pan-congelado": {
            "name": "Pan integral",
            "section": "despensa",
            "unit": "g",
            "frozen": True,
        },
    }
    (data_dir / "ingredients.yaml").write_text(yaml.safe_dump(ings, allow_unicode=True))
    _add_recipe(
        data_dir,
        recipe(
            "eat-out",
            ["lunch", "dinner"],
            "quick",
            "mixed",
            ["out"],
            [{"id": "pan-congelado", "qty": 55}],
        ),
    )
    data = load(data_dir)
    (data_dir / "state").mkdir(exist_ok=True)
    db = DB(data_dir / "state" / "test.db")
    plan = generate(data, MONDAY, 1)
    p = plans_dir(data) / f"{MONDAY.isoformat()}.yaml"
    plan.save(p)

    sunday = MONDAY + dt.timedelta(days=6)
    # Positive control: before setting eat-out, Sunday's normal lunch includes 6 guest servings.
    before_eaters = servings_by_eater(data, db, plan, MONDAY)
    sun_lunch_before = plan.day(sunday).lunch
    assert before_eaters[sun_lunch_before].get("guests") == 6

    # Set Sunday lunch to the `out` recipe, cooked that morning.
    # Relax weekly rules so swapping Sunday lunch always validates regardless of what was there.
    data.household.rules.legumes_min = 0
    data.household.rules.fish_min = 0
    data.household.rules.oily_fish_min = 0
    ops = menu.parse(
        [{"set": {"date": str(sunday), "meal": "lunch", "recipe": "eat-out", "cook": str(sunday)}}],
        data,
    )
    menu.apply(data, ops, MONDAY)
    updated = load_plan(p)

    hh_servings = sum(factors(data, db, sunday, meal="lunch").values())
    expected_qty = hh_servings * 55

    # 1. Shopping list (servings_by_eater + needs): no guests, household servings stay.
    eaters = servings_by_eater(data, db, updated, MONDAY)
    assert "eat-out" in eaters
    assert "guests" not in eaters["eat-out"]
    assert sum(eaters["eat-out"].values()) == pytest.approx(hh_servings)
    assert needs(data, db, updated, MONDAY)["pan-congelado"] == pytest.approx(expected_qty)

    # 2. Pantry: day consumption takes only household servings, not guest servings.
    stock = 1000.0
    before_lunch = dt.datetime(
        sunday.year, sunday.month, sunday.day, 10, tzinfo=ZoneInfo("Europe/Madrid")
    )
    pantry.correct(data, db, {"pan-congelado": stock}, before_lunch)
    left = next(
        x.qty
        for x in pantry.now(data, db, sunday + dt.timedelta(days=1))
        if x.ingredient == "pan-congelado"
    )
    assert left == pytest.approx(stock - expected_qty)

    # 3. Batch sheet: no guest servings, household servings stay.
    sheet = batch_sheet(data, db, updated, sunday)
    dish = next(b for b in sheet if b.recipe.id == "eat-out")
    assert "guests" not in dish.eaters
    assert dish.total == pytest.approx(hh_servings)
    assert dish.need["pan-congelado"] == pytest.approx(expected_qty)

    # 4. Thaw task: only household servings, not guest servings.
    thaws = thaw_for(data, db, updated, sunday)
    bread_thaw = next(x for x in thaws if x.ingredient.id == "pan-congelado")
    assert bread_thaw.qty == pytest.approx(expected_qty)


def test_out_meal_lowers_weekly_minimums(data_dir):
    _add_recipe(
        data_dir,
        recipe(
            "eat-out",
            ["lunch", "dinner"],
            "quick",
            "mixed",
            ["out"],
            [{"id": "aceite", "qty": 10}],
        ),
    )
    data = load(data_dir)
    plan = generate(data, MONDAY, 4)
    p = plans_dir(data) / f"{MONDAY.isoformat()}.yaml"
    plan.save(p)

    # Find a week 1 oily-fish dinner (in the default seed, Saturday 2026-10-17 is salmon-cena-*).
    week1 = plan.days[:7]
    oily_dinners = [d for d in week1 if data.recipes[d.dinner].has("oily-fish")]
    assert oily_dinners
    target = oily_dinners[-1]

    # Set `eat-out` on that fish dinner without relaxing weekly minimums: must succeed.
    ops = menu.parse(
        [{"set": {"date": str(target.date), "meal": "dinner", "recipe": "eat-out"}}],
        data,
    )
    menu.apply(data, ops, MONDAY)
    updated = load_plan(p)
    assert updated.day(target.date).dinner == "eat-out"
    assert validate(data, updated, repeats=False) == []

    # Positive control: with 1 `out` meal in week 1, fish_min drops from 3 to 2 (not 0).
    raw = updated.to_dict()
    for d in raw["days"][:7]:
        if data.recipes[d["lunch"]].has("fish"):
            d["lunch"] = "pollo-1"
        if data.recipes[d["dinner"]].has("fish"):
            d["dinner"] = "ensalada-0"
    errs = validate(data, type(updated).from_dict(raw), repeats=False)
    assert any("week 1: fish 0 < 2" in e for e in errs)
    assert any("week 1: oily fish 0 < 1" in e for e in errs)


def test_guests_at_out_dinner_add_nothing(data_dir):
    hh = {**HOUSEHOLD, "guests": {"friday_dinner": 4}}
    (data_dir / "household.yaml").write_text(yaml.safe_dump(hh, allow_unicode=True))
    ings = {
        **INGREDIENTS,
        "pan-congelado": {
            "name": "Pan integral",
            "section": "despensa",
            "unit": "g",
            "frozen": True,
        },
    }
    (data_dir / "ingredients.yaml").write_text(yaml.safe_dump(ings, allow_unicode=True))
    _add_recipe(
        data_dir,
        recipe(
            "eat-out",
            ["lunch", "dinner"],
            "quick",
            "mixed",
            ["out"],
            [{"id": "pan-congelado", "qty": 55}],
        ),
    )
    data = load(data_dir)
    (data_dir / "state").mkdir(exist_ok=True)
    db = DB(data_dir / "state" / "test.db")
    plan = generate(data, MONDAY, 1)
    p = plans_dir(data) / f"{MONDAY.isoformat()}.yaml"
    plan.save(p)

    friday = MONDAY + dt.timedelta(days=4)
    # Positive control: before setting eat-out, Friday's normal dinner includes 4 guest servings.
    before_eaters = servings_by_eater(data, db, plan, MONDAY)
    fri_dinner_before = plan.day(friday).dinner
    assert before_eaters[fri_dinner_before].get("guests") == 4

    ops = menu.parse(
        [{"set": {"date": str(friday), "meal": "dinner", "recipe": "eat-out"}}],
        data,
    )
    menu.apply(data, ops, MONDAY)
    updated = load_plan(p)

    hh_servings = sum(factors(data, db, friday, meal="dinner").values())
    expected_qty = hh_servings * 55

    # 1. Shopping list: no guests for eat-out dinner, household servings stay.
    eaters = servings_by_eater(data, db, updated, MONDAY)
    assert "guests" not in eaters["eat-out"]
    assert sum(eaters["eat-out"].values()) == pytest.approx(hh_servings)
    assert needs(data, db, updated, MONDAY)["pan-congelado"] == pytest.approx(expected_qty)

    # 2. Pantry: Friday consumption takes only household servings.
    stock = 1000.0
    before_lunch = dt.datetime(
        friday.year, friday.month, friday.day, 10, tzinfo=ZoneInfo("Europe/Madrid")
    )
    pantry.correct(data, db, {"pan-congelado": stock}, before_lunch)
    left = next(
        x.qty
        for x in pantry.now(data, db, friday + dt.timedelta(days=1))
        if x.ingredient == "pan-congelado"
    )
    assert left == pytest.approx(stock - expected_qty)

    # 3. Thaw task: only household servings, not guest servings.
    thaws = thaw_for(data, db, updated, friday)
    bread_thaw = next(x for x in thaws if x.ingredient.id == "pan-congelado")
    assert bread_thaw.qty == pytest.approx(expected_qty)


def test_guests_at_out_lunch_skip_side_salad_too(data_dir):
    hh = {**HOUSEHOLD, "guests": {"sunday_lunch": 6}}
    (data_dir / "household.yaml").write_text(yaml.safe_dump(hh, allow_unicode=True))
    ings = {
        **INGREDIENTS,
        "pan-congelado": {
            "name": "Pan integral",
            "section": "despensa",
            "unit": "g",
            "frozen": True,
        },
        "picatostes-congelados": {
            "name": "Picatostes",
            "section": "despensa",
            "unit": "g",
            "frozen": True,
        },
    }
    (data_dir / "ingredients.yaml").write_text(yaml.safe_dump(ings, allow_unicode=True))
    _add_recipe(
        data_dir,
        recipe(
            "eat-out",
            ["lunch", "dinner"],
            "quick",
            "mixed",
            ["out"],
            [{"id": "pan-congelado", "qty": 55}],
        ),
    )
    _add_recipe(
        data_dir,
        recipe(
            "ensalada-lado",
            ["lunch", "dinner"],
            "assemble",
            "mixed",
            ["salad", "side"],
            [{"id": "lechuga", "qty": 60}, {"id": "picatostes-congelados", "qty": 20}],
        ),
    )
    data = load(data_dir)
    (data_dir / "state").mkdir(exist_ok=True)
    db = DB(data_dir / "state" / "test.db")
    plan = generate(data, MONDAY, 1)
    p = plans_dir(data) / f"{MONDAY.isoformat()}.yaml"
    plan.save(p)

    sunday = MONDAY + dt.timedelta(days=6)
    # Set Sunday lunch to eat-out and Sunday side salad to ensalada-lado.
    ops = menu.parse(
        [
            {
                "set": {
                    "date": str(sunday),
                    "meal": "lunch",
                    "recipe": "eat-out",
                    "cook": str(sunday),
                }
            },
            {"set": {"date": str(sunday), "meal": "side", "recipe": "ensalada-lado"}},
        ],
        data,
    )
    menu.apply(data, ops, MONDAY)
    updated = load_plan(p)

    hh_lunch = sum(factors(data, db, sunday, meal="lunch").values())
    hh_side = sum(factors(data, db, sunday, meal="side").values())
    expected_lunch_qty = hh_lunch * 55
    expected_side_qty = hh_side * 20

    # 1. Shopping list: neither eat-out nor its side salad gets Sunday lunch guests.
    eaters = servings_by_eater(data, db, updated, MONDAY)
    assert "guests" not in eaters["eat-out"]
    assert "guests" not in eaters["ensalada-lado"]
    week_needs = needs(data, db, updated, MONDAY)
    assert week_needs["pan-congelado"] == pytest.approx(expected_lunch_qty)
    # Count only Sunday's contribution if ensalada-lado wasn't drawn on other days;
    # check Sunday's own servings_on directly for exact isolation.
    from supermealplanner.portions import ingredients_of, servings_on

    sun_servings = servings_on(data, db, updated, {sunday})
    assert "guests" not in sun_servings["eat-out"]
    assert "guests" not in sun_servings["ensalada-lado"]
    sun_needs = ingredients_of(data, sun_servings)
    assert sun_needs["pan-congelado"] == pytest.approx(expected_lunch_qty)
    assert sun_needs["picatostes-congelados"] == pytest.approx(expected_side_qty)

    # 2. Pantry: Sunday consumption takes only household servings for both lunch and side.
    stock = 1000.0
    before_lunch = dt.datetime(
        sunday.year, sunday.month, sunday.day, 10, tzinfo=ZoneInfo("Europe/Madrid")
    )
    pantry.correct(data, db, {"pan-congelado": stock, "picatostes-congelados": stock}, before_lunch)
    after = {x.ingredient: x.qty for x in pantry.now(data, db, sunday + dt.timedelta(days=1))}
    assert after["pan-congelado"] == pytest.approx(stock - expected_lunch_qty)
    assert after["picatostes-congelados"] == pytest.approx(stock - expected_side_qty)

    # 3. Batch sheet: no guest servings on eat-out.
    sheet = batch_sheet(data, db, updated, sunday)
    dish = next(b for b in sheet if b.recipe.id == "eat-out")
    assert "guests" not in dish.eaters
    assert dish.total == pytest.approx(hh_lunch)

    # 4. Thaw task: neither eat-out nor its side salad includes guests.
    thaws = {x.ingredient.id: x.qty for x in thaw_for(data, db, updated, sunday)}
    assert thaws["pan-congelado"] == pytest.approx(expected_lunch_qty)
    assert thaws["picatostes-congelados"] == pytest.approx(expected_side_qty)


def test_plan_brief_marks_out_meal(data_dir):
    _add_recipe(
        data_dir,
        recipe(
            "eat-out",
            ["lunch", "dinner"],
            "quick",
            "mixed",
            ["out"],
            [{"id": "aceite", "qty": 10}],
        ),
    )
    data = load(data_dir)
    (data_dir / "state").mkdir(exist_ok=True)
    db = DB(data_dir / "state" / "test.db")
    plan = generate(data, MONDAY, 4)
    p = plans_dir(data) / f"{MONDAY.isoformat()}.yaml"
    plan.save(p)

    # Before setting `eat-out`: no effective-minimum line in the brief or context.
    brief_before, _ = verifier.plan_brief(data, db, MONDAY)
    assert "eaten out" not in brief_before
    assert f"week of {MONDAY.isoformat()}:" not in brief_before

    target = MONDAY + dt.timedelta(days=5)
    ops = menu.parse(
        [{"set": {"date": str(target), "meal": "dinner", "recipe": "eat-out"}}],
        data,
    )
    menu.apply(data, ops, MONDAY)

    expected_rule = (
        f"- week of {MONDAY.isoformat()}: legumes >= 3, fish >= 2, oily fish >= 1 "
        "(one meal eaten out)"
    )
    brief, _key = verifier.plan_brief(data, db, MONDAY)
    assert "Eat out [eat-out] (eaten out or brought by guests)" in brief
    assert expected_rule in brief
    assert "do not flag" not in brief

    facts = context.facts(data, db, MONDAY)
    assert expected_rule in facts


def test_out_meal_lowers_each_weekly_minimum_by_one(data_dir):
    """Each `out` lunch or dinner lowers each weekly minimum by 1 (never below 0).
    Dropping below that effective minimum is still refused, and an `out` breakfast does not count."""
    _add_recipe(
        data_dir,
        recipe("eat-out", ["breakfast", "lunch", "dinner"], "quick", "mixed", ["out"]),
    )
    data = load(data_dir)
    plan = generate(data, MONDAY, 4)
    p = plans_dir(data) / f"{MONDAY.isoformat()}.yaml"
    plan.save(p)

    # An `out` breakfast does not lower weekly minimums.
    raw = plan.to_dict()
    raw["days"][0]["breakfast"] = "eat-out"
    for d in raw["days"][:7]:
        if data.recipes[d["lunch"]].has("legume"):
            d["lunch"] = "pollo-1"
        if data.recipes[d["dinner"]].has("legume"):
            d["dinner"] = "ensalada-0"
    errs = validate(data, type(plan).from_dict(raw), repeats=False)
    assert any(e == "week 1: legumes 0 < 4" for e in errs), errs

    # One `out` dinner lowers the legume minimum from 4 to 3; dropping to 2 is refused.
    salad = next(d for d in plan.days[:7] if d.dinner.startswith("ensalada-"))
    menu.apply(
        data,
        menu.parse(
            [{"set": {"date": str(salad.date), "meal": "dinner", "recipe": "eat-out"}}], data
        ),
        MONDAY,
    )
    effective_min = data.household.rules.legumes_min - 1

    def legs():
        days = load_plan(p).days[:7]
        return sum(
            data.recipes[d.lunch].has("legume") + data.recipes[d.dinner].has("legume") for d in days
        )

    refused = False
    while legs() >= effective_min and not refused:
        days = load_plan(p).days[:7]
        d = next((d for d in days if data.recipes[d.dinner].has("legume")), None)
        if d is not None:
            op = {"set": {"date": str(d.date), "meal": "dinner", "recipe": "ensalada-1"}}
        else:
            d = next(d for d in days if data.recipes[d.lunch].has("legume"))
            op = {
                "set": {
                    "date": str(d.date),
                    "meal": "lunch",
                    "recipe": "pollo-1",
                    "cook": str(d.lunch_cook),
                }
            }
        try:
            menu.apply(data, menu.parse([op], data), MONDAY)
        except menu.MenuError:
            refused = True
    assert refused and legs() == effective_min


def test_an_out_meal_over_legume_forgives_the_legume_minimum(data_dir):
    """Control: putting an `out` meal directly over a legume dish forgives that legume slot."""
    _add_recipe(
        data_dir,
        recipe("eat-out", ["lunch", "dinner"], "quick", "mixed", ["out"]),
    )
    data = load(data_dir)
    plan = generate(data, MONDAY, 4)
    p = plans_dir(data) / f"{MONDAY.isoformat()}.yaml"
    plan.save(p)

    minimum = data.household.rules.legumes_min

    def legs():
        days = load_plan(p).days[:7]
        return sum(
            data.recipes[d.lunch].has("legume") + data.recipes[d.dinner].has("legume") for d in days
        )

    # First trim any extra legumes down to the exact minimum.
    while legs() > minimum:
        days = load_plan(p).days[:7]
        d = next((d for d in days if data.recipes[d.dinner].has("legume")), None)
        if d is not None:
            op = {"set": {"date": str(d.date), "meal": "dinner", "recipe": "ensalada-1"}}
        else:
            d = next(d for d in days if data.recipes[d.lunch].has("legume"))
            op = {
                "set": {
                    "date": str(d.date),
                    "meal": "lunch",
                    "recipe": "pollo-1",
                    "cook": str(d.lunch_cook),
                }
            }
        menu.apply(data, menu.parse([op], data), MONDAY)
    assert legs() == minimum

    # Now replace one of the remaining legume dishes with `eat-out`: must succeed.
    days = load_plan(p).days[:7]
    d = next((d for d in days if data.recipes[d.dinner].has("legume")), None)
    if d is not None:
        op = {"set": {"date": str(d.date), "meal": "dinner", "recipe": "eat-out"}}
    else:
        d = next(d for d in days if data.recipes[d.lunch].has("legume"))
        op = {
            "set": {
                "date": str(d.date),
                "meal": "lunch",
                "recipe": "eat-out",
                "cook": str(d.date),
            }
        }
    menu.apply(data, menu.parse([op], data), MONDAY)
    assert legs() == minimum - 1


def _week_count(data, plan, tag, week=0):
    days = plan.days[7 * week : 7 * week + 7]
    return sum(data.recipes[d.lunch].has(tag) + data.recipes[d.dinner].has(tag) for d in days)


def _trim_fish_to(data, path, target):
    """Directly edit week-1 dinners so week 1 holds exactly `target` fish meals."""
    plan = load_plan(path)
    for d in plan.days[:7]:
        if _week_count(data, plan, "fish") <= target:
            break
        if data.recipes[d.dinner].has("fish") and not data.recipes[d.dinner].has("oily-fish"):
            d.dinner = "crema-legumbre-0" if d.dinner != "crema-legumbre-0" else "ensalada-5"
    plan.save(path)
    return _week_count(data, plan, "fish")


@pytest.mark.parametrize("one_apply", [True, False])
def test_out_forgiveness_does_not_depend_on_batching(data_dir, one_apply):
    _add_recipe(data_dir, recipe("eat-out", ["lunch", "dinner"], "quick", "mixed", ["out"]))
    data = load(data_dir)
    rules = data.household.rules
    rules.legumes_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 99
    rules.fish_min = 2
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    have = _trim_fish_to(data, path, 3)
    assert have == 3
    plan = load_plan(path)
    fish = [
        (d, m) for d in plan.days[:7] for m in ("dinner",) if data.recipes[d.dinner].has("fish")
    ]
    assert len(fish) >= 2, fish
    (d1, _), (d2, _) = fish[:2]
    out = {"set": {"date": str(d1.date), "meal": "dinner", "recipe": "eat-out"}}
    drop = {"set": {"date": str(d2.date), "meal": "dinner", "recipe": "ensalada-4"}}
    if one_apply:
        menu.apply(data, menu.parse([out, drop], data), MONDAY)
    else:
        menu.apply(data, menu.parse([out], data), MONDAY)
        menu.apply(data, menu.parse([drop], data), MONDAY)
    assert _week_count(data, load_plan(path), "fish") == 1


def test_redraw_on_sunday_after_eating_out_over_the_weeks_fish(data_dir):
    _add_recipe(data_dir, recipe("eat-out", ["lunch", "dinner"], "quick", "mixed", ["out"]))
    data = load(data_dir)
    rules = data.household.rules
    rules.legumes_min = rules.oily_fish_min = 0
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    rules.max_repeats_per_4_weeks = 99
    plan = load_plan(path)
    ops = []
    for d in plan.days[:6]:
        if data.recipes[d.dinner].has("fish"):
            ops.append({"set": {"date": str(d.date), "meal": "dinner", "recipe": "eat-out"}})
        if data.recipes[d.lunch].has("fish"):
            ops.append({"set": {"date": str(d.date), "meal": "lunch", "recipe": "eat-out"}})
    assert ops
    menu.apply(data, menu.parse(ops, data), MONDAY)
    assert _week_count(data, load_plan(path), "fish") < rules.fish_min

    sunday = MONDAY + dt.timedelta(days=6)
    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], sunday)


def test_redraw_after_eating_out_three_evenings(data_dir):
    _add_recipe(data_dir, recipe("eat-out", ["lunch", "dinner"], "quick", "mixed", ["out"]))
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    plan = load_plan(path)
    ops = [
        {"set": {"date": str(d.date), "meal": "dinner", "recipe": "eat-out"}} for d in plan.days[:3]
    ]
    menu.apply(data, menu.parse(ops, data), MONDAY)
    thursday = MONDAY + dt.timedelta(days=3)
    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], thursday)
