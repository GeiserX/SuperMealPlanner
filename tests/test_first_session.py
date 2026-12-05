import datetime as dt
from types import SimpleNamespace

import pytest

from supermealplanner import calendar, cli, doctor, menu, scheduler, tasks
from supermealplanner.db import DB
from supermealplanner.model import Ahead, RecipeItem
from supermealplanner.planner import (
    Plans,
    Swap,
    generate,
    load_plan,
    plan_for,
    plans_dir,
    save_paused,
    validate,
    without,
)
from supermealplanner.portions import batch_sheet, session_sheets

from .conftest import MONDAY

FRIDAY = MONDAY + dt.timedelta(days=4)
SATURDAY = MONDAY + dt.timedelta(days=5)
SUNDAY = MONDAY + dt.timedelta(days=6)
START = MONDAY + dt.timedelta(days=7)
OPENING_LUNCHES = [START + dt.timedelta(days=i) for i in range(3)]


@pytest.fixture
def previous(data):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    plan = generate(data, MONDAY, 1)
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    return plan


def _draw(data, previous):
    plan = generate(data, START, previous=previous, today=MONDAY)
    plan.save(plans_dir(data) / f"{START}.yaml")
    return plan


def test_redraw_of_the_current_week_keeps_lunches_cooked_this_week(data):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    path = plans_dir(data) / f"{MONDAY}.yaml"
    old = generate(data, MONDAY)
    old.save(path)
    wednesday = MONDAY + dt.timedelta(days=2)
    thursday = MONDAY + dt.timedelta(days=3)
    batch = next(s for s in old.sessions if s.date == wednesday)
    future_lunches = [e for dish in batch.dishes for e in dish.eat if e >= thursday]
    assert future_lunches
    db = DB(data.state / "supermealplanner.db")
    db.set_kv(tasks.SINCE, MONDAY.isoformat())
    db.mark_task(tasks.session_key(wednesday, False), tasks.DONE, None)
    before = session_sheets(data, db, Plans(data), wednesday)

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], thursday)

    new = load_plan(path)
    assert [(new.day(e).lunch, new.day(e).lunch_cook) for e in future_lunches] == [
        (old.day(e).lunch, wednesday) for e in future_lunches
    ]
    assert new.days[:3] == old.days[:3]
    assert session_sheets(data, db, Plans(data), wednesday) == before
    assert new.seed != old.seed
    assert validate(data, new) == []


def test_redraw_inside_a_plan_gets_the_saturday_opening_too(data):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    menu.apply(data, [menu.Op("regenerate", {"from": START})], MONDAY)
    assert load_plan(path).days[-1].date == SUNDAY
    first = plan_for(data, START, raw=True).sessions[0]
    assert (first.date, first.morning) == (SATURDAY, False)


def test_redraw_replans_the_lunches_of_a_missed_batch_from_today(data):
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    path = plans_dir(data) / f"{MONDAY}.yaml"
    old = generate(data, MONDAY)
    old.save(path)
    wednesday = MONDAY + dt.timedelta(days=2)
    thursday = MONDAY + dt.timedelta(days=3)
    db = DB(data.state / "supermealplanner.db")
    db.set_kv(tasks.SINCE, MONDAY.isoformat())
    db.mark_task(tasks.session_key(wednesday, False), tasks.NOT_DONE, None)

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], thursday)

    new = load_plan(path)
    assert new.days[:3] == old.days[:3]
    assert all(d.lunch_cook >= thursday for d in new.days[3:])
    assert validate(data, new) == []


def test_opening_lunches_are_cooked_in_the_previous_weeks_batch(data, previous):
    plan = _draw(data, previous)
    assert all(day.lunch_cook == SATURDAY for day in plan.days[:3])
    first = plan.sessions[0]
    assert (first.date, first.morning) == (SATURDAY, False)
    assert [x.eat for x in first.dishes] == [OPENING_LUNCHES[:2], OPENING_LUNCHES[2:]]
    assert not any(s.morning and s.date == START for s in plan.sessions)
    assert plan == generate(data, START, previous=previous, today=MONDAY)

    [(_, merged)] = Plans(data).sessions_on(SATURDAY)
    assert merged.dishes == previous.sessions[-1].dishes + first.dishes


