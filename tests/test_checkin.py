"""My Numbers check-in: DRI-scoped list, one-tap saves, the login redirect,
the nav badge, and demo-mode isolation."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import db as dbm
from app import demo
from app import weeks as wk
from app.auth import hash_password

PW = "a-fine-password-123"


def due_week():
    return wk.last_closed_week(datetime.now(timezone.utc)).isoformat()


def cur_week():
    return wk.current_week(datetime.now(timezone.utc)).isoformat()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    from app.main import app

    start = (wk.parse_week(due_week()) - timedelta(days=28)).isoformat()
    with dbm.get_db() as con:
        dbm.init_db(con)
        con.execute("INSERT INTO sections (id, name, sort_order) VALUES (1,'Sales',0)")
        for uid, email, name, role in ((1, "boss@x.co", "Boss", "admin"),
                                       (2, "ed@x.co", "Eddie", "editor"),
                                       (3, "vi@x.co", "Val", "viewer")):
            con.execute(
                """INSERT INTO users (id, email, password_hash, display_name, role,
                                      must_change_password) VALUES (?,?,?,?,?,0)""",
                (uid, email, hash_password(PW), name, role))
        con.execute("""INSERT INTO metrics (id, section_id, name, metric_type, rollup,
                                            start_week, dri_user_id)
                       VALUES (1, 1, 'Eddie Calls', 'numeric', 'sum', ?, 2)""", (start,))
        con.execute("""INSERT INTO metrics (id, section_id, name, metric_type,
                                            start_week, dri_user_id)
                       VALUES (2, 1, 'Eddie Client', 'status', ?, 2)""", (start,))
        con.execute("""INSERT INTO metrics (id, section_id, name, metric_type, rollup,
                                            start_week, dri_user_id)
                       VALUES (3, 1, 'Boss Metric', 'numeric', 'sum', ?, 1)""", (start,))
    yield TestClient(app)


def login(client, email="ed@x.co"):
    return client.post("/login", data={"email": email, "password": PW})


def test_login_lands_on_checkin_when_numbers_are_missing(env):
    client = env
    r = login(client)
    assert r.status_code == 200
    assert str(r.url).endswith("/checkin")
    assert "My numbers" in r.text
    assert "Eddie Calls" in r.text and "Eddie Client" in r.text
    assert "Boss Metric" not in r.text          # only own metrics
    assert "is-missing" in r.text               # missing emphasis
    assert "0</b> of 2 in" in r.text            # progress counter
    assert "Due: week of " in r.text            # the due tab, plain words
    assert "Q4-W" not in r.text and "Q1-W" not in r.text   # no week codes


def test_save_due_and_status_then_login_goes_home(env):
    client = env
    login(client)
    r = client.post(f"/checkin/1/{due_week()}", data={"value": "12"})
    assert r.status_code == 200 and "12" in r.text
    r = client.post(f"/checkin/2/{due_week()}", data={"value": "G"})
    assert r.status_code == 200
    with dbm.get_db() as con:
        e = con.execute("SELECT * FROM entries WHERE metric_id=1").fetchone()
        assert (e["value_numeric"], e["source"], e["entered_by_user_id"]) == (12.0, "manual", 2)
        assert con.execute("SELECT value_status FROM entries WHERE metric_id=2")\
                  .fetchone()["value_status"] == "G"
    client.post("/logout")
    r = login(client)
    assert not str(r.url).endswith("/checkin")  # all caught up -> home


def test_human_number_forms_are_accepted(env):
    client = env
    login(client)
    r = client.post(f"/checkin/1/{due_week()}", data={"value": "$1,500"})
    assert r.status_code == 200
    with dbm.get_db() as con:
        assert con.execute("SELECT value_numeric FROM entries WHERE metric_id=1")\
                  .fetchone()["value_numeric"] == 1500.0


def test_bad_value_answers_200_keeps_the_text_and_saves_nothing(env):
    """htmx does not swap a 4xx: a 422 was a box that silently kept "12 posts"
    and saved nothing. The row comes back in place, text kept, red box, and
    the plain instruction under it - the quick editor's rule."""
    client = env
    login(client)
    r = client.post(f"/checkin/1/{due_week()}", data={"value": "12 posts"})
    assert r.status_code == 200
    assert 'id="ck-1"' in r.text
    assert 'value="12 posts"' in r.text                 # typed text kept
    assert "is-bad" in r.text and 'aria-invalid="true"' in r.text
    assert "Type just the number, like 12" in r.text
    assert "hx-swap-oob" not in r.text                  # nothing else moved
    with dbm.get_db() as con:
        assert con.execute("SELECT COUNT(*) c FROM entries").fetchone()["c"] == 0
        assert con.execute("SELECT COUNT(*) c FROM entry_audit").fetchone()["c"] == 0


