"""Settings as one page: switches that save on tap, a Needs-fixing strip whose
every Fix lands on the right row, and Screenshot mode that cannot be left on.

The old page had three tabs, and 7 of the Status page's 14 fix links opened a
tab that did not hold the setting. These tests hold the fix links and the
rendered anchors together."""
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import auth, features, readiness
from app import db as dbm

NOW = datetime.now(timezone.utc)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(readiness, "_slack_call",
                        lambda *a, **kw: (False, {"error": "invalid_auth"}))
    from app.main import app
    with dbm.get_db() as con:
        dbm.init_db(con)
        con.execute("INSERT INTO sections (id, name, sort_order) VALUES (1,'Sales',0)")
        con.execute("""INSERT INTO users (id, email, password_hash, display_name, role)
                       VALUES (1,'a@example.com','x','Ada','admin')""")
        con.execute("""INSERT INTO users (id, email, password_hash, display_name,
                                          role, slack_member_id)
                       VALUES (2,'b@example.com','x','Bo','editor', NULL)""")
        con.execute("""INSERT INTO metrics (id, section_id, name, metric_type, rollup,
                                            start_week, dri_user_id)
                       VALUES (1, 1, 'Calls', 'numeric', 'sum', '2026-01-05', 2)""")
        dbm.set_setting(con, "display_token", "tv-token")
        admin = auth.create_session(con, 1)
        staff = auth.create_session(con, 2)
    c = TestClient(app)
    c.cookies.set(auth.SESSION_COOKIE, admin)
    c.staff_session = staff
    return c


def setting(key):
    with dbm.get_db() as con:
        return dbm.get_setting(con, key)


HX = {"HX-Request": "true"}


# ------------------------------------------------------------ fix links land
def _all_checks():
    with dbm.get_db() as con:
        return readiness.local_checks(con, NOW) + readiness.network_checks(con, NOW)


def test_every_settings_fix_link_lands_on_a_rendered_row(env):
    page = env.get("/admin/settings").text
    urls = {c.fix_url for c in _all_checks() if c.fix_url}
    settings_urls = [u for u in urls if u.startswith("/admin/settings")]
    assert settings_urls, "some checks must be fixed on Settings"
    for url in settings_urls:
        anchor = url.split("#", 1)[1]
        assert f'id="{anchor}"' in page, url


def test_switch_fixes_point_at_the_switch_not_the_slack_form(env):
    by_key = {c.key: c for c in _all_checks()}
    assert by_key["alerts_enabled"].fix_url == "/admin/settings#late-list"
    assert by_key["public_base_url"].fix_url == "/admin/settings#public-url"
    assert by_key["display_token"].fix_url == "/admin/settings#tv-display"
    assert by_key["slack_credentials"].fix_url == "/admin/settings#slack"


def test_a_problem_on_a_person_opens_their_drawer(env):
    env.post("/admin/settings/slack", data={"slack_bot_token": "xoxb-t"})
    strip = None
    with dbm.get_db() as con:
        strip = readiness.needs_fixing(con, NOW)
    bo = [f for f in strip if f["text"].startswith("Bo ")]
    assert bo and bo[0]["text"] == "Bo has no Slack ID, so gets no reminders."
    assert bo[0]["url"] == "/admin/users?open=2#usr-2"
    users = env.get(bo[0]["url"]).text
    assert 'id="usr-2"' in users
    drawer = users.split('id="usr-2"')[1][:20]
    assert "hidden" not in drawer, "the drawer opens on arrival"


def test_status_fix_buttons_use_the_same_links(env):
    page = env.get("/admin/status").text
    assert 'href="/admin/settings#late-list">Fix</a>' in page
    assert 'href="/admin/settings#slack">Fix</a>' in page


def test_the_strip_and_its_all_clear(env, monkeypatch):
    page = env.get("/admin/settings").text
    assert "Needs fixing (" in page
    assert "Messages are switched off, so Scorecard sends nothing." in page
    assert 'href="/admin/settings#late-list">Fix</a>' in page
    monkeypatch.setattr(readiness, "needs_fixing", lambda con, now: [])
    page = env.get("/admin/settings").text
    assert "Needs fixing (" not in page and "Everything is working." in page


