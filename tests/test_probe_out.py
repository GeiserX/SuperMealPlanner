"""Weekly minimums when a meal is marked as eaten out."""

import datetime as dt

import pytest
import yaml

from supermealplanner import cli, menu
from supermealplanner.model import load
from supermealplanner.planner import generate, load_plan, plans_dir, validate

from .conftest import MONDAY, recipe


def _add_out(data_dir):
    r = recipe("eat-out", ["lunch", "dinner"], "quick", "mixed", ["out"])
    (data_dir / "recipes" / "eat-out.yaml").write_text(yaml.safe_dump(r, allow_unicode=True))


def _fish(data, days):
    return sum(data.recipes[d.lunch].has("fish") + data.recipes[d.dinner].has("fish") for d in days)


def test_marking_a_plain_dinner_eaten_out_in_a_week_already_short_of_fish(data_dir):
    _add_out(data_dir)
    data = load(data_dir)
    rules = data.household.rules
    rules.legumes_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 99
    rules.salad_daily = False
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    plan = load_plan(path)
    k = _fish(data, plan.days[:7])
    rules.fish_min = k + 3  # the household asks for more fish: week 1 is now short by 3
    assert f"week 1: fish {k} < {k + 3}" in validate(data, plan, repeats=False)
    plain = next(d for d in plan.days[:7] if not data.recipes[d.dinner].has("fish"))
    op = {"set": {"date": str(plain.date), "meal": "dinner", "recipe": "eat-out"}}
    menu.apply(data, menu.parse([op], data), MONDAY)
    assert load_plan(path).day(plain.date).dinner == "eat-out"


def test_sunday_redraw_with_an_out_dinner_and_a_short_week(data_dir):
    _add_out(data_dir)
    data = load(data_dir)
    rules = data.household.rules
    rules.legumes_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 99
    rules.salad_daily = False
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    sunday = MONDAY + dt.timedelta(days=6)
    menu.apply(
        data,
        menu.parse([{"set": {"date": str(sunday), "meal": "dinner", "recipe": "eat-out"}}], data),
        MONDAY,
    )
    plan = load_plan(path)
    k = _fish(data, plan.days[:7])
    rules.fish_min = k + 3  # one out meal: need k + 2, so week 1 is short by two
    assert f"week 1: fish {k} < {k + 2}" in validate(data, plan, repeats=False)
    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], sunday)


def test_sunday_redraw_that_narrows_a_kept_shortfall(data_dir):
    data = load(data_dir)
    rules = data.household.rules
    rules.legumes_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 99
    rules.salad_daily = False
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    sunday = MONDAY + dt.timedelta(days=6)
    plan = load_plan(path)
    k = _fish(data, plan.days[:7])
    rules.fish_min = k + 3
    assert f"week 1: fish {k} < {k + 3}" in validate(data, plan, repeats=False)
    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], sunday)


def test_marking_dinner_out_can_improve_an_existing_fish_shortfall(data):
    plan = generate(data, MONDAY, weeks=1)
    out = data.recipes["ensalada-0"].model_copy(update={"id": "eat-out", "tags": ["out", "salad"]})
    data.recipes[out.id] = out
    target = next(d for d in plan.days if not data.recipes[d.dinner].has("fish"))
    fish = sum(data.recipes[rid].has("fish") for d in plan.days for rid in (d.lunch, d.dinner))
    data.household.rules.fish_min = fish + 2
    path = plans_dir(data) / f"{MONDAY}.yaml"
    plan.save(path)
    assert validate(data, plan, repeats=False) == [f"week 1: fish {fish} < {fish + 2}"]
    ops = menu.parse(
        [
            {
                "set": {
                    "date": str(target.date),
                    "meal": "dinner",
                    "recipe": out.id,
                }
            }
        ],
        data,
    )
    menu.apply(data, ops, MONDAY)
    updated = load_plan(path)
    assert updated.day(target.date).dinner == out.id
    assert validate(data, updated, repeats=False) == [f"week 1: fish {fish} < {fish + 1}"]


@pytest.mark.parametrize("redraw", ["menu", "cli"])
def test_redraw_keeps_future_out_lunches_and_dinners(data_dir, redraw):
    _add_out(data_dir)
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    lunch_day = MONDAY + dt.timedelta(days=9)
    dinner_day = lunch_day + dt.timedelta(days=1)
    ops = [
        {"set": {"date": str(lunch_day), "meal": "lunch", "recipe": "eat-out"}},
        {"set": {"date": str(dinner_day), "meal": "dinner", "recipe": "eat-out"}},
    ]
    menu.apply(data, menu.parse(ops, data), MONDAY)

    if redraw == "menu":
        menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], MONDAY)
    else:
        assert (
            cli.main(
                [
                    "--data",
                    str(data_dir),
                    "plan",
                    "--start",
                    str(MONDAY),
                    "--no-calendar",
                    "--write",
                ]
            )
            == 0
        )

    plan = load_plan(path)
    assert plan.day(lunch_day).lunch == plan.day(dinner_day).dinner == "eat-out"
    assert not any(d.recipe == "eat-out" for s in plan.sessions for d in s.dishes)
    assert plan.day(lunch_day).dinner != "eat-out"
    assert plan.day(dinner_day).lunch != "eat-out"
    assert not validate(data, plan)


def test_the_plan_preview_shows_what_write_would_save(data_dir, capsys):
    """Without --write, smp plan prints the menu that --write saves: a future meal eaten out stays."""
    _add_out(data_dir)
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    dinner_day = MONDAY + dt.timedelta(days=10)
    ops = [{"set": {"date": str(dinner_day), "meal": "dinner", "recipe": "eat-out"}}]
    menu.apply(data, menu.parse(ops, data), MONDAY)
    argv = ["--data", str(data_dir), "plan", "--start", str(MONDAY), "--no-calendar"]
    capsys.readouterr()

    assert cli.main(argv) == 0

    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith(str(dinner_day)))
    assert "dinner=eat-out" in line
