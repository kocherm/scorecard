"""MRR that adds itself up from its clients (app/automrr.py): amounts carry
forward, the total and the weekly change are worked out on read, nobody is
asked for or can type them, and weeks before the switch keep what was typed."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import alerts, auth, automrr, entry_ops, readiness
from app import ceo as ceom
from app import db as dbm
from app import grid as gridm
from app import weeks as wk

NOW = datetime.now(timezone.utc)
CUR = wk.current_week(NOW)
CLOSED = wk.last_closed_week(NOW)
BEFORE = CLOSED - timedelta(days=7)
OLDER = CLOSED - timedelta(days=14)
START = (CLOSED - timedelta(days=70)).isoformat()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    from app.main import app

    ids = {}
    with dbm.get_db() as con:
        dbm.init_db(con)
        dbm.set_setting(con, "ceo_visibility", "everyone")
        con.execute("INSERT INTO sections (id, name, sort_order) VALUES (1,'Revenue',1)")
        for uid, role in ((1, "admin"), (2, "editor")):
            con.execute("INSERT INTO users (id, email, password_hash, display_name, role) "
                        "VALUES (?,?,'x',?,?)", (uid, f"u{uid}@x.co", f"User {role}", role))
        for i, (name, rollup, direction) in enumerate((
                ("Current MRR", "average", "up"), ("New MRR added", "sum", "up"),
                ("Churn risk", "average", "down"), ("Acme", "average", "up"),
                ("Birch", "average", "up"), ("Cedar", "average", "up"))):
            ids[name] = con.execute(
                """INSERT INTO metrics (section_id, name, metric_type, rollup, direction,
                                        unit, dri_user_id, start_week, sort_order)
                   VALUES (1,?,'numeric',?,?,'$',1,?,?)""",
                (name, rollup, direction, START, i)).lastrowid
        dbm.set_setting(con, "ceo_slot_revenue", str(ids["Current MRR"]))
        dbm.set_setting(con, "ceo_breakdown_revenue",
                        f"{ids['Acme']},{ids['Birch']},{ids['Cedar']}")
        sessions = {uid: auth.create_session(con, uid) for uid in (1, 2)}
        tok = auth.new_api_token(con, "bot", "read_write", 1)

    def client(uid=1):
        c = TestClient(app)
        c.cookies.set(auth.SESSION_COOKIE, sessions[uid])
        return c
    client.ids = ids
    client.api = {"Authorization": f"Bearer {tok}"}
    # What was typed: the clients in one old week, and a total that disagrees.
    put(ids["Acme"], OLDER, 5000)
    put(ids["Birch"], OLDER, 3000)
    put(ids["Cedar"], OLDER, 1000)
    put(ids["Current MRR"], BEFORE, 12000)
    return client


def put(mid, week, v):
    with dbm.get_db() as con:
        dbm.upsert_entry(con, mid, week, value_numeric=v, source="manual", user_id=1)


def on(env, change=True):
    with dbm.get_db() as con:
        return automrr.turn_on(con, NOW, env.ids["New MRR added"] if change else None)


def cell(mid, week):
    with dbm.get_db() as con:
        vm = gridm.build_grid(con, NOW)
    return next(c for s in vm.sections for r in s.rows if r.metric_id == mid
                for c in r.cells if c.week == week)


def stored(mid, week):
    with dbm.get_db() as con:
        r = con.execute("SELECT value_numeric FROM entries WHERE metric_id=? AND week_start=?",
                        (mid, week.isoformat())).fetchone()
    return r and r["value_numeric"]


def archive(mid, week):
    with dbm.get_db() as con:
        con.execute("UPDATE metrics SET archived_at = ? WHERE id = ?", (week.isoformat(), mid))


# ------------------------------------------------------------- the numbers
def test_off_changes_nothing(env):
    assert cell(env.ids["Acme"], CLOSED).raw is None
    assert cell(env.ids["Current MRR"], CLOSED).raw is None
    with dbm.get_db() as con:
        assert automrr.fill(con, NOW) == {}


def test_amounts_carry_and_the_total_adds_up(env):
    on(env)
    mrr = env.ids["Current MRR"]
    for week in (CLOSED, CUR):
        assert cell(env.ids["Acme"], week).raw == 5000
        assert cell(env.ids["Acme"], week).auto == "carried"
        assert cell(mrr, week).raw == 9000
        assert cell(mrr, week).auto == "total"
    assert stored(mrr, CLOSED) is None, "worked out on read, never stored"


def test_weeks_before_the_switch_keep_what_was_typed(env):
    on(env)
    assert cell(env.ids["Current MRR"], BEFORE).raw == 12000
    assert cell(env.ids["Acme"], BEFORE).raw is None


def test_a_new_amount_moves_its_week_and_the_ones_after(env):
    on(env)
    put(env.ids["Acme"], CUR, 7500)
    assert cell(env.ids["Current MRR"], CLOSED).raw == 9000
    assert cell(env.ids["Current MRR"], CUR).raw == 11500
    put(env.ids["Acme"], CLOSED, 6000)
    assert cell(env.ids["Current MRR"], CLOSED).raw == 10000
    assert cell(env.ids["Current MRR"], CUR).raw == 11500


def test_a_typed_total_does_not_outrank_the_clients(env):
    put(env.ids["Current MRR"], CLOSED, 99999)
    on(env)
    assert cell(env.ids["Current MRR"], CLOSED).raw == 9000


def test_the_change_is_against_the_week_before(env):
    on(env)
    new = env.ids["New MRR added"]
    assert cell(new, CLOSED).raw == -3000, "against the 12000 somebody typed"
    assert cell(new, CUR).raw is None, "nothing yet, in a week that is not over"
    put(env.ids["Birch"], CUR, 0)
    assert cell(new, CUR).raw == -3000


def test_no_change_without_a_week_to_compare(env):
    with dbm.get_db() as con:
        con.execute("DELETE FROM entries WHERE metric_id = ?", (env.ids["Current MRR"],))
    on(env)
    assert cell(env.ids["New MRR added"], CLOSED).raw is None
    put(env.ids["Acme"], CUR, 5500)
    assert cell(env.ids["New MRR added"], CUR).raw == 500


def test_an_archived_client_stays_in_the_weeks_it_paid_for(env):
    on(env)
    archive(env.ids["Birch"], CUR)
    assert cell(env.ids["Current MRR"], CLOSED).raw == 9000
    assert cell(env.ids["Current MRR"], CUR).raw == 6000


def test_a_client_with_no_amount_is_left_out_and_said_so(env):
    on(env)
    with dbm.get_db() as con:
        ceom.add_category(con, "revenue", "Dune", NOW)
        assert [c.name for c in automrr.without_amount(con, NOW)] == ["Dune"]
        check = next(c for c in readiness.local_checks(con, NOW) if c.key == "mrr")
        due = {m["name"] for m in entry_ops.missing_due_metrics(con, 1, NOW)}
    assert cell(env.ids["Current MRR"], CLOSED).raw == 9000
    assert check.state == readiness.WARN and check.items[0]["name"] == "Dune"
    assert "Dune" in due, "a client nobody has priced is still asked for"


# ----------------------------------------------------- every surface agrees
def test_every_reader_shows_the_same_total(env):
    on(env)
    mrr = env.ids["Current MRR"]
    with dbm.get_db() as con:
        tv = gridm.build_tv(con, NOW)
        page = gridm.build_metric(con, mrr, NOW, *wk.quarter_of(CUR))
    assert tv.mrr.value_display == "$9,000" and not tv.mrr.asof_stale
    assert tv.ceo.tiles["revenue"].row.latest_raw == 9000
    assert next(p for p in page.points if p.week == CUR).raw == 9000
    c = env()
    rows = c.get(f"/m/{mrr}.csv").text.splitlines()
    assert rows[-1].startswith(f"{CUR.isoformat()},9000,") and ",auto," in rows[-1]
    body = c.get("/api/v1/scorecard", headers=env.api).json()
    api = next(m for sec in body["sections"] for m in sec["metrics"] if m["id"] == mrr)
    assert api["last_closed_week"]["value"] == 9000
    assert "$9,000" in c.get("/ceo").text


def test_revenue_per_employee_reads_the_total(env):
    """The month's average must include the weeks nobody typed."""
    on(env)
    with dbm.get_db() as con:
        dbm.set_setting(con, "mrr_auto_since", START)
        put_old = wk.parse_week(START)
        con.execute("DELETE FROM entries WHERE metric_id = ?", (env.ids["Current MRR"],))
        dbm.upsert_entry(con, env.ids["Acme"], put_old, value_numeric=4000,
                         source="manual", user_id=1)
        vm = gridm.build_grid(con, NOW)
        ceo, _ = gridm.ceo_for(con, NOW, gridm._board_rows(con, vm))
        rpe = gridm.build_rpe(con, ceo, NOW)
    assert rpe.months[-1].revenue is not None


