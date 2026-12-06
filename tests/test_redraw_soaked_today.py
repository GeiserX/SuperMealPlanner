"""A redraw today and the dried foods already soaked for today: what the saved task list had the
household soak the evening before, and the chat's soak reminders."""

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


def _remind_soak(data, db, recipe, date):
    evening = dt.datetime.combine(date - DAY, dt.time(21), ZoneInfo(data.household.timezone))
    rid = db.add_reminder(
        1, "ana", evening.timestamp(), "Soak it.", recipe=recipe, date=str(date), kind="soak"
    )
    assert db.settle_reminder(rid, "sent")


def _redraw(start=START):
    return menu.Op("regenerate", {"from": start})


@pytest.mark.parametrize("reminded", [True, False])
def test_a_soak_reminder_for_tonights_dinner_lets_the_redraw_keep_it(data, reminded):
    original, path, db = _case(data)
    original.day(TODAY).dinner = FAVORITE
    _save(data, original)
    if reminded:
        _remind_soak(data, db, FAVORITE, TODAY)

    menu.apply(data, [_redraw()], TODAY)

    result = planner.load_plan(path)
    assert result.days[:-1] == original.days[:-1]
    assert result.day(TODAY).dinner == (FAVORITE if reminded else READY)
    assert planner.validate(data, result) == []


def test_a_soak_reminder_for_a_dinner_swapped_to_the_dried_pulse_counts_that_pulse(data):
    original, path, db = _case(data)
    original.day(TODAY).swaps = [planner.Swap("dinner", "garbanzo", DRY)]
    _save(data, original)
    _remind_soak(data, db, READY, TODAY)

    menu.apply(data, [_redraw()], TODAY)

    assert planner.load_plan(path).day(TODAY).dinner == FAVORITE


def test_a_soak_reminder_for_another_day_does_not_count_today(data):
    _, path, db = _case(data)
    _remind_soak(data, db, FAVORITE, TODAY + DAY)

    menu.apply(data, [_redraw()], TODAY)

    assert planner.load_plan(path).day(TODAY).dinner == READY


def test_the_soak_before_a_pot_today_counts_for_any_dish_with_that_food(data):
    original, path, _ = _case(data)
    menu._put_lunch(original, original.day(TODAY), _dry_pot(data), TODAY)
    _save(data, original)

    menu.apply(data, [_redraw()], TODAY)

    assert planner.load_plan(path).day(TODAY).dinner == FAVORITE


def test_a_pot_tomorrow_soaks_this_evening_and_does_not_count_today(data):
    original, path, _ = _case(data)
    later = planner.generate(data, TODAY + DAY, 4, previous=original)
    menu._put_lunch(later, later.day(TODAY + DAY), _dry_pot(data), TODAY + DAY)
    _save(data, later)

    menu.apply(data, [_redraw()], TODAY)

    assert planner.load_plan(path).day(TODAY).dinner == READY


def test_a_pot_today_swapped_to_the_dried_pulse_counts(data):
    original, path, db = _case(data)
    ready_pot = _recipe(
        data, "review-ready-pot", base="legumbre-0", ingredients=data.recipes[READY].ingredients
    )
    day = original.day(TODAY)
    menu._put_lunch(original, day, ready_pot, TODAY)
    day.swaps = [planner.Swap("lunch", "garbanzo", DRY)]
    db.mark_task(tasks.session_key(TODAY, True), tasks.DONE, "ana")
    _save(data, original)

    menu.apply(data, [_redraw()], TODAY)

    result = planner.load_plan(path).day(TODAY)
    assert (result.lunch, result.swaps) == (ready_pot, day.swaps)
    assert result.dinner == FAVORITE


