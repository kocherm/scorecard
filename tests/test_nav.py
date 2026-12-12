"""Top-level navigation: three labelled destinations grouped by cadence, with
the seven admin screens one level down. Guards the regression that made it a
route table - nine unlabelled glyphs, seven of them quarterly."""
import pytest
from fastapi.testclient import TestClient

from app import db as dbm
from app.auth import hash_password

PW = "a-fine-password-123"

# The subnav, in how-often order. Activity and API keys are reached from
# Settings > Connections, so they are admin pages but not subnav items.
SUBNAV_HREFS = ["/admin/metrics", "/admin/users", "/admin/targets",
                "/admin/settings", "/admin/status"]
ADMIN_HREFS = SUBNAV_HREFS + ["/admin/activity", "/admin/tokens"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    from app.main import app
    with dbm.get_db() as con:
        dbm.init_db(con)
        for uid, email, name, role in ((1, "b@x.co", "Boss", "admin"),
                                       (2, "e@x.co", "Eddie", "editor"),
                                       (3, "v@x.co", "Val", "viewer")):
            con.execute(
                """INSERT INTO users (id, email, password_hash, display_name, role,
                                      must_change_password) VALUES (?,?,?,?,?,0)""",
                (uid, email, hash_password(PW), name, role))
    return TestClient(app)


def login(client, email):
    client.post("/login", data={"email": email, "password": PW})
    return client


def test_rail_holds_four_destinations_not_nine(env):
    body = login(env, "b@x.co").get("/").text
    rail = body.split('<aside class="sidenav">')[1].split("</aside>")[0]
    # Board, My numbers, CEO metrics, Admin, More (phone only), account,
    # sign out
    assert rail.count('class="nav-item') == 7
    for label in ("Board", "CEO metrics", "My numbers", "Admin", "More"):
        assert f"<span>{label}</span>" in rail
    # Every admin screen is behind the single Admin entry, not in the rail.
    for href in ADMIN_HREFS:
        assert href not in rail


def test_admin_lands_on_settings_while_something_is_broken(env):
    """A fresh instance has its messages switched off, which is blocked: Admin
    opens on Settings, whose Needs-fixing strip lists it."""
    r = login(env, "b@x.co").get("/admin", follow_redirects=False)
    assert r.headers["location"] == "/admin/settings"


def test_admin_lands_on_metrics_when_nothing_is_broken(env, monkeypatch):
    from app import readiness
    monkeypatch.setattr(readiness, "needs_fixing", lambda con, now: [])
    r = login(env, "b@x.co").get("/admin", follow_redirects=False)
    assert r.headers["location"] == "/admin/metrics"


def test_admin_screens_carry_their_own_second_level_nav(env):
    body = login(env, "b@x.co").get("/admin/targets").text
    sub = body.split('<nav class="subnav"')[1].split("</nav>")[0]
    for href in SUBNAV_HREFS:
        assert href in sub
    assert 'class="on"' in sub                      # the current page is marked


def test_non_admin_screens_have_no_subnav(env):
    assert 'class="subnav"' not in login(env, "b@x.co").get("/").text


def test_editors_and_viewers_see_only_what_they_can_use(env):
    ed = login(env, "e@x.co").get("/").text
    assert "<span>My numbers</span>" in ed and "<span>Admin</span>" not in ed
    env.post("/logout")
    vi = login(env, "v@x.co").get("/").text
    assert "<span>My numbers</span>" not in vi and "<span>Admin</span>" not in vi


# ---------------------------------------------------------------- UX rework
def test_logo_goes_to_the_board_and_the_nav_is_labelled(env):
    body = login(env, "e@x.co").get("/checkin").text
    rail = body.split('<aside class="sidenav">')[1].split("</aside>")[0]
    assert '<a class="logo" href="/"' in rail
    assert '<nav aria-label="Main">' in rail
    assert 'aria-current="page"' in rail          # My numbers is marked


def test_ceo_metrics_only_for_those_allowed(env):
    ed = login(env, "e@x.co")
    assert "<span>CEO metrics</span>" not in ed.get("/").text
    assert ed.get("/ceo").status_code == 404      # refused, not just hidden
    env.post("/logout")
    with dbm.get_db() as con:
        con.execute("UPDATE users SET can_see_ceo = 1 WHERE id = 2")
    ed = login(env, "e@x.co")
    assert "<span>CEO metrics</span>" in ed.get("/").text
    assert ed.get("/ceo").status_code == 200
    env.post("/logout")
    boss = login(env, "b@x.co")
    assert "<span>CEO metrics</span>" in boss.get("/").text


def test_ceo_metrics_for_everyone_when_the_setting_says_so(env):
    with dbm.get_db() as con:
        dbm.set_setting(con, "ceo_visibility", "everyone")
    vi = login(env, "v@x.co")
    assert "<span>CEO metrics</span>" in vi.get("/").text
    assert vi.get("/ceo").status_code == 200


def test_phone_more_sheet_holds_the_rest(env):
    body = login(env, "b@x.co").get("/").text
    sheet = body.split('<dialog id="more-sheet"')[1].split("</dialog>")[0]
    for href in ('href="/ceo"', 'href="/admin"', 'href="/account"', 'action="/logout"'):
        assert href in sheet
    env.post("/logout")
    vi = login(env, "v@x.co").get("/").text
    sheet = vi.split('<dialog id="more-sheet"')[1].split("</dialog>")[0]
    assert 'href="/admin"' not in sheet and 'href="/ceo"' not in sheet
    assert 'href="/account"' in sheet


def test_my_numbers_badge_is_always_swappable_by_id(env):
    """Out-of-band saves elsewhere replace it by id, so it must exist even at
    zero - hidden, not missing."""
    body = login(env, "e@x.co").get("/").text
    assert 'id="nav-badge-mynumbers"' in body
    assert body.count('id="nav-badge-mynumbers"') == 1
    assert 'class="nav-badge nav-badge-mynumbers" id="nav-badge-mynumbers" hidden>' in body
