"""Someone of the household who does not eat a meal at home (`people[].away`): `out` takes their
plate out of everything that is bought, cooked and thawed, `packed` only says it is taken along,
`home` cancels a weekly value for one date. Before it, a trip could only be written as a guest, so
the house cooked one plate more instead of one less."""

import datetime as dt
import sqlite3
import threading

import pytest
import yaml
from fastapi.testclient import TestClient

from supermealplanner import bot as botmod
from supermealplanner import changes, context, doctor, tasks, verifier
from supermealplanner.db import DB
from supermealplanner.i18n import Translator
from supermealplanner.model import DataError, Reminder, check, load
from supermealplanner.pantry import Walk
from supermealplanner.planner import Plans, generate, load_plan, plans_dir
from supermealplanner.portions import (
    AWAY_LOG,
    AWAY_SEEN,
    batch_sheet,
    factors,
    needs,
    note_away,
    person_days,
    servings_by_eater,
    session_at,
    thaw_for,
)
from supermealplanner.web import App

from .conftest import MONDAY
from .test_app_api import auth, pair
from .test_chains import at
from .test_reminders import ZONE, setup
from .test_settings_stores_bot import run
from .test_turns import sends

EN = Translator("en")
MEALS = ("breakfast", "lunch", "snack", "dinner")
DRAWN: list[str] = []  # the plan fixture's text


def D(n):
    return MONDAY + dt.timedelta(days=n)


def away(data_dir, guests=None, **people):
    """The household with those people away; the data as the app loads it."""
    path = data_dir / "household.yaml"
    hh = yaml.safe_load(path.read_text())
    for p in hh["people"]:
        p.pop("away", None)
        if p["id"] in people:
            p["away"] = {str(k): v for k, v in people[p["id"]].items()}
    if guests is not None:
        hh["guests"] = guests
    path.write_text(yaml.safe_dump(hh, allow_unicode=True))
    return load(data_dir)


def freeze_all(data_dir):
    path = data_dir / "ingredients.yaml"
    ings = yaml.safe_load(path.read_text())
    for x in ings.values():
        x["frozen"] = True
    path.write_text(yaml.safe_dump(ings, allow_unicode=True))


@pytest.fixture
def plan(data_dir):
    """The same four weeks for every test, drawn once: a draw is slow and always the same."""
    freeze_all(data_dir)
    path = plans_dir(load(data_dir)) / f"{MONDAY}.yaml"
    if not DRAWN:
        generate(load(data_dir), MONDAY, 4).save(path)
        DRAWN.append(path.read_text())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DRAWN[0])
    return load_plan(path)


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "a.db")


@pytest.fixture
def pages(data_dir, plan, monkeypatch):
    """The web app over the data as it is when a page is asked for."""
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setenv("SMP_BOT", "0")
    from supermealplanner.web import create_app

    def client():
        return TestClient(create_app(data_dir))

    return client


def pot(plan, eat):
    return next((s, x) for s in plan.sessions for x in s.dishes if eat in x.eat)


def grams(data, db, plan, monday=MONDAY):
    return needs(data, db, Plans(data), monday)


def thawed(data, db, plan, day, meal):
    return {t.ingredient.id: t.qty for t in thaw_for(data, db, plan, day) if t.meal == meal}


def total(b):
    return sum(sum(c.servings.values()) for c in b.containers)


# ------------------------------------------------------------------ quantities


def test_out_takes_the_plate_off_the_list_the_pot_and_the_thaw_and_packed_takes_nothing(
    data_dir, plan, db
):
    day = D(5)
    s, x = pot(plan, day)
    before = load(data_dir)
    r = before.recipes[x.recipe]
    share = factors(before, db, day, meal="lunch")["ana"]

    def sheet(data):
        return next(b for b in batch_sheet(data, db, plan, s.date) if b.recipe.id == r.id)

    out = away(data_dir, ana={f"{day}_lunch": "out"})
    side = before.recipes[plan.day(day).side] if plan.day(day).side else None
    for item in r.ingredients:
        gone = share * (
            item.qty + sum(i.qty for i in (side.ingredients if side else ()) if i.id == item.id)
        )
        assert grams(before, db, plan)[item.id] - grams(out, db, plan)[item.id] == pytest.approx(
            gone
        )
        was, now = (thawed(d, db, plan, day, "lunch") for d in (before, out))
        assert was[item.id] - now[item.id] == pytest.approx(share * item.qty)
    assert total(sheet(before)) - total(sheet(out)) == pytest.approx(share)
    assert "ana" not in next(c for c in sheet(out).containers if c.eat == day).servings

    packed = away(data_dir, ana={f"{day}_lunch": "packed"})
    assert grams(packed, db, plan) == grams(before, db, plan)
    assert thaw_for(packed, db, plan, day) == thaw_for(before, db, plan, day)
    assert sheet(packed).lines == sheet(before).lines
    assert total(sheet(packed)) == total(sheet(before))
    assert [c.packed for c in sheet(packed).containers if c.eat == day] == [("Ana",)]


