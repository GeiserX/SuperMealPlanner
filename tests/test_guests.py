"""Guests at any meal the household names (`<weekday>_<meal>`), not only Sunday lunch: they are
bought for, cooked for and thawed for on the day they eat, and an occasion the app cannot place is
refused instead of ignored."""

import datetime as dt

import pytest
import yaml

from supermealplanner import changes
from supermealplanner.db import DB
from supermealplanner.model import DataError, check, load
from supermealplanner.planner import generate
from supermealplanner.portions import batch_sheet, needs, servings_by_eater, thaw_for

from .conftest import MONDAY

SATURDAY = MONDAY + dt.timedelta(days=5)


def _guests(data_dir, guests: dict) -> None:
    path = data_dir / "household.yaml"
    hh = yaml.safe_load(path.read_text())
    hh["guests"] = guests
    path.write_text(yaml.safe_dump(hh, allow_unicode=True))


def _frozen(data_dir, ids) -> None:
    path = data_dir / "ingredients.yaml"
    ings = yaml.safe_load(path.read_text())
    for iid in ids:
        ings[iid]["frozen"] = True
    path.write_text(yaml.safe_dump(ings, allow_unicode=True))


def _saturday_lunch(plan):
    """The batch dish whose containers include Saturday's lunch, and its session."""
    return next((s, x) for s in plan.sessions for x in s.dishes if SATURDAY in x.eat)


@pytest.fixture
def week(data_dir, tmp_path):
    """One plan drawn without guests, then the household's data with and without them."""
    before = load(data_dir)
    plan = generate(before, MONDAY, 4)
    return plan, before, DB(tmp_path / "g.db")


def test_saturday_lunch_guests_are_on_the_weeks_shopping_list(data_dir, week):
    plan, before, db = week
    _guests(data_dir, {"sunday_lunch": 0, "saturday_lunch": 4})
    after = load(data_dir)
    rows = servings_by_eater(after, db, plan, MONDAY)
    assert sum(row.get("guests", 0) for row in rows.values()) == 4
    _s, x = _saturday_lunch(plan)
    r = after.recipes[x.recipe]
    grew = {
        k: v - needs(before, db, plan, MONDAY).get(k, 0)
        for k, v in needs(after, db, plan, MONDAY).items()
    }
    for item in r.ingredients:
        assert grew[item.id] == pytest.approx(4 * item.qty)


def test_saturday_lunch_guests_are_in_that_days_container_on_the_batch_sheet(data_dir, week):
    plan, _before, db = week
    _guests(data_dir, {"saturday_lunch": 4})
    after = load(data_dir)
    s, x = _saturday_lunch(plan)
    dish = next(b for b in batch_sheet(after, db, plan, s.date) if b.recipe.id == x.recipe)
    for c in dish.containers:
        assert c.servings.get("guests", 0) == (4 if c.eat == SATURDAY else 0)
    assert dish.eaters["guests"] == 4


def test_saturday_lunch_guests_are_thawed_for_on_saturday(data_dir, week):
    plan, before, db = week
    _s, x = _saturday_lunch(plan)
    r = before.recipes[x.recipe]
    _frozen(data_dir, [item.id for item in r.ingredients])
    before = load(data_dir)
    _guests(data_dir, {"saturday_lunch": 4})
    after = load(data_dir)

    def lunch(data):
        return {
            t.ingredient.id: t.qty for t in thaw_for(data, db, plan, SATURDAY) if t.meal == "lunch"
        }

    was, now = lunch(before), lunch(after)
    assert was
    for item in r.ingredients:
        assert now[item.id] == pytest.approx(was[item.id] + 4 * item.qty)