def test_percent_and_money_forms_still_save(env):
    client = env
    login(client)
    r = client.post(f"/checkin/1/{due_week()}", data={"value": "12%"})
    assert r.status_code == 200 and "Type just the number" not in r.text
    with dbm.get_db() as con:
        assert con.execute("SELECT value_numeric FROM entries WHERE metric_id=1")\
                  .fetchone()["value_numeric"] == 12.0


def test_cannot_save_someone_elses_metric(env):
    """The save used to land BEFORE the route noticed the metric was not
    yours. A Slack-link session writes through here, so: yours only."""
    client = env
    login(client)
    r = client.post(f"/checkin/3/{due_week()}", data={"value": "9"})
    assert r.status_code == 403
    with dbm.get_db() as con:
        assert con.execute("SELECT COUNT(*) c FROM entries WHERE metric_id=3")\
                  .fetchone()["c"] == 0


def test_future_week_rejected(env):
    client = env
    login(client)
    future = (wk.parse_week(cur_week()) + timedelta(days=7)).isoformat()
    assert client.post(f"/checkin/1/{future}", data={"value": "3"}).status_code == 422


def test_viewer_is_403_and_never_redirected(env):
    client = env
    r = login(client, "vi@x.co")
    assert not str(r.url).endswith("/checkin")
    assert client.get("/checkin").status_code == 403


def test_nav_badge_counts_missing(env):
    client = env
    login(client)
    # The badge element is always there (so a save can swap it by id); it is
    # hidden, and empty, once nothing is missing.
    badge = 'id="nav-badge-mynumbers"'
    page = client.get("/").text
    assert badge in page and f'{badge}>2<' in page
    client.post(f"/checkin/1/{due_week()}", data={"value": "5"})
    client.post(f"/checkin/2/{due_week()}", data={"value": "G"})
    page = client.get("/").text
    assert f'{badge} hidden' in page


def test_backfill_lives_on_the_catch_up_page_not_the_weekly_one(env):
    """Earlier weeks are a separate room: a two-month-old gap must not reopen
    on the weekly page every Monday, which is what made it unusable."""
    client = env
    login(client)
    gap = (wk.parse_week(due_week()) - timedelta(days=14)).isoformat()

    weekly = client.get("/checkin").text
    assert gap not in weekly                    # not offered on the weekly page
    assert "older numbers are late. Add them" in weekly   # but the way there is

    cu = client.get("/checkin/catch-up").text
    assert "Fill in the empty boxes." in cu
    assert f"v:1:{gap}" in cu and "Eddie Calls" in cu   # the full matrix, folded
    assert "Show all weeks" in cu
    assert f'id="cu-1-{gap}"' in cu                # and one row per empty box
    assert "Boss Metric" not in cu              # still DRI-scoped
    for word in ("audit trail", "display window", "Q4-W", "Q1-W"):
        assert word not in cu


