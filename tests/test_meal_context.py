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


def test_batch_link_distinguishes_two_pots_of_the_same_recipe(kitchen):
    client, state, plan = kitchen
    plan.sessions[0].dishes = [Dish(RID, COOK, [FIRST]), Dish(RID, COOK, [SECOND])]
    plan.save(plans_dir(state.data) / "example.yaml")
    page = client.get(f"/recipe/{RID}?d={SECOND}").text
    assert f'href="/batch?d={COOK}#{RID}-{COOK}-{SECOND}"' in page


@pytest.mark.parametrize("kind", ["soak", "soak-fridge"])
def test_scheduled_soak_replaces_undated_instruction_only_for_that_meal(kitchen, kind):
    client, state, _ = kitchen
    recipe = state.data.recipes["ensalada-1"]
    ing = state.data.ingredients[recipe.ingredients[0].id]
    ing.soak = True
    add_job(state, kind, recipe.id)
    page = client.get(f"/recipe/{recipe.id}?d={FIRST}").text
    assert "Ready the pot · Monday 6 Jan · 15:00" in page
    assert f"Soak {ing.name}" not in page
    assert f"Soak {ing.name}" in client.get(f"/recipe/{recipe.id}?d={SECOND}").text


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


def test_dish_answer_confirms_its_pot_for_every_day_and_not_the_session(kitchen):
    client, state, _ = kitchen
    state.data.settings.bot.chat_id = 1
    rid = add_job(state, "cook")
    state.db.mark_task(f"r:{rid}", "done", None)
    assert "Confirmed" in client.get(f"/?d={FIRST}").text
    assert "Confirmed" in client.get(f"/?d={SECOND}").text  # one pot, two days
    assert not [k for k in state.db.task_states() if k.startswith("cook:")]


def test_container_storage_overrides_free_text(kitchen):
    client, state, _ = kitchen
    for days, storage in [(2, "fridge"), (0, "freezer")]:
        state.data.recipes[RID].fridge_days = days
        for path in (f"/batch?d={COOK}", RECIPE, f"/?d={FIRST}"):
            page = client.get(path).text
            note = "Use the fridge or freezer shown in the plan for each container."
            assert page.index(note) < page.index("Freeze leftovers.")
            assert page.split(note)[0].rsplit("<p ", 1)[1].startswith('class="note">')
            assert "Follow the rest of the steps as written." in page
            assert storage in page.lower()


def test_old_tick_reopens_only_the_difference_and_undo_keeps_original(data_dir, data):
    import json
    import sqlite3
    from contextlib import closing

    from supermealplanner import context, pantry

    from .test_app_api import auth, pair

    # Before 0.42 the pantry had no use_by or frozen columns. No tick timestamp either.
    at = dt.datetime.combine(COOK, dt.time(10), dt.UTC)
    with closing(sqlite3.connect(data.state / "supermealplanner.db")) as old, old:
        old.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        old.execute(
            "INSERT INTO kv VALUES ('shop.ticked', ?)", (json.dumps({str(COOK): ["yogur"]}),)
        )
        old.execute(
            "CREATE TABLE pantry (id INTEGER PRIMARY KEY AUTOINCREMENT, ingredient TEXT NOT NULL, qty REAL NOT NULL, at TEXT NOT NULL, source TEXT NOT NULL, week TEXT)"
        )
        old.execute(
            "INSERT INTO pantry VALUES (NULL, 'yogur', 1500, ?, 'tick', ?)",
            (at.isoformat(), str(COOK)),
        )
    app, plan = example(data_dir)
    client, state = TestClient(app), app.state.smp
    db = state.db
    before = db.lots()
    headers = auth(pair(client, data_dir)["token"])
    url = f"/list?d={COOK}"
    checked = 'data-item="yogur" checked'
    assert checked in client.get(url).text
    state.data.household.guests[f"{SECOND}_breakfast"] = 2
    assert checked not in client.get(url).text
    assert "to buy" in next(s for s in context.list_now(state.data, db, FIRST) if "[yogur]" in s)
    for endpoint in ("list", "list/ticks"):
        assert (
            "yogur"
            not in client.get(f"/api/v1/{endpoint}?d={COOK}", headers=headers).json()["ticked"]
        )
    from supermealplanner.portions import needs

    short = needs(state.data, db, plan, COOK)["yogur"] - 1500
    lines = client.get("/api/v1" + url, headers=headers).json()["stores"]
    item = next(
        x
        for s in lines
        for sec in s["sections"]
        for x in sec["lines"]
        if x["ingredient"] == "yogur"
    )
    assert not item["ticked"] and item["qty"] == round(short, 2)
    state.data.household.guests.clear()
    assert checked in client.get(url).text
    state.data.household.guests[f"{SECOND}_breakfast"] = 2
    for _ in range(2):
        client.post("/list/tick", data={"item": "yogur", "week": str(COOK)})
    assert checked in client.get(url).text and len(db.lots()) == 2
    assert short <= db.lots()[-1]["qty"] < short + 10
    for _ in range(2):
        client.post("/list/tick", data={"item": "yogur", "week": str(COOK), "on": "0"})
    assert db.lots() == before and checked not in client.get(url).text
    assert "yogur" in {i.id for i, _ in pantry.unbought(state.data, db, plan, SECOND)}