def test_a_dinner_out_is_not_bought_and_nobody_else_eats_more(data_dir, plan, db):
    day = D(2)
    before = load(data_dir)
    r = before.recipes[plan.day(day).dinner]
    data = away(data_dir, luis={f"{day}_dinner": "out"})
    assert factors(data, db, day, meal="dinner") == {
        "ana": factors(before, db, day, meal="dinner")["ana"]
    }
    luis = factors(before, db, day, meal="dinner")["luis"]
    for item in r.ingredients:
        drop = grams(before, db, plan)[item.id] - grams(data, db, plan)[item.id]
        assert drop == pytest.approx(luis * item.qty)
    was = {pd.person_id: pd for pd in person_days(before, db, plan, day)}
    now = {pd.person_id: pd for pd in person_days(data, db, plan, day)}
    assert "dinner" not in now["luis"].plates and now["luis"].away == {"dinner": "out"}
    assert now["luis"].plates["lunch"] == was["luis"].plates["lunch"]
    assert now["luis"].kcal_target == was["luis"].kcal_target
    assert now["luis"].toppers == was["luis"].toppers  # no extra protein for a meal eaten out
    assert now["ana"] == was["ana"]


def test_a_dated_value_beats_the_weekly_one(data_dir):
    data = away(
        data_dir,
        ana={"tuesday_lunch": "packed", f"{D(8)}_lunch": "home", f"{D(15)}_lunch": "out"},
    )
    ana = data.household.person("ana")
    assert [ana.away_at(D(n), "lunch") for n in (1, 8, 15, 22)] == ["packed", "", "out", "packed"]
    assert [ana.away_at(D(n), "side") for n in (1, 8, 15)] == ["packed", "", "out"]
    assert ana.away_at(D(1), "dinner") == "" and ana.away_at(D(1), None) == ""


def test_the_side_salad_goes_with_lunch(data_dir, plan, db):
    day = next(d for d in plan.days if d.side)
    data = away(data_dir, ana={f"{day.date}_lunch": "out"})
    monday = day.date - dt.timedelta(days=day.date.weekday())
    was = servings_by_eater(away(data_dir), db, plan, monday)
    now = servings_by_eater(data, db, plan, monday)
    lost = sum(r.get("ana", 0) for r in was.values()) - sum(r.get("ana", 0) for r in now.values())
    assert lost == pytest.approx(2 * factors(away(data_dir), db, day.date, meal="lunch")["ana"])


def test_a_lunch_counts_on_the_day_it_is_eaten_though_it_is_cooked_the_week_before(
    data_dir, plan, db
):
    s, x, eat = next(
        (s, x, e)
        for s in plan.sessions
        for x in s.dishes
        for e in x.eat
        if s.date.weekday() > e.weekday() and (e - s.date).days < 7
    )
    cooks = s.date - dt.timedelta(days=s.date.weekday())
    before = load(data_dir)
    share = factors(before, db, eat, meal="lunch")["ana"]
    # away on the day it is cooked, that lunch is hers all the same
    cooking = away(data_dir, ana={f"{s.date}_dinner": "out"})
    data = away(data_dir, ana={f"{eat}_lunch": "out"})

    def servings(d):
        return next(total(b) for b in batch_sheet(d, db, plan, s.date) if b.recipe.id == x.recipe)

    assert servings(cooking) == servings(before)
    assert servings(before) - servings(data) == pytest.approx(share)
    for item in before.recipes[x.recipe].ingredients:
        drop = grams(before, db, plan, cooks)[item.id] - grams(data, db, plan, cooks)[item.id]
        assert drop == pytest.approx(share * item.qty)


def everyone(day, *meals, state="out"):
    return {pid: {f"{day}_{m}": state for m in meals or MEALS} for pid in ("ana", "luis")}


def test_when_everybody_is_out_the_meal_needs_no_food(data_dir, plan, db):
    s, x = next((s, x) for s in plan.sessions for x in s.dishes if len(x.eat) == 1)
    eat = x.eat[0]
    data = away(data_dir, **everyone(eat))
    assert data.household.nobody_at(eat, "lunch") and data.household.nobody_at(eat, "side")
    monday = eat - dt.timedelta(days=eat.weekday())
    rows = servings_by_eater(data, db, plan, monday)
    was = servings_by_eater(away(data_dir), db, plan, monday)
    assert sum(sum(r.values()) for r in rows.values()) < sum(sum(r.values()) for r in was.values())
    data = away(data_dir, **everyone(eat))
    plans = Plans(data)
    assert not any(eat in y.eat for _, z in plans.sessions_on(s.date) for y in z.dishes)
    assert all(b.containers for b in batch_sheet(data, db, plan, s.date))
    assert x.recipe not in [b.recipe.id for b in batch_sheet(data, db, plan, s.date)]
    assert thaw_for(data, db, plan, eat) == []
    found = tasks.tasks_for(data, db, eat - dt.timedelta(days=7), eat, plans=plans)
    assert not [j for j in found if j.eat == eat or (x.recipe, eat) in j.dishes]
    # one guest, and there is a meal again
    fed = away(data_dir, guests={f"{eat}_lunch": 1}, **everyone(eat))
    assert not fed.household.nobody_at(eat, "lunch")
    sheet = next(b for b in batch_sheet(fed, db, plan, s.date) if b.recipe.id == x.recipe)
    assert total(sheet) == 1
    # packed is food cooked at home: somebody eats it
    assert not away(data_dir, **everyone(eat, state="packed")).household.nobody_at(eat, "lunch")