def test_dinner_guests_are_bought_and_thawed_for_on_their_day(data_dir, week):
    plan, before, db = week
    d = plan.day(SATURDAY)
    r = before.recipes[d.dinner]
    _frozen(data_dir, [item.id for item in r.ingredients])
    before = load(data_dir)
    _guests(data_dir, {"saturday_dinner": 2})
    after = load(data_dir)
    rows = servings_by_eater(after, db, plan, MONDAY)
    assert sum(row.get("guests", 0) for row in rows.values()) == 2

    def dinner(data):
        return {
            t.ingredient.id: t.qty for t in thaw_for(data, db, plan, SATURDAY) if t.meal == "dinner"
        }

    for item in r.ingredients:
        assert dinner(after)[item.id] == pytest.approx(dinner(before)[item.id] + 2 * item.qty)
    # the other days of the week have no guests
    friday = SATURDAY - dt.timedelta(days=1)
    assert thaw_for(after, db, plan, friday) == thaw_for(before, db, plan, friday)


@pytest.mark.parametrize(
    "guests, says",
    [
        ({"party": 2}, "party"),
        ({"sunday_brunch": 2}, "sunday_brunch"),
        ({"sunday": 2}, "sunday"),
        ({"saturday_side": 1}, "saturday_side"),
        ({"Saturday_lunch": 1}, "Saturday_lunch"),
        ({"saturday_lunch": -1}, "saturday_lunch"),
    ],
)
def test_smp_check_refuses_a_guest_occasion_it_cannot_place(data_dir, guests, says):
    _guests(data_dir, guests)
    with pytest.raises(DataError, match=f"guests.*{says}"):
        check(data_dir, health=False)


def test_smp_check_takes_any_weekday_and_meal(data_dir):
    _guests(
        data_dir,
        {"sunday_lunch": 4, "saturday_lunch": 6, "friday_dinner": 2, "monday_breakfast": 0},
    )
    assert check(data_dir, health=False).startswith("ok")


@pytest.mark.parametrize("occasion", ["party", "sunday_brunch"])
def test_the_chat_cannot_set_guests_for_an_occasion_the_app_would_ignore(data_dir, data, occasion):
    p = changes.parse({"asked": True, "set": {f"household.guests.{occasion}": 2}}, data, "ana")
    with pytest.raises(
        changes.ChangeError, match=f"(?s)would not validate.*{occasion}.*saturday_lunch"
    ):
        changes.validate(data_dir, changes.render(data_dir, p))


def test_the_chat_can_set_guests_for_saturday_lunch(data_dir, data):
    p = changes.parse({"asked": True, "set": {"household.guests.saturday_lunch": 6}}, data, "ana")
    changes.validate(data_dir, changes.render(data_dir, p))


def _tag_guests(data_dir, ids) -> None:
    for rid in ids:
        path = data_dir / "recipes" / f"{rid}.yaml"
        r = yaml.safe_load(path.read_text())
        r["tags"] = [*r["tags"], "guests"]
        path.write_text(yaml.safe_dump(r, allow_unicode=True))


def _saturday_guest_dinners(data_dir) -> int:
    data = load(data_dir)
    n = 0
    for w in range(8):
        plan = generate(data, MONDAY + dt.timedelta(days=28 * w), 4)
        n += sum(data.recipes[d.dinner].has("guests") for d in plan.days if d.date.weekday() == 5)
    return n


def test_the_planner_leans_to_guest_dishes_where_the_household_has_guests(data_dir):
    _tag_guests(data_dir, [f"merluza-cena-{i}" for i in range(4)])
    without = _saturday_guest_dinners(data_dir)
    _guests(data_dir, {"saturday_dinner": 4})
    assert _saturday_guest_dinners(data_dir) >= without + 5


def test_sunday_lunch_guests_leave_the_plan_as_it_was(data_dir):
    """Sundays always leaned to guest dishes: naming Sunday lunch guests changes no dish."""
    plan = generate(load(data_dir), MONDAY, 4)
    _guests(data_dir, {"sunday_lunch": 4})
    again = generate(load(data_dir), MONDAY, 4)
    assert again.days == plan.days and again.sessions == plan.sessions
