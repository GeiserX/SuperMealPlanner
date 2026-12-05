"""Rule breaks across the meals a redraw keeps and the weeks it draws anew."""

import datetime as dt

import pytest
import yaml

from supermealplanner import menu, tasks
from supermealplanner.db import DB
from supermealplanner.model import load
from supermealplanner.planner import (
    generate,
    has_main_salad,
    load_plan,
    paused_days,
    plans_dir,
    validate,
    without,
)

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


def _avoid_a_new_food_in(data, rid, food="pimenton"):
    """A person starts to avoid a food that only this recipe uses."""
    data.ingredients[food] = data.ingredients["tomate"].model_copy(
        update={"id": food, "name": food.capitalize()}
    )
    r = data.recipes[rid]
    r.ingredients.append(r.ingredients[0].model_copy(update={"id": food, "qty": 2}))
    data.household.people[0].avoid_ingredients.append(food)


def _with_out_meal(data_dir):
    out = recipe("eat-out", ["lunch", "dinner"], "quick", "mixed", ["out"])
    (data_dir / "recipes" / "eat-out.yaml").write_text(yaml.safe_dump(out, allow_unicode=True))
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    return data, path


def _set(data, day, meal, rid):
    ops = [{"set": {"date": str(day), "meal": meal, "recipe": rid}}]
    menu.apply(data, menu.parse(ops, data), MONDAY)


def _cooked(data, plan, day):
    """The household marks done the session that cooks this day's lunch; returns its date."""
    session = next(s for s in plan.sessions if any(day in x.eat for x in s.dishes))
    DB(data.state / "supermealplanner.db").mark_task(
        tasks.session_key(session.date, session.morning), tasks.DONE, None
    )
    return session.date


def _keeps_one_day_only(data, rid):
    data.recipes[rid].fridge_days = 0
    data.recipes[rid].freezes = False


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
    data, path = _with_out_meal(data_dir)
    _set(data, D(10), "dinner", "eat-out")
    _avoid_a_new_food_in(data, "eat-out")

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], D(3))

    after = load_plan(path)
    assert after.day(D(10)).dinner == "eat-out"
    assert [e for e in validate(data, after, repeats=False) if "avoided ingredient" in e] == [
        f"{D(10)} dinner: eat-out uses an avoided ingredient"
    ]


def test_redraw_keeps_a_cooked_pot_that_a_pause_and_a_shorter_fridge_limit_make_too_old(data_dir):
    """The pause moves the pot's cook day, so its break differs from the one the old file holds."""
    data, path = _with_out_meal(data_dir)
    menu.apply(data, menu.parse([{"pause": {"from": str(D(25)), "to": str(D(25))}}], data), D(24))
    shown = without(load_plan(path), paused_days(data))
    assert shown.day(D(27)).lunch_cook == D(26)
    assert _cooked(data, shown, D(27)) == D(26)
    rid = shown.day(D(27)).lunch
    _keeps_one_day_only(data, rid)

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], D(27))

    after = load_plan(path)
    assert (after.day(D(27)).lunch, after.day(D(27)).lunch_cook) == (rid, D(26))
    assert f"{D(27)} lunch {rid}: 1 days old and does not freeze" in validate(data, after)


@pytest.mark.parametrize("kept", ["lunch", "dinner"])
def test_a_kept_meals_break_still_counts_when_the_other_main_is_deleted(data_dir, kept):
    data, path = _with_out_meal(data_dir)
    if kept == "lunch":
        old = load_plan(path)
        cook = _cooked(data, old, D(27))
        rid = old.day(D(27)).lunch
        _keeps_one_day_only(data, rid)
        expected = f"{D(27)} lunch {rid}: {(D(27) - cook).days} days old and does not freeze"
    else:
        _set(data, D(27), "dinner", "eat-out")
        old = load_plan(path)
        data.recipes["eat-out"].tags.append("spicy")
        person = data.household.people[0]
        person.avoid_tags_at_dinner.append("spicy")
        expected = f"{D(27)} dinner eat-out: {person.name} avoids ['spicy'] at dinner"
    other = old.day(D(27)).dinner if kept == "lunch" else old.day(D(27)).lunch
    del data.recipes[other]
    assert expected in validate(data, old, repeats=False)

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], D(27))

    assert expected in validate(data, load_plan(path), repeats=False)


def test_a_redraw_keeps_a_day_with_no_salad_when_both_mains_are_kept_and_no_side_fits(data_dir):
    data, path = _with_out_meal(data_dir)
    old = load_plan(path)
    assert old.day(D(27)).side is None and has_main_salad(data, old.day(D(27)))
    data.household.rules.salad_daily = False
    _set(data, D(27), "dinner", "eat-out")
    data.household.rules.salad_daily = True
    _avoid_a_new_food_in(data, "guarnicion-0")
    _avoid_a_new_food_in(data, "guarnicion-1", food="comino")
    old = load_plan(path)
    _cooked(data, old, D(27))
    assert f"{D(27)}: no salad" in validate(data, old, repeats=False)

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], D(27))

    after = load_plan(path)
    assert (after.day(D(27)).lunch, after.day(D(27)).dinner) == (old.day(D(27)).lunch, "eat-out")


def test_a_redraw_still_adds_a_salad_when_it_can_change_the_dinner(data_dir):
    data, path = _with_out_meal(data_dir)
    data.household.rules.salad_daily = False
    _set(data, D(27), "dinner", "merluza-cena-0")
    data.household.rules.salad_daily = True
    _avoid_a_new_food_in(data, "guarnicion-0")
    _avoid_a_new_food_in(data, "guarnicion-1", food="comino")
    old = load_plan(path)
    _cooked(data, old, D(27))
    assert f"{D(27)}: no salad" in validate(data, old, repeats=False)

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], D(27))

    assert f"{D(27)}: no salad" not in validate(data, load_plan(path), repeats=False)


