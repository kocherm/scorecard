"""Admin > Metrics: every action lands back ON its row and says what happened
there. Each arrow, star or archive used to reload at the top of a 2,500px
page, and a new metric said "its first colour is due this week" when it had
no goal and so no colour at all."""
import pytest
from fastapi.testclient import TestClient

from app import db as dbm
from app import auth


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    from app.main import app
    with dbm.get_db() as con:
        dbm.init_db(con)
        con.execute("""INSERT INTO users (id, email, password_hash, display_name, role)
                       VALUES (1,'b@x.co','x','Boss','admin'), (2,'m@x.co','x','Mo','editor')""")
        con.execute("INSERT INTO sections (id, name, sort_order) VALUES (1, 'Sales', 1)")
        for mid, name in ((1, "Calls"), (2, "Demos")):
            con.execute("""INSERT INTO metrics (id, section_id, name, metric_type, rollup,
                                                direction, dri_user_id, start_week, sort_order)
                           VALUES (?,1,?,'numeric','sum','up',2,'2026-01-05',?)""",
                        (mid, name, mid))
        sess = auth.create_session(con, 1)
    c = TestClient(app)
    c.cookies.set(auth.SESSION_COOKIE, sess)
    return c


def loc(r):
    assert r.status_code == 303
    return r.headers["location"]


@pytest.mark.parametrize("path,data,done", [
    ("/admin/metrics/2/move", {"dir": "up"}, "up"),
    ("/admin/metrics/1/move", {"dir": "down"}, "down"),
    ("/admin/metrics/1/key", {}, "starred"),
    ("/admin/metrics/1/archive", {}, "archived"),
])
def test_actions_land_on_their_row(env, path, data, done):
    mid = path.split("/")[3]
    assert loc(env.post(path, data=data, follow_redirects=False)) == \
        f"/admin/metrics?done={done}&m={mid}#met-{mid}"


def test_the_row_says_what_happened(env):
    env.post("/admin/metrics/1/key")
    body = env.get("/admin/metrics?done=starred&m=1").text
    row = body.split('id="met-1"')[1].split("</tr>")[0]
    assert "Starred. It is a key number now." in row


def test_archive_offers_undo_on_the_spot(env):
    env.post("/admin/metrics/1/archive")
    body = env.get("/admin/metrics?done=archived&m=1").text
    undo = body.split('id="met-1"')[1].split("</div>")[0]
    assert "is archived" in undo and 'action="/admin/metrics/1/unarchive"' in undo
    assert loc(env.post("/admin/metrics/1/unarchive", follow_redirects=False)) == \
        "/admin/metrics?done=restored&m=1#met-1"
    with dbm.get_db() as con:
        assert con.execute("SELECT archived_at FROM metrics WHERE id=1").fetchone()[0] is None


def test_new_metric_lands_on_its_row_and_points_at_its_goal(env):
    r = env.post("/admin/metrics", data={"section_id": "1", "name": "Proposals",
                                         "metric_type": "numeric", "dri_user_id": "1"},
                 follow_redirects=False)
    with dbm.get_db() as con:
        mid = con.execute("SELECT id FROM metrics WHERE name='Proposals'").fetchone()[0]
    assert loc(r) == f"/admin/metrics?done=added&m={mid}#met-{mid}"
    row = env.get(f"/admin/metrics?done=added&m={mid}").text.split(f'id="met-{mid}"')[1]
    row = row.split("</tr>")[0]
    assert "It has no goal yet, so it shows no colour." in row
    assert f'href="/admin/targets#tg-{mid}">Set its goal' in row
    assert "first colour is due" not in row


def test_new_metric_form_defaults_the_owner_to_you_and_steals_no_focus(env):
    body = env.get("/admin/metrics").text
    form = body.split('action="/admin/metrics" class="met-form"')[1].split("</form>")[0]
    assert '<option value="1" selected>Boss</option>' in form
    assert "autofocus" not in form
    assert "DRI" not in form


def test_hiding_a_section_says_so_on_the_section(env):
    assert loc(env.post("/admin/sections/1/toggle", follow_redirects=False)) == \
        "/admin/metrics?done=hidden&sec=1#sec-1"
    assert "Section hidden." in env.get("/admin/metrics?done=hidden&sec=1").text


def test_edit_page_is_owner_first_with_the_rest_folded(env):
    body = env.get("/admin/metrics/1").text
    assert ">Owner</label>" in body and ">DRI<" not in body
    more = body.split("<summary>More settings</summary>")[1].split("</details>")[0]
    for field in ('name="metric_type"', 'name="rollup"', 'name="unit"',
                  'name="direction"', 'name="start_week"'):
        assert field in more
    assert 'type="hidden" name="sort_order"' in body and "Sort order" not in body
    assert 'action="/admin/metrics/1/archive"' in body
    assert 'href="/admin/targets#tg-1">Goals for this metric' in body


def test_edit_save_returns_to_the_row(env):
    r = env.post("/admin/metrics/1", data={"section_id": "1", "name": "Calls made",
                                           "metric_type": "numeric", "rollup": "sum",
                                           "direction": "up", "dri_user_id": "2",
                                           "start_week": "2026-01-05", "sort_order": "1"},
                 follow_redirects=False)
    assert loc(r) == "/admin/metrics?done=saved&m=1#met-1"