def test_a_whole_week_with_nobody_at_home_breaks_no_page_and_no_check(data_dir, plan, pages, db):
    trip = {f"{D(n)}_{m}": "out" for n in range(14) for m in MEALS}
    data = away(data_dir, ana=trip, luis=trip)
    assert grams(data, db, plan) == {}
    keys = [p for p in doctor.problems(data, db, MONDAY) if p.kind != "avoided"]
    assert keys == []
    with pages() as c:
        for url in (
            f"/?d={D(1)}",
            f"/week?d={MONDAY}",
            f"/batch?d={MONDAY}",
            f"/list?d={MONDAY}",
            f"/tasks?d={MONDAY}",
            f"/recipe/{plan.day(D(1)).lunch}?d={D(1)}",
        ):
            assert c.get(url).status_code == 200, url
        assert "Nobody eats at home" in c.get(f"/?d={D(1)}").text
        assert "Nobody eats at home" in c.get(f"/week?d={MONDAY}").text
        assert "Nobody eats at home" in c.get(f"/recipe/{plan.day(D(1)).lunch}?d={D(1)}").text


# ------------------------------------------------------------------ what people see


def test_the_day_page_shows_who_is_away_with_no_plate_and_who_takes_it_along(data_dir, plan, pages):
    away(data_dir, ana={f"{D(1)}_lunch": "out"}, luis={f"{D(1)}_lunch": "packed"})
    with pages() as c:
        lunch = c.get(f"/?d={D(1)}").text.split('data-meal="lunch"')[1].split('data-meal="')[0]
        assert "<h3>Ana <small>Away</small></h3>" in lunch
        assert "To take along" in lunch and "Everyone" not in lunch
        page = c.get(f"/recipe/{plan.day(D(1)).lunch}?d={D(1)}").text
        assert "<h3>Ana <small>Away</small></h3>" in page and "To take along" in page
        assert "Ana is away · Luis takes it along" in c.get(f"/week?d={MONDAY}").text
        sheet = c.get(f"/batch?d={plan.day(D(1)).lunch_cook}").text
        assert "Luis takes it along" in sheet


def test_the_api_says_who_is_away_and_adds_nothing_when_nobody_is(data_dir, plan, pages):
    def lunch(day):
        return next(m for m in day["meals"] if m["meal"] == "lunch")

    with pages() as c:
        me = auth(pair(c, data_dir)["token"])
        plain = c.get(f"/api/v1/day?d={D(1)}", headers=me).json()
        assert "away" not in str(plain) and "nobody" not in str(plain)
        assert "away" not in c.get(f"/api/v1/week?d={MONDAY}", headers=me).text
        assert "packed" not in c.get(f"/api/v1/cook?d={pot(plan, D(1))[0].date}", headers=me).text
    rid = plan.day(D(1)).lunch
    away(data_dir, ana={f"{D(1)}_lunch": "out"}, luis={f"{D(1)}_lunch": "packed"})
    with pages() as c:
        meal = lunch(c.get(f"/api/v1/day?d={D(1)}", headers=me).json())
        assert meal["away"] == {"ana": "out", "luis": "packed"} and "nobody" not in meal
        dish, was = meal["dishes"][0], lunch(plain)["dishes"][0]
        assert [p["person"] for p in dish["plates"]] == ["luis"]
        assert dish["plates"][0] == next(p for p in was["plates"] if p["person"] == "luis")
        assert dish["total"]["factor"] == dish["plates"][0]["factor"]
        got = c.get(f"/api/v1/recipe/{rid}?d={D(1)}", headers=me).json()
        assert got["plate"] is None and [p["person"] for p in got["plates"]] == ["luis"]
        cook = c.get(f"/api/v1/cook?d={pot(plan, D(1))[0].date}", headers=me).json()
        boxes = [x for d in cook["dishes"] for x in d["containers"] if x["eat"] == str(D(1))]
        assert boxes and all(x["packed"] == ["Luis"] and "ana" not in x["servings"] for x in boxes)
    away(data_dir, **everyone(D(1), "lunch"))
    with pages() as c:
        meal = lunch(c.get(f"/api/v1/day?d={D(1)}", headers=me).json())
        assert meal["nobody"] is True and meal["dishes"][0]["plates"] == []
        week = c.get(f"/api/v1/week?d={MONDAY}", headers=me).json()["days"][1]
        assert next(m for m in week["meals"] if m["meal"] == "lunch")["nobody"] is True


def test_the_chat_texts_say_who_is_away_and_a_meal_of_nobody_has_no_reminder(
    data_dir, plan, tmp_path
):
    lunch = Reminder(id="lunch", kind="meal", meal="lunch", at=["13:00"], days="daily")
    said = "Ana is away · Luis takes it along"
    away(data_dir, ana={f"{D(1)}_lunch": "out"}, luis={f"{D(1)}_lunch": "packed"})
    b, _ = setup(data_dir, tmp_path)
    text = b.day_text(D(1))
    lunch_text = text.split("Lunch: ")[1].split("Snack: ")[0]
    assert text.count(said) == 1 and said in lunch_text
    assert "Ana:" not in lunch_text and "Luis:" in lunch_text
    assert b.menu_text(plan, D(1)).count(said) == 1
    assert b.reminder_text(lunch, D(1)).endswith(said)
    b.state.data = away(data_dir, **everyone(D(1), "lunch"))
    assert "Nobody eats at home" in b.day_text(D(1))
    assert "Nobody eats at home" in b.menu_text(plan, D(1))
    assert b.reminder_text(lunch, D(1)) is None
    b.state.data = away(data_dir)
    assert "at home" not in b.day_text(D(1)) + b.menu_text(plan, D(1))
    assert b.reminder_text(lunch, D(1))
    es = Translator("es")
    assert es("away_out", name="Ana") == "Ana está fuera"
    assert es("nobody_home") == "Nadie come en casa"


