"""Tests for the canonical `out` planner tag (meals eaten out or brought by guests)."""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
import yaml

from supermealplanner import context, menu, pantry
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
        plan = _draft(data, MONDAY, 4, {}, None, seed, ratings)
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
        plan = _draft(data, MONDAY, 4, {}, None, seed, {"aaa-comida-fuera": 2})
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
    assert any("eat-out:" in line and "out (set by hand only)" in line for line in recipe_lines)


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