def test_full_purchase_kept_in_freezer_stays_ticked_after_estimated_expiry(kitchen, data_dir):
    from supermealplanner import pantry

    from .test_app_api import auth, pair

    client, state, _ = kitchen
    state.data.ingredients["yogur"].keeps_days = 1
    headers = auth(pair(client, data_dir)["token"])
    args = {"item": "yogur", "week": str(COOK)}
    client.post("/list/tick", data=args)
    # Putting the purchase in the freezer at home leaves no trace on the list.
    for date in (FIRST, SECOND):
        state.now = lambda d=date: dt.datetime.combine(d, dt.time(13), dt.UTC)
        assert 'data-item="yogur" checked' in client.get(f"/list?d={COOK}").text
        for endpoint in ("list", "list/ticks"):
            body = client.get(f"/api/v1/{endpoint}?d={COOK}", headers=headers).json()
            assert "yogur" in body["ticked"]
        client.post("/list/tick", data=args)
        assert len(state.db.lots()) == 1
    # Pantry estimates still honour the shelf life unless told otherwise.
    assert not pantry.now(state.data, state.db, SECOND)
    client.post("/list/tick", data={**args, "on": "0"})
    assert not state.db.lots()


def test_evening_purchase_after_none_left_is_counted_once(kitchen):
    from supermealplanner import pantry

    client, state, _ = kitchen
    pantry.correct(
        state.data, state.db, {"yogur": 0}, dt.datetime.combine(COOK, dt.time(16), dt.UTC)
    )
    state.now = lambda: dt.datetime.combine(COOK, dt.time(18), dt.UTC)
    args = {"item": "yogur", "week": str(COOK)}
    for _ in range(4):
        client.post("/list/tick", data=args)
    assert [x["source"] for x in state.db.lots()] == ["set", "tick"]
    assert 'data-item="yogur" checked' in client.get(f"/list?d={COOK}").text
    client.post("/list/tick", data={**args, "on": "0"})
    assert not pantry.now(state.data, state.db, FIRST)


def test_selected_store_pack_survives_navigation_tick_and_undo(kitchen):
    import yaml

    client, state, _ = kitchen
    folder = state.root / "stores"
    folder.mkdir()
    for sid, qty in [("store", 1000), ("market", 500)]:
        product = {"name": sid + " tub", "pack": {"qty": qty, "unit": "g"}}
        (folder / f"{sid}.yaml").write_text(
            yaml.safe_dump({"store": sid, "products": {"yogur": [product]}})
        )
    page = client.get(f"/list?d={COOK}&store=market").text
    assert "market tub" in page
    data = {"item": "yogur", "week": str(COOK), "store": "market"}
    client.post("/list/tick", data=data)
    assert state.db.lots()[0]["qty"] == 1500
    assert 'data-item="yogur" checked' in client.get(f"/list?d={COOK}").text
    assert 'data-store="market"' in page
    assert f"/list?d={COOK}&amp;store=market" in page.split("<nav")[1]
    client.post("/list/tick", data={**data, "on": "0"})
    assert not state.db.lots()
    client.post("/list/tick", data={"item": "yogur", "week": str(COOK)})
    assert state.db.lots()[0]["qty"] == 2000