# ------------------------------------------------------------ nobody is asked
def test_nobody_is_asked_for_a_number_that_works_itself_out(env):
    with dbm.get_db() as con:
        assert len(entry_ops.missing_due_metrics(con, 1, NOW)) == 6
    on(env)
    with dbm.get_db() as con:
        assert [m["name"] for m in entry_ops.missing_due_metrics(con, 1, NOW)] == ["Churn risk"]


def test_the_late_list_leaves_them_out(env, monkeypatch):
    on(env)
    posts = []
    monkeypatch.setattr(alerts, "alerts_enabled", lambda con: True)
    monkeypatch.setattr(alerts, "post_rollup",
                        lambda con, week, kind, head, lines: posts.append((head, lines)) or True)
    monkeypatch.setattr(alerts, "_dm_owners", lambda *a, **k: (0, 0, []))
    alerts.stale_sweep(wk.stale_at(CLOSED) + timedelta(hours=1))
    text = str(posts)
    assert "Churn risk" in text and "Acme" not in text and "MRR" not in text


def test_my_numbers_lists_clients_filled_in_and_not_the_total(env):
    on(env)
    html = env().get("/checkin").text
    assert "Current MRR" not in html and "New MRR added" not in html
    assert "$5,000" in html and "Same as" in html
    assert "<b>3</b> of 4 in" in html


