"""A week's list and the pantry read every plan: a session can come before its own plan starts
(a Saturday that cooks the next plan's Monday lunch), an older plan stops counting for the days a
newer one covers, and each dish keeps its own plan's swaps. A fresh «I have it» mark keeps food
off a week's list only while it still holds on the last day that week uses it."""

import datetime as dt
import math

import pytest
import yaml

from supermealplanner import pantry
from supermealplanner.db import DB
from supermealplanner.model import load
from supermealplanner.pantry import Walk
from supermealplanner.planner import (
    Day,
    Dish,
    Plan,
    Plans,
    Session,
    Swap,
    generate,
    plan_for,
    plans_dir,
    save_paused,
)
from supermealplanner.portions import factors, needs, session_sheets, shopping_list

from .conftest import MONDAY


def D(n):
    return MONDAY + dt.timedelta(days=n)


def day(d, lunch="", cook=None, swaps=()):
    return Day(d, "", lunch, cook or d, "", "", None, swaps=list(swaps))


def cooked(cook, recipe, *eat, morning=False):
    return Session(cook, morning, dishes=[Dish(recipe, cook, list(eat))])


def write(data, *plans):
    for p in plans:
        p.save(plans_dir(data) / f"{p.start}.yaml")


def lunch(data, db, d):
    """Everyone's reference servings at lunch on day d."""
    return sum(factors(data, db, d, meal="lunch").values())


def on_list(shop):
    return {line.ingredient.id for s in shop.stores for line in s.lines}


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "x.db")


def test_a_session_before_its_plan_is_bought_in_the_week_it_is_cooked(data, db):
    """The next plan's Monday lunch is cooked on Saturday of this plan's week: this week's list
    buys it, the pantry takes it out on Saturday, and next week's list does not buy it again."""
    week = Plan(MONDAY, 1, 0, [day(D(n)) for n in range(7)], [])
    nxt = Plan(
        D(7), 1, 0, [day(D(7), "pescado-batch", D(5))], [cooked(D(5), "pescado-batch", D(7))]
    )
    write(data, week, nxt)
    fish = 150 * lunch(data, db, D(7))
    assert needs(data, db, plan_for(data, MONDAY), MONDAY).get("merluza") == pytest.approx(fish)
    assert "merluza" not in needs(data, db, plan_for(data, D(7)), D(7))
    assert Walk(data, db).uses(D(5)).get("merluza") == pytest.approx(fish)
    # the batch sheet asks for the same amount the list buys
    sheet = [b for _, dishes in session_sheets(data, db, Plans(data), D(5)) for b in dishes]
    assert [b.need for b in sheet] == [{"merluza": pytest.approx(fish)}]
    # a paused day eats off the plan: nothing is bought or cooked for it
    save_paused(data, {D(7)})
    assert "merluza" not in needs(data, db, plan_for(data, MONDAY), MONDAY)
    assert "merluza" not in Walk(data, db).uses(D(5))


def test_a_generated_opening_batch_is_bought_once_in_the_previous_plans_last_week(data, db):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    data.household.shopping_day = "monday"
    previous = generate(data, MONDAY - dt.timedelta(weeks=3))
    following = generate(data, D(7), previous=previous, today=MONDAY)
    assert following.sessions[0].date == D(5)

    marker = "opening-beans"
    data.ingredients[marker] = data.ingredients["lenteja"].model_copy(
        update={"id": marker, "name": "Opening beans"}
    )
    for d in following.days[:3]:
        item = next(
            x for x in data.recipes[d.lunch].ingredients if data.ingredients[x.id].unit == "g"
        )
        d.swaps.append(Swap("lunch", item.id, marker, 30))
    write(data, previous, following)
    qty = 30 * sum(lunch(data, db, d.date) for d in following.days[:3])

    earlier_list = shopping_list(data, db, previous, MONDAY)
    [line] = [
        line
        for store in earlier_list.stores
        for line in store.lines
        if line.ingredient.id == marker
    ]
    assert line.qty == pytest.approx(qty)
    assert needs(data, db, previous, MONDAY)[marker] == pytest.approx(qty)
    assert marker not in on_list(shopping_list(data, db, following, D(7)))
    assert marker not in needs(data, db, following, D(7))
    assert pantry.bought(data, db, MONDAY, marker) == math.ceil(qty / 10) * 10
    assert pantry.bought(data, db, D(7), marker) is None
    assert [i.id for i, _ in pantry.unbought(data, db, previous, D(5))].count(marker) == 1
    assert marker not in {i.id for i, _ in pantry.unbought(data, db, following, D(9))}

    [(_, sheet)] = session_sheets(data, db, Plans(data), D(5))
    assert sum(dish.need.get(marker, 0) for dish in sheet) == pytest.approx(qty)
    pantry.tick(data, db, MONDAY, marker, True, at=dt.datetime.combine(MONDAY, dt.time(), dt.UTC))
    walk = Walk(data, db)
    assert walk.uses(D(5))[marker] == pytest.approx(qty)
    assert all(marker not in walk.uses(day.date) for day in following.days[:7])
    stock, _ = walk.run(D(6))
    assert sum(lot.qty for lot in stock.get(marker, [])) == pytest.approx(
        math.ceil(qty / 10) * 10 - qty
    )
    assert marker not in {i.id for i, _ in pantry.unbought(data, db, previous, D(5))}