def test_status_sorts_needs_fixing_first_and_folds_what_works(env):
    env.post("/admin/settings/switch/alerts", data={"on": "1"})
    page = env.get("/admin/status").text
    config = page.split('id="config"')[1].split('id="verify"')[0]
    chips = re.findall(r'<span class="chip \w+">([^<]+)</span>', config.split("<details")[0])
    order = {"Needs fixing": 0, "Check": 1, "Not checked": 2}
    assert chips == sorted(chips, key=order.get), chips
    assert "things working</summary>" in config or "thing working</summary>" in config
    assert "Not used (" in config
    for word in ("BLOCKED", "WARN", ">OK<"):
        assert word not in config


# --------------------------------------------------------------- switches
@pytest.mark.parametrize("name,key", [("nudges", "nudges_enabled"),
                                      ("alerts", "alerts_enabled"),
                                      ("screensaver", "screensaver_enabled"),
                                      ("oto", features.OTO_KEY)])
def test_a_switch_saves_an_explicit_value(env, name, key):
    for _ in range(2):   # a double tap must not undo itself
        env.post(f"/admin/settings/switch/{name}", data={"on": "1"})
        assert setting(key) == "1"
    env.post(f"/admin/settings/switch/{name}", data={})
    assert setting(key) == "0"


def test_htmx_switch_returns_its_rows_with_saved(env):
    r = env.post("/admin/settings/switch/alerts", data={"on": "1", "row": "red-alert"},
                 headers=HX)
    assert r.status_code == 200
    # One setting, two rows (late list and red alert), plus the Monday row
    # that warns while it is off: all three come back, each by id.
    for row in ("red-alert", "late-list", "nudges"):
        assert f'id="{row}"' in r.text
    assert r.text.count('hx-swap-oob="true"') == 3
    assert r.text.count(">Saved<") == 1, "Saved sits by the switch you touched"
    assert "<!doctype" not in r.text.lower(), "a fragment, not a page"


def test_monday_reminders_say_when_nothing_will_send(env):
    env.post("/admin/settings/switch/nudges", data={"on": "1"})
    assert "Not sending: messages are off." in env.get("/admin/settings").text
    env.post("/admin/settings/switch/alerts", data={"on": "1"})
    assert "Not sending: messages are off." not in env.get("/admin/settings").text


def test_unknown_switch_is_404(env):
    assert env.post("/admin/settings/switch/everything", data={"on": "1"}).status_code == 404


def test_oto_switch_drives_the_feature(env):
    with dbm.get_db() as con:
        assert not features.oto_enabled(con)
    env.post("/admin/settings/switch/oto", data={"on": "1"})
    with dbm.get_db() as con:
        assert features.oto_enabled(con)


def test_ceo_visibility_saves_and_refuses_nonsense(env):
    r = env.post("/admin/settings/ceo-visibility", data={"ceo_visibility": "everyone"},
                 headers=HX)
    assert r.status_code == 200 and 'id="ceo-visibility"' in r.text
    assert setting(features.CEO_VIS_KEY) == "everyone"
    assert env.post("/admin/settings/ceo-visibility",
                    data={"ceo_visibility": "world"}).status_code == 422


def test_tv_views_save_in_place(env):
    r = env.post("/admin/settings/tv-views", data={"views": ["board", "act"],
                                                   "rotate_seconds": "30"}, headers=HX)
    assert r.status_code == 200 and 'id="tv-views"' in r.text and ">Saved<" in r.text
    assert setting("display_views") == "board,act"


def test_non_admin_cannot_flip_a_switch(env):
    env.cookies.set(auth.SESSION_COOKIE, env.staff_session)
    r = env.post("/admin/settings/switch/alerts", data={"on": "1"}, follow_redirects=False)
    assert r.status_code in (303, 401, 403)
    assert setting("alerts_enabled") is None


