"""The board after the UX rework: who may change what, the "Needs you"
cards, the Out tag, and the plain words a phone shows."""
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import auth
from app import db as dbm
from app import grid as gridm
from app import weeks as wk
from app.auth import hash_password

PW = "a-fine-password-123"


def now():
    return datetime.now(timezone.utc)


def due():
    return wk.last_closed_week(now())


def squash(html: str) -> str:
    return " ".join(html.split())


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Riley owns metrics 1-4 (none in for last week), Alex owns 5 (red),
    Morgan owns 6 (not in) and has paused reminders."""
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    from app.main import app
    start = (due() - timedelta(days=28)).isoformat()
    with dbm.get_db() as con:
        dbm.init_db(con)
        from migrate import ux_simplify
        list(ux_simplify.migrate(con))
        con.execute("INSERT INTO sections (id, name, sort_order) VALUES (1,'Sales',0)")
        for uid, email, name, role in ((1, "alex@x.co", "Alex Rivera", "admin"),
                                       (2, "riley@x.co", "Riley Chen", "editor"),
                                       (3, "morgan@x.co", "Morgan Diaz", "editor"),
                                       (4, "val@x.co", "Val Viewer", "viewer")):
            con.execute(
                """INSERT INTO users (id, email, password_hash, display_name, role,
                                      must_change_password) VALUES (?,?,?,?,?,0)""",
                (uid, email, hash_password(PW), name, role))
        con.execute("UPDATE users SET reminders_paused_until = ? WHERE id = 3",
                    ((date.today() + timedelta(days=10)).isoformat(),))
        owners = {1: 2, 2: 2, 3: 2, 4: 2, 5: 1, 6: 3}
        for mid, dri in owners.items():
            con.execute(
                """INSERT INTO metrics (id, section_id, name, metric_type, rollup,
                                        start_week, dri_user_id)
                   VALUES (?,1,?,'numeric','sum',?,?)""", (mid, f"Metric {mid}", start, dri))
            w = due() - timedelta(days=28)
            while w <= wk.current_week(now()):
                y, q = wk.quarter_of(w)
                con.execute("""INSERT OR IGNORE INTO targets (metric_id, year, quarter,
                               baseline_value, stretch_value) VALUES (?,?,?,10,10)""",
                            (mid, y, q))
                w += timedelta(days=7)
        dbm.upsert_entry(con, 5, due(), value_numeric=1.0, source="manual", user_id=1)
    return app


def client_for(app, uid, scope="full"):
    with dbm.get_db() as con:
        tok = auth.create_session(con, uid, scope=scope)
    c = TestClient(app)
    c.cookies.set("scorecard_session", tok)
    return c


# ------------------------------------------------------------ who may change
def test_slack_link_session_gets_pencils_only_on_its_own_rows(env):
    body = client_for(env, 2, scope="checkin").get("/").text
    assert "You’re signed in from Slack. You can change your own numbers." in body
    for mid in (1, 2, 3, 4):
        assert f'hx-get="/quick/{mid}"' in body
    for mid in (5, 6):
        assert f'hx-get="/quick/{mid}"' not in body          # no pencil
        assert f'hx-get="/quick/{mid}?week=' not in body     # no clickable cell


def test_full_session_editor_may_change_any_row(env):
    body = client_for(env, 2).get("/").text
    assert "signed in from Slack" not in body
    for mid in range(1, 7):
        assert f'hx-get="/quick/{mid}"' in body


def test_viewer_is_told_once_and_gets_no_pencils(env):
    body = client_for(env, 4).get("/").text
    assert "You can look, not change." in body
    assert 'class="mpen"' not in body and 'class="vadd' not in body


# ------------------------------------------------------------ "Needs you"
def test_own_cards_first_with_an_add_button(env):
    body = client_for(env, 2).get("/").text
    cards = body.split('id="needs-grid"')[1].split("</section>")[0]
    first = cards.split("<article")[1]
    assert "Yours" in first and "Add it" in first
    assert f'hx-get="/quick/1?week={due().isoformat()}"' in cards


def test_at_most_three_cards_then_show_more(env):
    body = client_for(env, 2).get("/").text
    cards = body.split('id="needs-grid"')[1].split("</section>")[0]
    assert cards.count("<article") == 6
    assert cards.count("data-extra hidden") == 3
    assert "Show 3 more" in body


def test_someone_elses_number_says_who_it_waits_on(env):
    body = squash(client_for(env, 1).get("/").text)
    assert "Waiting on Riley" in body
    # Morgan paused reminders: the card says so instead of waiting.
    assert "Morgan is out" in body and "Waiting on Morgan" not in body


def test_red_card_links_to_the_number_when_the_1_3_1_is_off(env):
    body = client_for(env, 2).get("/").text
    assert "See why" in body and 'href="/m/5"' in body
    assert "1-3-1" not in body


def test_paused_owner_shows_out_on_their_rows(env):
    body = client_for(env, 1).get("/").text
    row = body.split('id="mrow-6"')[1].split("</tr>")[0]
    assert 'class="out-tag"' in row and ">Out<" in row
    row1 = body.split('id="mrow-1"')[1].split("</tr>")[0]
    assert 'class="out-tag"' not in row1


def test_build_needs_orders_mine_then_red_then_name():
    vm = gridm.GridVM(weeks=[], bands=[], current_week=date(2026, 12, 7),
                      last_closed=date(2026, 11, 30), sections=[],
                      quarter_label="", summary=gridm.Summary())

    def row(mid, name, state, dri, streak=0):
        cell = gridm.Cell(week=date(2026, 11, 30), state=None, display="3" if state == "red" else "",
                          raw=3.0 if state == "red" else None, is_current=False, editable=True)
        return gridm.Row(metric_id=mid, last_state=state, is_key=False, name=name,
                         metric_type="numeric", rollup="sum", direction="up", unit=None,
                         dri_name={1: "Alex Rivera", 2: "Riley Chen"}[dri], dri_user_id=dri,
                         cells=[cell], band_subtotals=[], target_display="6",
                         actual_display="-", spark=[], red_streak=streak,
                         escalation=0, has_131=False, latest_131_week=None)
    vm.sections = [gridm.SectionVM(1, "S", "chart", rows=[
        row(1, "Zed", "pending", 2), row(2, "Amp", "red", 1, 2),
        row(3, "Bee", "stale", 1), row(4, "Cat", "red", 2, 1), row(5, "Dog", "green", 2)])]
    cards = gridm.build_needs(vm, 2, can_edit=True)
    assert [c.name for c in cards] == ["Cat", "Zed", "Amp", "Bee"]
    assert cards[0].why == "Went red last week." and cards[2].why == "Red 2 weeks in a row."
    assert cards[1].action == "add" and cards[3].action == "wait"
    assert cards[3].kind == "late" and cards[3].action_label == "Waiting on Alex"


# ------------------------------------------------------------ page furniture
def test_filters_and_the_spreadsheet_link(env):
    body = client_for(env, 2).get("/").text
    for f in ("all", "mine", "red", "key", "missing"):
        assert f'data-gf="{f}"' in body
    assert ">Key numbers<" in body and ">Not in yet<" in body
    assert "Export CSV" not in body
    assert 'href="/export.csv" download>Download spreadsheet<' in body


def test_quick_editor_reaches_every_quarter_the_board_window_touches():
    """Early January: the board still shows November and December, so the
    quick editor must reach last quarter as well as this one."""
    from app import main
    jan = datetime(2027, 1, 6, 18, 0, tzinfo=timezone.utc)
    with dbm.connect(":memory:") as con:
        dbm.init_db(con)
        qs = main._quick_quarters(con, jan)
    assert (2026, 4) in qs and (2027, 1) in qs