def test_an_older_plans_dish_for_a_day_a_newer_plan_covers_is_not_bought(data, db):
    """A new draw took over next Monday: the old plan's Saturday fish for that day is no longer
    cooked, so no list buys it and the pantry does not take it out."""
    old = Plan(
        MONDAY,
        2,
        0,
        [day(D(n)) for n in range(7)] + [day(D(7), "pescado-batch", D(5))],
        [cooked(D(5), "pescado-batch", D(7))],
    )
    new = Plan(D(7), 1, 0, [day(D(7), "pollo-0")], [cooked(D(7), "pollo-0", D(7), morning=True)])
    write(data, old, new)
    assert "merluza" not in needs(data, db, plan_for(data, MONDAY), MONDAY)
    assert "merluza" not in Walk(data, db).uses(D(5))
    nxt = needs(data, db, plan_for(data, D(7)), D(7))
    assert "merluza" not in nxt
    assert nxt["pollo"] == pytest.approx(150 * lunch(data, db, D(7)))
    assert not session_sheets(data, db, Plans(data), D(5))


def test_two_plans_cooking_on_one_day_keep_each_dishs_own_swaps(data, db):
    """Saturday cooks Sunday's lentil-free stew for this plan and Monday's for the next one,
    whose Monday swaps chickpeas for lentils. One session, two dishes, each with its own plan's
    ingredients, on the sheet and on the list alike."""
    this = Plan(
        MONDAY,
        1,
        0,
        [day(D(n)) for n in range(6)] + [day(D(6), "legumbre-0", D(5))],
        [cooked(D(5), "legumbre-0", D(6))],
    )
    swap = Swap("lunch", "garbanzo", "lenteja")
    nxt = Plan(
        D(7), 1, 0, [day(D(7), "legumbre-0", D(5), [swap])], [cooked(D(5), "legumbre-0", D(7))]
    )
    write(data, this, nxt)
    sun, mon = 70 * lunch(data, db, D(6)), 70 * lunch(data, db, D(7))
    [(_, sheet)] = session_sheets(data, db, Plans(data), D(5))
    assert [sorted(b.need) for b in sheet] == [["aceite", "garbanzo"], ["aceite", "lenteja"]]
    assert sheet[0].need["garbanzo"] == pytest.approx(sun)
    assert sheet[1].need["lenteja"] == pytest.approx(mon)
    week = needs(data, db, plan_for(data, MONDAY), MONDAY)
    assert week["garbanzo"] == pytest.approx(sun)
    assert week["lenteja"] == pytest.approx(mon)