def test_stale_recipe_offers_next_serving_then_previous(kitchen):
    from supermealplanner.planner import save_paused

    client, state, _ = kitchen
    stale = f"/recipe/{RID}?d={COOK}"
    assert "Not on the menu" in client.get(stale).text
    assert f'href="{RECIPE}"' in client.get(stale).text
    save_paused(state.data, {FIRST})
    assert f'href="/recipe/{RID}?d={SECOND}"' in client.get(stale).text
    later = SECOND + dt.timedelta(days=1)
    assert f'href="/recipe/{RID}?d={SECOND}"' in client.get(f"/recipe/{RID}?d={later}").text
    save_paused(state.data, set())
    assert "Not on the menu" not in client.get(RECIPE).text
    assert "Not on the menu" not in client.get(f"/recipe/{RID}").text


def test_two_topups_undo_retry_and_older_writer(kitchen, data_dir):
    from supermealplanner import context, pantry

    from .test_app_api import auth, pair

    client, state, _ = kitchen
    db = state.db
    headers = auth(pair(client, data_dir)["token"])
    args = {"item": "yogur", "week": str(COOK)}

    def buy():
        client.post("/list/tick", data=args)

    def undo():
        client.post("/list/tick", data={**args, "on": "0"})

    for n in (0, 1, 2):
        state.data.household.guests[f"{SECOND}_breakfast"] = n
        buy()
    assert len(db.lots()) == 3
    undo()
    undo()
    assert len(db.lots()) == 2
    buy()
    buy()
    assert len(db.lots()) == 3
    assert "yogur" not in pantry.covered(state.data, db, COOK, FIRST)
    assert "bought" in next(x for x in context.list_now(state.data, db, FIRST) if "[yogur]" in x)
    total = sum(x["qty"] for x in db.lots())
    stock = client.get("/api/v1/pantry", headers=headers).json()["items"]
    assert stock[0]["qty"] == total
    state.data.ingredients["yogur"].keeps_days = 1
    assert not pantry.now(state.data, db, SECOND)
    state.data.ingredients["yogur"].keeps_days = None
    # An older writer undoes every 'tick' for this week. Earlier purchases must survive.
    with db.conn() as c:
        c.execute(
            "DELETE FROM pantry WHERE source='tick' AND week=? AND ingredient=?",
            (str(COOK), "yogur"),
        )
    assert len(db.lots()) == 2
    assert pantry.now(state.data, db, FIRST)[0].qty == sum(x["qty"] for x in db.lots())


@pytest.mark.parametrize("bought", [100, 800])
def test_full_balance_is_immediately_buyable_and_undoable(kitchen, data_dir, bought):
    from supermealplanner.portions import needs

    from .test_app_api import auth, pair

    client, state, plan = kitchen
    state.data.ingredients["yogur"].keeps_days = 1
    state.db.tick(COOK, "yogur", True, state.now())
    state.db.add_lot("yogur", bought, state.now(), "tick", COOK)
    args = {"item": "yogur", "week": str(COOK)}
    expected = needs(state.data, state.db, plan, COOK)["yogur"] - bought
    assert 'data-item="yogur">' in client.get(f"/list?d={COOK}").text
    h = auth(pair(client, data_dir)["token"])
    poll = client.get(f"/api/v1/list/ticks?d={COOK}", headers=h).json()
    assert poll["reopened"]["yogur"]["buy_from"] is None
    stores = client.get(f"/api/v1/list?d={COOK}", headers=h).json()["stores"]
    item = next(
        x
        for s in stores
        for sec in s["sections"]
        for x in sec["lines"]
        if x["ingredient"] == "yogur"
    )
    assert item["buy_from"] is None
    assert item["qty"] == poll["reopened"]["yogur"]["qty"] == round(expected, 2)
    for _ in range(2):
        client.post("/list/tick", data=args)
    assert len(state.db.lots()) == 2
    assert 'data-item="yogur" checked' in client.get(f"/list?d={COOK}").text
    for _ in range(2):
        client.post("/list/tick", data={**args, "on": "0"})
    assert [r["qty"] for r in state.db.lots()] == [bought]