@pytest.mark.parametrize("blocked", ["busy", "avoided", "today", "past", "no today", "no previous"])
def test_opening_lunches_keep_the_monday_session_when_saturday_is_unavailable(
    data, previous, blocked
):
    assert generate(data, START, previous=previous, today=MONDAY).sessions[0].date == SATURDAY
    busy = {SATURDAY: ["An appointment"]} if blocked == "busy" else {}
    if blocked == "avoided":
        data.household.batch.avoid_days = ["saturday"]
    today = {"today": SATURDAY, "past": SUNDAY, "no today": None}.get(blocked, MONDAY)
    previous = None if blocked == "no previous" else previous

    plan = generate(data, START, busy=busy, previous=previous, today=today)
    assert plan == generate(data, START, busy=busy, previous=previous)
    first = plan.sessions[0]
    assert (first.date, first.morning) == (START, True)
    assert [x.eat for x in first.dishes] == [OPENING_LUNCHES[:2], OPENING_LUNCHES[2:]]


def test_latest_free_preferred_afternoon_wins(data, previous):
    data.household.batch.preferred_days += ["friday", "sunday", "thursday"]
    assert generate(data, START, previous=previous, today=MONDAY).sessions[0].date == SUNDAY
    busy = {SATURDAY: ["A visit"], SUNDAY: ["An appointment"]}
    assert (
        generate(data, START, busy=busy, previous=previous, today=MONDAY).sessions[0].date == FRIDAY
    )
    busy[FRIDAY] = ["A lesson"]
    assert (
        generate(data, START, busy=busy, previous=previous, today=MONDAY).sessions[0].date == START
    )


def test_opening_session_skips_a_paused_batch_day(data, previous):
    data.household.batch.preferred_days = ["wednesday", "friday", "saturday"]
    data.household.batch.avoid_days = ["sunday"]
    plan = generate(data, START, previous=previous, today=MONDAY, paused={SATURDAY})
    assert (plan.sessions[0].date, plan.sessions[0].morning) == (FRIDAY, False)
    assert all(day.lunch_cook == FRIDAY for day in plan.days[:3])


def test_opening_session_requires_a_plan_ending_at_the_boundary(data, previous):
    start = START + dt.timedelta(weeks=1)
    plan = generate(data, start, previous=previous, today=MONDAY)
    assert (plan.sessions[0].date, plan.sessions[0].morning) == (start, True)
    assert plan == generate(data, start, previous=previous)


def test_opening_lunches_beyond_the_fridge_limit_get_defrost_tasks(data, previous):
    plan = _draw(data, previous)
    db = DB(data.state / "supermealplanner.db")
    sheet = batch_sheet(data, db, plan, SATURDAY)
    assert [(c.eat, c.storage) for dish in sheet for c in dish.containers] == list(
        zip(OPENING_LUNCHES, ["fridge", "freezer", "freezer"], strict=True)
    )
    frozen = [
        (dish.recipe.id, c) for dish in sheet for c in dish.containers if c.storage == "freezer"
    ]
    assert all(data.recipes[rid].freezes for rid, _ in frozen)
    jobs = tasks.tasks_for(data, db, SATURDAY, OPENING_LUNCHES[-1])
    for rid, c in frozen:
        assert c.defrost_on == c.eat - dt.timedelta(days=1)
        assert any(
            task.kind == "defrost"
            and (task.day, task.recipe, task.eat) == (c.defrost_on, rid, c.eat)
            for task in jobs
        )


def test_opening_session_soaks_on_friday_evening(data, previous):
    plan = _draw(data, previous)
    first_lunch = plan.days[0].lunch
    food = "garbanzo"
    recipe = data.recipes[first_lunch]
    if not any(item.id == food for item in recipe.ingredients):
        recipe.ingredients.append(RecipeItem(id=food, qty=30))
    data.ingredients[food].soak = True
    db = DB(data.state / "supermealplanner.db")
    jobs = tasks.tasks_for(data, db, FRIDAY, SUNDAY)
    [soak] = [
        job for job in jobs if job.kind == "soak" and job.eat == START and job.ingredient == food
    ]
    assert (soak.day, soak.at, soak.recipe) == (FRIDAY, "20:00", first_lunch)


def test_doctor_finds_the_opening_session_on_both_sides_of_the_boundary(data, previous):
    plan = _draw(data, previous)
    db = DB(data.state / "supermealplanner.db")
    db.set_kv(tasks.SINCE, START.isoformat())  # the Saturday session predates task confirmations
    assert plan.days[0].lunch_cook == SATURDAY
    for today in (MONDAY, START):
        defects = [
            p
            for p in doctor.problems(data, db, today)
            if p.kind in {"off_day", "no_session", "too_old", "uncooked"}
        ]
        assert defects == []


