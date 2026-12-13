import datetime as dt
import re
from dataclasses import replace

from markupsafe import escape

from supermealplanner.db import DB
from supermealplanner.i18n import Translator
from supermealplanner.model import load
from supermealplanner.planner import generate, plans_dir
from supermealplanner.portions import batch_dish_text, batch_for_text, batch_sheet

from .conftest import MONDAY
from .test_settings_stores_bot import FakeBot, bot_data
from .test_web_tasks_list_ratings import _app


def _session(data):
    plan = generate(data, MONDAY, 4)
    return plan, next(s for s in plan.sessions if s.dishes)


def test_the_batch_sheet_shows_whole_servings_then_the_split_by_person(data_dir, data, monkeypatch):
    c, plan = _app(data_dir, data, monkeypatch)
    s = next(s for s in plan.sessions if s.dishes and not s.morning)
    with c:
        page = c.get(f"/batch?d={s.date}").text
    dishes = batch_sheet(data, DB(data_dir / "x.db"), plan, s.date)
    assert dishes
    for b in dishes:
        assert f"{b.servings} servings" in page or "1 serving" in page
    assert not re.search(r"\d+\.\d servings", page)  # never a decimal total
    assert "Per person: " in page and "Cook on " in page and "For the lunch of " in page


def test_a_total_rounds_to_a_whole_number_of_servings(data, tmp_path):
    plan, s = _session(data)
    b = batch_sheet(data, DB(tmp_path / "b.db"), plan, s.date)[0]
    b.total = 3.5
    assert b.servings == 4
    b.total = 0.2
    assert b.servings == 1


def test_the_dish_text_says_when_it_is_cooked_and_which_lunches_it_is_for(data, tmp_path):
    plan, s = _session(data)
    t = Translator("en")
    b = batch_sheet(data, DB(tmp_path / "b.db"), plan, s.date)[0]
    text = batch_dish_text(t, b, {"ana": "Ana"})
    assert t.date(s.date) in text and "Per person: " in text
    assert batch_for_text(t, [MONDAY, MONDAY.replace(day=MONDAY.day + 1)]) == (
        "For the lunch of monday and tuesday"
    )
    es = Translator("es")
    assert batch_for_text(es, [MONDAY, MONDAY.replace(day=MONDAY.day + 1)]) == (
        "Para la comida del lunes y del martes"
    )


def test_the_batch_reminder_lists_each_dish_with_its_servings_and_days(data_dir, tmp_path):
    data = bot_data(data_dir)
    plan, s = _session(data)
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    data = load(data_dir)
    bot = FakeBot(data, DB(tmp_path / "b.db"), MONDAY)
    text = bot.batch_text(data, plan, s.date, s)
    assert "servings" in text or "1 serving" in text
    assert "Cook on " in text and "For the lunch of " in text and "Per person: " in text


def test_a_session_dish_links_to_its_place_on_the_sheet_never_to_a_one_meal_recipe(
    data_dir, tmp_path
):
    # The recipe page is sized for one meal: from a session that cooks four servings it showed
    # half the amounts of the sheet, and the cook had to tap back and forth to compare.
    data = bot_data(data_dir)
    plan, s = _session(data)
    plan.save(plans_dir(data) / f"{MONDAY}.yaml")
    data = load(data_dir)
    bot = FakeBot(data, DB(tmp_path / "b.db"), MONDAY)
    text = bot.batch_text(data, plan, s.date, s)
    ids = {x.recipe for x in s.dishes}
    sheet = [
        b
        for b in batch_sheet(data, DB(tmp_path / "b.db"), plan, s.date)
        if b.containers and b.recipe.id in ids
    ]
    assert sheet
    for b in sheet:
        assert f"/batch?d={s.date}#{b.recipe.id}-{s.date}-{b.containers[0].eat})" in text
    assert "/recipe/" not in text


def test_the_sheet_shows_each_dish_with_its_steps_on_one_page(data_dir, data, monkeypatch):
    c, plan = _app(data_dir, data, monkeypatch)
    s = next(s for s in plan.sessions if s.dishes and not s.morning)
    with c:
        page = c.get(f"/batch?d={s.date}").text
    dishes = batch_sheet(data, DB(data_dir / "x.db"), plan, s.date)
    assert dishes
    for b in dishes:
        assert f'<h3 id="{b.anchor}">' in page  # the place a chat link opens
        assert f'href="/recipe/{b.recipe.id}' not in page  # no tap away to other amounts
        for step in b.recipe.steps:
            assert f"<li>{escape(step)}</li>" in page


def test_two_entries_of_one_recipe_cooked_on_one_day_each_have_their_own_place(data, tmp_path):
    # Two plans' dishes of one recipe can share a session: with the recipe and the cook day
    # alone both headings had one id, and the second entry's link opened the first.
    plan, s = _session(data)
    b = batch_sheet(data, DB(tmp_path / "b.db"), plan, s.date)[0]
    other = replace(
        b, containers=[replace(b.containers[0], eat=b.containers[0].eat + dt.timedelta(days=7))]
    )
    assert b.anchor.startswith(f"{b.recipe.id}-{s.date}-")
    assert b.anchor != other.anchor


def test_the_sheet_keeps_each_dishs_video(data_dir, data, monkeypatch):
    # The sheet replaced the recipe page in the chat links: a dish whose instructions are a
    # video must still show it there.
    import yaml

    for f in (data_dir / "recipes").glob("*.yaml"):
        r = yaml.safe_load(f.read_text())
        r["video"] = f"https://video.example/{r['id']}"
        f.write_text(yaml.safe_dump(r, allow_unicode=True))
    c, plan = _app(data_dir, data, monkeypatch)
    s = next(s for s in plan.sessions if s.dishes and not s.morning)
    with c:
        page = c.get(f"/batch?d={s.date}").text
    for x in s.dishes:
        assert f'href="https://video.example/{x.recipe}"' in page, x.recipe