def test_catalogue_rounding_is_not_another_purchase(kitchen, data_dir):
    import yaml

    from supermealplanner.portions import needs

    from .test_app_api import auth, pair

    client, state, plan = kitchen
    h = auth(pair(client, data_dir)["token"])
    need = needs(state.data, state.db, plan, COOK)["yogur"]
    pack = need / 1.04
    folder = state.root / "stores"
    folder.mkdir()
    product = {"name": "Tub", "pack": {"qty": pack, "unit": "g"}}
    (folder / "market.yaml").write_text(
        yaml.safe_dump({"store": "market", "products": {"yogur": [product]}})
    )
    args = {"ingredient": "yogur", "store": "market", "d": str(COOK)}
    for _ in range(2):
        response = client.post("/api/v1/list/tick", headers=h, json=args)
        assert "yogur" in response.json()["ticked"]
    assert [r["qty"] for r in state.db.lots()] == [pack]
    state.data.household.guests[f"{SECOND}_breakfast"] = 1
    assert 'data-item="yogur" checked' not in client.get(f"/list?d={COOK}").text


def test_combined_thaw_keeps_dinner_link(kitchen):
    client, state, _ = kitchen
    state.data.settings.base_url = "https://example.org"
    state.data.ingredients["garbanzo"].frozen = True
    state.data.recipes["ensalada-1"].ingredients[0].id = "garbanzo"
    page = client.get(f"/tasks?d={COOK}").text
    assert f"/recipe/ensalada-1?d={FIRST}" in page
    assert f"/batch?d={COOK}#{RID}-{COOK}-{FIRST}" in page


def test_interrupted_tick_rolls_back_the_purchase(kitchen, monkeypatch):
    from supermealplanner import pantry
    from supermealplanner.db import DB

    _, state, _ = kitchen

    def interrupt(*args, **kwargs):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(DB, "tick", interrupt)
    with pytest.raises(RuntimeError):
        pantry.tick(state.data, state.db, COOK, "yogur", True, state.now())
    assert not state.db.lots()


def test_concurrent_topup_buys_once(kitchen):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from supermealplanner import pantry

    _, state, _ = kitchen
    args = (state.data, state.db, COOK, "yogur", True, state.now())
    pantry.tick(*args)
    state.data.household.guests[f"{SECOND}_breakfast"] = 2
    start = threading.Barrier(2)

    def buy():
        start.wait(timeout=5)
        pantry.tick(*args)

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(buy) for _ in range(2)]
        for f in futures:
            f.result()
    assert len(state.db.lots()) == 2
    assert not pantry.shortfalls(state.data, state.db, COOK, FIRST)


def test_sunday_purchase_for_next_week_survives_sundays_meals(kitchen, data_dir):
    from supermealplanner import pantry
    from supermealplanner.portions import needs

    from .test_app_api import auth, pair

    client, state, plan = kitchen
    sunday = COOK - dt.timedelta(days=1)
    previous = Plan(
        COOK - dt.timedelta(days=7),
        1,
        2,
        [Day(sunday, "desayuno-a", RID, sunday, "ensalada-1", "merienda-a")],
        [],
    )
    previous.save(plans_dir(state.data) / "previous.yaml")
    plan.days.insert(0, Day(COOK, "desayuno-a", "", COOK, "", ""))
    plan.save(plans_dir(state.data) / "example.yaml")
    state.now = lambda: dt.datetime.combine(sunday, dt.time(10), dt.UTC)
    assert pantry.Walk(state.data, state.db).uses(sunday)["yogur"] > 0
    h = auth(pair(client, data_dir)["token"])
    args = {"ingredient": "yogur", "d": str(COOK)}
    checked = 'data-item="yogur" checked'

    def tick(on):
        return client.post("/api/v1/list/tick", headers=h, json={**args, "on": on}).json()

    assert "yogur" in tick(True)["ticked"]
    assert checked in client.get(f"/list?d={COOK}").text
    first = state.db.lots()
    assert len(first) == 1
    assert "yogur" in tick(True)["ticked"] and state.db.lots() == first
    held = {x.ingredient: x.qty for x in pantry.now(state.data, state.db, COOK)}
    assert held["yogur"] == first[0]["qty"]  # the pantry keeps it for its week too
    for _ in range(2):
        assert "yogur" not in tick(False)["ticked"]
        assert not state.db.lots()

    # Sunday still uses ordinary stock, so it cannot cover extra guests next week.
    pantry.correct(state.data, state.db, {"yogur": 100}, state.now() - dt.timedelta(hours=1))
    tick(True)
    state.data.household.guests[f"{SECOND}_breakfast"] = 2
    assert checked not in client.get(f"/list?d={COOK}").text
    balance = needs(state.data, state.db, plan, COOK)["yogur"] - first[0]["qty"]
    assert "yogur" in tick(True)["ticked"]
    assert balance <= state.db.lots()[-1]["qty"] < balance + 10
    assert "yogur" not in tick(False)["ticked"]
    assert [x["source"] for x in state.db.lots()] == ["set", "tick"]