def fresh(data_dir, **days):
    raw = yaml.safe_load((data_dir / "ingredients.yaml").read_text())
    for iid, n in days.items():
        raw[iid]["keeps_days"] = n
    (data_dir / "ingredients.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    return load(data_dir)


@pytest.mark.parametrize(("cook", "kept"), [(1, True), (5, False)])
def test_a_fresh_mark_holds_only_if_it_still_keeps_on_the_day_it_is_used(data_dir, db, cook, kept):
    """Chicken marked «I have it» on Monday keeps two days: it covers Tuesday's lunch, but the
    list must still buy it for Saturday's."""
    data = fresh(data_dir, pollo=2)
    days = [day(D(n)) for n in range(7)]
    days[cook] = day(D(cook), "pollo-0")
    plan = Plan(MONDAY, 1, 0, days, [cooked(D(cook), "pollo-0", D(cook), morning=True)])
    write(data, plan)
    db.set_have("pollo", True, D(0))
    db.set_have("aceite", True, D(0))  # keeps: off the list whatever day uses it
    shop = shopping_list(data, db, plan_for(data, MONDAY), MONDAY, today=D(0))
    have = {i.id for i in shop.have}
    assert "aceite" in have and "aceite" not in on_list(shop)
    assert ("pollo" in have) is kept
    assert ("pollo" in on_list(shop)) is not kept


# ---------------------------------------------------------------- guests, once, from the plan
# that owns their date


def at(d, meal="lunch"):
    return {f"{d.isoformat()}_{meal}": 3}


def three_ways(data, db, cook, iid):
    """What the cook day's week buys of an ingredient, what the pantry takes out on the cook day
    and what that day's batch sheets ask for: the three must agree."""
    monday = cook - dt.timedelta(days=cook.weekday())
    bought = needs(data, db, plan_for(data, monday), monday).get(iid, 0)
    used = Walk(data, db).uses(cook).get(iid, 0)
    sheets = session_sheets(data, db, Plans(data), cook)
    asked = sum(b.need.get(iid, 0) for _, dishes in sheets for b in dishes)
    return bought, used, asked


def sheet_guests(data, db, cook):
    return {
        c.eat: c.servings.get("guests", 0)
        for _, dishes in session_sheets(data, db, Plans(data), cook)
        for b in dishes
        for c in b.containers
    }


def test_guests_at_a_lunch_cooked_before_its_plan_are_bought_in_the_cook_week(data_dir, db):
    """Three guests at the next plan's Tuesday lunch, cooked on this week's Saturday: this week's
    list buys their lentils and oil, the pantry takes them out on Saturday, the sheet cooks them,
    and next week's list does not buy them again."""
    data = load(data_dir)
    week = Plan(MONDAY, 1, 0, [day(D(n)) for n in range(7)], [])
    nxt = Plan(
        D(7), 1, 0, [day(D(7)), day(D(8), "legumbre-1", D(5))], [cooked(D(5), "legumbre-1", D(8))]
    )
    write(data, week, nxt)
    data = load_with_guests(data_dir, at(D(8)))
    lentils = 70 * (lunch(data, db, D(8)) + 3)
    oil = 8 * (lunch(data, db, D(8)) + 3)
    assert three_ways(data, db, D(5), "lenteja") == pytest.approx((lentils,) * 3)
    assert three_ways(data, db, D(5), "aceite") == pytest.approx((oil,) * 3)
    assert sheet_guests(data, db, D(5)) == {D(8): 3}
    assert "lenteja" not in needs(data, db, plan_for(data, D(7)), D(7))


def test_guests_at_a_lunch_two_plans_cover_count_once_from_the_newer_plan(data_dir, db):
    """The old plan cooked next Monday's lunch on Saturday; a new draw over next Monday cooks it
    that morning. The three guests are bought once, in next week, as the new plan cooks it."""
    data = load(data_dir)
    old = Plan(
        MONDAY,
        2,
        0,
        [day(D(n)) for n in range(7)] + [day(D(7), "legumbre-1", D(5))],
        [cooked(D(5), "legumbre-1", D(7))],
    )
    new = Plan(
        D(7), 1, 0, [day(D(7), "legumbre-1")], [cooked(D(7), "legumbre-1", D(7), morning=True)]
    )
    write(data, old, new)
    data = load_with_guests(data_dir, at(D(7)))
    assert three_ways(data, db, D(5), "lenteja") == (0, 0, 0)
    lentils = 70 * (lunch(data, db, D(7)) + 3)
    assert three_ways(data, db, D(7), "lenteja") == pytest.approx((lentils,) * 3)
    assert sheet_guests(data, db, D(5)) == {}
    assert sheet_guests(data, db, D(7)) == {D(7): 3}


def test_guests_at_a_swapped_lunch_in_a_merged_session_eat_the_swap(data_dir, db):
    """Saturday cooks Sunday's chickpea stew for this plan and Monday's for the next plan, whose
    Monday swaps chickpeas for lentils and has three guests: the guests' share is lentils too."""
    data = load(data_dir)
    this = Plan(
        MONDAY,
        1,
        0,
        [day(D(n)) for n in range(6)] + [day(D(6), "legumbre-0", D(5))],
        [cooked(D(5), "legumbre-0", D(6))],
    )
    swap = Swap("lunch", "garbanzo", "lenteja")
    nxt = Plan(
        D(7), 1, 0, [day(D(7), "legumbre-0", D(5), [swap])], [cooked(D(5), "legumbre-0", D(7))]
    )
    write(data, this, nxt)
    data = load_with_guests(data_dir, at(D(7)))
    sun, mon = 70 * lunch(data, db, D(6)), 70 * (lunch(data, db, D(7)) + 3)
    assert three_ways(data, db, D(5), "garbanzo") == pytest.approx((sun,) * 3)
    assert three_ways(data, db, D(5), "lenteja") == pytest.approx((mon,) * 3)
    assert sheet_guests(data, db, D(5)) == {D(6): 0, D(7): 3}


def load_with_guests(data_dir, guests_at):
    path = data_dir / "household.yaml"
    hh = yaml.safe_load(path.read_text())
    hh["guests"] = guests_at
    path.write_text(yaml.safe_dump(hh, allow_unicode=True))
    return load(data_dir)
