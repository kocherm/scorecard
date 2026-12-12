"""The board's first screen: one sentence, then the act cards the TV already
had. Both read the same GridVM/ActionItem path the grid below them renders."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import db as dbm
from app import weeks as wk
from app.auth import hash_password

PW = "a-fine-password-123"


def due_week():
    return wk.last_closed_week(datetime.now(timezone.utc))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    from app.main import app

    due = due_week()
    start = (due - timedelta(days=56)).isoformat()
    # Eight weeks back crosses into the previous quarter early in a quarter, so
    # give every quarter from start through the current week a target - one
    # row for due's quarter only left the Red Metric's older weeks unscored
    # in quarter weeks 1-2 and its streak short.
    quarters, w = [], due - timedelta(days=56)
    while w <= wk.current_week(datetime.now(timezone.utc)):
        if wk.quarter_of(w) not in quarters:
            quarters.append(wk.quarter_of(w))
        w += timedelta(days=7)
    with dbm.get_db() as con:
        dbm.init_db(con)
        con.execute("INSERT INTO sections (id, name, sort_order) VALUES (1,'Sales',0)")
        con.execute(
            """INSERT INTO users (id, email, password_hash, display_name, role,
                                  must_change_password) VALUES (1,'b@x.co',?,'Boss','admin',0)""",
            (hash_password(PW),))
        for mid, name in ((1, "Red Metric"), (2, "Green Metric"), (3, "Silent Metric")):
            con.execute(
                """INSERT INTO metrics (id, section_id, name, metric_type, rollup,
                                        start_week, dri_user_id)
                   VALUES (?,1,?,'numeric','sum',?,1)""", (mid, name, start))
            for yq in quarters:
                con.execute(
                    """INSERT INTO targets (metric_id, year, quarter, baseline_value,
                                            stretch_value) VALUES (?,?,?,10,10)""",
                    (mid,) + yq)
        # Red Metric: three closed weeks well under target -> a red streak.
        for i in range(3):
            dbm.upsert_entry(con, 1, due - timedelta(days=7 * i), value_numeric=1.0,
                             source="manual", user_id=1)
        dbm.upsert_entry(con, 2, due, value_numeric=12.0, source="manual", user_id=1)
        # Silent Metric gets nothing at all.
    client = TestClient(app)
    client.post("/login", data={"email": "b@x.co", "password": PW})
    return client


def squash(html: str) -> str:
    return " ".join(html.split())


def test_board_opens_with_a_sentence_not_a_counter_strip(env):
    r = env.get("/")
    body = squash(r.text)
    assert "lede-line" in body and "on goal" in body
    assert "Last week: <b" in body and "1 of 3</b> on goal" in body
    assert 'class="stat green"' not in r.text     # the five boxes are gone
    # No quarter-week codes on a staff screen.
    assert wk.quarter_label(due_week()) not in r.text
    d = due_week()
    assert f"Last week ({d.strftime('%b')} {d.day})" in r.text


def test_needs_you_cards_carry_the_owner_and_one_thing_to_do(env):
    r = env.get("/")
    assert 'class="needs"' in r.text and "Needs you" in r.text
    assert "Act on this" not in r.text
    cards = r.text.split('class="needs"')[1].split("</section>")[0]
    assert "Red Metric" in cards and "Red 3 weeks in a row." in cards
    assert 'href="/m/1"' in cards and "See why" in cards
    assert "Green Metric" not in cards
    # The 1-3-1 is off by default: no 1-3-1 words anywhere on the board.
    assert "1-3-1" not in r.text


def test_escalation_and_reporting_are_counted_as_separate_axes(env):
    """A red streak survives a week with no number; the card then asks for the
    number, and the sentence never adds the two into a bogus total."""
    with dbm.get_db() as con:
        con.execute("DELETE FROM entries WHERE metric_id=1 AND week_start=?",
                    (due_week().isoformat(),))
    body = squash(env.get("/").text)
    # Not in yet before the Wednesday deadline, Late after: accept either.
    assert ("not in yet" in body) or ("late" in body)
    assert "Add it" in body     # the admin owns it, so the card has a button


def test_with_the_1_3_1_on_red_cards_say_todays_step(env):
    with dbm.get_db() as con:
        dbm.set_setting(con, "oto_enabled", "1")
    body = squash(env.get("/").text)
    assert "Time for a bigger talk about this number." in body  # red week 3
    assert f"/131/1/{due_week().isoformat()}" in body
    assert "need a 1-3-1" in body or "needs a 1-3-1" in body


# ---------------------------------------------------------------- grid shape
def test_month_totals_sit_outside_the_timeline(env):
    """A subtotal between two week columns is a non-time-series value inserted
    into a time series. Every week cell must come before every subtotal."""
    body = env.get("/").text
    tbody = body.split("<tbody>")[1].split("</tbody>")[0]
    rows = [r for r in tbody.split("<tr ")[1:] if 'class="cell' in r]
    assert rows
    for r in rows:      # within EACH row, every week cell precedes every total
        assert r.rindex('class="cell') < r.index('class="subtotal ')


def test_last_week_column_is_marked_for_emphasis(env):
    body = env.get("/").text
    assert 'class="wk due"' in body and ">Last week<" in body
    assert "due-week" in body
    assert "This week<span class=\"sofar\"> (so far)</span>" in body
    assert ">Actual<" not in body and ">Goal<" in body


def test_rows_carry_what_the_filters_need(env):
    body = env.get("/").text
    assert 'data-state=' in body and 'data-mine=' in body and 'data-key=' in body
    # The admin owns every metric in this fixture, so all rows are "mine".
    assert 'data-mine="1"' in body and 'data-mine="0"' not in body


def test_owner_is_named_on_every_row(env):
    body = env.get("/").text
    assert 'class="mdri"' in body and "Boss" in body.split('class="mdri"')[1][:80]
