"""Sign-in keeps where you were going: next= through RequireRole, the login
form, passkeys and Slack links; htmx bounces navigate instead of swapping a
login page into a cell; the login banner comes from fixed codes; and the
Account page's reminder pause."""
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app import db as dbm
from app import weeks as wk
from app.auth import create_magic_link, hash_password

PW = "a-fine-password-123"
NR = {"follow_redirects": False}


def due_week():
    return wk.last_closed_week(datetime.now(timezone.utc)).isoformat()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    from app.main import app

    start = (wk.parse_week(due_week()) - timedelta(days=28)).isoformat()
    with dbm.get_db() as con:
        dbm.init_db(con)
        con.execute("INSERT INTO sections (id, name, sort_order) VALUES (1,'S',0)")
        for uid, email, role in ((1, "boss@x.co", "admin"), (2, "ed@x.co", "editor"),
                                 (3, "vi@x.co", "viewer")):
            con.execute(
                """INSERT INTO users (id, email, password_hash, display_name, role,
                                      must_change_password) VALUES (?,?,?,?,?,0)""",
                (uid, email, hash_password(PW), email.split("@")[0], role))
        for mid, dri, name in ((1, 1, "Proposals sent"), (2, 2, "Calls booked")):
            con.execute("""INSERT INTO metrics (id, section_id, name, metric_type,
                                                rollup, start_week, dri_user_id)
                           VALUES (?, 1, ?, 'numeric', 'sum', ?, ?)""",
                        (mid, name, start, dri))
    yield app


def login(c, email="ed@x.co", **extra):
    return c.post("/login", data={"email": email, "password": PW, **extra}, **NR)


def q(loc):
    u = urlparse(loc)
    return u.path, {k: v[0] for k, v in parse_qs(u.query).items()}


# ------------------------------------------------------------------ next=
def test_an_unauthenticated_page_carries_next_to_the_login_form(env):
    c = TestClient(env)
    r = c.get("/m/2?year=2026&quarter=4", **NR)
    path, params = q(r.headers["location"])
    assert path == "/login" and params == {"next": "/m/2?year=2026&quarter=4"}
    page = c.get(r.headers["location"]).text
    assert 'name="next" value="/m/2?year=2026&amp;quarter=4"' in page


def test_password_login_goes_to_next(env):
    r = login(TestClient(env), next="/m/2")
    assert r.headers["location"] == "/m/2"


@pytest.mark.parametrize("bad", ["//evil.example/x", "https://evil.example/",
                                 "/\\evil.example", "/login", "javascript:alert(1)"])
def test_next_is_local_paths_only(env, bad):
    r = login(TestClient(env), next=bad)
    assert r.headers["location"] in ("/", "/checkin")


def test_a_forced_password_change_beats_next(env):
    with dbm.get_db() as con:
        con.execute("UPDATE users SET must_change_password = 1 WHERE id = 2")
    assert login(TestClient(env), next="/m/2").headers["location"] == "/account"


def test_a_failed_login_keeps_next(env):
    r = TestClient(env).post("/login", data={"email": "ed@x.co", "password": "nope",
                                             "next": "/m/2"})
    assert 'name="next" value="/m/2"' in r.text


# ------------------------------------------------------------------ htmx
def test_htmx_with_no_session_gets_hx_redirect_to_the_page(env):
    r = TestClient(env).get("/quick/2", headers={
        "HX-Request": "true", "HX-Current-URL": "http://testserver/?view=key"}, **NR)
    assert r.status_code == 401
    path, params = q(r.headers["HX-Redirect"])
    assert path == "/login"
    assert params == {"why": "expired", "next": "/?view=key"}


def test_htmx_post_with_no_session_too(env):
    r = TestClient(env).post(f"/checkin/2/{due_week()}", data={"value": "3"}, headers={
        "HX-Request": "true", "HX-Current-URL": "http://testserver/checkin"}, **NR)
    assert r.status_code == 401
    assert q(r.headers["HX-Redirect"])[1]["next"] == "/checkin"


def test_a_limited_htmx_bounce_names_the_page_not_the_fragment(env):
    with dbm.get_db() as con:
        token = create_magic_link(con, 2)
    c = TestClient(env)
    c.get("/checkin", params={"t": token})
    r = c.get("/quick/1", headers={"HX-Request": "true",
                                   "HX-Current-URL": "http://testserver/"}, **NR)
    path, params = q(r.headers["HX-Redirect"])
    assert params == {"why": "full", "next": "/"}


# ------------------------------------------------------------------ banners
def test_banners_come_from_fixed_codes(env):
    c = TestClient(env)
    assert "That link is too old." in c.get("/login?why=expired").text
    assert "only opens your own numbers" in c.get("/login?why=full").text
    page = c.get("/login?why=<script>x</script>").text
    assert "<script>x" not in page and "&lt;script&gt;x" not in page