def test_catch_up_still_corrects_the_weeks_that_were_typed(env):
    """/m/{id} sends "Change" for an old week here, so the row must be here."""
    on(env)
    c, key = env(), f"{env.ids['Current MRR']}:{BEFORE.isoformat()}"
    html = c.get("/checkin/catch-up").text
    assert f'name="v:{key}"' in html
    assert f'name="v:{env.ids["Current MRR"]}:{CUR.isoformat()}"' not in html
    c.post("/checkin/catch-up", data={f"o:{key}": "$12,000", f"v:{key}": "9000"})
    assert stored(env.ids["Current MRR"], BEFORE) == 9000
    assert cell(env.ids["New MRR added"], CLOSED).raw == 0


# ------------------------------------------------------------ nobody can type
def test_typing_the_total_is_refused_everywhere(env):
    on(env)
    mrr, c = env.ids["Current MRR"], env()
    r = c.post(f"/api/v1/metrics/{mrr}/entries", headers=env.api,
               json={"week_start": CLOSED.isoformat(), "value": 1})
    assert r.status_code == 409 and "clients" in r.json()["detail"]
    assert c.post(f"/checkin/{mrr}/{CLOSED.isoformat()}", data={"value": "1"}).status_code == 409
    r = c.post(f"/quick/{mrr}/{CLOSED.isoformat()}", data={"value": "1"})
    assert "adds up from your clients" in r.text
    assert c.post("/ceo/revenue/total", data={"week": CLOSED.isoformat()}).status_code == 409
    assert stored(mrr, CLOSED) is None
    # A week before the switch is still an ordinary number.
    assert c.post(f"/api/v1/metrics/{mrr}/entries", headers=env.api,
                  json={"week_start": BEFORE.isoformat(), "value": 11000}).status_code == 200
    assert stored(mrr, BEFORE) == 11000


def test_the_breakdown_call_reports_the_worked_out_total(env):
    on(env)
    c, url = env(), "/api/v1/ceo/revenue/breakdown"
    body = {"week_start": CLOSED.isoformat(), "categories": {"Acme": 6000}}
    r = c.post(url, headers=env.api, json=body).json()
    assert r["total_written"] == 10000 and r["missing"] == []
    r = c.post(url, headers=env.api, json={**body, "categories": {"Acme": 1}, "total": 5})
    assert r.status_code == 409 and stored(env.ids["Acme"], CLOSED) == 6000
    assert stored(env.ids["Current MRR"], CLOSED) is None