def test_pausing_saturday_moves_the_opening_session_to_sunday(data, previous):
    plan = _draw(data, previous)
    paused = without(plan, {SATURDAY})
    assert paused.sessions[0].date == SUNDAY
    assert not paused.sessions[0].morning
    assert {d.lunch_cook for d in paused.days[:3]} == {SUNDAY}
    assert [e for dish in paused.sessions[0].dishes for e in dish.eat] == OPENING_LUNCHES


def test_prep_uses_the_day_the_opening_session_moves_to(data):
    data.household.batch.preferred_days = ["wednesday", "saturday", "friday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 14
    previous = generate(data, MONDAY, 1)
    assert previous.sessions[-1].date == SATURDAY

    fallback = "ensalada-0"
    for recipe in data.recipes.values():
        if "dinner" in recipe.meals and recipe.id != fallback:
            recipe.ahead = [Ahead(step="Roast a pepper.", session=True)]

    ratings = {fallback: -1}
    wednesday = OPENING_LUNCHES[-1]
    plan = generate(data, START, 1, previous=previous, today=MONDAY, ratings=ratings)
    assert plan.day(wednesday).dinner == fallback
    # The earlier plan's Saturday session moves to Sunday, close enough for Wednesday prep.
    paused = generate(
        data, START, 1, previous=previous, today=MONDAY, ratings=ratings, paused={SATURDAY}
    )
    assert paused.sessions[0].date == FRIDAY
    assert paused.day(wednesday).dinner != fallback


@pytest.mark.parametrize("today", [SATURDAY, SUNDAY])
def test_a_redraw_keeps_the_opening_lunches_already_cooked(data, previous, today):
    plan = _draw(data, previous)
    day = plan.days[0]
    original = data.recipes[day.lunch].ingredients[0].id
    data.ingredients["opening-swap"] = data.ingredients[original].model_copy(
        update={"id": "opening-swap"}
    )
    day.swaps.append(Swap(meal="lunch", out=original, use="opening-swap"))
    plan.save(plans_dir(data) / f"{START}.yaml")
    db = DB(data.state / "supermealplanner.db")
    db.mark_task(tasks.session_key(SATURDAY, False), tasks.DONE, None)

    menu.apply(data, [menu.Op("regenerate", {"from": START})], today)

    new = plan_for(data, START, raw=True)
    assert new.seed != plan.seed
    assert [x for x in new.sessions if x.date < START] == [plan.sessions[0]]
    assert [(d.lunch, d.lunch_cook, d.swaps) for d in new.days[:3]] == [
        (d.lunch, d.lunch_cook, d.swaps) for d in plan.days[:3]
    ]
    assert not any(s.morning and s.date == START for s in new.sessions)
    assert validate(data, new) == []
    assert [p for p in doctor.problems(data, db, SUNDAY) if p.kind != "avoided"] == []


@pytest.mark.parametrize(
    ("answer", "buttons_since", "keeps_lunches"),
    [
        (tasks.NOT_DONE, SATURDAY, False),
        (None, SATURDAY, False),
        (None, SUNDAY, True),
        (tasks.NOT_DONE, SUNDAY, False),
    ],
)
def test_redraw_uses_the_cooks_task_answer(data, previous, answer, buttons_since, keeps_lunches):
    plan = _draw(data, previous)
    db = DB(data.state / "supermealplanner.db")
    db.set_kv(tasks.SINCE, buttons_since.isoformat())
    if answer is not None:
        db.mark_task(tasks.session_key(SATURDAY, False), answer, None)

    menu.apply(data, [menu.Op("regenerate", {"from": START})], SUNDAY)

    new = plan_for(data, START, raw=True)
    if keeps_lunches:
        assert new.sessions[0] == plan.sessions[0]
        assert all(day.lunch_cook == SATURDAY for day in new.days[:3])
    else:
        assert (new.sessions[0].date, new.sessions[0].morning) == (START, True)
        assert all(day.lunch_cook == START for day in new.days[:3])


def test_redraw_uses_the_task_for_a_session_moved_by_a_pause(data, previous):
    plan = _draw(data, previous)
    save_paused(data, {SATURDAY})
    db = DB(data.state / "supermealplanner.db")
    db.set_kv(tasks.SINCE, MONDAY.isoformat())
    db.mark_task(tasks.session_key(SATURDAY, False), tasks.NOT_DONE, None)
    db.mark_task(tasks.session_key(SUNDAY, False), tasks.DONE, None)

    menu.apply(data, [menu.Op("regenerate", {"from": START})], SUNDAY)

    saved = plan_for(data, START, raw=True)
    assert (saved.sessions[0].date, saved.sessions[0].morning) == (SUNDAY, False)
    assert [d.lunch for d in saved.days[:3]] == [d.lunch for d in plan.days[:3]]
    assert all(d.lunch_cook == SUNDAY for d in saved.days[:3])


def test_cli_write_keeps_the_confirmed_opening_session(data, previous, monkeypatch):
    plan = _draw(data, previous)
    db = DB(data.state / "supermealplanner.db")
    db.set_kv(tasks.SINCE, MONDAY.isoformat())
    db.mark_task(tasks.session_key(SATURDAY, False), tasks.DONE, None)

    class FixedTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.combine(SUNDAY, dt.time(10), tz)

    monkeypatch.setattr(
        cli, "dt", SimpleNamespace(date=dt.date, datetime=FixedTime, timedelta=dt.timedelta)
    )
    assert (
        cli.main(
            ["--data", str(data.root), "plan", "--start", str(START), "--no-calendar", "--write"]
        )
        == 0
    )

    saved = plan_for(data, START, raw=True)
    assert saved.sessions[0] == plan.sessions[0]
    assert [(d.lunch, d.lunch_cook) for d in saved.days[:3]] == [
        (d.lunch, d.lunch_cook) for d in plan.days[:3]
    ]


def test_the_merged_sheet_uses_swaps_from_the_plan_that_owns_the_lunch(data, previous):
    plan = _draw(data, previous)
    dish = plan.days[0]
    ingredient = data.recipes[dish.lunch].ingredients[0].id
    replacement = "opening-swap"
    data.ingredients[replacement] = data.ingredients[ingredient].model_copy(
        update={"id": replacement}
    )
    dish.swaps.append(Swap(meal="lunch", out=ingredient, use=replacement))
    plan.save(plans_dir(data) / f"{START}.yaml")

    db = DB(data.state / "supermealplanner.db")
    [(_, sheet)] = session_sheets(data, db, Plans(data), SATURDAY)
    [opening] = [item for item in sheet if item.containers[0].eat == START]
    assert opening.need[replacement] > 0


def test_swapping_opening_lunches_in_the_same_plan_keeps_the_batch(data, previous):
    plan = _draw(data, previous)
    a, b = plan.days[:2]
    menu.apply(data, [menu.Op("swap", {"a": a.date, "b": b.date, "meal": "lunch"})], MONDAY)
    updated = plan_for(data, START)
    assert all(day.lunch_cook == SATURDAY for day in updated.days[:3])
    assert updated.sessions[0] == plan.sessions[0]


@pytest.mark.parametrize("entry_point", ["scheduler", "chat"])
@pytest.mark.parametrize("busy_saturday", [False, True])
def test_draw_reads_the_calendar_before_the_plan_starts(
    data, previous, monkeypatch, entry_point, busy_saturday
):
    earlier_dates = []

    def busy_afternoons(household, start, end):
        earlier_dates.append(start)
        assert end == START + dt.timedelta(days=28)
        return {SATURDAY: ["An appointment"]} if busy_saturday and start <= SATURDAY < end else {}

    monkeypatch.setattr(calendar, "busy_afternoons", busy_afternoons)
    monkeypatch.setattr(scheduler, "busy_afternoons", busy_afternoons)
    if entry_point == "scheduler":
        state = SimpleNamespace(data=data, db=DB(data.state / "supermealplanner.db"))
        scheduler.ensure_plan(state, MONDAY)
    else:
        menu.apply(data, [menu.Op("regenerate", {"from": START})], MONDAY)
    assert earlier_dates == [FRIDAY]
    first = plan_for(data, START).sessions[0]
    assert (first.date, first.morning) == (START if busy_saturday else SATURDAY, busy_saturday)


def test_resume_then_regenerate_does_not_keep_a_never_cooked_batch(data):
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    generate(data, START, 1).save(plans_dir(data) / f"{START}.yaml")
    menu.apply(
        data,
        [
            menu.Op(
                "set", {"date": START, "meal": "lunch", "recipe": "pescado-batch", "cook": SATURDAY}
            )
        ],
        MONDAY,
    )
    save_paused(data, {SATURDAY, SUNDAY})
    assert Plans(data).day(START).lunch_cook == START
    menu.apply(
        data,
        [
            menu.Op("resume", {"from": SATURDAY, "to": SUNDAY}),
            menu.Op("regenerate", {"from": START}),
        ],
        SUNDAY,
    )
    assert Plans(data).day(START).lunch_cook >= SUNDAY