# ------------------------------------------------------------------ the chat sets it


def parse(data, sets, asker="luis"):
    return changes.parse({"asked": True, "set": sets}, data, asker)


def key(pid, day, meal):
    return f"household.people.{pid}.away.{day}_{meal}"


def save(data_dir, p):
    texts = changes.render(data_dir, p)
    changes.validate(data_dir, texts)
    for name, text in texts.items():
        (data_dir / name).write_text(text, encoding="utf-8")
    return load(data_dir)


def test_the_chat_sets_a_trip_for_another_person_and_takes_it_back(data_dir, data, plan):
    trip = {key("ana", D(n), m): "out" for n in (1, 2, 3) for m in ("lunch", "dinner")}
    p = parse(data, trip)
    assert changes.describe(p, data, EN) == [
        "• Ana does not eat at home: from Tuesday 13 Oct to Thursday 15 Oct (lunch, dinner)"
    ]
    after = save(data_dir, p)
    ana = after.household.person("ana")
    assert [ana.away_at(D(n), "dinner") for n in range(5)] == ["", "out", "out", "out", ""]
    assert changes.summary(p, after, EN) == (
        "✓ Done: Ana does not eat at home: from Tuesday 13 Oct to Thursday 15 Oct (lunch, dinner)."
    )
    back = parse(after, dict.fromkeys(trip))
    assert "Ana is as usual again: from" in changes.summary(back, after, EN)
    again = save(data_dir, back)
    assert not again.household.person("ana").away
    assert factors(again, DB(data_dir / "x.db"), D(1), meal="lunch").keys() == {"ana", "luis"}


def test_the_confirmation_reads_in_plain_words_in_both_languages(data):
    p = parse(
        data,
        {
            key("ana", "tuesday", "lunch"): "packed",
            key("luis", D(1), "lunch"): "home",
            **{key("ana", D(9), m): "out" for m in MEALS},
            key("ana", D(12), "dinner"): "out",
        },
    )
    assert [x.removeprefix("• ") for x in changes.describe(p, data, EN)] == [
        "Ana takes the portion along: every Tuesday (lunch)",
        "Luis eats at home: Tuesday 13 Oct (lunch)",
        "Ana does not eat at home: Wednesday 21 Oct (every meal); Saturday 24 Oct (dinner)",
    ]
    assert [x.removeprefix("• ") for x in changes.describe(p, data, Translator("es"))] == [
        "Ana se lleva su ración: cada martes (comida)",
        "Luis come en casa: martes 13 oct (comida)",
        "Ana no come en casa: miércoles 21 oct (todas las comidas); sábado 24 oct (cena)",
    ]
    raw = {"set": {key("ana", D(1), "brunch"): "out"}}
    assert changes.unsaved(raw, data, EN) == "meals away from home (Ana)"


@pytest.mark.parametrize(
    ("path", "value", "says"),
    [
        ("household.people.eva.away.monday_lunch", "out", "no person eva"),
        ("household.people.ana.away.monday_lunch", -1, "is out, packed, home, or null"),
        ("household.people.ana.away.monday_lunch", ["out"], "is out, packed, home, or null"),
        ("household.people.ana.away.monday_side", "out", "not an occasion"),
        ("household.people.ana.away.2026-02-30_lunch", "out", "not an occasion"),
    ],
)
def test_the_chat_refuses_what_the_app_cannot_place(data, path, value, says):
    with pytest.raises(changes.ChangeError, match=says):
        parse(data, {path: value})


def test_smp_check_refuses_an_occasion_it_cannot_place(data_dir):
    path = data_dir / "household.yaml"
    hh = yaml.safe_load(path.read_text())
    hh["people"][0]["away"] = {"monday_brunch": "out"}
    path.write_text(yaml.safe_dump(hh))
    with pytest.raises(DataError, match="monday_brunch"):
        check(data_dir, health=False)


def test_the_ai_is_told_how_to_say_it_and_sees_who_is_away(data_dir, plan, db):
    said = " ".join(context.CHANGES.split())
    assert "never a guest, and never a negative one" in said
    assert "- packed: they eat this same food somewhere else" in said
    assert "no setting takes their plate out" not in said
    data = away(data_dir, ana={f"{D(1)}_lunch": "out", f"{D(2)}_dinner": "packed"})
    facts = "\n".join(context.menu_now(data, EN, MONDAY)) + context.settings_now(data, "luis")
    assert "(ana away, no plate)" in facts and "(ana takes it along)" in facts
    assert f"- household.people.ana.away: {{'{D(1)}_lunch': 'out'" in facts
    text, k, _ = verifier.plan_state(data, db, MONDAY)
    assert "ana away, no plate" in text
    # a lunch after the two weeks, cooked in them, is on no menu line of theirs
    later = verifier.later_lunches(Plans(data), MONDAY)[0][0]
    assert later > D(13)
    text, _, _ = verifier.plan_state(away(data_dir, ana={f"{later}_lunch": "out"}), db, MONDAY)
    assert f"{later} lunch: ana away, no plate" in text
    plain = away(data_dir)
    text, other, _ = verifier.plan_state(plain, db, MONDAY)
    assert "away" not in "\n".join(context.menu_now(plain, EN, MONDAY)) and k != other
    assert ".away" not in context.settings_now(plain)


# ------------------------------------------------------------------ food already cooked


