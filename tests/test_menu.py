"""Menu changes from the chat, changes made at once when the person asked, and the whole day in
the app."""

import datetime as dt

import pytest
import yaml
from fastapi.testclient import TestClient

from supermealplanner import changes, context, menu
from supermealplanner.db import DB
from supermealplanner.i18n import Translator
from supermealplanner.model import Ahead, load
from supermealplanner.planner import (
    Plans,
    Swap,
    ahead_session_dates,
    generate,
    load_plan,
    nibbles,
    paused_days,
    plan_for,
    plans_dir,
    validate,
)
from supermealplanner.portions import batch_sheet, needs

from .conftest import MONDAY, recipe
from .test_conversations import TO_BOT, ChatBot, block, plugin_data, refusals, reply
from .test_settings_stores_bot import FakeBot, bot_data, msg, run


def D(n: int) -> dt.date:
    return MONDAY + dt.timedelta(days=n)


def planned(data_dir):
    data = load(data_dir)
    generate(data, MONDAY, 4).save(plans_dir(data) / f"{MONDAY}.yaml")
    return data


def change(data, *ops, today=MONDAY):
    menu.apply(data, menu.parse(list(ops), data), today)


def snacks(data_dir):
    """A plan drawn with two more snacks than the fixture's one, then a third snack that uses an
    avoided ingredient (added after the draw, as a recipe someone adds later)."""
    more = [("fruta", None), ("frutos-secos", None)]
    late = [("batido-verde", [{"id": "espinaca", "qty": 50}])]
    for batch in (more, late):
        for rid, items in batch:
            r = recipe(rid, ["snack"], "fixed", "mixed", [], items, kcal=150, prot=5)
            (data_dir / "recipes" / f"{rid}.yaml").write_text(yaml.safe_dump(r, allow_unicode=True))
        if batch is more:
            planned(data_dir)
    return load(data_dir)


# ---------------------------------------------------------------- set and swap


def test_a_dish_is_put_in_any_meal_of_a_day(data_dir):
    data = planned(data_dir)
    before = plan_for(data, D(2))
    dinner = next(
        r for r in ("ensalada-0", "ensalada-1", "ensalada-2") if r != before.day(D(2)).dinner
    )
    change(data, {"set": {"date": str(D(2)), "meal": "dinner", "recipe": dinner}})
    change(data, {"set": {"date": str(D(2)), "meal": "breakfast", "recipe": "desayuno-b"}})
    after = plan_for(data, D(2))
    assert after.day(D(2)).dinner == dinner and after.day(D(2)).breakfast == "desayuno-b"
    assert after.day(D(3)) == before.day(D(3))  # nothing else moved
    assert validate(data, after) == validate(data, before)


def test_a_new_lunch_leaves_its_old_container_and_gets_its_own(data_dir):
    data = planned(data_dir)
    before = plan_for(data, D(1)).day(D(1))
    change(data, {"set": {"date": str(D(1)), "meal": "lunch", "recipe": "pollo-2"}}, today=D(1))
    plan = plan_for(data, D(1))
    day = plan.day(D(1))
    assert day.lunch == "pollo-2" and day.lunch_cook == D(1)  # its batch day is gone: fresh
    dishes = [x for s in plan.sessions for x in s.dishes if D(1) in x.eat]
    assert [(x.recipe, x.cook) for x in dishes] == [("pollo-2", D(1))]
    old = [x for s in plan.sessions for x in s.dishes if x.recipe == before.lunch]
    assert all(D(1) not in x.eat for x in old)


def test_a_lunch_is_cooked_the_day_the_household_said(data_dir):
    # the chef said «cook it on Wednesday night»; the Cook page put it on Monday and again later
    data = planned(data_dir)
    lunch = plan_for(data, D(3)).day(D(3)).lunch

    def put(date, cook, rid=lunch, meal="lunch", today=MONDAY):
        op = {"date": str(date), "meal": meal, "recipe": rid, "cook": str(cook)}
        change(data, {"set": op}, today=today)

    put(D(3), D(2))
    put(D(4), D(2))
    plan = plan_for(data, D(3))
    assert plan.day(D(3)).lunch_cook == D(2) == plan.day(D(4)).lunch_cook
    boxes = [(s.date, s.morning, x.eat) for s in plan.sessions for x in s.dishes if D(3) in x.eat]
    assert boxes == [(D(2), False, [D(3), D(4)])]  # one session, the evening before, for both
    op = {"set": {"date": str(D(3)), "meal": "lunch", "recipe": lunch, "cook": str(D(2))}}
    assert "cooked on" in menu.describe(menu.parse([op], data), data, Translator("en"))[0]
    with pytest.raises(menu.MenuError, match="after it is eaten"):
        put(D(3), D(4))
    with pytest.raises(menu.MenuError, match="already past"):
        put(D(2), D(0), today=D(1))
    with pytest.raises(menu.MenuError, match="keeps 2 days"):  # does not freeze either
        put(D(5), D(1), rid="pollo-sin-congelar")
    with pytest.raises(menu.MenuError, match="other meals"):
        put(D(3), D(2), meal="dinner")


def test_two_days_swap_and_every_lunch_is_still_cooked_before_it_is_eaten(data_dir):
    data = planned(data_dir)
    before = plan_for(data, MONDAY)
    a, b = before.day(D(1)), before.day(D(4))
    change(data, {"swap": {"a": str(D(1)), "b": str(D(4))}})
    after = plan_for(data, MONDAY)
    for meal in ("breakfast", "lunch", "snack", "dinner", "side"):
        assert getattr(after.day(D(1)), meal) == getattr(b, meal)
        assert getattr(after.day(D(4)), meal) == getattr(a, meal)
    assert all(d.lunch_cook <= d.date for d in after.days)
    assert not [e for e in validate(data, after) if "cooked after" in e]
    change(data, {"swap": {"a": str(D(2)), "b": str(D(5)), "meal": "dinner"}})
    again = plan_for(data, MONDAY)
    assert again.day(D(2)).dinner == after.day(D(5)).dinner
    assert again.day(D(2)).lunch == after.day(D(2)).lunch
    # a lunch that a later batch day cooks moves to an earlier day: cooked that morning instead
    late = next(d for d in again.days if d.lunch_cook > D(1))
    change(data, {"swap": {"a": str(D(1)), "b": str(late.date), "meal": "lunch"}})
    moved = plan_for(data, MONDAY).day(D(1))
    assert moved.lunch == late.lunch and moved.lunch_cook == D(1)
    # cooking it once more went over the repeat limit, which never refuses a dish asked for
    assert any("cooked 3 times" in e for e in validate(data, plan_for(data, MONDAY)))