def test_catchup_saves_changed_cells_with_audit(env):
    client = env
    login(client)
    gap = (wk.parse_week(due_week()) - timedelta(days=14)).isoformat()
    older = (wk.parse_week(due_week()) - timedelta(days=21)).isoformat()

    r = client.post("/checkin/catch-up", data={
        f"v:1:{gap}": "7", f"o:1:{gap}": "",
        f"v:1:{older}": "", f"o:1:{older}": "",      # untouched blank
    }, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/checkin?saved=1"

    with dbm.get_db() as con:
        e = con.execute("SELECT * FROM entries WHERE metric_id=1 AND week_start=?",
                        (gap,)).fetchone()
        a = con.execute("SELECT * FROM entry_audit WHERE metric_id=1 AND week_start=?",
                        (gap,)).fetchone()
        untouched = con.execute(
            "SELECT COUNT(*) c FROM entry_audit WHERE week_start=?", (older,)
        ).fetchone()["c"]
    assert e["value_numeric"] == 7.0
    assert a["old_numeric"] is None and a["new_numeric"] == 7.0   # first entry
    assert untouched == 0        # unchanged field wrote nothing, audited nothing


def test_catchup_skips_unchanged_values_and_rejects_other_peoples_metrics(env):
    client = env
    login(client)
    gap = (wk.parse_week(due_week()) - timedelta(days=14)).isoformat()
    client.post("/checkin/catch-up", data={f"v:1:{gap}": "7", f"o:1:{gap}": ""})

    # Re-submitting the same number is a no-op: no second audit row.
    client.post("/checkin/catch-up", data={f"v:1:{gap}": "7", f"o:1:{gap}": "7"})
    with dbm.get_db() as con:
        assert con.execute(
            "SELECT COUNT(*) c FROM entry_audit WHERE metric_id=1 AND week_start=?",
            (gap,)).fetchone()["c"] == 1

    # Metric 3 belongs to the boss; the field name is not authorisation.
    r = client.post("/checkin/catch-up",
                    data={f"v:3:{gap}": "9", f"o:3:{gap}": ""})
    assert r.status_code == 403
    with dbm.get_db() as con:
        assert con.execute("SELECT COUNT(*) c FROM entries WHERE metric_id=3")\
                  .fetchone()["c"] == 0


def test_current_week_is_a_tab_not_a_second_field_on_every_row(env):
    client = env
    login(client)
    due, cur = due_week(), cur_week()

    weekly = client.get("/checkin").text
    assert f'/checkin/1/{due}' in weekly and f'/checkin/1/{cur}' not in weekly

    early = client.get(f"/checkin?week={cur}").text
    assert f'/checkin/1/{cur}' in early and f'/checkin/1/{due}' not in early

    # An unknown week falls back to the due week rather than 404ing.
    fallback = client.get("/checkin?week=not-a-week").text
    assert f'/checkin/1/{due}' in fallback


def test_saving_swaps_the_row_and_the_counter_together(env):
    client = env
    login(client)
    r = client.post(f"/checkin/1/{due_week()}", data={"value": "12"})
    assert r.status_code == 200
    assert 'id="ck-1"' in r.text                       # the row
    assert 'id="ck-top" hx-swap-oob' in r.text          # the counter, out of band
    assert "1</b> of 2 in" in r.text
    assert "You&rsquo;re done" not in r.text


def test_correction_keeps_old_value_in_the_audit_trail(env):
    client = env
    login(client)
    client.post(f"/checkin/1/{due_week()}", data={"value": "12"})
    client.post(f"/checkin/1/{due_week()}", data={"value": "15"})
    with dbm.get_db() as con:
        assert con.execute("SELECT value_numeric FROM entries WHERE metric_id=1")\
                  .fetchone()["value_numeric"] == 15.0
        audits = con.execute(
            "SELECT * FROM entry_audit WHERE metric_id=1 ORDER BY id").fetchall()
    assert len(audits) == 2
    assert audits[1]["old_numeric"] == 12.0 and audits[1]["new_numeric"] == 15.0


def test_demo_mode_suppresses_login_redirect(env):
    client = env
    with dbm.get_db() as con:
        dbm.set_setting(con, "display_demo_data", "1")
    r = login(client)
    # Screenshot mode only changes what the Board and TV show: real numbers
    # are still missing, so sign-in still lands on My numbers.
    assert r.url.path == "/checkin"


def test_screenshot_mode_never_captures_real_input(env):
    """Screenshot mode changes what the Board and TV SHOW. My numbers and
    catch-up read and write the REAL db while it is on: the nudge keeps
    asking for the real number, and the demo copy is thrown away."""
    from app import features
    client = env
    with dbm.get_db() as con:
        features.set_screenshot_mode(con, True, datetime.now(timezone.utc))
    login(client)
    page = client.get("/checkin").text
    assert "Eddie Calls" in page                 # the real metrics, not demo ones
    r = client.post(f"/checkin/1/{due_week()}", data={"value": "777"})
    assert r.status_code == 200
    with dbm.get_db() as con:
        row = con.execute("SELECT value_numeric FROM entries WHERE metric_id=1 "
                          "AND week_start=?", (due_week(),)).fetchone()
    assert row["value_numeric"] == 777.0         # real DB written
    if demo.demo_path().exists():
        with dbm.connect(str(demo.demo_path())) as dcon:
            assert dcon.execute(
                "SELECT COUNT(*) c FROM entries WHERE metric_id=1 AND week_start=? "
                "AND value_numeric=777", (due_week(),)).fetchone()["c"] == 0

    gap = (wk.parse_week(due_week()) - timedelta(days=14)).isoformat()
    cu = client.get("/checkin/catch-up").text
    assert "Eddie Calls" in cu
    r = client.post(f"/checkin/1/{gap}", data={"value": "5", "view": "catchup"})
    assert r.status_code == 200 and f'id="cu-1-{gap}"' in r.text
    with dbm.get_db() as con:
        assert con.execute("SELECT value_numeric FROM entries WHERE metric_id=1 "
                           "AND week_start=?", (gap,)).fetchone()["value_numeric"] == 5.0


def test_last_number_shows_done_and_updates_the_nav_badge(env):
    client = env
    login(client)
    r = client.post(f"/checkin/1/{due_week()}", data={"value": "4"})
    assert 'id="nav-badge-mynumbers"' in r.text and ">1</span>" in r.text
    assert "You&rsquo;re done" not in r.text
    r = client.post(f"/checkin/2/{due_week()}", data={"value": "G"})
    due = wk.parse_week(due_week())
    assert f"All 2 in. You&rsquo;re done for {due:%b %-d}." in r.text
    assert 'href="/">See the board' in r.text
    # Badge: zero, still present (so the next save can find it), hidden.
    assert '<span id="nav-badge-mynumbers" class="nav-badge" hx-swap-oob="true" hidden></span>' in r.text
    assert "add early" in r.text                  # the links under the list, OOB
    # A reload reads the finished week back, with a Change button per number.
    page = client.get("/checkin").text
    assert "You&rsquo;re done for" in page and "is-summary" in page
    assert 'aria-label="Change Eddie Calls"' in page
    assert "ck-donebtn" not in page


def test_early_tab_points_back_at_the_due_week(env):
    client = env
    login(client)
    due = wk.parse_week(due_week())
    early = client.get(f"/checkin?week={cur_week()}").text
    assert "This week <span>(not over yet)</span>" in early
    assert f"{due:%b %-d} still needs 2 numbers. Do those first" in early
    client.post(f"/checkin/1/{due_week()}", data={"value": "4"})
    client.post(f"/checkin/2/{due_week()}", data={"value": "G"})
    early = client.get(f"/checkin?week={cur_week()}").text
    assert "still needs" not in early
    assert f"Done: week of {due:%b %-d}" in early


def test_phone_rows_have_no_links_no_enter_hint_and_a_done_button(env):
    client = env
    login(client)
    page = client.get("/checkin").text
    assert 'href="/m/1"' not in page              # names are not links here
    assert "<kbd>" not in page
    assert "Each number saves when you move to the next box." in page
    assert 'type="button" class="btn ck-donebtn" data-ck-done' in page
    assert "<form" not in page.split("data-ck-done")[0].rsplit("ck-actions", 1)[1]
    assert ">Green</button>" in page and ">Red</button>" in page


def test_context_line_says_week_before_and_goal(env):
    client = env
    login(client)
    due = wk.parse_week(due_week())
    prev = (due - timedelta(days=7)).isoformat()
    y, q = wk.quarter_of(due)
    with dbm.get_db() as con:
        con.execute("INSERT INTO targets (metric_id, year, quarter, baseline_value, "
                    "stretch_value) VALUES (1, ?, ?, 6, 6)", (y, q))
        dbm.upsert_entry(con, 1, wk.parse_week(prev), value_numeric=7,
                         source="manual", user_id=2)
    page = client.get("/checkin").text
    assert "<span>Week before 7</span> &middot; <span>Goal 6</span>" in page


def test_owning_nothing_says_ask_your_admin(env):
    client = env
    with dbm.get_db() as con:
        con.execute("UPDATE metrics SET dri_user_id = 1")
    login(client)
    page = client.get("/checkin").text
    assert "No numbers are yours yet. Ask your admin to give you some." in page
    assert "DRI" not in page and "Admin &rarr;" not in page


def test_catchup_matrix_keeps_typed_values_on_error(env):
    client = env
    login(client)
    gap = (wk.parse_week(due_week()) - timedelta(days=14)).isoformat()
    older = (wk.parse_week(due_week()) - timedelta(days=21)).isoformat()
    r = client.post("/checkin/catch-up", data={
        f"v:1:{gap}": "about 200", f"o:1:{gap}": "",
        f"v:1:{older}": "8", f"o:1:{older}": "",
    }, follow_redirects=False)
    assert r.status_code == 200
    assert 'value="about 200"' in r.text          # typed text kept
    assert "just a number, like 12" in r.text
    with dbm.get_db() as con:
        got = {row["week_start"]: row["value_numeric"] for row in con.execute(
            "SELECT week_start, value_numeric FROM entries WHERE metric_id=1")}
    assert got == {older: 8.0}                     # the good box saved


def test_catchup_box_saves_on_its_own_and_keeps_bad_text(env):
    client = env
    login(client)
    gap = (wk.parse_week(due_week()) - timedelta(days=14)).isoformat()
    r = client.post(f"/checkin/1/{gap}", data={"value": "1.5k", "view": "catchup"})
    assert r.status_code == 200
    assert f'id="cu-1-{gap}"' in r.text and 'value="1.5k"' in r.text
    assert "Type just the number, like 12" in r.text
    assert 'name="view" value="catchup"' in r.text   # the next try stays a catch-up row
    with dbm.get_db() as con:
        assert con.execute("SELECT COUNT(*) c FROM entries").fetchone()["c"] == 0
    r = client.post(f"/checkin/1/{gap}", data={"value": "$1,500", "view": "catchup"})
    assert r.status_code == 200 and "Type just the number" not in r.text
    assert 'aria-label="Saved"' in r.text