def cooked(data_dir, plan, db):
    """A lunch some day after its session, the session marked done, and now: the day after it."""
    s, x, eat = next(
        (s, x, x.eat[-1]) for s in plan.sessions for x in s.dishes if (x.eat[-1] - s.date).days >= 2
    )
    db.mark_task(tasks.session_key(s.date, s.morning), "done", None)
    h, m = (int(v) for v in session_at(load(data_dir), s.date, s.morning).split(":"))
    start = dt.datetime.combine(s.date, dt.time(h, m), ZONE)
    return s, x, eat, start, s.date + dt.timedelta(days=1)


def reads(db, data, when):
    """The app reads the household at that time, as at a start, a sync or a saved change."""
    note_away(db, data.household, when)
    return data


def forget(db):
    db.set_kv(AWAY_LOG, None)
    db.set_kv(AWAY_SEEN, None)


def spares(data, db, today, offered=()):
    return [p for p in doctor.problems(data, db, today, offered) if p.kind == "spare"]


def test_a_portion_already_cooked_for_someone_who_then_goes_away_is_spare(data_dir, plan, db):
    _s, x, eat, start, today = cooked(data_dir, plan, db)
    before = load(data_dir)
    assert spares(before, db, today) == []
    p = parse(before, {key("ana", eat, "lunch"): "out"})
    reads(db, before, start - dt.timedelta(days=1))
    after = reads(db, save(data_dir, p), start + dt.timedelta(hours=15))
    (found,) = spares(after, db, today)
    assert x.recipe in found.text and "not eaten by Ana" in found.text
    assert "unless" not in found.text
    share = factors(before, db, eat, meal="lunch")["ana"]
    assert f"{share:.1f} servings are spare" in found.text
    assert "Ana" in EN("problem_spare", **{**found.args, "date": "x"})
    # a reminder to put it away settles it, offered or set
    move = {"when": f"{today} 20:00", "recipe": x.recipe, "date": str(eat), "kind": "move"}
    assert spares(after, db, today, [{**move, "text": "Freeze it"}]) == []
    db.add_reminder(-100, "luis", at(today, "20:00"), "Freeze it", 7, x.recipe, str(eat), "move")
    assert spares(after, db, today) == []


def test_a_pot_made_without_that_portion_has_none_spare(data_dir, plan, db):
    _s, _x, eat, start, today = cooked(data_dir, plan, db)
    before = load(data_dir)
    p = parse(before, {key("ana", eat, "lunch"): "out"})
    reads(db, before, start - dt.timedelta(days=1))
    after = reads(db, save(data_dir, p), start - dt.timedelta(hours=5))
    assert spares(after, db, today) == []
    # a habit set long ago and a portion taken along leave nothing over either
    weekday = eat.strftime("%A").lower()
    forget(db)
    assert spares(away(data_dir, ana={f"{weekday}_lunch": "out"}), db, today) == []
    assert spares(away(data_dir, ana={f"{eat}_lunch": "packed"}), db, today) == []
    # there when the app first looked: nobody knows since when, so it says to make sure
    (found,) = spares(away(data_dir, ana={f"{eat}_lunch": "out"}), db, today)
    assert "unless the pot was already made without them" in found.text


def test_the_pot_counts_who_it_was_made_for_whatever_changes_later(data_dir, plan, db):
    """After the pot, `out` leaves its portion spare and its food used; before it, neither."""
    s, _, eat, start, today = cooked(data_dir, plan, db)
    hour, weekday = dt.timedelta(hours=1), eat.strftime("%A").lower()

    def tell(day, value, at, who="ana"):
        now = load(data_dir)
        p = parse(now, {key(who, day, "lunch"): value})
        return reads(db, save(data_dir, p), at)

    def used(data):
        return Walk(data, db, Plans(data)).uses(s.date)

    full = used(reads(db, load(data_dir), start - 9 * hour))
    after = tell(eat, "out", start + hour)
    assert used(after) == full and len(spares(after, db, today)) == 1
    nobody = tell(eat, "out", start + hour, who="luis")
    assert nobody.household.nobody_at(eat, "lunch") and used(nobody) == full
    # out before the pot, home and out again after it: the pot never had that portion
    forget(db)
    reads(db, away(data_dir), start - 9 * hour)
    small = used(tell(eat, "out", start - hour))
    assert small != full
    tell(eat, "home", start + hour)
    again = tell(eat, "out", start + 2 * hour)
    assert used(again) == small and spares(again, db, today) == []
    # home that day when it was cooked, then back to the weekly out
    forget(db)
    weekly = {f"{weekday}_lunch": "out", f"{eat}_lunch": "home"}
    reads(db, away(data_dir, ana=weekly), start - 9 * hour)
    back = tell(eat, None, start + hour)
    assert back.household.person("ana").away_at(eat, "lunch") == "out"
    (found,) = spares(back, db, today)
    assert "unless" not in found.text


def test_a_change_that_makes_no_difference_that_day_reopens_nothing(data_dir, plan, db):
    """A portion already put away stays settled until they are home and out once more."""
    _s, x, eat, start, today = cooked(data_dir, plan, db)
    hour, weekday = dt.timedelta(hours=1), eat.strftime("%A").lower()
    reads(db, away(data_dir), start - hour)
    out = reads(db, away(data_dir, ana={f"{eat}_lunch": "out"}), start + hour)
    assert len(spares(out, db, today)) == 1
    db.add_reminder(-100, "luis", at(today, "20:00"), "Freeze it", 7, x.recipe, str(eat), "move")
    assert spares(out, db, today) == []
    later = dt.datetime.now(dt.UTC) + dt.timedelta(days=1)
    both = {f"{eat}_lunch": "out", f"{weekday}_lunch": "packed"}
    same = reads(db, away(data_dir, ana=both), later)
    assert spares(same, db, today) == []
    reads(db, away(data_dir), later + hour)
    again = reads(db, away(data_dir, ana={f"{eat}_lunch": "out"}), later + 2 * hour)
    assert len(spares(again, db, today)) == 1