def test_the_dialog_shows_the_clients_instead_of_a_box(env):
    on(env)
    c = env()
    html = c.get(f"/quick/{env.ids['Current MRR']}?week={CLOSED.isoformat()}").text
    assert "Your clients add up to <b>$9,000</b>" in html
    assert 'name="value"' not in html and f"/quick/{env.ids['Acme']}?week=" in html
    html = c.get(f"/quick/{env.ids['Acme']}").text
    assert 'name="value"' in html and "since the week of" in html
    assert 'name="value"' in c.get(
        f"/quick/{env.ids['Current MRR']}?week={BEFORE.isoformat()}").text


def test_saving_a_client_on_the_board_moves_mrr_in_the_same_answer(env):
    on(env)
    r = env().post(f"/quick/{env.ids['Acme']}/{CLOSED.isoformat()}", data={"value": "6000"})
    for name in ("Acme", "Current MRR", "New MRR added"):
        assert f'id="mrow-{env.ids[name]}"' in r.text
    assert "$10,000" in r.text
    r = env().post(f"/quick/{env.ids['Acme']}/{CLOSED.isoformat()}", data={"value": ""})
    assert "keeps $5,000" in r.text


# --------------------------------------------------------------------- setup
def test_settings_turn_it_on_and_off(env):
    c = env()
    r = c.post("/admin/settings/mrr-auto",
               data={"on": "1", "change_metric_id": env.ids["New MRR added"]})
    assert "Acme + Birch + Cedar" in r.text
    assert cell(env.ids["Current MRR"], CLOSED).raw == 9000
    c.post("/admin/settings/mrr-auto", data={})
    with dbm.get_db() as con:
        assert automrr.config(con) is None
    # What was showing stays, now as ordinary numbers.
    assert stored(env.ids["Current MRR"], CLOSED) == 9000
    assert stored(env.ids["Acme"], CUR) == 5000
    assert stored(env.ids["New MRR added"], CLOSED) == -3000


def test_saving_again_never_moves_the_start(env):
    on(env)
    with dbm.get_db() as con:
        later = automrr.turn_on(con, NOW + timedelta(days=21), None)
    assert later.since == CLOSED and later.change_id is None


def test_only_an_admin_can_switch_it(env):
    assert env(2).post("/admin/settings/mrr-auto", data={"on": "1"}).status_code == 403


def test_a_weekly_number_is_refused(env):
    """Carrying a week's sales forward would invent sales."""
    with dbm.get_db() as con:
        con.execute("UPDATE metrics SET rollup='sum' WHERE id=?", (env.ids["Current MRR"],))
    r = env().post("/admin/settings/mrr-auto", data={"on": "1"})
    assert "counted week by week" in r.text
    with dbm.get_db() as con:
        assert automrr.config(con) is None


def test_a_client_row_nobody_linked_is_flagged_and_one_tap_counts_it(env):
    on(env)
    with dbm.get_db() as con:
        elm = con.execute(
            """INSERT INTO metrics (section_id, name, metric_type, rollup, direction, unit,
                                    dri_user_id, start_week)
               VALUES (1,'Elm','numeric','sum','up','$',1,?)""", (START,)).lastrowid
    put(elm, CLOSED, 2000)
    with dbm.get_db() as con:
        check = next(c for c in readiness.local_checks(con, NOW) if c.key == "mrr")
        # Not Churn risk (lower is better) and not New MRR (the change).
        assert [i["name"] for i in check.items] == ["Elm"]
    c = env()
    assert "Count Elm" in c.get("/admin/settings").text
    c.post("/admin/settings/mrr-auto/count", data={"metric_id": elm})
    assert cell(env.ids["Current MRR"], CLOSED).raw == 11000
    with dbm.get_db() as con:
        assert con.execute("SELECT rollup FROM metrics WHERE id=?", (elm,)).fetchone()[0] == "average"
        check = next(c for c in readiness.local_checks(con, NOW) if c.key == "mrr")
    assert check.state == readiness.OK


def test_adding_a_part_by_an_existing_name_links_that_row(env):
    with dbm.get_db() as con:
        dbm.set_setting(con, "ceo_breakdown_revenue", str(env.ids["Acme"]))
        assert ceom.add_category(con, "revenue", "birch", NOW) == env.ids["Birch"]
        assert ceom.breakdown_ids(con, "revenue") == [env.ids["Acme"], env.ids["Birch"]]
