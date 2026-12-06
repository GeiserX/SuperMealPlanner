"""A redraw today and the dishes it may cook today though they need a soak: the ones the saved
plans, as the household sees them, already cook today. Soaks count by dish, as the doctor reads
them, and come from the plans alone, so a preview on a copy of the plans agrees."""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from supermealplanner import menu, planner, tasks
from supermealplanner.db import DB

DAY = dt.timedelta(days=1)
START = dt.date(2026, 10, 5)
TODAY = dt.date(2026, 11, 1)
DRY = "review-dry-pulse"
FAVORITE = "review-favorite"
READY = "review-ready"


def _rules(data):
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.salad_daily = False
    rules.max_repeats_per_4_weeks = 20


def _pulse(data):
    data.ingredients[DRY] = data.ingredients["garbanzo"].model_copy(
        update={"id": DRY, "soak": True}
    )
    return data.recipes["legumbre-0"].ingredients[0].model_copy(update={"id": DRY})


def _recipe(data, rid, *, base="crema-legumbre-0", **changes):
    data.recipes[rid] = data.recipes[base].model_copy(update={"id": rid, **changes})
    return rid


def _save(data, plan):
    path = planner.plans_dir(data) / f"{plan.start}.yaml"
    plan.save(path)
    return path


def _case(data, *, overlap=False):
    """A 4-week plan that ends today. Tonight a liked dinner needs the dried pulse and a disliked
    one does not; only those two are in season."""
    _rules(data)
    if overlap:
        _save(data, planner.generate(data, START - DAY * 7, weeks=8))
    original = planner.generate(data, START, weeks=4)
    pulse = _pulse(data)
    for recipe in data.recipes.values():
        if "dinner" in recipe.meals and not recipe.has("side"):
            recipe.season = [10]
    _recipe(data, FAVORITE, season=[11], ingredients=[pulse])
    _recipe(data, READY, season=[11], ingredients=[pulse.model_copy(update={"id": "garbanzo"})])
    original.day(TODAY).dinner = READY
    menu._put_lunch(original, original.day(TODAY), "pollo-0", TODAY)
    db = DB(data.state / "supermealplanner.db")
    db.rate(FAVORITE, "ana", 1, TODAY)
    db.rate(READY, "ana", -1, TODAY)
    path = _save(data, original)
    return original, path, db


def _dry_pot(data):
    return _recipe(
        data, "review-dry-pot", base="legumbre-0", ingredients=data.recipes[FAVORITE].ingredients
    )


def _redraw(start=START):
    return menu.Op("regenerate", {"from": start})


def _apply(data, monkeypatch, ops, today=TODAY):
    """menu.apply, and the dishes that each redraw got as cooked today."""
    real = menu.generate
    passed = []

    def record(*args, **kwargs):
        passed.append(kwargs.get("soaked"))
        return real(*args, **kwargs)

    monkeypatch.setattr(menu, "generate", record)
    menu.apply(data, ops, today)
    return passed


@pytest.mark.parametrize("saved", [FAVORITE, READY])
def test_a_redraw_keeps_tonights_dinner_only_when_the_saved_plan_had_it(data, saved):
    original, path, _ = _case(data)
    original.day(TODAY).dinner = saved
    _save(data, original)

    menu.apply(data, [_redraw()], TODAY)

    result = planner.load_plan(path)
    assert result.days[:-1] == original.days[:-1]
    assert result.day(TODAY).dinner == saved
    assert planner.validate(data, result) == []


def test_the_saved_dinner_counts_for_its_own_dish_only(data):
    original, path, db = _case(data)
    other = _recipe(
        data, "review-other-favorite", season=[11], ingredients=data.recipes[FAVORITE].ingredients
    )
    db.rate(other, "ana", 1, TODAY)
    db.rate(other, "luis", 1, TODAY)
    db.rate(FAVORITE, "ana", 0, TODAY)  # neutral: the liked dish would win if its food counted
    original.day(TODAY).dinner = FAVORITE
    _save(data, original)

    menu.apply(data, [_redraw()], TODAY)

    assert planner.load_plan(path).day(TODAY).dinner == FAVORITE


def test_a_soak_reminder_does_not_count_without_the_saved_dish(data, monkeypatch):
    _, path, db = _case(data)
    evening = dt.datetime.combine(TODAY - DAY, dt.time(21), ZoneInfo(data.household.timezone))
    rid = db.add_reminder(
        1, "ana", evening.timestamp(), "Soak it.", recipe=FAVORITE, date=str(TODAY), kind="soak"
    )
    assert db.settle_reminder(rid, "sent")

    passed = _apply(data, monkeypatch, [_redraw()])

    assert FAVORITE not in passed[0]
    assert planner.load_plan(path).day(TODAY).dinner == READY


