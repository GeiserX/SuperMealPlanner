"""Weekly minimums across the weeks a redraw keeps and draws anew."""

import datetime as dt

import yaml

from supermealplanner import menu
from supermealplanner.model import load
from supermealplanner.planner import generate, load_plan, plans_dir, validate

from .conftest import HOUSEHOLD, MONDAY


def D(n: int) -> dt.date:
    return MONDAY + dt.timedelta(days=n)


def drawn_then_rule_raised(data_dir, **rules):
    """A plan drawn under the default rules, then the household raises a weekly minimum."""
    data = load(data_dir)
    path = plans_dir(data) / f"{MONDAY}.yaml"
    generate(data, MONDAY).save(path)
    household = {**HOUSEHOLD, "rules": rules}
    (data_dir / "household.yaml").write_text(yaml.safe_dump(household, allow_unicode=True))
    return load(data_dir), path


def test_redraw_on_the_last_day_is_not_refused_for_improving_a_kept_week(data_dir):
    data, path = drawn_then_rule_raised(data_dir, oily_fish_min=4)
    before = load_plan(path)
    assert "week 4: oily fish 2 < 4" in validate(data, before)
    assert before.day(D(27)).lunch_cook < D(27)  # Sunday's lunch was cooked earlier: kept

    menu.apply(data, [menu.Op("regenerate", {"from": MONDAY})], D(27))

    assert load_plan(path).days[:27] == before.days[:27]