def test_an_old_change_is_kept_for_the_pots_still_replayed(data_dir, plan, db):
    s, _x, eat, start, _today = cooked(data_dir, plan, db)
    hour = dt.timedelta(hours=1)
    full = Walk(reads(db, away(data_dir), start - hour), db, Plans(load(data_dir))).uses(s.date)
    out = {f"{eat}_lunch": "out"}
    reads(db, away(data_dir, ana=out), start + hour)
    more = {**out, "sunday_dinner": "out"}
    late = reads(db, away(data_dir, ana=more), start + dt.timedelta(days=400))
    assert Walk(late, db, Plans(late)).uses(s.date) == full


def test_two_readings_at_once_log_a_change_once(data_dir, plan, db, monkeypatch):
    now = dt.datetime.now(dt.UTC)
    reads(db, away(data_dir), now)
    gone = away(data_dir, ana={"monday_lunch": "out"})
    get, second = db.get_kv, threading.Thread(target=reads, args=(db, gone, now))

    def between(k, *rest):
        v = get(k, *rest)
        if second.ident is None:  # the other reading comes in right after this one looked
            second.start()
            second.join(0.5)
        return v

    monkeypatch.setattr(db, "get_kv", between)
    reads(db, gone, now)
    second.join()
    assert len(get(AWAY_LOG)) == 1


def test_a_change_by_hand_counts_from_when_the_app_reads_it(data_dir, plan, db):
    """Written in the file or taken back in git, it is logged as one from the chat is."""
    s, _, eat, start, today = cooked(data_dir, plan, db)
    hour, out = dt.timedelta(hours=1), {f"{eat}_lunch": "out"}

    def used(data):
        return Walk(data, db, Plans(data)).uses(s.date)

    full = used(reads(db, away(data_dir), start - 9 * hour))
    later = reads(db, away(data_dir, ana=out), start + hour)  # out after the pot
    assert used(later) == full
    assert "unless" not in spares(later, db, today)[0].text
    assert used(reads(db, away(data_dir), start + 2 * hour)) == full  # and back
    forget(db)
    reads(db, away(data_dir), start - 9 * hour)
    small = used(reads(db, away(data_dir, ana=out), start - hour))  # out before the pot
    assert small != full
    assert used(reads(db, away(data_dir), start + hour)) == small  # taken back after it
    entries = db.get_kv(AWAY_LOG)
    reads(db, away(data_dir), start + 3 * hour)  # nothing changed: nothing logged
    assert db.get_kv(AWAY_LOG) == entries and len(entries) == 2


def test_the_app_notes_who_is_away_each_time_it_reads_the_data(data_dir):
    app = App(data_dir)
    assert not app.db.get_kv(AWAY_LOG)
    away(data_dir, ana={"friday_lunch": "out"})
    app.reload()
    (x,) = app.db.get_kv(AWAY_LOG)
    assert (x["who"], x["occasion"], x["was"]) == ("ana", "friday_lunch", None)


def test_the_menu_says_who_takes_lunch_along_before_the_cooking_warning(data_dir, plan, tmp_path):
    b, db = setup(data_dir, tmp_path)
    d, _ = lunch_later(plan)
    assert tasks.unconfirmed_cook(db, Plans(b.data), d)
    away(data_dir, ana={f"{d.date}_lunch": "packed"})
    b.state.reload()
    lunch, warning = b.menu_text(plan, d.date).split(EN("meal_lunch"))[1].splitlines()[:2]
    assert "Ana takes it along" in lunch and "Ana" not in warning


def test_in_a_private_chat_a_reminder_stays_with_its_person(data_dir, plan, tmp_path):
    d, _ = lunch_later(plan)
    away(data_dir, ana={f"{d.date}_lunch": "out"})
    b, db = setup(data_dir, tmp_path, reminders_for="ana", people={"luis": 7, "ana": 8})
    link = (d.lunch, str(d.date), "note")
    for chat in (8, -100):
        db.add_reminder(chat, "ana", at(d.date, "13:00"), "Heat it", 8, *link, usual=True)
    assert b.once_names(db.reminders(8)) == "Ana"
    assert b.once_names(db.reminders(-100)) == "Luis"


def test_nothing_is_spare_of_a_pot_nobody_cooked(data_dir, plan, db):
    s, _x, eat, _start, today = cooked(data_dir, plan, db)
    db.mark_task(tasks.session_key(s.date, s.morning), "not_done", None)
    assert spares(away(data_dir, ana={f"{eat}_lunch": "out"}), db, today) == []


