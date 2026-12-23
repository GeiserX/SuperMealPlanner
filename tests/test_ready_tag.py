"""The `ready` tag: portions already cooked at home that are only heated. No session cooks them."""

import pytest
import yaml
from fastapi.testclient import TestClient

from supermealplanner import menu, verifier
from supermealplanner.context import menu_now
from supermealplanner.db import DB
from supermealplanner.i18n import Translator
from supermealplanner.model import Reminder, load
from supermealplanner.planner import MEALS, Plans, _eligible, generate, load_plan, plans_dir
from supermealplanner.portions import factors, needs, session_sheets

from .conftest import MONDAY, recipe
from .test_app_api import auth, pair
from .test_reminders import setup

LUNCH = Reminder(id="lunch", kind="meal", meal="lunch", at=["13:00"], days="daily")
BATCH = Reminder(id="batch", kind="batch", at=["21:30"], days="daily")


@pytest.fixture
def served_at(data_dir):
    """A day whose lunch becomes the dish with those tags, heated that same day: (day, data)."""

    def make(*tags):
        rows = [{"id": "aceite", "qty": 10}, {"id": "pollo", "qty": 100}]
        r = recipe("from-freezer", ["lunch"], "quick", "mixed", tags, rows)
        (data_dir / "recipes" / "from-freezer.yaml").write_text(yaml.safe_dump(r))
        data = load(data_dir)
        path = plans_dir(data) / f"{MONDAY}.yaml"
        generate(data, MONDAY, 4).save(path)
        # a day after the first with no session of its own
        cooks = {s.date for s in load_plan(path).sessions}
        d = next(d.date for d in load_plan(path).days[1:] if d.date not in cooks)
        op = {"date": str(d), "meal": "lunch", "recipe": "from-freezer", "cook": str(d)}
        menu.apply(data, menu.parse([{"set": op}], data), MONDAY)
        return d, load(data_dir)

    return make


@pytest.mark.parametrize("tags, cooked", [((), True), (("ready",), False)])
def test_only_a_dish_somebody_cooks_makes_a_cooking_day(
    served_at, data_dir, tmp_path, monkeypatch, tags, cooked
):
    b, db = setup(data_dir, tmp_path)  # it draws a menu of its own, so the dish goes in after
    d, b.state.data = served_at(*tags)
    plans = Plans(b.data)
    assert bool(plans.sessions_on(d)) is cooked
    assert bool(session_sheets(b.data, db, plans, d)) is cooked
    # the evening before does not ask anyone to cook it, and its own day has no such task
    eve = b.reminder_text(BATCH, d.fromordinal(d.toordinal() - 1)) or ""
    assert ("From freezer" in eve) is cooked
    assert any(x.kind == "cook" for x in b.kitchen_tasks(d, d)) is cooked
    said = "\n".join(verifier.sessions_now(b.data, plans, MONDAY))
    assert (f"from-freezer for {d}" in said) is cooked
    # it says it is only heated, never that it is freshly made
    for text in (b.reminder_text(LUNCH, d), b.menu_text(plans.plan(d), d)):
        assert ("Already cooked, just heat it" in text) is not cooked
    assert ("Freshly made" in b.reminder_text(LUNCH, d)) is cooked

    monkeypatch.setenv("SMP_SCHEDULER", "0")
    monkeypatch.setenv("SMP_BOT", "0")
    from supermealplanner.web import create_app

    with TestClient(create_app(data_dir)) as c:
        row = c.get(f"/week?d={d}").text.split(f"/?d={d}")[1].split("/?d=")[0]
        assert ('class="tag"' in row) is cooked
        assert ("From freezer" in c.get(f"/batch?d={d}").text) is cooked
        page = c.get(f"/?d={d}").text
        assert "From freezer" in page
        assert ("Already cooked, just heat it" in page) is not cooked
        me = auth(pair(c, data_dir)["token"])
        assert bool(c.get(f"/api/v1/cook?d={d}", headers=me).json()["sessions"]) is cooked


def test_what_a_ready_dish_uses_is_still_bought(served_at, tmp_path):
    d, data = served_at("ready")
    db = DB(tmp_path / "n.db")
    monday = d.fromordinal(d.toordinal() - d.weekday())
    with_it = needs(data, db, Plans(data), monday)["pollo"]
    data.recipes["from-freezer"].ingredients.pop()
    without = needs(data, db, Plans(data), monday).get("pollo", 0)
    assert with_it - without == pytest.approx(
        100 * sum(factors(data, db, d, meal="lunch").values()), rel=0.02
    )


def test_a_ready_dish_is_never_drawn_and_the_ai_knows_what_it_is(served_at):
    _, data = served_at("ready")
    r = data.recipes["from-freezer"]
    assert not any(_eligible(data, r, m, None) for m in MEALS)
    text = "\n".join(menu_now(data, Translator("en"), MONDAY))
    assert "[from-freezer] (already cooked, only heated)" in text
    assert "- from-freezer: From freezer; lunch; quick, ready" in text
    r.tags.remove("ready")
    assert _eligible(data, r, "lunch", None)