def test_none_left_reopens_the_remaining_meals_and_allows_repurchase(kitchen, data_dir):
    from supermealplanner import context, pantry

    from .test_app_api import auth, pair

    client, state, _ = kitchen
    headers = auth(pair(client, data_dir)["token"])
    args = {"item": "yogur", "week": str(COOK)}
    checked = 'data-item="yogur" checked'
    client.post("/list/tick", data=args)
    assert checked in client.get(f"/list?d={COOK}").text
    at = dt.datetime.combine(SECOND, dt.time(9), dt.UTC)
    pantry.correct(state.data, state.db, {"yogur": 0}, at)
    assert [x["source"] for x in state.db.lots()] == ["set"]
    state.now = lambda: at + dt.timedelta(hours=1)
    assert checked not in client.get(f"/list?d={COOK}").text
    assert "to buy" in next(
        s for s in context.list_now(state.data, state.db, SECOND) if "[yogur]" in s
    )
    poll = client.get(f"/api/v1/list/ticks?d={COOK}", headers=headers).json()
    remaining = pantry.Walk(state.data, state.db).uses(SECOND)["yogur"]
    assert poll["reopened"]["yogur"]["qty"] == round(remaining, 2)
    for _ in range(2):
        client.post("/list/tick", data=args)
    assert checked in client.get(f"/list?d={COOK}").text
    assert [x["source"] for x in state.db.lots()] == ["set", "tick"]
    assert remaining <= state.db.lots()[-1]["qty"] < remaining + 10
    client.post("/list/tick", data={**args, "on": "0"})
    assert checked not in client.get(f"/list?d={COOK}").text
    assert [x["source"] for x in state.db.lots()] == ["set"]


def test_correction_before_a_tick_without_a_lot_does_not_reopen_it(kitchen):
    from supermealplanner import pantry

    _, state, _ = kitchen
    at = dt.datetime.combine(FIRST, dt.time(9), dt.UTC)
    pantry.correct(state.data, state.db, {"yogur": 0}, at)
    state.db.tick(COOK, "yogur", True, at + dt.timedelta(hours=1))
    assert not pantry.shortfalls(state.data, state.db, COOK, FIRST)


def test_a_recipe_page_still_asks_to_soak_the_food_no_reminder_names(kitchen):
    client, state, _ = kitchen
    dish = state.data.recipes["ensalada-1"]
    pulses = [i for i in ("garbanzo", "lenteja") if i in state.data.ingredients]
    dish.ingredients = [dish.ingredients[0].model_copy(update={"id": i}) for i in pulses]
    for i in pulses:
        state.data.ingredients[i].soak = True
    state.data.settings.bot.chat_id = 1
    at = dt.datetime.combine(COOK, dt.time(15), dt.UTC).timestamp()
    state.db.add_reminder(
        1, None, at, "Soak the garbanzo", recipe=dish.id, date=str(FIRST), kind="soak"
    )
    page = client.get(f"/recipe/{dish.id}?d={FIRST}").text
    assert "Soak Lenteja" in page and "Soak Garbanzo" not in page and "Soak the garbanzo" in page
