"""hide_on_tv: a metric (a client on maintenance, say) that stays on the board,
in check-ins and in totals, but leaves the TV - its row, its "Act on this"
card, its tile on the Clients and Key views, and its dot in the header counts."""
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import auth
from app import db as dbm
from app import grid as gridm

START = "2026-01-05"
# Friday 2026-03-06: the last closed week is 2026-02-23, in Q1 2026.
NOW = datetime(2026, 3, 6, 18, 0, tzinfo=timezone.utc)
CLOSED = "2026-02-23"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    from app.main import app

    with dbm.get_db() as con:
        dbm.init_db(con)
        dbm.set_setting(con, "display_token", "tok")
        con.execute("INSERT INTO sections (id, name, sort_order) VALUES (1,'Revenue',0)")
        con.execute("INSERT INTO sections (id, name, sort_order) VALUES (2,'Client Health',1)")
        con.execute(
            """INSERT INTO users (id, email, password_hash, display_name, role)
               VALUES (1,'a@x.co','x','Ada Lovelace','admin')""")
        # Two red numbers and two red clients; one of each is on maintenance.
        for mid, name in ((1, "Active Retainer"), (2, "Maintenance Retainer")):
            con.execute(
                """INSERT INTO metrics (id, section_id, name, metric_type, rollup, direction,
                                        start_week, dri_user_id, is_key)
                   VALUES (?, 1, ?, 'numeric', 'average', 'up', ?, 1, 1)""",
                (mid, name, START))
            con.execute("""INSERT INTO targets (metric_id, year, quarter, baseline_value,
                                                stretch_value) VALUES (?, 2026, 1, 10, 10)""",
                        (mid,))
            con.execute("""INSERT INTO entries (metric_id, week_start, value_numeric, source,
                                                entered_by_user_id) VALUES (?, ?, 1, 'manual', 1)""",
                        (mid, CLOSED))
        for mid, name in ((3, "Active Client"), (4, "Maintenance Client")):
            con.execute(
                """INSERT INTO metrics (id, section_id, name, metric_type, direction,
                                        start_week, dri_user_id)
                   VALUES (?, 2, ?, 'status', 'up', ?, 1)""", (mid, name, START))
            con.execute("""INSERT INTO entries (metric_id, week_start, value_status, source,
                                                entered_by_user_id) VALUES (?, ?, 'R', 'manual', 1)""",
                        (mid, CLOSED))
        con.execute("UPDATE metrics SET hide_on_tv = 1 WHERE id IN (2, 4)")
        sess = auth.create_session(con, 1)
        token = auth.new_api_token(con, "admin", "admin", 1)
    c = TestClient(app)
    c.cookies.set(auth.SESSION_COOKIE, sess)
    return c, token


def tv_names(tv):
    return {r.name for col in tv.columns for sec in col for r in sec.rows}


def test_the_tv_leaves_hidden_metrics_out(env):
    with dbm.get_db() as con:
        tv = gridm.build_tv(con, NOW)
    assert tv_names(tv) == {"Active Retainer", "Active Client"}
    assert [r.name for r in tv.roster] == ["Active Client"]
    assert {a.name for a in tv.actions} == {"Active Retainer", "Active Client"}
    # The header counts what the TV shows, not what it left out.
    assert tv.vm.summary.red == 2
    assert not any("Maintenance" in n for n in tv.vm.summary.red_names)
    # ...but the CEO view's by-id lookup still sees every live row.
    assert {r.name for r in tv.rows} >= {"Maintenance Retainer", "Maintenance Client"}


def test_the_board_still_shows_and_counts_them(env):
    with dbm.get_db() as con:
        vm = gridm.build_grid(con, NOW)
        actions = gridm.build_actions(con, vm)
    names = {r.name for s in vm.sections for r in s.rows}
    assert {"Maintenance Retainer", "Maintenance Client"} <= names
    assert vm.summary.red == 4
    assert {a.name for a in actions} >= {"Maintenance Retainer", "Maintenance Client"}


def test_no_hidden_metrics_means_the_tv_counts_exactly_as_the_board(env):
    with dbm.get_db() as con:
        con.execute("UPDATE metrics SET hide_on_tv = 0")
        tv = gridm.build_tv(con, NOW)
        board = gridm.build_grid(con, NOW)
    assert tv.vm.summary == board.summary


def test_rendered_tv_and_board(env):
    client, _ = env
    for view in ("board", "clients", "key", "act"):
        html = client.get("/display/body", params={"token": "tok", "view": view}).text
        assert "Maintenance" not in html, view
    assert "Maintenance Retainer" in client.get("/").text


def hidden(mid):
    with dbm.get_db() as con:
        return con.execute("SELECT hide_on_tv FROM metrics WHERE id = ?", (mid,)).fetchone()[0]


def test_admin_edit_form_sets_and_clears_the_flag(env):
    client, _ = env
    form = {"section_id": 1, "name": "Active Retainer", "metric_type": "numeric",
            "rollup": "average", "direction": "up", "dri_user_id": "1",
            "start_week": START, "sort_order": 0, "is_key": "1"}
    assert "Hide on TV" in client.get("/admin/metrics/1").text
    client.post("/admin/metrics/1", data={**form, "hide_on_tv": "1"}, follow_redirects=False)
    assert hidden(1) == 1
    assert "not on TV" in client.get("/admin/metrics").text
    client.post("/admin/metrics/1", data=form, follow_redirects=False)   # box unticked
    assert hidden(1) == 0


def test_api_patch_sets_it_and_reports_it(env):
    client, token = env
    h = {"Authorization": f"Bearer {token}"}
    r = client.patch("/api/v1/metrics/1", headers=h, json={"hide_on_tv": True})
    assert r.status_code == 200 and r.json()["hide_on_tv"] is True
    assert hidden(1) == 1
    # Fields not sent are left alone.
    r = client.patch("/api/v1/metrics/1", headers=h, json={"unit": "$"})
    assert r.json()["hide_on_tv"] is True
    assert client.patch("/api/v1/metrics/1", headers=h,
                        json={"hide_on_tv": None}).status_code == 422
    r = client.patch("/api/v1/metrics/1", headers=h, json={"hide_on_tv": False})
    assert r.json()["hide_on_tv"] is False and hidden(1) == 0
