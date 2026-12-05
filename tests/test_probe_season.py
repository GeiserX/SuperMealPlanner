"""Month-boundary lunches when the shared recipes fail the planner filters."""

import datetime as dt

from supermealplanner.planner import generate

START = dt.date(2026, 10, 26)
SUNDAY = dt.date(2026, 11, 1)


def _setup(data):
    data.household.batch.preferred_days = ["wednesday", "friday"]
    rules = data.household.rules
    rules.legumes_min = rules.fish_min = rules.oily_fish_min = 0
    for r in data.recipes.values():
        if "lunch" in r.meals and r.kind == "batch":
            r.season = [10]
    data.recipes["pollo-2"].season = [10, 11]  # the only dish for both months: disliked
    data.recipes["pollo-1"].season = [11]  # a November dish nobody dislikes


def test_split_avoids_a_disliked_dish_when_in_season_dishes_exist(data):
    _setup(data)
    plan = generate(data, START, weeks=1, ratings={"pollo-2": -1})
    for d in plan.days:
        assert data.recipes[d.lunch].in_season(d.date.month)
    # A disliked dish should only fill a slot nothing else can; separate dishes could.
    assert "pollo-2" not in {d.lunch for d in plan.days}, [(d.date, d.lunch) for d in plan.days]


def test_split_decision_ignoring_dislike_makes_the_draw_always_fail(data):
    _setup(data)
    # A second two-month dish that does not keep the two days from Friday to Sunday.
    data.recipes["pollo-sin-congelar"].season = [10, 11]
    data.recipes["pollo-sin-congelar"].fridge_days = 1
    plan = generate(data, START, weeks=1, ratings={"pollo-2": -1})
    sunday = plan.day(SUNDAY)
    assert sunday.lunch == "pollo-1"
    assert sunday.lunch_cook == dt.date(2026, 10, 30)