def test_a_change_made_in_the_chat_notes_when_it_was_set(data_dir, plan, tmp_path, monkeypatch):
    b, _ = setup(data_dir, tmp_path)
    b.state = App(data_dir)  # as it runs: every reload notes who is away
    db = b.state.db
    monkeypatch.setenv("SMP_GIT_WRITE_TOKEN", "x")

    def apply(root, proposal, message, token, rehearsal):
        save(data_dir, proposal)
        return "abc123"

    monkeypatch.setattr(changes, "apply", apply)
    day = dt.datetime.now(ZONE).date() + dt.timedelta(days=3)
    change = {"asked": True, "set": {key("ana", day, "dinner"): "out"}}
    line = run(b._make({"change": change, "asker": "luis", "name": "Luis"}, True))
    assert "Ana does not eat at home" in line
    (set_,) = db.get_kv(AWAY_LOG)
    assert (set_["who"], set_["occasion"], set_["was"]) == ("ana", f"{day}_dinner", None)
    change = {"asked": True, "set": {key("ana", day, "dinner"): None}}
    run(b._make({"change": change, "asker": "luis", "name": "Luis"}, True))
    assert [x["was"] for x in db.get_kv(AWAY_LOG)] == [None, "out"]
    assert not b.data.household.person("ana").away


def test_a_step_for_a_dish_nobody_eats_is_cancelled_and_a_portion_to_put_away_is_not(
    data_dir, plan, db
):
    _s, x = next((s, x) for s in plan.sessions for x in s.dishes if len(x.eat) == 1)
    eat = x.eat[0]
    data = away(data_dir, **everyone(eat, "lunch"))
    rows = {
        kind: db.add_reminder(-100, "ana", at(eat, "09:00"), "x", 7, x.recipe, str(eat), kind)
        for kind in ("soak", "cook", "thaw", "buy", "move", "note")
    }
    stale = {k for k, rid in rows.items() if doctor.stale(data, db.reminder(rid))}
    assert stale == {"soak", "cook", "thaw", "buy"}
    one = away(data_dir, ana={f"{eat}_lunch": "out"})
    assert not any(doctor.stale(one, db.reminder(rid)) for rid in rows.values())


# ------------------------------------------------------------------ who a reminder calls


def lunch_later(plan):
    """A lunch cooked the day before it is eaten or earlier, and the evening before it."""
    d = next(d for d in plan.days if (d.date - d.lunch_cook).days >= 1 and d.date > MONDAY)
    return d, d.date - dt.timedelta(days=1)


def said_at(b, monkeypatch, day, hm):
    n = len(sends(b, -100))
    monkeypatch.setattr(botmod.time, "time", lambda: at(day, hm) + 30)
    run(b.tick_once(None))
    return "\n".join(p["text"] for p in sends(b, -100)[n:])


@pytest.mark.parametrize("state", ["out", "packed"])
def test_a_reminder_of_nobody_goes_to_someone_at_home_and_a_named_one_stays(
    data_dir, plan, tmp_path, monkeypatch, state
):
    d, _ = lunch_later(plan)
    away(data_dir, ana={f"{d.date}_lunch": state})
    b, db = setup(data_dir, tmp_path, reminders_for="ana", people={"luis": 7, "ana": 8})
    link = (d.lunch, str(d.date), "note")
    db.add_reminder(-100, "ana", at(d.date, "13:00"), "Heat it", 7, *link, usual=True)
    db.add_reminder(-100, "ana", at(d.date, "18:00"), "Wash up", 7, *link)
    assert "Luis: Heat it" in b.chat_reminders(-100)
    assert "Ana: Wash up" in b.chat_reminders(-100)
    assert said_at(b, monkeypatch, d.date, "13:00").startswith("⏰ Luis: Heat it")
    assert said_at(b, monkeypatch, d.date, "18:00").startswith("⏰ Ana: Wash up")


def test_the_evening_before_looks_at_that_evening_only(data_dir, plan, tmp_path, monkeypatch):
    d, eve = lunch_later(plan)
    link = (d.lunch, str(d.date), "thaw")

    def names(**people):
        away(data_dir, **people)
        b, db = setup(data_dir, tmp_path, reminders_for="ana", people={"luis": 7, "ana": 8})
        for r in db.reminders():
            db.settle_reminder(r["id"], "cancelled")
        db.add_reminder(-100, "ana", at(eve, "21:30"), "Take it out", 7, *link, usual=True)
        return b.once_names(db.reminders())

    assert names() == "Ana"
    assert names(ana={f"{d.date}_lunch": "out"}) == "Ana"  # at home that evening
    assert names(ana={f"{eve}_lunch": "out"}) == "Ana"
    assert names(ana={f"{eve}_dinner": "out"}) == "Luis"
    assert names(ana={f"{eve}_dinner": "packed"}) == "Luis"
    both = {f"{eve}_dinner": "out"}
    assert names(ana=both, luis=both) == "Ana"  # nobody at home: it still reaches somebody


def test_a_reminder_with_no_dish_and_one_from_before_stay_with_their_person(
    data_dir, plan, tmp_path
):
    d, _ = lunch_later(plan)
    away(data_dir, ana={f"{d.date}_{m}": "out" for m in MEALS})
    b, db = setup(data_dir, tmp_path, reminders_for="ana", people={"luis": 7, "ana": 8})
    db.add_reminder(-100, "ana", at(d.date, "13:00"), "Call the shop", 7, usual=True)
    assert b.once_names(db.reminders()) == "Ana"


def test_naming_a_person_later_makes_it_theirs(data_dir, plan, tmp_path):
    d, _ = lunch_later(plan)
    away(data_dir, ana={f"{d.date}_lunch": "out"})
    b, db = setup(data_dir, tmp_path, reminders_for="ana", people={"luis": 7, "ana": 8})
    link = (d.lunch, str(d.date), "note")
    rid = db.add_reminder(-100, "ana", at(d.date, "13:00"), "Heat it", 7, *link, usual=True)
    same = {"at": at(d.date, "13:30"), "person": "ana", "text": "Heat it"}
    db.move_reminder(rid, {**same, "default": True})
    assert b.once_names([db.reminder(rid)]) == "Luis"
    db.move_reminder(rid, same)
    assert b.once_names([db.reminder(rid)]) == "Ana"


