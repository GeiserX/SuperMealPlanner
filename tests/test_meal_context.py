"""The cook sees the same planned meal from a reminder, menu or cooking sheet."""

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from supermealplanner.bot import Bot
from supermealplanner.planner import Day, Dish, Plan, Session, Swap, plans_dir
from supermealplanner.web import create_app

COOK = dt.date(2031, 1, 6)
FIRST = COOK + dt.timedelta(days=1)
SECOND = FIRST + dt.timedelta(days=1)
RID = "legumbre-1"
RECIPE = f"/recipe/{RID}?d={FIRST}"


def example(root):
    app = create_app(root)
    state = app.state.smp
    state.now = lambda: dt.datetime.combine(FIRST, dt.time(13))
    r = state.data.recipes[RID]
    r.name = "Lentil stew"
    r.steps = ["Simmer the lentils.", "Freeze leftovers."]
    days = [Day(d, "desayuno-a", RID, COOK, "ensalada-1", "merienda-a") for d in (FIRST, SECOND)]
    days[0].swaps = [Swap("lunch", "lenteja", "garbanzo")]
    plan = Plan(COOK, 1, 1, days, [Session(COOK, dishes=[Dish(RID, COOK, [FIRST, SECOND])])])
    plan.save(plans_dir(state.data) / "example.yaml")
    return app, plan


@pytest.fixture
def kitchen(data_dir):
    app, plan = example(data_dir)
    return TestClient(app), app.state.smp, plan


@pytest.mark.parametrize("view", ["/", "/week", "/batch", RECIPE, "menu", "group", "private"])
def test_swaps_follow_meal_and_undo(kitchen, view):
    client, state, plan = kitchen
    bot = Bot(state)

    def read():
        if view == "menu":
            return bot.menu_text(plan, FIRST)
        if view in ("group", "private"):
            return bot.day_text(FIRST, None if view == "group" else "ana")
        return client.get(view, params={"d": FIRST.isoformat()}).text

    page = read()
    note = "Lenteja → Garbanzo"
    assert note in page
    if view in ("/", "/batch", RECIPE):
        assert page.split("<main>")[-1].count(note) == 2
        assert page.rindex(note) < page.index("Simmer the lentils.")
    assert note not in client.get(f"/recipe/{RID}?d={SECOND}").text
    plan.days[0].swaps.clear()
    plan.save(plans_dir(state.data) / "example.yaml")
    assert note not in read()


def test_dated_recipe_scopes_plates_and_links_whole_pot(kitchen):
    client, state, _ = kitchen
    state.data.household.guests[f"{FIRST}_lunch"] = 2
    page = client.get(RECIPE).text
    assert "Lunch · Tuesday 7 Jan · 4 plates" in page
    assert f'href="/batch?d={COOK}#{RID}-{COOK}-{FIRST}"' in page
    assert "Whole batch" in page
    assert "Whole batch" not in client.get(f"/recipe/ensalada-1?d={FIRST}").text


def test_advance_work_precedes_minutes_and_respects_swap(kitchen):
    from supermealplanner.model import Ahead

    client, state, _ = kitchen
    state.data.ingredients["garbanzo"].soak = True
    state.data.recipes[RID].ahead = [Ahead(step="Roast peppers", days=1)]
    page = client.get(RECIPE).text.split("20 min")[0]
    assert "Roast peppers" in page and "Monday 6 Jan" in page
    assert "Soak Garbanzo" in page and "Sunday 5 Jan · 20:00" in page
    assert "Soak Garbanzo" not in client.get(f"/recipe/{RID}?d={SECOND}").text


def add_job(state, kind="note", recipe=RID, date=FIRST):
    from zoneinfo import ZoneInfo

    at = dt.datetime.combine(COOK, dt.time(15), ZoneInfo(state.data.household.timezone))
    return state.db.add_reminder(
        1, None, at.timestamp(), "Ready the pot", recipe=recipe, date=str(date), kind=kind
    )


@pytest.mark.parametrize("path", ["/", "/tasks", "/batch"])
def test_task_links_follow_dish_or_session(kitchen, path):
    client, state, _ = kitchen
    add_job(state, "cook")
    add_job(state, "note", "ensalada-1")
    page = client.get(f"{path}?d={COOK}").text
    assert f'href="/batch?d={COOK}#{RID}-{COOK}-{FIRST}"' in page
    assert f'href="/recipe/ensalada-1?d={FIRST}"' in page


def test_session_anchor_and_week_tabs(kitchen):
    client, state, _ = kitchen
    state.data.settings.base_url = "https://example.org"
    page = client.get(f"/tasks?d={SECOND}").text
    assert f'href="/batch?d={COOK}#cook:{COOK}:pm"' in page
    assert f'id="cook:{COOK}:pm"' in client.get(f"/batch?d={COOK}").text
    for tab in ("week", "tasks", "batch", "list"):
        nav = client.get(f"/{tab}?d={SECOND}").text.split("<nav")[1]
        for target in ("week", "tasks", "batch", "list"):
            assert f'href="/{target}?d={COOK}"' in nav
        assert 'href="/"' in nav


def test_session_state_is_explicit_and_reversible(kitchen):
    client, state, _ = kitchen
    key = f"cook:{COOK}:pm"
    for answer, label in [
        ("unknown", "Planned"),
        ("done", "Confirmed"),
        ("not_done", "Not done"),
        ("unknown", "Planned"),
    ]:
        state.db.mark_task(key, answer, None)
        page = client.get(f"/?d={FIRST}").text
        assert label in page
        assert label in Bot(state).menu_text(kitchen[2], FIRST)
        assert ("From the fridge" in page) == (answer == "done")
        for path in ("/tasks", "/batch"):
            assert label in client.get(f"{path}?d={COOK}").text


def test_dish_answer_does_not_confirm_the_session(kitchen):
    client, state, _ = kitchen
    state.data.settings.bot.chat_id = 1
    rid = add_job(state, "cook")
    state.db.mark_task(f"r:{rid}", "done", None)
    assert "Confirmed" in client.get(f"/?d={FIRST}").text
    assert "Planned" in client.get(f"/?d={SECOND}").text


def test_container_storage_overrides_free_text(kitchen):
    client, state, _ = kitchen
    for days, storage in [(2, "fridge"), (0, "freezer")]:
        state.data.recipes[RID].fridge_days = days
        for path in (f"/batch?d={COOK}", RECIPE, f"/?d={FIRST}"):
            page = client.get(path).text
            assert "Ignore any storage advice in the steps" in page
            assert page.index("Ignore any storage advice") < page.index("Freeze leftovers.")
            assert storage in page.lower()
