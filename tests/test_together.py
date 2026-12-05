"""The dish for everyone together: what the cook weighs out before splitting it into plates.

* **The sum of the plates.** Each person's servings and swaps, added up, with the kitchen count
  («≈ 3 contramuslos») worked out on the total, not on one plate.
* **On both faces.** The Today and recipe pages show it above the split, and `/api/v1` sends it
  for every dish of the day and for a recipe, so the phone can show the same.
"""

import datetime as dt

import pytest
import yaml
from fastapi.testclient import TestClient

from supermealplanner.db import DB
from supermealplanner.planner import Day, Plan, generate, plans_dir
from supermealplanner.portions import fmt_qty, person_days, plate, together

from .conftest import MONDAY
from .test_app_api import auth, pair
from .test_fields import edit, swapping


def test_the_total_adds_up_every_plate_with_each_persons_swaps(data_dir, tmp_path):
    data = swapping(data_dir)  # Ana eats turkey where the recipe says chicken, kefir for yogurt
    db = DB(tmp_path / "x.db")
    r = next(x for x in data.recipes.values() if x.ingredients[0].id == "pollo")
    f = {pd.person_id: pd.factor for pd in person_days(data, db, generate(data, MONDAY, 4), MONDAY)}
    all_ = together(data, r, f)
    assert all_.factor == pytest.approx(f["ana"] + f["luis"])
    assert all_.kcal == pytest.approx(
        sum(plate(data, r, f[p.id], p.swaps).kcal for p in data.household.people)
    )
    # a batch dish is one pot: the whole of it is chicken, Ana's swap does not split it
    pollo = data.ingredients["pollo"]
    assert f"Pollo: {fmt_qty(pollo, 150 * (f['luis'] + f['ana']), data.locale)}" in all_.lines
    assert not any(x.startswith("Pavo") for x in all_.lines)
    snack = data.recipes["merienda-a"]  # plated per person: each plate keeps its swap
    split = together(data, snack, f)
    assert any(x.startswith("Kéfir") for x in split.lines)
    assert any(x.startswith("Yogur") for x in split.lines)
    both = together(data, r, {"luis": 2.0, "x": 1.0})  # 450 g of chicken: about four thighs
    assert "Pollo: 450 g (≈ 4 contramuslos)" in both.lines


@pytest.fixture
def client(data_dir, monkeypatch):
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setenv("SMP_BOT", "0")
    data = swapping(data_dir)
    plan = generate(data, MONDAY, 4)
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    from supermealplanner.web import create_app

    with TestClient(create_app(data_dir)) as c:
        yield c, data, plan


def test_today_and_the_recipe_page_show_the_total_above_the_split(client):
    c, data, plan = client
    rid = plan.day(MONDAY).lunch
    db = DB(data.state / "supermealplanner.db")
    f = {pd.person_id: pd.factor for pd in person_days(data, db, plan, MONDAY)}
    first = together(data, data.recipes[rid], f).lines[0]
    for path in (f"/?d={MONDAY}", f"/recipe/{rid}?d={MONDAY}"):
        page = c.get(path).text
        part = page.split(f"/recipe/{rid}", 1)[1] if path.startswith("/?") else page
        assert "Everyone together" in part, path
        assert part.index("Everyone together") < part.index("<h3>Ana"), path
        assert first in part, path


def test_the_api_sends_the_total_of_every_dish_and_of_a_recipe(client, data_dir):
    c, _, _ = client
    h = auth(pair(c, data_dir)["token"])
    day = c.get(f"/api/v1/day?d={MONDAY}", headers=h).json()
    for meal in day["meals"]:
        for dish in meal["dishes"]:
            total = dish["total"]
            assert total["factor"] == pytest.approx(
                sum(p["factor"] for p in dish["plates"]), abs=0.01
            )
            assert total["kcal"] == pytest.approx(sum(p["kcal"] for p in dish["plates"]), abs=2)
            assert total["lines"] and total["recipe"]["id"] == dish["recipe"]["id"]
    lunch = next(m for m in day["meals"] if m["meal"] == "lunch")["dishes"][0]
    r = c.get(f"/api/v1/recipe/{lunch['recipe']['id']}?d={MONDAY}", headers=h).json()
    assert r["total"] == lunch["total"]
    assert {p["person"] for p in r["plates"]} == {"ana", "luis"}
    assert [p["lines"] for p in r["plates"]] == [p["lines"] for p in lunch["plates"]]


SATURDAY = MONDAY + dt.timedelta(days=5)
NEXT_SATURDAY = SATURDAY + dt.timedelta(days=7)


@pytest.fixture
def guest_client(data_dir, monkeypatch):
    data = edit(
        data_dir,
        lambda hh: hh.update(
            guests={
                "saturday_lunch": 2,
                "saturday_dinner": 1,
                f"{SATURDAY}_lunch": 3,
                f"{SATURDAY}_dinner": 2,
            }
        ),
    )
    days = [
        Day(day, "desayuno-a", "pollo-0", day, "salmon-cena-0", "merienda-a", "guarnicion-0")
        for day in (SATURDAY, NEXT_SATURDAY)
    ]
    plan = Plan(MONDAY, 2, 0, days, [])
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setenv("SMP_BOT", "0")
    from supermealplanner.web import create_app

    return TestClient(create_app(data_dir)), data, plan