@pytest.mark.parametrize("default", [False, True])
def test_the_same_reminder_asked_again_for_a_person_by_name_becomes_theirs(
    data_dir, plan, tmp_path, default
):
    """It is not stored twice, and only a request that names them binds it to them."""
    d, _ = lunch_later(plan)
    away(data_dir, ana={f"{d.date}_lunch": "out"})
    b, db = setup(data_dir, tmp_path, reminders_for="ana", people={"luis": 7, "ana": 8})
    when = at(d.date, "13:00")
    link = (d.lunch, str(d.date), "note")
    dish = dict(zip(("recipe", "date", "kind"), link, strict=True))
    asked = {"at": when, "text": "Heat it", "person": "ana", "default": default, **dish}

    def stored():
        for r in db.reminders():
            db.settle_reminder(r["id"], "cancelled")
        return db.add_reminder(-100, "ana", when, "Heat it", 7, *link, usual=True)

    who = "Luis" if default else "Ana"
    rid = stored()
    assert b.near_reminder(-100, when, "Heat it", "ana", asked)[0] == "same"
    assert b.once_names([db.reminder(rid)]) == who
    rid = stored()
    assert b.move_same_steps(-100, [dict(asked)], 7, True)
    assert b.once_names([db.reminder(rid)]) == who
    assert [r["id"] for r in db.reminders()] == [rid]


def test_a_plan_that_cannot_be_read_holds_no_reminder_back(data_dir, plan, tmp_path, monkeypatch):
    d, _ = lunch_later(plan)
    away(data_dir, ana={f"{d.date}_lunch": "out"})
    b, db = setup(data_dir, tmp_path, reminders_for="ana", people={"luis": 7, "ana": 8})
    link = (d.lunch, str(d.date), "note")
    db.add_reminder(-100, "ana", at(d.date, "13:00"), "Heat it", 7, *link, usual=True)
    (plans_dir(b.data) / f"{MONDAY}.yaml").write_text("days: [broken")
    assert said_at(b, monkeypatch, d.date, "13:00").startswith("⏰ Ana: Heat it")


def test_the_check_leaves_a_reminder_that_got_another_dish_meanwhile(
    data_dir, plan, tmp_path, monkeypatch
):
    eat = next(x.eat[0] for s in plan.sessions for x in s.dishes if len(x.eat) == 1)
    d = next(d for d in plan.days if d.date == eat)
    other = next(o for o in plan.days if o.lunch != d.lunch)
    away(data_dir, **everyone(d.date, "lunch"))
    b, db = setup(data_dir, tmp_path, reminders_for="ana", people={"luis": 7, "ana": 8})
    rid = db.add_reminder(-100, "ana", at(d.date, "09:00"), "Buy", 7, d.lunch, str(d.date), "buy")
    found = doctor.problems(b.data, db, MONDAY)
    assert rid in [p.reminder for p in found]
    checked = b.problems

    async def changed(offered=()):
        db.reword_reminder(
            rid, {"text": "Buy", "recipe": other.lunch, "date": str(other.date), "kind": "buy"}
        )
        return found

    monkeypatch.setattr(b, "problems", changed)
    run(b.checkup(None))
    assert db.reminder(rid)["state"] == "pending"
    monkeypatch.setattr(b, "problems", checked)
    db.reword_reminder(rid, {"text": "Buy", "recipe": d.lunch, "date": str(d.date), "kind": "buy"})
    run(b.checkup(None))
    assert db.reminder(rid)["state"] == "cancelled"


def test_a_database_from_before_gets_the_column_and_its_reminders_stay(tmp_path):
    path = tmp_path / "old.db"
    db = DB(path)
    db.add_reminder(-100, "ana", 1.0, "x")
    with sqlite3.connect(path) as c:
        c.execute("ALTER TABLE reminder DROP COLUMN usual")
    (r,) = DB(path).reminders()
    assert r["person"] == "ana" and r["usual"] is None


# ------------------------------------------------------------------ nothing set, nothing changes


def test_an_empty_away_changes_nothing(data_dir, plan, db, pages):
    plain = load(data_dir)
    _text, k, _ = verifier.plan_state(plain, db, MONDAY)
    with pages() as c:
        was = [c.get(u).text for u in (f"/?d={D(1)}", f"/week?d={MONDAY}", f"/batch?d={MONDAY}")]
    data = away(data_dir, ana={}, luis={f"{D(1)}_lunch": "home"})
    assert grams(data, db, plan) == grams(plain, db, plan)
    assert person_days(data, db, plan, D(1)) == person_days(plain, db, plan, D(1))
    assert verifier.plan_state(data, db, MONDAY)[1] == k
    with pages() as c:
        now = [c.get(u).text for u in (f"/?d={D(1)}", f"/week?d={MONDAY}", f"/batch?d={MONDAY}")]
    assert now == was
    assert "Away" not in was[0] and "take along" not in was[0]
    d, name = plan.day(D(1)), {r.id: r.name for r in plain.recipes.values()}
    line = next(x for x in context.menu_now(plain, EN, MONDAY) if str(d.date) in x)
    assert line.endswith(f"snack {name[d.snack]} [{d.snack}]; dinner {name[d.dinner]} [{d.dinner}]")
