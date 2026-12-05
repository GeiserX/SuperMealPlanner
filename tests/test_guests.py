"""Guests at any meal the household names, not only Sunday lunch: every week (`<weekday>_<meal>`)
or on one date (`<YYYY-MM-DD>_<meal>`). They are bought for, cooked for and thawed for on the day
they eat, and an occasion the app cannot place is refused instead of ignored."""

import datetime as dt
import re

import pytest
import yaml

from supermealplanner import changes
from supermealplanner.db import DB
from supermealplanner.model import DataError, check, load
from supermealplanner.planner import generate
from supermealplanner.portions import batch_sheet, needs, recipe_of, servings_by_eater, thaw_for

from .conftest import MONDAY

SATURDAY = MONDAY + dt.timedelta(days=5)
NEXT_SATURDAY = SATURDAY + dt.timedelta(days=7)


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
    assert _guests_in_week(after, db, plan, MONDAY) == 4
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


# Guests for one day: <YYYY-MM-DD>_<meal> applies on that date only and wins over <weekday>_<meal>.


def _lunch_dishes(plan, day):
    """Each batch dish whose containers include `day`'s lunch, with its session."""
    return [(s, x) for s in plan.sessions for x in s.dishes if day in x.eat]


def _guests_in_week(data, db, plan, monday) -> float:
    """Guest servings of the week's main dishes (lunch guests eat the side salad on top)."""
    rows = servings_by_eater(data, db, plan, monday)
    return sum(
        row.get("guests", 0) for k, row in rows.items() if not recipe_of(data, k).has("side")
    )


def test_a_dated_lunch_is_bought_for_on_its_date_only(data_dir, week):
    plan, _before, db = week
    _guests(data_dir, {f"{SATURDAY}_lunch": 4})
    after = load(data_dir)
    assert _guests_in_week(after, db, plan, MONDAY) == 4
    assert _guests_in_week(after, db, plan, MONDAY + dt.timedelta(days=7)) == 0


def test_a_dated_lunch_is_in_that_days_container_only(data_dir, week):
    plan, _before, db = week
    _guests(data_dir, {f"{SATURDAY}_lunch": 4})
    after = load(data_dir)
    for day, want in ((SATURDAY, 4), (NEXT_SATURDAY, 0)):
        for s, x in _lunch_dishes(plan, day):
            dish = next(b for b in batch_sheet(after, db, plan, s.date) if b.recipe.id == x.recipe)
            for c in dish.containers:
                assert c.servings.get("guests", 0) == (want if c.eat == day else 0)


def test_a_dated_lunch_is_thawed_for_on_its_date_only(data_dir, week):
    plan, before, db = week
    ids = {
        item.id
        for day in (SATURDAY, NEXT_SATURDAY)
        for _s, x in _lunch_dishes(plan, day)
        for item in before.recipes[x.recipe].ingredients
    }
    _frozen(data_dir, ids)
    before = load(data_dir)
    _guests(data_dir, {f"{SATURDAY}_lunch": 4})
    after = load(data_dir)

    def lunch(data, day):
        return {t.ingredient.id: t.qty for t in thaw_for(data, db, plan, day) if t.meal == "lunch"}

    (_s, x), *_ = _lunch_dishes(plan, SATURDAY)
    for item in after.recipes[x.recipe].ingredients:
        assert lunch(after, SATURDAY)[item.id] == pytest.approx(
            lunch(before, SATURDAY)[item.id] + 4 * item.qty
        )
    assert lunch(before, NEXT_SATURDAY)
    assert lunch(after, NEXT_SATURDAY) == lunch(before, NEXT_SATURDAY)


def test_a_dated_zero_cancels_the_weekly_guests_on_that_day_only(data_dir, week):
    plan, _before, db = week
    _guests(data_dir, {"saturday_lunch": 4, f"{SATURDAY}_lunch": 0})
    after = load(data_dir)
    assert after.household.guests_at(SATURDAY, "lunch") == 0
    assert after.household.guests_at(NEXT_SATURDAY, "lunch") == 4
    assert _guests_in_week(after, db, plan, MONDAY) == 0
    assert _guests_in_week(after, db, plan, MONDAY + dt.timedelta(days=7)) == 4