def test_a_stranger_is_never_told_a_metric_name(env):
    page = TestClient(env).get("/login?next=/m/1").text
    assert "Sign in to keep going." in page
    assert "Proposals sent" not in page


def test_someone_whose_session_lapsed_sees_the_metric_name(env):
    c = TestClient(env)
    login(c)
    with dbm.get_db() as con:
        con.execute("UPDATE sessions SET expires_at = '2000-01-01'")
    r = c.get("/m/1", follow_redirects=True)
    assert r.url.path == "/login"
    assert "Sign in to see Proposals sent" in r.text
    assert "Sign in to see Calls booked" in c.get(
        f"/login?next=/131/2/{due_week()}").text


# --------------------------------------------------------- Slack link + next
def test_a_red_dm_link_signs_in_and_lands_on_the_metric(env):
    with dbm.get_db() as con:
        token = create_magic_link(con, 2)
    c = TestClient(env)
    r = c.get("/checkin", params={"t": token, "next": "/m/2"}, **NR)
    assert r.headers["location"] == "/m/2"
    assert c.get("/m/2", **NR).status_code == 200
    with dbm.get_db() as con:
        assert con.execute("SELECT scope FROM sessions").fetchone()[0] == "checkin"


@pytest.mark.parametrize("bad", ["/admin/settings", "//evil.example", "/m/2x",
                                 "https://evil.example/m/2"])
def test_a_link_only_goes_to_pages_a_link_session_can_open(env, bad):
    with dbm.get_db() as con:
        token = create_magic_link(con, 2)
    r = TestClient(env).get("/checkin", params={"t": token, "next": bad}, **NR)
    assert r.headers["location"] == "/checkin"


def test_already_signed_in_a_link_just_goes_there(env):
    c = TestClient(env)
    login(c)
    r = c.get("/checkin", params={"t": "anything", "next": "/m/2"}, **NR)
    assert r.headers["location"] == "/m/2"


# -------------------------------------------------- password: saved + onward
def test_password_change_says_saved_and_goes_to_my_numbers(env):
    c = TestClient(env)
    login(c)
    r = c.post("/account/password", data={"current": PW, "new": "z" * 20}, **NR)
    assert r.headers["location"] == "/checkin"   # Calls booked is missing
    page = c.get("/checkin").text
    assert "Password saved." in page
    assert "Password saved." not in c.get("/checkin").text, "shown once"


def test_password_change_goes_to_the_board_when_nothing_is_missing(env):
    c = TestClient(env)
    login(c, email="vi@x.co")
    r = c.post("/account/password", data={"current": PW, "new": "z" * 20}, **NR)
    assert r.headers["location"] == "/"


# ------------------------------------------------------------ reminder pause
def today():
    return datetime.now(wk.BUSINESS_TZ).date()


def paused_until(uid=2):
    with dbm.get_db() as con:
        return con.execute("SELECT reminders_paused_until FROM users WHERE id=?",
                           (uid,)).fetchone()[0]


def test_pause_this_week_resumes_next_monday(env):
    c = TestClient(env)
    login(c)
    c.post("/account/reminders", data={"pause": "week"})
    until = date.fromisoformat(paused_until())
    assert until.weekday() == 0 and 0 < (until - today()).days <= 7
    page = c.get("/account").text
    assert f"Paused until {until.strftime('%a %b %-d')}." in page
    assert "Turn my reminders back on" in page
    c.post("/account/reminders", data={"pause": "off"})
    assert paused_until() is None


def test_pause_until_a_date(env):
    c = TestClient(env)
    login(c)
    assert 'type="date"' in c.get("/account?pick=date").text
    d = (today() + timedelta(days=10)).isoformat()
    c.post("/account/reminders", data={"pause": "date", "until": d})
    assert paused_until() == d
    for bad in (today().isoformat(), "2099-01-01", "soon"):
        r = c.post("/account/reminders", data={"pause": "date", "until": bad})
        assert r.status_code == 200 and "Pick a day after today" in r.text
    assert paused_until() == d


def test_view_as_cannot_pause_someone_elses_reminders(env):
    c = TestClient(env)
    login(c, email="boss@x.co")
    c.post("/admin/users/2/impersonate")
    assert 'value="week"' not in c.get("/account").text
    assert c.post("/account/reminders", data={"pause": "week"}).status_code == 403
    assert paused_until() is None


def test_the_account_page_drops_the_role_and_uses_plain_words(env):
    c = TestClient(env)
    login(c)
    page = c.get("/account").text
    assert "My reminders" in page and "Where" in page and "Slack" in page
    assert "Sign in with Face ID or fingerprint" in page
    assert "editor" not in page.lower().replace("ed@x.co", "")