def test_a_pot_today_counts_and_its_food_does_not_count_for_tonights_dinner(data, monkeypatch):
    original, path, _ = _case(data)
    dry_pot = _dry_pot(data)
    menu._put_lunch(original, original.day(TODAY), dry_pot, TODAY)
    _save(data, original)

    passed = _apply(data, monkeypatch, [_redraw()])

    assert passed == [{dry_pot, READY}]
    assert planner.load_plan(path).day(TODAY).dinner == READY


def test_a_pot_cooked_this_morning_leaves_no_soak_for_tonights_dinner(data):
    original, path, db = _case(data)
    menu._put_lunch(original, original.day(TODAY), _dry_pot(data), TODAY)
    db.mark_task(tasks.session_key(TODAY, True), tasks.DONE, "ana")
    _save(data, original)

    menu.apply(data, [_redraw()], TODAY)

    assert planner.load_plan(path).day(TODAY).dinner == READY


def test_a_pot_tomorrow_does_not_count_today(data, monkeypatch):
    original, _, _ = _case(data)
    later = planner.generate(data, TODAY + DAY, 4, previous=original)
    dry_pot = _dry_pot(data)
    menu._put_lunch(later, later.day(TODAY + DAY), dry_pot, TODAY + DAY)
    _save(data, later)

    assert dry_pot not in _apply(data, monkeypatch, [_redraw()])[0]


def test_a_lunch_cooked_this_morning_outside_a_session_counts(data, monkeypatch):
    original, _, _ = _case(data)
    dry_pot = _dry_pot(data)
    day = original.day(TODAY)
    day.lunch, day.lunch_cook = dry_pot, TODAY
    _save(data, original)

    assert dry_pot in _apply(data, monkeypatch, [_redraw()])[0]


def test_a_lunch_cooked_earlier_does_not_count_today(data, monkeypatch):
    original, _, _ = _case(data)
    dry_pot = _dry_pot(data)
    menu._put_lunch(original, original.day(TODAY), dry_pot, TODAY - DAY)
    _save(data, original)

    assert dry_pot not in _apply(data, monkeypatch, [_redraw()])[0]


@pytest.mark.parametrize("paused", ["yesterday", "today"])
def test_a_pot_counts_on_the_day_the_saved_pause_cooks_it(data, monkeypatch, paused):
    original, _, _ = _case(data)
    dry_pot = _dry_pot(data)
    if paused == "yesterday":  # the pause moved yesterday's pot to today
        menu._put_lunch(original, original.day(TODAY), dry_pot, TODAY - DAY)
        planner.save_paused(data, {TODAY - DAY})
        assert planner.Plans(data).day(TODAY).lunch_cook == TODAY
    else:  # the pause hides today and its pot
        menu._put_lunch(original, original.day(TODAY), dry_pot, TODAY)
        planner.save_paused(data, {TODAY})
    _save(data, original)

    passed = _apply(data, monkeypatch, [_redraw()])

    assert (dry_pot in passed[0]) == (paused == "yesterday")


@pytest.mark.parametrize("shadow", ["dinner", "pot"])
def test_a_meal_of_a_plan_a_newer_plan_replaces_does_not_count(data, monkeypatch, shadow):
    _case(data, overlap=True)
    older = planner.load_plan(planner.plans_dir(data) / f"{START - DAY * 7}.yaml")
    if shadow == "dinner":
        older.day(TODAY).dinner = FAVORITE
        shadowed = FAVORITE
    else:
        shadowed = _dry_pot(data)
        menu._put_lunch(older, older.day(TODAY), shadowed, TODAY)
    _save(data, older)

    assert shadowed not in _apply(data, monkeypatch, [_redraw()])[0]


@pytest.mark.parametrize("kind", ["pause", "shift"])
@pytest.mark.parametrize("edit_first", [True, False])
def test_the_cooked_dishes_are_read_before_the_blocks_edits(data, monkeypatch, kind, edit_first):
    original, _, _ = _case(data)
    dry_pot = _dry_pot(data)
    menu._put_lunch(original, original.day(TODAY), dry_pot, TODAY)
    _save(data, original)
    edit = (
        menu.Op("pause", {"from": TODAY, "to": TODAY})
        if kind == "pause"
        else menu.Op("shift", {"from": TODAY, "weeks": 1})
    )

    passed = _apply(data, monkeypatch, [edit, _redraw()] if edit_first else [_redraw(), edit])

    assert passed == [{dry_pot, READY}]


def test_the_opening_pot_of_a_later_plan_counts_before_that_plan_starts(data, monkeypatch):
    original, _, _ = _case(data)
    later_start = TODAY + DAY
    later = planner.generate(data, later_start, 4, today=TODAY - DAY * 3, previous=original)
    dry_pot = _dry_pot(data)
    menu._put_lunch(later, later.day(later_start), dry_pot, TODAY)
    _save(data, later)

    assert dry_pot in _apply(data, monkeypatch, [_redraw(later_start)])[0]
