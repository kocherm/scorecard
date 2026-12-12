"""The TV, people first: a "Needs you" strip on the board, a Needs-you view
grouped by owner, plain words in the header, and no 1-3-1 talk while the
1-3-1 is switched off (it is, by default)."""
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import db as dbm
from app import features
from app import grid as gridm
from app import weeks as wk

NOW = datetime.now(timezone.utc)
CLOSED = wk.last_closed_week(NOW)
# Before Wednesday 08:00 a missing number is "not in yet"; after, "late".
MISSING = "late" if NOW >= wk.stale_at(CLOSED) else "not in yet"


def week(n_back: int):
    return CLOSED - timedelta(days=7 * n_back)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    from app.main import app

    with dbm.get_db() as con:
        dbm.init_db(con)
        dbm.set_setting(con, "display_token", "tok")
        con.execute("INSERT INTO sections (id, name, sort_order) VALUES (1,'Sales',0)")
        for uid, name in ((1, "Alex Rivera"), (2, "Riley Chen")):
            con.execute("""INSERT INTO users (id, email, password_hash, display_name, role)
                           VALUES (?,?,'x',?,'editor')""", (uid, f"u{uid}@x.co", name))
        start = week(10).isoformat()
        # Alex: Proposals, red two closed weeks running.
        con.execute("""INSERT INTO metrics (id, section_id, name, metric_type, rollup,
                       start_week, dri_user_id) VALUES (1,1,'Proposals sent','numeric','sum',?,1)""",
                    (start,))
        # Riley: four metrics with no number for last week.
        for mid in range(2, 6):
            con.execute("""INSERT INTO metrics (id, section_id, name, metric_type, rollup,
                           start_week, dri_user_id) VALUES (?,1,?,'numeric','sum',?,2)""",
                        (mid, f"Content {mid}", start))
        quarters = {wk.quarter_of(week(i)) for i in range(0, 11)} | {
            wk.quarter_of(wk.current_week(NOW))}
        for mid in range(1, 6):
            for y, q in quarters:
                con.execute("""INSERT INTO targets (metric_id, year, quarter, baseline_value,
                               stretch_value) VALUES (?,?,?,10,10)""", (mid, y, q))
        for i in (0, 1):
            dbm.upsert_entry(con, 1, week(i), value_numeric=2.0, source="manual", user_id=1)
        for mid in range(2, 6):
            for i in (1, 2, 3):
                dbm.upsert_entry(con, mid, week(i), value_numeric=12.0,
                                 source="manual", user_id=2)
    return TestClient(app)


def body(c, **params):
    params.setdefault("token", "tok")
    return c.get("/display/body", params=params).text


def test_the_header_says_last_week_in_words_and_labels_the_counts(env):
    html = body(env)
    assert f"Last week ({CLOSED.strftime('%b %-d')})" in html
    assert "on goal" in html and "close" in html and "> red" in html.replace("</b>", ">")
    assert f"<b>4</b> {MISSING}" in html
    assert "Q4-W" not in html and "Q1-W" not in html and "Q2-W" not in html and "Q3-W" not in html


def test_the_board_names_the_people_who_owe_something(env):
    html = body(env)
    strip = html[html.index('class="b-needs"'):html.index('class="b-cols')]
    assert "Needs you" in strip
    assert "Alex" in strip and "Proposals sent is red" in strip
    assert "Riley" in strip and f"4 numbers {MISSING}" in strip
    assert strip.index("Alex") < strip.index("Riley")    # reds first


def test_three_trend_squares_per_row(env):
    html = body(env)
    trends = re.findall(r'<span class="b-trend"[^>]*>(.*?)</span>', html)
    assert trends and all(t.count("<i ") == 3 for t in trends)


def test_no_1_3_1_words_on_the_tv_while_it_is_off(env):
    for view in ("board", "act"):
        assert "1-3-1" not in body(env, view=view), view


def test_with_the_1_3_1_on_a_first_red_week_asks_for_one(env):
    with dbm.get_db() as con:
        dbm.set_setting(con, "oto_enabled", "1")
        # Make Proposals a first-week red: the week before was fine.
        dbm.upsert_entry(con, 1, week(1), value_numeric=50.0, source="manual", user_id=1)
    assert "Write a 1-3-1 before the team meeting." in body(env, view="act")


def test_needs_you_groups_missing_numbers_by_owner(env):
    html = body(env, view="act")
    assert "Needs you" in html
    assert html.count('class="va-card stale"') == 1                 # one card for Riley
    assert "Riley" in html and f"4 numbers {MISSING}" in html
    assert "Red 2 weeks in a row" in html and "Proposals sent" in html
    assert "edit mode" not in html


def test_needs_you_shows_at_most_six_cards_then_points_at_the_board(env):
    with dbm.get_db() as con:
        for mid in range(6, 13):          # seven more reds, one per metric
            con.execute("""INSERT INTO metrics (id, section_id, name, metric_type, rollup,
                           start_week, dri_user_id) VALUES (?,1,?,'numeric','sum',?,1)""",
                        (mid, f"Red {mid}", week(10).isoformat()))
            for y, q in {wk.quarter_of(week(0)), wk.quarter_of(week(1))}:
                con.execute("""INSERT INTO targets (metric_id, year, quarter,
                               baseline_value, stretch_value) VALUES (?,?,?,10,10)""",
                            (mid, y, q))
            dbm.upsert_entry(con, mid, week(0), value_numeric=1.0, source="manual", user_id=1)
    html = body(env, view="act")
    assert html.count('<article class="va-card') == 6
    assert "on the board" in html
    with dbm.get_db() as con:
        tv = gridm.build_tv(con, NOW)
    shown = sum(c.count for c in tv.needs)
    assert shown + tv.needs_more == 8 + 4      # every number accounted for


def test_screenshot_mode_is_a_corner_tag_not_a_banner(env):
    assert "Screenshot mode" not in body(env)
    with dbm.get_db() as con:
        features.set_screenshot_mode(con, True, NOW)
    html = body(env)
    assert 'class="tv-shot-tag">Screenshot mode<' in html
    page = env.get("/display", params={"token": "tok"}).text
    assert "tv-shot-tag" in page and "screenshot-banner" not in page


def test_the_goal_band_says_plan_not_pace(env):
    with dbm.get_db() as con:
        con.execute("""INSERT INTO metrics (id, section_id, name, metric_type, rollup,
                       start_week, dri_user_id) VALUES (20,1,'MRR','numeric','average',?,1)""",
                    (week(10).isoformat(),))
        y, q = wk.quarter_of(wk.current_week(NOW))
        con.execute("""INSERT INTO targets (metric_id, year, quarter, baseline_value,
                       stretch_value) VALUES (20,?,?,50000,50000)""", (y, q))
        dbm.upsert_entry(con, 20, week(0), value_numeric=60000.0, source="manual", user_id=1)
        dbm.set_setting(con, "mrr_milestones", "80000:$80k")
    html = body(env)
    band = html[html.index('class="b-goal"'):html.index('class="b-cols')]
    assert "vs plan" in band and "pace" not in band
    assert "Goal <b>$100,000</b>" in band and "$80k" not in band