def test_a_dated_key_wins_over_the_weekday_key(data_dir):
    _guests(data_dir, {"saturday_lunch": 4, f"{SATURDAY}_lunch": 6, f"{SATURDAY}_dinner": 2})
    hh = load(data_dir).household
    assert hh.guests_at(SATURDAY, "lunch") == 6
    assert hh.guests_at(SATURDAY, "dinner") == 2
    assert hh.guests_at(NEXT_SATURDAY, "lunch") == 4
    assert hh.guests_at(NEXT_SATURDAY, "dinner") == 0
    assert hh.guests_at(SATURDAY - dt.timedelta(days=1), "lunch") == 0


BOTH_FORMS = re.escape("<weekday>_<meal>") + ".*" + re.escape("<YYYY-MM-DD>_<meal>")


@pytest.mark.parametrize("key", ["2026-02-30_lunch", "2026-12-12_brunch", "12-12-2026_lunch"])
def test_smp_check_refuses_a_dated_key_it_cannot_place_and_names_both_forms(data_dir, key):
    _guests(data_dir, {key: 4})
    with pytest.raises(DataError, match=f"(?s)guests.*{re.escape(key)}.*{BOTH_FORMS}"):
        check(data_dir, health=False)


@pytest.mark.parametrize("n", [-1, float("nan"), float("inf")])
def test_smp_check_refuses_a_dated_count_that_is_not_servings(data_dir, n):
    _guests(data_dir, {"2026-12-12_lunch": n})
    with pytest.raises(DataError, match=r"guests\.2026-12-12_lunch: .* 0 or more"):
        check(data_dir, health=False)


def test_smp_check_takes_dated_keys_past_ones_too(data_dir):
    _guests(data_dir, {"sunday_lunch": 4, "2026-12-12_lunch": 6, "2020-02-29_dinner": 0})
    assert check(data_dir, health=False).startswith("ok")


def test_the_chat_sets_and_removes_guests_for_one_day(data_dir, data):
    """The AI's block, the comment-keeping writer and the app's reader all keep the dated key as
    the text it is, never a date."""
    _clean, raw = changes.extract(
        "Done.\n```change\nasked: true\nset:\n  household.guests.2026-12-12_lunch: 4\n```"
    )
    texts = changes.render(data_dir, changes.parse(raw, data, "ana"))
    changes.validate(data_dir, texts)
    assert re.search(r"(?m)^  2026-12-12_lunch: 4$", texts["household.yaml"])
    (data_dir / "household.yaml").write_text(texts["household.yaml"], encoding="utf-8")
    assert list(yaml.safe_load(texts["household.yaml"])["guests"]) == ["2026-12-12_lunch"]
    again = load(data_dir)
    assert again.household.guests["2026-12-12_lunch"] == 4
    assert again.household.guests_at(dt.date(2026, 12, 12), "lunch") == 4

    # another change from the chat saves the file again and leaves the dated key as it was
    p = changes.parse({"asked": True, "set": {"household.lunch_time": "14:30"}}, again, "ana")
    texts = changes.render(data_dir, p)
    assert re.search(r"(?m)^  2026-12-12_lunch: 4$", texts["household.yaml"])
    (data_dir / "household.yaml").write_text(texts["household.yaml"], encoding="utf-8")

    # null removes it
    p = changes.parse(
        {"asked": True, "set": {"household.guests.2026-12-12_lunch": None}}, load(data_dir), "ana"
    )
    texts = changes.render(data_dir, p)
    changes.validate(data_dir, texts)
    assert "2026-12-12" not in texts["household.yaml"]
    (data_dir / "household.yaml").write_text(texts["household.yaml"], encoding="utf-8")
    assert load(data_dir).household.guests_at(dt.date(2026, 12, 12), "lunch") == 0


def test_the_planner_leans_to_guest_dishes_on_a_dated_day(data_dir):
    """Guests on every Saturday the plans cover, one dated key each, draw the same plans as a
    weekly Saturday key, and lean to guest dishes the same way."""
    _tag_guests(data_dir, [f"merluza-cena-{i}" for i in range(4)])
    without = _saturday_guest_dinners(data_dir)
    _guests(data_dir, {"saturday_dinner": 4})
    weekly = _saturday_guest_dinners(data_dir)
    _guests(data_dir, {f"{SATURDAY + dt.timedelta(days=7 * k)}_dinner": 4 for k in range(32)})
    assert _saturday_guest_dinners(data_dir) == weekly >= without + 5


