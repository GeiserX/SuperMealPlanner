"""Rule breaks across the meals a redraw keeps and the weeks it draws anew."""

import datetime as dt

import yaml

from supermealplanner import menu, tasks
from supermealplanner.db import DB
from supermealplanner.model import load
from supermealplanner.planner import generate, load_plan, plans_dir, validate

from .conftest import HOUSEHOLD, MONDAY, recipe


def D(n: int) -> dt.date:
    return MONDAY + dt.timedelta(days=n)


def drawn_then_rule_raised(data_dir, **rules):
    """A plan drawn under the default rules, then the household raises a weekly minimum."""
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    household = {**HOUSEHOLD, "rules": rules}
    (data_dir / "household.yaml").write_text(yaml.safe_dump(household, allow_unicode=True))
    return load(data_dir), path


def test_redraw_on_the_last_day_is_not_refused_for_improving_a_kept_week(data_dir):
    data, path = drawn_then_rule_raised(data_dir, oily_fish_min=4)
    before = load_plan(path)
    assert "week 4: oily fish 2 < 4" in validate(data, before)
    assert before.day(D(27)).lunch_cook < D(27)  # Sunday's lunch was cooked earlier: kept

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], D(27))

    assert load_plan(path).days[:27] == before.days[:27]


def test_redraw_does_not_keep_an_old_break_in_a_week_it_draws_anew(data_dir):
    data, path = drawn_then_rule_raised(data_dir, fish_min=5)
    assert "week 4: fish 4 < 5" in validate(data, load_plan(path))

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], D(9))

    after = load_plan(path)
    assert not [e for e in validate(data, after) if e.startswith("week 4")], validate(data, after)


def _avoid_a_new_food_in(data, rid):
    """A person starts to avoid a food that only this recipe uses."""
    data.ingredients["pimenton"] = data.ingredients["tomate"].model_copy(
        update={"id": "pimenton", "name": "Pimentón"}
    )
    r = data.recipes[rid]
    r.ingredients.append(r.ingredients[0].model_copy(update={"id": "pimenton", "qty": 2}))
    data.household.people[0].avoid_ingredients.append("pimenton")


def test_redraw_keeps_a_cooked_pot_that_now_holds_an_avoided_food(data_dir):
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    plan = load_plan(path)
    today, session = next(
        (D(n), s)
        for n in range(1, 27)
        for s in plan.sessions
        if s.date < D(n) and any(e >= D(n) for x in s.dishes for e in x.eat)
    )
    DB(data.state / "supermealplanner.db").mark_task(
        tasks.session_key(session.date, session.morning), tasks.DONE, None
    )
    dish = next(x for x in session.dishes if any(e >= today for e in x.eat))
    _avoid_a_new_food_in(data, dish.recipe)
    assert any("avoided ingredient" in e for e in validate(data, plan, repeats=False))

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], today)

    after = load_plan(path)
    assert after.days[: (today - MONDAY).days] == plan.days[: (today - MONDAY).days]
    assert all(after.day(e).lunch == dish.recipe for e in dish.eat if e >= today)
    pot = tuple(f"{e} lunch" for e in dish.eat)
    avoided = [e for e in validate(data, after, repeats=False) if "avoided ingredient" in e]
    assert avoided and all(e < str(today) or e.startswith(pot) for e in avoided), avoided


def test_redraw_keeps_a_meal_eaten_out_that_now_holds_an_avoided_food(data_dir):
    out = recipe("eat-out", ["lunch", "dinner"], "quick", "mixed", ["out"])
    (data_dir / "recipes" / "eat-out.yaml").write_text(yaml.safe_dump(out, allow_unicode=True))
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    ops = [{"set": {"date": str(D(10)), "meal": "dinner", "recipe": "eat-out"}}]
    menu.apply(data, menu.parse(ops, data), MONDAY)
    _avoid_a_new_food_in(data, "eat-out")

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], D(3))

    after = load_plan(path)
    assert after.day(D(10)).dinner == "eat-out"
    assert [e for e in validate(data, after, repeats=False) if "avoided ingredient" in e] == [
        f"{D(10)} dinner: eat-out uses an avoided ingredient"
    ]