def test_a_menu_change_that_breaks_a_hard_rule_is_refused_and_nothing_is_written(data_dir):
    data = planned(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    text = path.read_text()
    for op, why in (
        ({"set": {"date": str(D(2)), "meal": "dinner", "recipe": "fritura"}}, "at dinner"),
        (
            {"set": {"date": str(D(2)), "meal": "lunch", "recipe": "espinacas-con-garbanzos"}},
            "avoided ingredient",
        ),
        ({"set": {"date": str(D(2)), "meal": "dinner", "recipe": "guarnicion-0"}}, "side salad"),
        ({"set": {"date": "2031-01-01", "meal": "dinner", "recipe": "ensalada-0"}}, "no plan"),
    ):
        with pytest.raises(menu.MenuError, match=why):
            change(data, op)
        assert path.read_text() == text
    for raw, why in (
        ([{"set": {"date": str(D(2)), "meal": "dinner", "recipe": "nope"}}], "no recipe"),
        ([{"set": {"date": "soon", "meal": "dinner", "recipe": "fritura"}}], "date"),
        ([{"set": {"date": str(D(2)), "meal": "supper", "recipe": "fritura"}}], "not a meal"),
        ([{"regenerate": {"from": str(D(2))}}], "Monday"),
        ([{"pause": {"from": str(D(3)), "to": str(D(2))}}], "days"),
        ([{"pause": {"from": str(D(0)), "to": "2031-01-01"}}], "days"),
        ([{"undo": True}, {"pause": {"from": str(D(0)), "to": str(D(1))}}], "alone"),
        ([{"delete": {"date": str(D(2))}}], "not a menu change"),
    ):
        with pytest.raises(menu.MenuError, match=why):
            menu.parse(raw, data)


def _plan_with_side_swap(data, manual):
    plan = generate(data, MONDAY)
    day = next(d for d in plan.days if d.side and d.side == d.auto_side)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    plan.save(path)
    if manual:
        menu.apply(
            data, [menu.Op("set", {"date": day.date, "meal": "side", "recipe": day.side})], MONDAY
        )
        plan = load_plan(path)
        day = plan.day(day.date)
    day.swaps.append(Swap("side", data.recipes[day.side].ingredients[0].id, "tomate"))
    plan.save(path)
    return plan, day, path


@pytest.mark.parametrize("manual", [False, True])
def test_set_dinner_to_a_salad_drops_the_automatic_side(data, manual):
    _, day, path = _plan_with_side_swap(data, manual)
    menu.apply(
        data,
        [menu.Op("set", {"date": day.date, "meal": "dinner", "recipe": "ensalada-3"})],
        MONDAY,
    )
    result = load_plan(path).day(day.date)
    assert result.side == (day.side if manual else None)
    assert result.auto_side is None
    assert result.swaps == (day.swaps if manual else [])


@pytest.mark.parametrize("manual", [False, True])
def test_swap_dinner_onto_a_salad_day_drops_the_automatic_side(data, manual):
    plan, day, path = _plan_with_side_swap(data, manual)
    salad = next(d for d in plan.days if data.recipes[d.dinner].has("salad") and not d.side)
    menu.apply(data, [menu.Op("swap", {"a": day.date, "b": salad.date, "meal": "dinner"})], MONDAY)
    result = load_plan(path).day(day.date)
    assert result.dinner == salad.dinner
    assert result.side == (day.side if manual else None)
    assert result.auto_side is None
    assert result.swaps == (day.swaps if manual else [])


# ---------------------------------------------------------------- pause


def test_paused_days_have_no_dishes_no_shopping_and_no_batch(data_dir, tmp_path):
    data = planned(data_dir)
    db = DB(tmp_path / "x.db")
    raw = plan_for(data, MONDAY, raw=True)
    full = needs(data, db, raw, MONDAY)
    change(data, {"pause": {"from": str(D(1)), "to": str(D(6))}}, today=D(1))
    plan = plan_for(data, MONDAY)
    assert plan.day(D(0)) and plan.day(D(7))
    assert all(plan.day(D(i)) is None for i in range(1, 7))
    assert not [s for s in plan.sessions if D(1) <= s.date <= D(6)]  # nothing cooked meanwhile
    assert not [e for s in plan.sessions for x in s.dishes for e in x.eat if D(1) <= e <= D(6)]
    # the first day back still has its lunch, cooked that morning instead of during the pause
    back = plan.day(D(7))
    assert back.lunch == raw.day(D(7)).lunch and back.lunch_cook == D(7)
    assert any(s.date == D(7) and s.morning for s in plan.sessions)
    assert batch_sheet(data, db, plan, D(4)) == []
    less = needs(data, db, plan, MONDAY)
    assert sum(less.values()) < sum(full.values()) / 3  # only Monday is bought for
    assert plan_for(data, MONDAY, raw=True).days == raw.days  # the plan on disk is untouched


def test_a_pause_ends_by_itself_or_early_and_the_plan_is_back(data_dir):
    data = planned(data_dir)
    before = plan_for(data, MONDAY)
    change(data, {"pause": {"from": str(D(1)), "to": str(D(6))}})
    assert plan_for(data, D(7)).day(D(7)) is not None  # the day after the pause
    change(data, {"resume": {"from": str(D(4)), "to": str(D(6))}})
    assert paused_days(data) == {D(1), D(2), D(3)}
    plan = plan_for(data, MONDAY)
    assert plan.day(D(3)) is None and plan.day(D(4)) == before.day(D(4))
    change(data, {"resume": {"from": str(D(0)), "to": str(D(6))}})
    after = plan_for(data, MONDAY)
    assert after.days == before.days and after.sessions == before.sessions


def test_plan_reminders_stay_silent_on_paused_days(data_dir, tmp_path):
    data = bot_data(data_dir)
    raw = yaml.safe_load((data_dir / "settings.yaml").read_text())
    raw["reminders"] += [
        {"id": "lunch", "kind": "meal", "meal": "lunch", "at": ["13:00"]},
        {"id": "batch", "kind": "batch", "at": ["16:30"]},
        {"id": "shop", "kind": "shopping", "at": ["09:00"]},
        {"id": "day", "kind": "day", "at": ["08:00"]},
    ]
    (data_dir / "settings.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    data = load(data_dir)
    b = FakeBot(data, DB(tmp_path / "b.db"), MONDAY)
    by = {r.id: r for r in data.settings.reminders}
    plan = plan_for(data, MONDAY, raw=True)
    cook = next(s.date for s in plan.sessions if not s.morning and s.date > MONDAY)
    frozen = next(
        d.date - dt.timedelta(days=1)
        for d in plan.days
        if (d.date - d.lunch_cook).days > data.recipes[d.lunch].fridge_days and d.date > D(1)
    )
    days = {
        "lunch": D(2),
        "batch": cook,
        "shop": D(2),
        "defrost": frozen,
        "water": D(2),
        "day": D(2),
    }
    for rid, day in days.items():
        assert b.reminder_text(by[rid], day), rid  # they all speak while the plan runs
    change(data, {"pause": {"from": str(D(1)), "to": str(D(27))}})
    for rid, day in days.items():
        said = b.reminder_text(by[rid], day)
        assert (said is not None) == (rid == "water"), rid  # a plain message still goes
    assert b.day_text(D(2)) == b.t("paused_day")
    assert b.t("paused_short") in run(b.cmd_week("luis", "", {}))
    change(data, {"resume": {"from": str(D(1)), "to": str(D(27))}})
    for rid, day in days.items():
        assert b.reminder_text(by[rid], day), rid


def test_the_daily_menu_reminder_names_every_meal_and_snack_of_the_day(data_dir, tmp_path):
    from supermealplanner.planner import day_menu

    data = bot_data(data_dir)
    raw = yaml.safe_load((data_dir / "settings.yaml").read_text())
    raw["reminders"].append({"id": "day", "kind": "day", "at": ["08:00"]})
    (data_dir / "settings.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    for rid in ("fruta", "frutos-secos"):  # snacks to pick at besides the day's own
        r = recipe(rid, ["snack"], "fixed", "mixed", [], None, kcal=150, prot=5)
        (data_dir / "recipes" / f"{rid}.yaml").write_text(yaml.safe_dump(r, allow_unicode=True))
    data = load(data_dir)
    b = FakeBot(data, DB(tmp_path / "b.db"), MONDAY)
    r = next(r for r in data.settings.reminders if r.id == "day")
    d = plan_for(data, D(2)).day(D(2))
    rows = day_menu(data, d)
    meals = [m for m, _ in rows]
    assert meals[:2] == ["breakfast", "lunch"] and "snack" in meals and "dinner" in meals
    assert "nibble" in meals  # the snacks to pick at are part of the day too
    said = b.reminder_text(r, D(2))
    for meal, rec in rows:
        assert rec.name in said, (meal, rec.name)
    assert said.splitlines()[-1] == f"[See the day](https://meals.example/?d={D(2).isoformat()})"
    assert said.index(data.recipes[d.breakfast].name) < said.index(data.recipes[d.dinner].name)
    lunch = next(x for x in said.splitlines() if data.recipes[d.lunch].name in x)
    assert lunch.count("(") <= 1  # where lunch comes from reads as one note, never (a (b))


def test_the_batch_reminder_sounds_the_eve_of_the_first_day_back_from_a_pause(data_dir, tmp_path):
    data = bot_data(data_dir)
    raw = yaml.safe_load((data_dir / "settings.yaml").read_text())
    raw["reminders"].append({"id": "batch", "kind": "batch", "at": ["16:30"]})
    (data_dir / "settings.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    data = load(data_dir)
    b = FakeBot(data, DB(tmp_path / "b.db"), MONDAY)
    batch = next(r for r in data.settings.reminders if r.id == "batch")
    change(data, {"pause": {"from": str(D(1)), "to": str(D(6))}})
    said = b.reminder_text(batch, D(6))  # the eve is paused, the day after has a menu
    assert said and said.startswith("🍲 Batch cooking tomorrow morning")
    assert b.reminder_text(batch, D(5)) is None  # nothing cooks on D(6)
    change(data, {"resume": {"from": str(D(1)), "to": str(D(6))}})
    assert b.reminder_text(batch, D(6)) is None


def test_the_batch_reminder_sounds_the_eve_of_a_session_cooked_the_morning_of_its_lunch(
    data_dir, tmp_path
):
    data = bot_data(data_dir)
    raw = yaml.safe_load((data_dir / "settings.yaml").read_text())
    raw["reminders"].append({"id": "batch", "kind": "batch", "at": ["21:30"]})
    (data_dir / "settings.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    data = load(data_dir)
    b = FakeBot(data, DB(tmp_path / "b.db"), MONDAY)
    batch = next(r for r in data.settings.reminders if r.id == "batch")
    assert not any(s.date in (D(2), D(3)) for s in plan_for(data, D(3)).sessions)
    assert b.reminder_text(batch, D(2)) is None  # nothing cooks on Wednesday or Thursday
    lunch = data.recipes[plan_for(data, D(3)).day(D(3)).lunch]
    change(
        data, {"set": {"date": str(D(3)), "meal": "lunch", "recipe": lunch.id, "cook": str(D(3))}}
    )
    assert any(s.date == D(3) and s.morning for s in plan_for(data, D(3)).sessions)
    said = b.reminder_text(batch, D(2))  # not a paused day: the eve still says it
    assert said and said.startswith("🍲 Batch cooking tomorrow morning") and lunch.name in said
    # the chat set its own reminder to cook it for this evening: it is not said twice
    at = dt.datetime.combine(D(2), dt.time(21, 30), b._zone()).timestamp()
    about = {"recipe": lunch.id, "date": str(D(3))}
    b.state.db.add_reminder(b.chat_id, "ana", at, "Mañana cocinas", **about)
    assert lunch.name in b.reminder_text(batch, D(2))  # one of no kind is only a note
    b.state.db.add_reminder(b.chat_id, "ana", at, "Mañana cocinas", **about, kind="cook")
    assert b.reminder_text(batch, D(2)) is None


def test_the_shopping_reminder_goes_when_part_of_the_week_is_still_planned(data_dir, tmp_path):
    data = bot_data(data_dir)
    raw = yaml.safe_load((data_dir / "settings.yaml").read_text())
    raw["reminders"].append({"id": "shop", "kind": "shopping", "at": ["09:00"]})
    (data_dir / "settings.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    data = load(data_dir)
    b = FakeBot(data, DB(tmp_path / "b.db"), MONDAY)
    shop = next(r for r in data.settings.reminders if r.id == "shop")
    change(data, {"pause": {"from": str(D(0)), "to": str(D(2))}})
    assert b.reminder_text(shop, D(0))  # Thursday to Sunday still need food
    change(data, {"pause": {"from": str(D(3)), "to": str(D(6))}})
    assert b.reminder_text(shop, D(0)) is None


def test_pages_show_a_paused_day_as_paused(data_dir, monkeypatch):
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    data = planned(data_dir)
    change(data, {"pause": {"from": str(D(0)), "to": str(D(6))}})
    from supermealplanner.web import create_app

    t = Translator("en")
    with TestClient(create_app(data_dir)) as c:
        for path in (f"/?d={D(2)}", f"/week?d={MONDAY}", f"/list?d={MONDAY}", f"/batch?d={MONDAY}"):
            assert c.get(path).status_code == 200, path
        assert t("paused_day") in c.get(f"/?d={D(2)}").text
        assert c.get(f"/week?d={MONDAY}").text.count(t("paused_short")) == 7
        assert t("batch_none") in c.get(f"/batch?d={MONDAY}").text


# ---------------------------------------------------------------- regenerate and undo


@pytest.mark.parametrize("named_days", [3, 4])
def test_redraw_after_a_dish_asked_for_by_name_three_times(data, named_days):
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    favorite = "merluza-cena-0"
    menu.apply(
        data,
        [
            menu.Op("set", {"date": D(i), "meal": "dinner", "recipe": favorite})
            for i in range(named_days)
        ],
        MONDAY,
    )
    before = load_plan(path)
    assert any(e.startswith(f"{favorite} cooked") for e in validate(data, before))

    change(data, {"regenerate": {"from": str(MONDAY)}}, today=D(3))

    after = load_plan(path)
    assert after.days[:3] == before.days[:3]
    assert validate(data, after) == [f"{favorite} cooked 3 times (limit 2)"]


def test_a_new_draw_from_a_monday_keeps_the_days_before_it(data_dir):
    data = planned(data_dir)
    old = plan_for(data, MONDAY, raw=True)
    change(data, {"regenerate": {"from": str(D(7))}})
    first = plan_for(data, MONDAY, raw=True)
    assert first.days == old.days[:7]
    assert not [e for s in first.sessions for x in s.dishes for e in x.eat if e >= D(7)]
    new = plan_for(data, D(7))
    assert new.start == D(7) and len(new.days) == 28 and validate(data, new) == []
    assert [d.lunch for d in new.days[:7]] != [d.lunch for d in old.days[7:14]]
    change(data, {"regenerate": {"from": str(D(7))}})  # asked again: another draw
    again = plan_for(data, D(7))
    assert again.seed != new.seed and again.days != new.days
    assert sorted(p.name for p in plans_dir(data).glob("*.yaml")) == [
        f"{MONDAY}.yaml",
        f"{D(7)}.yaml",
    ]
    # the hourly check finds the coming week covered and draws nothing on top
    from supermealplanner.scheduler import ensure_plan

    state = type("S", (), {"data": data, "today": lambda self: MONDAY})()
    assert ensure_plan(state, MONDAY) is None
    assert load_plan(plans_dir(data) / f"{D(7)}.yaml").days == again.days


@pytest.mark.parametrize("pause_first", [True, False])
def test_a_new_draw_sees_a_pause_made_in_the_same_change(data_dir, pause_first):
    data = planned(data_dir)
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 14
    for r in data.recipes.values():
        if "dinner" in r.meals and r.id != "ensalada-0":
            r.ahead = [Ahead(step="Roast a pepper.", session=True)]
    # the weekend before the new draw is paused, so its Saturday session never happens
    ops = [{"pause": {"from": str(D(5)), "to": str(D(6))}}, {"regenerate": {"from": str(D(7))}}]
    change(data, *(ops if pause_first else ops[::-1]))
    plans = Plans(data)
    new = plans.plan(D(7), raw=True)
    assert new.start == D(7)
    for day in new.days[:3]:
        if any(step.session for step in data.recipes[day.dinner].ahead):
            before = [x for x in ahead_session_dates(day.date) if plans.sessions_on(x)]
            assert before, (day.date, day.dinner)


def test_a_new_draw_sees_a_pause_a_later_shift_moves_onto_it(data_dir):
    data = planned(data_dir)
    data.household.batch.preferred_days = ["wednesday", "saturday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    rules.max_repeats_per_4_weeks = 14
    for r in data.recipes.values():
        if "dinner" in r.meals and r.id != "ensalada-0":
            r.ahead = [Ahead(step="Roast a pepper.", session=True)]
    # the new draw moves a week on, onto the paused days: they hide its first days and sessions
    change(
        data,
        {"regenerate": {"from": str(D(7))}},
        {"shift": {"from": str(D(0)), "weeks": 1}},
        {"pause": {"from": str(D(14)), "to": str(D(16))}},
    )
    plans = Plans(data)
    for i in range(14, 28):
        day = plans.day(D(i))
        if day and any(step.session for step in data.recipes[day.dinner].ahead):
            assert plans.sessions_before(D(i)), (D(i), day.dinner)


def test_the_last_menu_change_can_be_undone_once(data_dir):
    data = planned(data_dir)
    before = plan_for(data, MONDAY)
    change(
        data, {"pause": {"from": str(D(1)), "to": str(D(6))}}, {"regenerate": {"from": str(D(7))}}
    )
    assert plan_for(data, D(7)).start == D(7) and paused_days(data)
    change(data, {"pause": {"from": str(D(1)), "to": str(D(6))}})  # already paused: no change
    change(data, {"undo": True})
    after = plan_for(data, MONDAY)
    assert not paused_days(data) and after.days == before.days and after.start == MONDAY
    assert [p.name for p in plans_dir(data).glob("*.yaml")] == [f"{MONDAY}.yaml"]
    with pytest.raises(menu.MenuError, match="no menu change to undo"):
        change(data, {"undo": True})


# ---------------------------------------------------------------- the bot


def test_a_change_the_person_asked_for_is_made_at_once(data_dir, tmp_path, monkeypatch):
    data = plugin_data(data_dir)
    monkeypatch.delenv("SMP_GIT_WRITE_TOKEN", raising=False)  # the menu needs no token
    b = ChatBot(data, DB(tmp_path / "b.db"))
    pause = {"pause": {"from": str(D(1)), "to": str(D(6))}}
    reply(data_dir, text=block({"asked": True, "plan": [pause]}))
    run(b.handle(None, msg("@chefbot esta semana comemos lo que hay")))
    said = ChatBot.texts(b, -100)
    assert len(said) == 1 and b.pending(-100) == []  # no yes/no round, one message
    said = said[0].split("\n\n")
    assert said[1].startswith("✓ Done: menu paused from Tuesday 13 Oct") and "yes" not in said[1]
    assert paused_days(b.state.data) == {D(i) for i in range(1, 7)}
    reply(data_dir, text=block({"asked": True, "plan": [{"undo": True}]}))
    run(b.handle(None, msg("@chefbot deshaz eso")))
    assert paused_days(b.state.data) == set()


def test_a_change_nobody_asked_for_still_waits_for_a_yes(data_dir, tmp_path, monkeypatch):
    data = plugin_data(data_dir)
    monkeypatch.delenv("SMP_GIT_WRITE_TOKEN", raising=False)
    b = ChatBot(data, DB(tmp_path / "b.db"))
    pause = {"pause": {"from": str(D(1)), "to": str(D(6))}}
    for extra in ({}, {"asked": False}, {"asked": "true"}):  # only a plain true skips the round
        reply(data_dir, text=block({**extra, "plan": [pause]}))
        run(b.handle(None, msg("@chefbot ¿qué hay hoy?")))
        assert "Tap Yes or No" in ChatBot.texts(b, -100)[-1] and len(b.pending(-100)) == 1
        assert paused_days(b.state.data) == set()
    run(b.handle(None, msg("yes", **TO_BOT)))
    assert paused_days(b.state.data) == {D(i) for i in range(1, 7)}
    assert ChatBot.texts(b, -100)[-1].startswith("✓ Done: menu paused from Tuesday 13 Oct")


def test_an_asked_settings_change_is_committed_at_once_and_the_safety_rules_hold(
    data_dir, tmp_path, monkeypatch
):
    from .test_conversations import git

    remote = tmp_path / "data.git"
    git(tmp_path, "init", "--bare", "-q", "-b", "main", str(remote))
    data = plugin_data(data_dir)
    (data_dir / ".gitignore").write_text("state/\n*.db\nplugins/*.json*\n")
    git(data_dir, "init", "-q", "-b", "main")
    git(data_dir, "add", ".")
    git(data_dir, "commit", "-q", "-m", "data")
    git(data_dir, "remote", "add", "origin", str(remote))
    git(data_dir, "push", "-q", "-u", "origin", "main")
    monkeypatch.setenv("SMP_GIT_WRITE_TOKEN", "token")
    b = ChatBot(data, DB(tmp_path / "b.db"))
    swap = {"swap": {"a": str(D(2)), "b": str(D(5)), "meal": "dinner"}}
    was = plan_for(data, MONDAY).day(D(2)).dinner
    reply(
        data_dir,
        text=block({"asked": True, "set": {"household.lunch_time": "14:30"}, "plan": [swap]}),
    )
    run(b.handle(None, msg("@chefbot comemos a las 14:30 y cambia miércoles por sábado")))
    said = ChatBot.texts(b, -100)[-1]
    assert b.state.data.household.lunch_time == "14:30"
    assert plan_for(b.state.data, MONDAY).day(D(5)).dinner == was
    sha = git(data_dir, "rev-parse", "--short", "HEAD")
    assert said.endswith(
        '✓ Done: the menu, lunch time.\n<a href="https://meals.example/week">Week\'s menu</a>'
    )
    assert "14:30" not in said and sha not in said  # no values, no change id in the chat
    body = git(remote, "log", "-1", "--format=%B")
    assert "Asked by Luis in the chat." in body and "confirmed" not in body
    assert "swap" not in body  # the menu is not in the data repo: the commit names settings only
    # asked or not, what the chat may never change stays refused
    for forbidden in (
        {"household.people.luis.pills": {}},
        {"household.people.luis.kcal.start": 1200},
        {"household.people.ana.avoid_ingredients": ["tomate"]},
        {"household.people.luis.avoid_ingredients": []},
        {
            "settings.reminders.pills": {"people": ["luis", "ana"]}
        },  # a pills reminder for someone else
    ):
        reply(data_dir, text=block({"asked": True, "set": forbidden}))
        run(b.handle(None, msg("@chefbot hazlo")))
        assert ChatBot.texts(b, -100)[-1].endswith(b.t("change_invalid"))
    assert git(data_dir, "rev-parse", "--short", "HEAD") == sha


def test_a_refused_menu_change_says_why_and_strangers_change_nothing(data_dir, tmp_path):
    data = plugin_data(data_dir, group_open=True)
    b = ChatBot(data, DB(tmp_path / "b.db"))
    bad = {"set": {"date": str(D(2)), "meal": "dinner", "recipe": "fritura"}}
    reply(data_dir, text=block({"asked": True, "plan": [bad]}))
    run(b.handle(None, msg("@chefbot fritura el miércoles")))
    said = ChatBot.texts(b, -100)[-1]
    assert said.endswith(b.t("change_invalid")) and "Done" not in said
    assert "at dinner" in refusals(b.state.db)[-1]  # the app's reason reaches the AI only
    pause = {"pause": {"from": str(D(1)), "to": str(D(6))}}
    reply(data_dir, text=block({"asked": True, "plan": [pause]}))
    run(b.handle(None, msg("@chefbot pausa", user=555)))
    assert ChatBot.texts(b, -100)[-1].endswith(b.t("change_members_only"))
    assert paused_days(b.state.data) == set()


def test_a_new_recipe_can_go_straight_into_the_menu(data):
    block_ = {
        "recipe": {
            "id": "sopa-nueva",
            "name": "Sopa nueva",
            "meals": ["dinner"],
            "kind": "quick",
            "ingredients": [{"id": "tomate", "qty": 200}],
            "nutrition": {"kcal": 300, "protein_g": 10},
        },
        "plan": [{"set": {"date": str(D(2)), "meal": "dinner", "recipe": "sopa-nueva"}}],
    }
    p = changes.parse(block_, data, "luis")
    assert "Sopa nueva" in changes.describe(p, data, Translator("en"))[-1]


def test_the_rules_teach_menu_changes_asked_and_research(data_dir, tmp_path):
    data = planned(data_dir)
    rules = context.rules(data)
    for needle in ("asked: true", "regenerate:", "pause:", "undo: true", "Never say you cannot"):
        assert needle in rules, needle
    assert "look it up" in rules and "source" in rules
    assert '"Ask your doctor" is not an answer' in " ".join(rules.split())  # the principles
    assert "only after they say yes" not in rules
    change(data, {"pause": {"from": str(D(1)), "to": str(D(2))}})
    facts = context.facts(data, DB(tmp_path / "x.db"), MONDAY)
    day = plan_for(data, MONDAY).day(D(3))
    assert f"({D(1)}): paused" in facts and f"[{day.snack}]" in facts and "## Next week" in facts
    assert "- fritura: Fritura; dinner; quick" in facts  # the ids a set may name


# ---------------------------------------------------------------- the whole day


def test_nibbles_are_other_snacks_never_a_treat_or_an_avoided_food(data_dir):
    data = snacks(data_dir)
    plan = plan_for(data, MONDAY)
    seen = set()
    for day in plan.days:
        picks = [r.id for r in nibbles(data, day)]
        assert picks == [r.id for r in nibbles(data, day)]  # the same day, the same list
        assert 1 <= len(picks) <= 3 and len(set(picks)) == len(picks)
        assert day.snack not in picks and "treat" not in picks and "batido-verde" not in picks
        seen |= set(picks)
    assert seen == {"fruta", "frutos-secos", "merienda-a"}


def test_the_week_and_the_day_show_breakfast_snack_and_nibbles(data_dir, monkeypatch, tmp_path):
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    data = snacks(data_dir)
    day = plan_for(data, MONDAY).day(D(2))
    names = [data.recipes[x].name for x in (day.breakfast, day.snack)]
    picks = [r.name for r in nibbles(data, day)]
    from supermealplanner.web import create_app

    with TestClient(create_app(data_dir)) as c:
        week = c.get(f"/week?d={MONDAY}").text
        today = c.get(f"/?d={D(2)}").text
    row = week[week.index(f'href="/?d={D(2)}"') : week.index(f'href="/?d={D(3)}"')]
    for name in (*names, *picks, "Breakfast", "Snack", "To nibble"):
        assert name in row, name
    assert "To nibble</h2>" in today and all(p in today for p in picks)
    b = FakeBot(data, DB(tmp_path / "b.db"), MONDAY)
    assert "To nibble: " + ", ".join(picks) in b.day_text(D(2))
    assert "Para picar" == Translator("es")("nibble_title")


# ---------------------------------------------------------------- recipes and notes


def committed(data_dir, tmp_path, monkeypatch):
    """The data folder as a clone the bot may push from, with a plan."""
    from .test_conversations import git

    remote = tmp_path / "data.git"
    git(tmp_path, "init", "--bare", "-q", "-b", "main", str(remote))
    data = plugin_data(data_dir)
    (data_dir / ".gitignore").write_text("state/\n*.db\nplugins/*.json*\n")
    git(data_dir, "init", "-q", "-b", "main")
    git(data_dir, "add", ".")
    git(data_dir, "commit", "-q", "-m", "data")
    git(data_dir, "remote", "add", "origin", str(remote))
    git(data_dir, "push", "-q", "-u", "origin", "main")
    monkeypatch.setenv("SMP_GIT_WRITE_TOKEN", "token")
    return data, remote


def test_a_recipe_taken_out_of_a_meal_leaves_the_days_planned_from_tomorrow(
    data_dir, tmp_path, monkeypatch
):
    path = data_dir / "recipes" / "desayuno-a.yaml"
    path.write_text("# the house yoghurt\n" + path.read_text())
    data, remote = committed(data_dir, tmp_path, monkeypatch)
    before = plan_for(data, MONDAY)
    assert sum(d.breakfast == "desayuno-a" for d in before.days) > 5
    b = ChatBot(data, DB(tmp_path / "b.db"))
    reply(
        data_dir,
        text=block({"asked": True, "recipes": {"desayuno-a": {"meals": [], "tags": ["dairy"]}}}),
    )
    run(b.handle(None, msg("@chefbot nada de yogur en el desayuno")))
    said = ChatBot.texts(b, -100)[-1]
    assert (
        '✓ Done: recipe «Desayuno a».\n<a href="https://meals.example/recipe/desayuno-a">Recipe</a>'
        in said
    )
    assert "breakfast → (none)" not in said
    assert "planned days from tomorrow on get another dish" in said
    new = b.state.data.recipes["desayuno-a"]
    assert new.meals == [] and new.tags == ["dairy"] and new.kind == "fixed"
    assert path.read_text().startswith("# the house yoghurt\n")  # the file keeps its comments
    after = plan_for(b.state.data, MONDAY)
    assert after.day(D(0)).breakfast == before.day(D(0)).breakfast  # today stays as planned
    assert all(d.breakfast == "desayuno-b" for d in after.days[1:])
    assert [d.lunch for d in after.days] == [d.lunch for d in before.days]
    from .test_conversations import git

    assert "Recipe Desayuno a" in git(remote, "log", "-1", "--format=%s")
    reply(data_dir, text=block({"asked": True, "plan": [{"undo": True}]}))
    run(b.handle(None, msg("@chefbot deshaz el menú")))
    assert plan_for(b.state.data, MONDAY).days == before.days
    # when the planned days cannot be changed, the answer says they keep the recipe
    monkeypatch.setattr(menu, "retire", lambda *a: 1 / 0)
    reply(data_dir, text=block({"asked": True, "recipes": {"merienda-a": {"meals": []}}}))
    run(b.handle(None, msg("@chefbot fuera esa merienda")))
    said = ChatBot.texts(b, -100)[-1]
    assert "✓ Done: recipe «Merienda a»." in said and b.t("recipe_replan_failed") in said


def test_only_some_fields_of_an_existing_recipe_change_and_the_data_must_still_check(
    data_dir, tmp_path, monkeypatch
):
    data, _ = committed(data_dir, tmp_path, monkeypatch)
    for raw, why in (
        ({"recipes": {"nope": {"meals": []}}}, "no recipe nope"),
        ({"recipes": {"fritura": {"kind": "batch"}}}, "kind cannot be changed"),
        ({"recipes": {"fritura": {"id": "otra"}}}, "id cannot be changed"),
        ({"recipes": {"fritura": {"fridge_days": 9}}}, "cannot be changed"),
        ({"recipes": {"fritura": {}}}, "fields that change"),
        ({"recipes": []}, "must map"),
    ):
        with pytest.raises(changes.ChangeError, match=why):
            changes.parse(raw, data, "luis")
    text = (data_dir / "recipes" / "fritura.yaml").read_text()
    for fields, why in (
        ({"ingredients": [{"id": "no-existe", "qty": 10}]}, "unknown ingredient"),
        ({"meals": ["supper"]}, "would not validate"),
        ({"nutrition": {"kcal": -5, "protein_g": 1}}, "would not validate"),
    ):
        p = changes.parse({"recipes": {"fritura": fields}}, data, "luis")
        with pytest.raises(changes.ChangeError, match=why):
            changes.apply(data_dir, p, "chat: bad", "token")
        assert (data_dir / "recipes" / "fritura.yaml").read_text() == text
    good = {
        "name": "Fritura ligera",
        "ingredients": [{"id": "merluza", "qty": 120}],
        "nutrition": {"kcal": 380, "protein_g": 30},
        "steps": ["Enharinar.", "Freír."],
    }
    p = changes.parse({"recipes": {"fritura": good}}, data, "luis")
    lines = "\n".join(changes.describe(p, data, Translator("en")))
    assert "Recipe Fritura, name: Fritura → Fritura ligera" in lines
    assert "steps: 2 steps change" in lines and "−" not in lines
    assert "ingredients: drops" in lines and "adds Merluza" in lines
    assert "nutrition: kcal 600.0, protein_g 35.0 → kcal 380, protein_g 30" in lines
    changes.apply(data_dir, p, "chat: ok", "token")
    r = load(data_dir).recipes["fritura"]
    assert (r.name, r.nutrition.kcal, len(r.steps)) == ("Fritura ligera", 380, 2)
    assert r.kind == "quick" and r.meals == ["dinner"]  # what was not sent stays


def test_the_chat_keeps_its_own_notes_and_never_touches_the_ones_written_by_hand(
    data_dir, tmp_path, monkeypatch
):
    raw = yaml.safe_load((data_dir / "household.yaml").read_text())
    raw["people"][0]["notes"] = ["Follow-up with the clinic in spring"]
    (data_dir / "household.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True))
    data, _ = committed(data_dir, tmp_path, monkeypatch)
    b = ChatBot(data, DB(tmp_path / "b.db"))
    note = "Works 9 to 14 on Tuesdays"
    reply(
        data_dir, text=block({"asked": True, "notes": [{"add": {"person": "ana", "text": note}}]})
    )
    run(b.handle(None, msg("@chefbot los martes Ana trabaja de 9 a 14")))
    assert ChatBot.texts(b, -100)[-1].endswith("✓ Done: notes on Ana.")
    ana = b.state.data.household.person("ana")
    assert ana.chat_notes == [note] and ana.notes == ["Follow-up with the clinic in spring"]
    group = context.facts(b.state.data, b.state.db, MONDAY, None, True)
    assert f"chat note: {note}" in group and "note: Follow-up with the clinic" in group
    # privately, someone else never sees them
    assert note not in context.facts(b.state.data, b.state.db, MONDAY, "luis", False)
    for bad, why in (
        ([{"remove": {"person": "ana", "text": "Follow-up with the clinic in spring"}}], "by hand"),
        ([{"remove": {"person": "ana", "text": "something else"}}], "exact text"),
        ([{"add": {"person": "ana", "text": note}}], "already there"),
        ([{"add": {"person": "ana", "text": "x" * 301}}], "300 characters"),
        ([{"add": {"person": "nadie", "text": "x"}}], "no person"),
        ([{"edit": {"person": "ana", "text": "x"}}], "add or remove"),
        ([{"add": {"person": "ana", "text": f"n{i}"}} for i in range(50)], "at most 50"),
    ):
        with pytest.raises(changes.ChangeError, match=why):
            changes.parse({"notes": bad}, b.state.data, "luis")
    # a household keeps up to 50 facts per person: with one there, 49 more still fit
    fits = [{"add": {"person": "ana", "text": f"n{i}"}} for i in range(49)]
    assert len(changes.parse({"notes": fits}, b.state.data, "luis").notes) == 49
    for path in ("household.people.ana.notes", "household.people.ana.chat_notes"):
        with pytest.raises(changes.ChangeError, match="cannot be changed"):
            changes.parse({"set": {path: []}}, b.state.data, "ana")
    edit = [
        {"remove": {"person": "ana", "text": note}},
        {"add": {"person": "ana", "text": "Works 9 to 15 on Tuesdays"}},
    ]
    reply(data_dir, text=block({"asked": True, "notes": edit}))
    run(b.handle(None, msg("@chefbot es hasta las 15")))
    ana = b.state.data.household.person("ana")
    assert ana.chat_notes == ["Works 9 to 15 on Tuesdays"]
    assert ana.notes == ["Follow-up with the clinic in spring"]


def test_the_rules_teach_recipe_edits_and_notes(data):
    rules = context.rules(data)
    for needle in ("recipes:\n", "notes:\n", "- add: {person:", "meals: []", "chat note"):
        assert needle in rules, needle


def test_the_week_message_lists_breakfast_and_snack_too(data_dir, tmp_path):
    data = bot_data(data_dir)
    b = FakeBot(data, DB(tmp_path / "b.db"), MONDAY)
    week = run(b.cmd_week("luis", "", {})).splitlines()
    day = plan_for(data, MONDAY).day(D(2))
    names = [data.recipes[x].name for x in (day.breakfast, day.lunch, day.snack, day.dinner)]
    assert week[3] == "Wed: " + " · ".join(
        f"{i} {n}" for i, n in zip("☕🍲🍎🌙", names, strict=True)
    )
    assert len(week) == 9  # title, seven days, the link


# ---------------------------------------------------------------- shift


def consistent(plan):
    """Every planned lunch is in exactly one container, cooked on its day or before."""
    for d in plan.days:
        boxes = [x for s in plan.sessions for x in s.dishes if d.date in x.eat]
        assert [(x.recipe, x.cook) for x in boxes] == [(d.lunch, d.lunch_cook)], d.date
        assert d.lunch_cook <= d.date
    for s in plan.sessions:
        assert all(x.cook == s.date for x in s.dishes)


def test_a_shift_moves_the_menu_a_week_later_and_pauses_the_gap(data_dir):
    data = planned(data_dir)
    old = plan_for(data, MONDAY, raw=True)
    change(data, {"shift": {"from": str(D(0)), "weeks": 1}})
    raw = plan_for(data, D(7), raw=True)
    assert raw.start == MONDAY and raw.weeks == 5 and raw.end == D(35)
    for was, now in zip(old.days, raw.days, strict=True):
        assert now.date == was.date + dt.timedelta(days=7)
        assert now.lunch_cook == was.lunch_cook + dt.timedelta(days=7)  # cooked a week later too
        assert (now.breakfast, now.lunch, now.snack, now.dinner, now.side) == (
            was.breakfast,
            was.lunch,
            was.snack,
            was.dinner,
            was.side,
        )
    consistent(raw)
    assert paused_days(data) == {D(i) for i in range(7)}
    assert all(plan_for(data, D(i)).day(D(i)) is None for i in range(7))
    assert validate(data, raw) == []
    # the hourly check finds the gap and the next week covered: it draws nothing on top
    from supermealplanner.scheduler import ensure_plan

    state = type("S", (), {"data": data, "today": lambda self: MONDAY})()
    assert ensure_plan(state, MONDAY) is None
    assert [p.name for p in plans_dir(data).glob("*.yaml")] == [f"{MONDAY}.yaml"]
    change(data, {"undo": True})
    assert plan_for(data, MONDAY, raw=True) == old and not paused_days(data)


def test_a_shift_from_midweek_moves_later_plans_and_paused_days_too(data_dir):
    data = planned(data_dir)
    generate(data, D(28), 4, previous=plan_for(data, MONDAY, raw=True)).save(
        plans_dir(data) / f"{D(28)}.yaml"
    )
    first, second = plan_for(data, D(3), raw=True), plan_for(data, D(28), raw=True)
    change(data, {"pause": {"from": str(D(20)), "to": str(D(20))}})
    change(data, {"shift": {"from": str(D(3)), "weeks": 1}})
    names = sorted(p.name for p in plans_dir(data).glob("*.yaml"))
    assert names == [f"{MONDAY}.yaml", f"{D(35)}.yaml"]  # the later plan moved whole
    assert plan_for(data, D(35), raw=True).days[0].lunch == second.days[0].lunch
    moved = plan_for(data, D(10), raw=True)
    assert moved.day(D(2)) == first.day(D(2))  # before the cut nothing moves
    assert moved.day(D(10)).dinner == first.day(D(3)).dinner
    consistent(moved)
    # nothing that moves is cooked before the cut: an early batch lunch is cooked on the first day back
    assert all(d.lunch_cook >= D(3) for d in moved.days if d.date >= D(10))
    consistent(plan_for(data, D(35), raw=True))
    assert paused_days(data) == {D(i) for i in range(3, 10)} | {D(27)}


def test_a_shift_asked_in_the_chat_is_done_and_said(data_dir, tmp_path):
    data = plugin_data(data_dir)
    b = ChatBot(data, DB(tmp_path / "b.db"))
    reply(
        data_dir, text=block({"asked": True, "plan": [{"shift": {"from": str(D(0)), "weeks": 1}}]})
    )
    run(b.handle(None, msg("@chefbot empezamos el menú la semana que viene")))
    said = ChatBot.texts(b, -100)[-1]
    assert "✓ Done: " in said and "starts again on Monday 19 Oct" in said
    assert "El menú a partir del" in Translator("es")("change_plan_shift", day="x", back="y")
    for bad in (
        {"from": str(D(0)), "weeks": 0},
        {"from": str(D(0)), "weeks": 5},
        {"from": str(D(0)), "weeks": "1"},
        {"weeks": 1},
    ):
        with pytest.raises(menu.MenuError):
            menu.parse([{"shift": bad}], data)
    assert "shift: {from:" in context.rules(data)


def test_the_assistant_sees_what_is_ticked_on_the_weeks_list(data_dir, tmp_path):
    # back from the shop, someone asks what was missing: the chef reads it, nobody reads it out
    data = planned(data_dir)
    db = DB(tmp_path / "x.db")
    lines = needs(data, db, plan_for(data, MONDAY), MONDAY)
    got, missing, home = sorted(lines)[:3]
    db.tick(MONDAY, got, True)
    db.set_have(home, True)
    facts = context.facts(data, db, MONDAY)
    assert "## Shopping list this week" in facts
    rows = {
        r.split("[")[1].split("]")[0]: r
        for r in facts.splitlines()
        if r.startswith("  - ") and "]," in r
    }
    assert rows[got].endswith(": bought") and rows[missing].endswith(": to buy")
    assert (
        home not in rows and data.ingredients[home].name in facts.split("at home, off the list:")[1]
    )


def test_food_bought_that_no_dish_uses_is_put_to_the_assistant_never_wasted(data_dir, tmp_path):
    # a dish moved after the shopping left the beef in the fridge with no day to eat it
    data = planned(data_dir)
    db = DB(tmp_path / "x.db")
    used = set(needs(data, db, plan_for(data, MONDAY), MONDAY))
    spare = next(i for i in sorted(data.ingredients) if i not in used)
    eaten = min(used)
    assert "## Bought and on no dish" not in context.facts(data, db, MONDAY)
    db.tick(MONDAY - dt.timedelta(days=7), spare, True)  # last week's list
    db.tick(MONDAY, eaten, True)
    facts = context.facts(data, db, MONDAY + dt.timedelta(days=2))
    part = facts.split("## Bought and on no dish")[1].split("\n## ")[0]
    assert data.ingredients[spare].name in part and data.ingredients[eaten].name not in part
    assert "Never let it go to waste" in part


def test_a_newer_change_on_the_same_thing_takes_the_buttons_off_the_one_still_waiting(
    data_dir, tmp_path, monkeypatch
):
    data = plugin_data(data_dir)
    monkeypatch.delenv("SMP_GIT_WRITE_TOKEN", raising=False)
    b = ChatBot(data, DB(tmp_path / "b.db"))
    week = {"pause": {"from": str(D(1)), "to": str(D(6))}}
    other = {"pause": {"from": str(D(8)), "to": str(D(9))}}
    reply(data_dir, text=block({"plan": [week]}))  # proposed: waits for a yes
    run(b.handle(None, msg("@chefbot ¿qué hay hoy?")))
    stale = 1000 + len(b.calls)  # the fake's id for the message with its buttons
    reply(data_dir, text=block({"plan": [other]}))
    run(b.handle(None, msg("@chefbot ¿y la otra semana?", user=8)))  # Ana's, on other days
    assert len(b.pending(-100)) == 2  # nothing in common: both wait
    reply(data_dir, text=block({"asked": True, "plan": [week]}))  # made at once
    run(b.handle(None, msg("@chefbot pausa esta semana")))
    (left,) = b.pending(-100)
    assert left["change"]["plan"] == [other]
    marked = [p for m, p in b.calls if m == "editMessageReplyMarkup"]
    assert [
        (p["message_id"], p["reply_markup"]["inline_keyboard"][0][0]["text"]) for p in marked
    ] == [(stale, "Replaced by a newer change")]