def test_lunch_guests_eat_the_side_salad_too(data_dir, week):
    plan, _before, db = week
    day = next(d for d in plan.days if d.side)
    _guests(data_dir, {f"{day.date}_lunch": 3})
    after = load(data_dir)
    monday = day.date - dt.timedelta(days=day.date.weekday())
    rows = servings_by_eater(after, db, plan, monday)
    side = [k for k in rows if recipe_of(after, k).id == day.side]
    assert sum(rows[k].get("guests", 0) for k in side) == 3


def test_guests_add_nothing_to_a_side_that_is_brought(data_dir, week):
    """A side tagged out (someone brings it) needs no guest servings, even at a lunch at home."""
    plan, _before, db = week
    day = next(d for d in plan.days if d.side)
    _guests(data_dir, {f"{day.date}_lunch": 3})
    after = load(data_dir)
    after.recipes[day.side].tags.append("out")
    monday = day.date - dt.timedelta(days=day.date.weekday())
    rows = servings_by_eater(after, db, plan, monday)
    side = [k for k in rows if recipe_of(after, k).id == day.side]
    assert side and sum(rows[k].get("guests", 0) for k in side) == 0
    lunch = [k for k in rows if recipe_of(after, k).id == day.lunch]
    assert sum(rows[k].get("guests", 0) for k in lunch) == 3


def test_the_plan_check_sees_the_guests(data_dir, week):
    from supermealplanner import verifier
    from supermealplanner.planner import plans_dir

    plan, before, db = week
    plan.save(plans_dir(before) / f"{MONDAY}.yaml")
    _text, key = verifier.plan_brief(before, db, MONDAY)
    _guests(data_dir, {f"{SATURDAY}_dinner": 2})
    text, guest_key = verifier.plan_brief(load(data_dir), db, MONDAY)
    assert guest_key != key
    assert f"{SATURDAY} dinner: 2" in text
    _guests(data_dir, {"sunday_lunch": 0})  # no guests: the brief is as it was
    assert verifier.plan_brief(load(data_dir), db, MONDAY)[1] == key


def test_the_check_after_an_answer_sees_the_guests(data_dir, week):
    """A change to one meal is judged with the week's guests, as the plan check judges it."""
    from supermealplanner import verifier
    from supermealplanner.planner import plans_dir

    plan, before, db = week
    plan.save(plans_dir(before) / f"{MONDAY}.yaml")
    _guests(data_dir, {f"{SATURDAY}_dinner": 4})
    data = load(data_dir)
    after = verifier.week(data, data, db, MONDAY, None, (), [], set())
    assert [g.split(":")[0] for g in after["guests"]] == [f"{SATURDAY} dinner"]
    assert f"{SATURDAY} dinner: 4" in verifier.brief(data, MONDAY, "-", [], after, None)


def test_the_checks_leave_out_guests_at_a_meal_eaten_out(data_dir, week):
    """Guests at a meal eaten out (tag `out`) eat no food from home: no check asks for it."""
    from supermealplanner import verifier
    from supermealplanner.planner import plans_dir

    plan, before, db = week
    rid = plan.day(SATURDAY).dinner
    path = data_dir / "recipes" / f"{rid}.yaml"
    raw = yaml.safe_load(path.read_text())
    raw["tags"] = [*raw.get("tags", []), "out"]
    path.write_text(yaml.safe_dump(raw, allow_unicode=True))
    plan.save(plans_dir(before) / f"{MONDAY}.yaml")
    _guests(data_dir, {f"{SATURDAY}_dinner": 4, f"{SATURDAY}_lunch": 2})
    data = load(data_dir)
    assert f"{SATURDAY} dinner" not in verifier.plan_brief(data, db, MONDAY)[0]
    after = verifier.week(data, data, db, MONDAY, None, (), [], set())
    assert [g.split(":")[0] for g in after["guests"]] == [f"{SATURDAY} lunch"]