def test_tomorrows_lunch_swapped_to_the_dried_pulse_counts_for_its_pot_today(data):
    original, path, _ = _case(data)
    saturday = TODAY - DAY
    ready_pot = _recipe(
        data, "review-ready-pot", base="legumbre-0", ingredients=data.recipes[READY].ingredients
    )
    menu._put_lunch(original, original.day(TODAY), ready_pot, saturday)
    original.day(TODAY).swaps = [planner.Swap("lunch", "garbanzo", DRY)]
    data.recipes[FAVORITE].season = [10, 11]
    _save(data, original)

    menu.apply(data, [_redraw()], saturday)

    assert planner.load_plan(path).day(saturday).dinner == FAVORITE


def test_a_pot_that_a_saved_pause_moved_to_today_counts(data):
    original, path, db = _case(data)
    dry_pot = _dry_pot(data)
    menu._put_lunch(original, original.day(TODAY), dry_pot, TODAY - DAY)
    _save(data, original)
    planner.save_paused(data, {TODAY - DAY})
    assert planner.Plans(data).day(TODAY).lunch_cook == TODAY
    db.mark_task(tasks.session_key(TODAY, True), tasks.DONE, "ana")

    menu.apply(data, [_redraw()], TODAY)

    result = planner.load_plan(path).day(TODAY)
    assert (result.lunch, result.lunch_cook) == (dry_pot, TODAY)
    assert result.dinner == FAVORITE


def test_a_dinner_a_saved_pause_hid_does_not_count_after_a_resume(data):
    original, path, db = _case(data)
    original.day(TODAY).dinner = FAVORITE
    _save(data, original)
    _remind_soak(data, db, FAVORITE, TODAY + DAY)  # a reminder for another day: no soak today
    planner.save_paused(data, {TODAY})

    menu.apply(data, [menu.Op("resume", {"from": TODAY, "to": TODAY}), _redraw()], TODAY)

    assert planner.load_plan(path).day(TODAY).dinner == READY


@pytest.mark.parametrize("shadow", ["dinner", "pot"])
def test_a_meal_of_a_plan_a_newer_plan_replaces_does_not_count(data, shadow):
    _, path, _ = _case(data, overlap=True)
    older = planner.load_plan(planner.plans_dir(data) / f"{START - DAY * 7}.yaml")
    if shadow == "dinner":
        older.day(TODAY).dinner = FAVORITE
    else:
        menu._put_lunch(older, older.day(TODAY), _dry_pot(data), TODAY)
    _save(data, older)
    assert planner.Plans(data).day(TODAY).dinner == READY

    menu.apply(data, [_redraw()], TODAY)

    assert planner.load_plan(path).day(TODAY).dinner == READY


@pytest.mark.parametrize("kind", ["pause", "shift"])
@pytest.mark.parametrize("edit_first", [True, False])
def test_the_soaked_foods_are_read_before_the_blocks_edits(data, monkeypatch, kind, edit_first):
    original, _, _ = _case(data)
    menu._put_lunch(original, original.day(TODAY), _dry_pot(data), TODAY)
    _save(data, original)
    real_generate = menu.generate
    passed = []

    def record(*args, **kwargs):
        passed.append(kwargs.get("soaked"))
        return real_generate(*args, **kwargs)

    monkeypatch.setattr(menu, "generate", record)
    edit = (
        menu.Op("pause", {"from": TODAY, "to": TODAY})
        if kind == "pause"
        else menu.Op("shift", {"from": TODAY, "weeks": 1})
    )
    menu.apply(data, [edit, _redraw()] if edit_first else [_redraw(), edit], TODAY)

    assert passed == [{DRY}]


def test_the_opening_pot_of_a_later_plan_counts_before_that_plan_starts(data, monkeypatch):
    original, _, _ = _case(data)
    later_start = TODAY + DAY
    later = planner.generate(data, later_start, 4, today=TODAY - DAY * 3, previous=original)
    menu._put_lunch(later, later.day(later_start), _dry_pot(data), TODAY)
    _save(data, later)
    real_generate = menu.generate
    passed = []

    def record(*args, **kwargs):
        passed.append(kwargs.get("soaked"))
        return real_generate(*args, **kwargs)

    monkeypatch.setattr(menu, "generate", record)
    menu.apply(data, [_redraw(later_start)], TODAY)

    assert passed == [{DRY}]