def _write_recipe(data_dir, rid, meals, tags, kind="quick", items=None):
    spec = recipe(rid, meals, kind, tags=tags, items=items)
    (data_dir / "recipes" / f"{rid}.yaml").write_text(yaml.safe_dump(spec, allow_unicode=True))


def _change(data, today, *ops):
    menu.apply(data, menu.parse(list(ops), data), today)


def _redraw():
    return {"regenerate": {"from": str(MONDAY)}}


@pytest.mark.parametrize("meal", ["out dinner", "cooked lunch"])
def test_a_meal_set_in_the_same_change_gets_no_pass_from_the_redraw(data_dir, meal):
    """A meal the redraw must keep may keep its old break. A meal set in the same change may not."""
    spinach = [{"id": "espinaca", "qty": 50}]
    _write_recipe(data_dir, "takeaway-with-spinach", ["dinner"], ["out"], "fixed", spinach)
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    if meal == "out dinner":
        today, slot, rid = D(26), "dinner", "takeaway-with-spinach"
        update = {"set": {"date": str(D(27)), "meal": slot, "recipe": rid}}
    else:
        slot, rid = "lunch", "espinacas-con-garbanzos"
        today = _cooked(data, load_plan(path), D(27))
        update = {"set": {"date": str(D(27)), "meal": slot, "recipe": rid, "cook": str(today)}}
    before = path.read_bytes()
    refused = f"{D(27)} {slot}: {rid} uses an avoided ingredient"
    with pytest.raises(menu.MenuError, match=refused):
        _change(data, today, update)

    with pytest.raises(menu.MenuError, match=refused):
        _change(data, today, update, _redraw())

    assert path.read_bytes() == before


def test_a_swap_after_the_redraw_cannot_take_away_the_salad_it_drew(data_dir):
    for f in (data_dir / "recipes").glob("*.yaml"):
        spec = yaml.safe_load(f.read_text())
        if "dinner" in spec["meals"] and "salad" not in spec["tags"]:
            spec["tags"].append("salad")
            f.write_text(yaml.safe_dump(spec, allow_unicode=True))
    _write_recipe(data_dir, "eat-out", ["lunch", "dinner"], ["out"], "fixed")
    _write_recipe(data_dir, "out-with-salad", ["dinner"], ["out", "salad"], "fixed")
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    saturday, sunday = D(26), D(27)
    _change(
        data,
        MONDAY,
        {"set": {"date": str(saturday), "meal": "lunch", "recipe": "eat-out"}},
        {"set": {"date": str(saturday), "meal": "dinner", "recipe": "eat-out"}},
        {"set": {"date": str(sunday), "meal": "dinner", "recipe": "out-with-salad"}},
    )
    for rid in ("guarnicion-0", "guarnicion-1"):
        data.recipes[rid].season = [1]  # out of season, so only the draw's fallback picks one
    before = path.read_bytes()
    assert load_plan(path).day(saturday).side in {"guarnicion-0", "guarnicion-1"}

    swap = {"swap": {"a": str(saturday), "b": str(sunday), "meal": "side"}}
    with pytest.raises(menu.MenuError, match=f"{saturday}: no salad"):
        _change(data, saturday, _redraw(), swap)

    assert path.read_bytes() == before


def _salad_household(data_dir):
    """Every ordinary dinner is a salad, so only the meals eaten out can leave a day without."""
    for f in (data_dir / "recipes").glob("*.yaml"):
        spec = yaml.safe_load(f.read_text())
        if "dinner" in spec["meals"] and "salad" not in spec["tags"]:
            spec["tags"].append("salad")
            f.write_text(yaml.safe_dump(spec, allow_unicode=True))
    _write_recipe(data_dir, "eat-out", ["lunch", "dinner"], ["out"], "fixed")
    _write_recipe(data_dir, "out-with-salad", ["lunch", "dinner"], ["out", "salad"], "fixed")
    _write_recipe(data_dir, "side-out", ["lunch"], ["out", "side", "salad"], "fixed")
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    return data, path


@pytest.mark.parametrize("edit", ["set", "swap"])
def test_a_change_before_the_redraw_cannot_take_away_a_kept_days_salad(data_dir, edit):
    """Both mains are eaten out and no side salad fits. The redraw may keep a day like that with
    no salad, but not one that a change of the same block left without."""
    data, path = _salad_household(data_dir)
    day, other = D(26), D(27)
    setup = [
        {"set": {"date": str(day), "meal": "lunch", "recipe": "eat-out"}},
        {"set": {"date": str(day), "meal": "dinner", "recipe": "out-with-salad"}},
    ]
    if edit == "set":
        update = {"set": {"date": str(day), "meal": "dinner", "recipe": "eat-out"}}
    else:
        setup[1] = {"set": {"date": str(day), "meal": "dinner", "recipe": "eat-out"}}
        setup += [
            {"set": {"date": str(day), "meal": "side", "recipe": "side-out"}},
            {"set": {"date": str(other), "meal": "dinner", "recipe": "out-with-salad"}},
        ]
        update = {"swap": {"a": str(day), "b": str(other), "meal": "side"}}
    _change(data, MONDAY, *setup)
    _avoid_a_new_food_in(data, "guarnicion-0")
    _avoid_a_new_food_in(data, "guarnicion-1", food="comino")
    before = path.read_bytes()
    assert f"{day}: no salad" not in validate(data, load_plan(path))
    with pytest.raises(menu.MenuError, match=f"{day}: no salad"):
        _change(data, day, update)

    with pytest.raises(menu.MenuError, match=f"{day}: no salad"):
        _change(data, day, update, _redraw())

    assert path.read_bytes() == before