# ---------------------------------------------------------- test reminder
def test_test_reminder_says_why_it_was_not_sent(env):
    r = env.post("/admin/settings/nudge-test", headers=HX)
    assert "Not sent: you have no Slack ID. Add it in People" in r.text
    assert 'href="/admin/users?open=1#usr-1"' in r.text
    r = env.post("/admin/settings/nudge-test", follow_redirects=False)
    assert r.headers["location"] == "/admin/settings?test=noid#test-reminder"
    assert "Saved" not in env.get("/admin/settings?test=noid").text.split('id="test-reminder"')[1][:900]


def test_test_reminder_reports_a_real_send(env, monkeypatch):
    from app import alerts
    with dbm.get_db() as con:
        con.execute("UPDATE users SET slack_member_id = 'U1' WHERE id = 1")
        dbm.set_setting(con, "slack_bot_token", "xoxb-t")
    monkeypatch.setattr(alerts, "compose_and_send_nudge", lambda *a, **k: False)
    monkeypatch.setattr(alerts, "send_direct", lambda *a, **k: True)
    r = env.post("/admin/settings/nudge-test", headers=HX)
    assert "Sent to you in Slack just now" in r.text
    monkeypatch.setattr(alerts, "send_direct", lambda *a, **k: False)
    r = env.post("/admin/settings/nudge-test", headers=HX)
    assert "Not sent: Slack did not take it." in r.text


# ---------------------------------------------------------- screenshot mode
def test_screenshot_mode_turns_on_until_midnight(env):
    env.post("/admin/settings/switch/screenshot", data={"on": "1"})
    assert setting(features.DEMO_KEY) == "1"
    until = datetime.fromisoformat(setting(features.DEMO_UNTIL_KEY))
    assert until > NOW and until - NOW <= timedelta(days=1, hours=1)
    with dbm.get_db() as con:
        assert features.screenshot_mode_on(con, NOW)
        assert not features.screenshot_mode_on(con, until + timedelta(seconds=1))


def test_screenshot_mode_past_midnight_reads_off_everywhere(env):
    with dbm.get_db() as con:
        dbm.set_setting(con, features.DEMO_KEY, "1")
        dbm.set_setting(con, features.DEMO_UNTIL_KEY,
                        (NOW - timedelta(minutes=1)).isoformat())
    page = env.get("/admin/settings").text
    assert "Screenshot mode is on" not in page
    assert "Turn on Screenshot mode" in page
    # The board reads the real database again, not the pretend company.
    assert "Calls" in env.get("/").text


def test_banner_shows_on_every_page_while_on(env):
    env.post("/admin/settings/switch/screenshot", data={"on": "1"})
    for path in ("/", "/admin/metrics", "/admin/settings", "/account"):
        body = env.get(path).text
        assert "Screenshot mode is on:" in body, path
        assert "Turn off now" in body, path
    env.cookies.set(auth.SESSION_COOKIE, env.staff_session)
    body = env.get("/account").text
    assert "Screenshot mode is on:" in body
    assert "Your numbers still save for real." in body
    assert "Turn off now" not in body


def test_turn_off_now_returns_to_the_page(env):
    env.post("/admin/settings/switch/screenshot", data={"on": "1"})
    r = env.post("/admin/settings/switch/screenshot",
                 data={"on": "0", "next": "/admin/metrics"}, follow_redirects=False)
    assert r.headers["location"] == "/admin/metrics"
    assert setting(features.DEMO_KEY) == "0"
    r = env.post("/admin/settings/switch/screenshot",
                 data={"on": "0", "next": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/admin/settings?saved=screenshot#screenshot"


def test_turning_on_asks_first(env):
    page = env.get("/admin/settings").text
    # The page button only opens the dialog; the POST lives inside it.
    assert 'data-open="shot-confirm"' in page
    dialog = page.split('id="shot-confirm"')[1].split("</dialog>")[0]
    assert "Turn on Screenshot mode?" in dialog and 'name="on" value="1"' in dialog
