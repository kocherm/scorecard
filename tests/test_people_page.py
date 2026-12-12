"""Admin > People (was Users): add someone with their Slack ID so reminders
work from day one, say what to do next, and let an admin open the CEO metrics
page to one person while it is admins-only."""
import pytest
from fastapi.testclient import TestClient

from app import auth, features
from app import db as dbm


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    from app.main import app
    with dbm.get_db() as con:
        dbm.init_db(con)
        con.execute("""INSERT INTO users (id, email, password_hash, display_name, role)
                       VALUES (1,'b@x.co','x','Boss','admin'), (2,'m@x.co','x','Mo','editor')""")
        sess = auth.create_session(con, 1)
    c = TestClient(app)
    c.cookies.set(auth.SESSION_COOKIE, sess)
    return c


def user(uid):
    with dbm.get_db() as con:
        return con.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()


def test_page_is_people_with_roles_in_plain_words(env):
    body = env.get("/admin/users").text
    assert "<h1>People</h1>" in body
    for label in ("Can change setup", "Can enter numbers", "Can only look"):
        assert label in body
    assert "Add a person" in body


def test_add_a_person_with_their_slack_id(env):
    r = env.post("/admin/users", data={"display_name": "Ann", "email": "ann@x.co",
                                       "role": "editor", "slack_member_id": " U0ANN123 "})
    assert r.status_code == 200
    assert "Next: give them numbers to own." in r.text
    with dbm.get_db() as con:
        ann = con.execute("SELECT * FROM users WHERE email='ann@x.co'").fetchone()
    assert ann["slack_member_id"] == "U0ANN123"


def test_a_bad_slack_id_adds_nobody(env):
    r = env.post("/admin/users", data={"display_name": "Ann", "email": "ann@x.co",
                                       "role": "editor", "slack_member_id": "ann"})
    assert "does not look like a Slack member ID" in r.text
    with dbm.get_db() as con:
        assert con.execute("SELECT 1 FROM users WHERE email='ann@x.co'").fetchone() is None


def test_match_button_shows_when_slack_can_answer(env):
    with dbm.get_db() as con:
        dbm.set_setting(con, "slack_bot_token", "xoxb-t")
    r = env.post("/admin/users", data={"display_name": "Ann", "email": "ann@x.co",
                                       "role": "editor"})
    assert 'action="/admin/status/match-ids"' in r.text


def test_can_see_ceo_checkbox_only_while_admins_only(env):
    body = env.get("/admin/users").text
    assert 'action="/admin/users/2/ceo"' in body
    # An admin always can: shown ticked and locked, never a form.
    assert 'action="/admin/users/1/ceo"' not in body
    r = env.post("/admin/users/2/ceo", data={"can_see_ceo": "1"}, follow_redirects=False)
    assert r.headers["location"] == "/admin/users?open=2&done=ceo#usr-2"
    assert user(2)["can_see_ceo"] == 1
    with dbm.get_db() as con:
        assert features.can_see_ceo(con, user(2))
    env.post("/admin/users/2/ceo", data={})
    assert user(2)["can_see_ceo"] == 0
    with dbm.get_db() as con:
        dbm.set_setting(con, features.CEO_VIS_KEY, "everyone")
    assert 'action="/admin/users/2/ceo"' not in env.get("/admin/users").text


@pytest.mark.parametrize("path,data,done", [
    ("/admin/users/2/notify", {"notify_channel": "slack", "address": "U0MO"}, "notify"),
    ("/admin/users/2/role", {"role": "viewer"}, "role"),
    ("/admin/users/2/toggle", {}, "active"),
])
def test_drawer_saves_reopen_the_drawer_with_a_message(env, path, data, done):
    r = env.post(path, data=data, follow_redirects=False)
    assert r.headers["location"] == f"/admin/users?open=2&done={done}#usr-2"
    body = env.get(f"/admin/users?open=2&done={done}").text
    drawer = body.split('id="usr-2"')[1].split("</tr>")[0]
    assert "hidden" not in drawer.split(">")[0]
    assert 'class="usr-saved' in drawer


def test_unknown_role_is_refused(env):
    assert env.post("/admin/users/2/role", data={"role": "owner"}).status_code == 422


def test_deactivate_and_reset_ask_first(env):
    drawer = env.get("/admin/users").text.split('id="usr-2"')[1].split("</tr>")[0]
    assert 'data-confirm="Reset Mo&#39;s password?' in drawer or \
        "data-confirm=\"Reset Mo's password?" in drawer
    assert 'data-confirm="Deactivate Mo?' in drawer