@pytest.fixture(params=[(SATURDAY, 3, 2), (NEXT_SATURDAY, 2, 1)], ids=["dated", "weekly"])
def occasion(request):
    return request.param


@pytest.mark.parametrize("meal", ["lunch", "side", "dinner"])
@pytest.mark.parametrize("view", ["today", "recipe"])
def test_the_web_total_includes_guests(guest_client, occasion, meal, view):
    c, data, plan = guest_client
    day, lunch_guests, dinner_guests = occasion
    rid = getattr(plan.day(day), meal)
    people = person_days(data, c.app.state.smp.db, plan, day)
    factor = sum(p.plates[meal].factor for p in people)
    factor += dinner_guests if meal == "dinner" else lunch_guests
    expected = plate(data, data.recipes[rid], factor)

    path = "/" if view == "today" else f"/recipe/{rid}"
    r = c.get(path, params={"d": day})
    assert r.status_code == 200
    page = r.text
    if view == "today":
        page = page.split(f'data-meal="{meal}"', 1)[1]
    total = page.split('<div class="who all">', 1)[1].split("</div>", 1)[0]
    assert f"×{factor:.2f}" in total
    assert all(line in total for line in expected.lines)


@pytest.mark.parametrize("path", ["/", "/recipe/salmon-cena-0"])
def test_the_web_shows_the_total_for_one_household_member_with_guests(guest_client, data_dir, path):
    c, _, _ = guest_client
    edit(data_dir, lambda hh: hh.update(people=hh["people"][:1]))
    c.app.state.smp.reload()
    assert "Everyone together" in c.get(path, params={"d": SATURDAY}).text


@pytest.mark.parametrize("meal", ["lunch", "side", "dinner"])
@pytest.mark.parametrize("view", ["day", "recipe"])
def test_the_api_total_includes_guests_but_the_plates_do_not(
    guest_client, data_dir, occasion, meal, view
):
    c, data, plan = guest_client
    day, lunch_guests, dinner_guests = occasion
    rid = getattr(plan.day(day), meal)
    h = auth(pair(c, data_dir)["token"])
    path = "/day" if view == "day" else f"/recipe/{rid}"
    r = c.get(f"/api/v1{path}", headers=h, params={"d": day})
    assert r.status_code == 200
    dish = r.json()
    if view == "day":
        dish = next(m["dishes"][0] for m in dish["meals"] if m["meal"] == meal)

    people = person_days(data, c.app.state.smp.db, plan, day)
    assert {p["person"]: p["lines"] for p in dish["plates"]} == {
        p.person_id: p.plates[meal].lines for p in people
    }
    factor = sum(p.plates[meal].factor for p in people)
    factor += dinner_guests if meal == "dinner" else lunch_guests
    assert dish["total"]["factor"] == pytest.approx(factor, abs=0.001)
    assert dish["total"]["lines"] == plate(data, data.recipes[rid], factor).lines


@pytest.fixture
def out_client(guest_client, data_dir):
    """The guest fixture, with Saturday's lunch and dinner eaten out (tag `out`)."""
    c, _, plan = guest_client
    for rid in ("pollo-0", "salmon-cena-0"):
        path = data_dir / "recipes" / f"{rid}.yaml"
        raw = yaml.safe_load(path.read_text())
        raw["tags"] = [*raw.get("tags", []), "out"]
        path.write_text(yaml.safe_dump(raw, allow_unicode=True))
    c.app.state.smp.reload()
    return c, c.app.state.smp.data, plan


@pytest.mark.parametrize("meal", ["lunch", "side", "dinner"])
@pytest.mark.parametrize("view", ["today", "recipe", "api-day", "api-recipe"])
def test_a_meal_eaten_out_adds_no_guests_to_the_total(out_client, data_dir, occasion, meal, view):
    c, data, plan = out_client
    day, _, _ = occasion
    rid = getattr(plan.day(day), meal)
    people = person_days(data, c.app.state.smp.db, plan, day)
    factor = sum(p.plates[meal].factor for p in people)  # the household only: guests eat out too

    if view.startswith("api"):
        h = auth(pair(c, data_dir)["token"])
        path = "/day" if view == "api-day" else f"/recipe/{rid}"
        dish = c.get(f"/api/v1{path}", headers=h, params={"d": day}).json()
        if view == "api-day":
            dish = next(m["dishes"][0] for m in dish["meals"] if m["meal"] == meal)
        assert dish["total"]["factor"] == pytest.approx(factor, abs=0.001)
        return
    page = c.get("/" if view == "today" else f"/recipe/{rid}", params={"d": day}).text
    if view == "today":
        page = page.split(f'data-meal="{meal}"', 1)[1]
    total = page.split('<div class="who all">', 1)[1].split("</div>", 1)[0]
    assert f"×{factor:.2f}" in total
