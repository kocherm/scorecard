"""Saving a settings panel should land you back on that panel and say so.

The bare redirect this replaces looked identical whether or not anything was
written, which is how a public base URL got filled in, discarded by a sibling
toggle's page reload, and reported as saved."""
import pytest
from fastapi.testclient import TestClient

from app import auth
from app import db as dbm
from app import readiness
from app.main import SETTINGS_ANCHORS


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "t.db"))
    # Saving the Slack panel verifies the token against Slack. No test reaches
    # the network for that; app/readiness.py owns the verification behaviour.
    monkeypatch.setattr(readiness, "_slack_call",
                        lambda *a, **kw: (False, {"error": "invalid_auth"}))
    from app.main import app

    with dbm.get_db() as con:
        dbm.init_db(con)
        con.execute(
            """INSERT INTO users (id, email, password_hash, display_name, role)
               VALUES (1,'a@example.com','x','Admin','admin')""")
        sess = auth.create_session(con, 1)
    c = TestClient(app)
    c.cookies.set(auth.SESSION_COOKIE, sess)
    return c


def setting(key):
    with dbm.get_db() as con:
        return dbm.get_setting(con, key)


def test_save_returns_to_the_row_and_confirms(client):
    r = client.post("/admin/settings/nudges",
                    data={"public_base_url": "https://score.example.com/",
                          "nudge_preset": "mon_tue"}, follow_redirects=False)
    assert r.status_code == 303
    # Anchor so the browser lands on the row, query param so the page says so.
    # One page now, so there is no tab to carry.
    assert r.headers["location"] == "/admin/settings?saved=public-url#public-url"

    page = client.get("/admin/settings?saved=public-url").text
    assert 'id="public-url"' in page
    assert page.count(">Saved<") == 1, "only the row that was saved says so"


@pytest.mark.parametrize("path,data,anchor", [
    ("/admin/settings/nudges", {"public_base_url": "https://x.test",
                                "nudge_preset": "mon"}, "public-url"),
    ("/admin/settings/nudges", {"nudge_preset": "mon"}, "nudges"),
    ("/admin/settings/nudges-toggle", {}, "nudges"),
    ("/admin/settings/slack", {"slack_bot_token": "xoxb-t"}, "slack"),
    ("/admin/settings/alerts-toggle", {}, "late-list"),
    ("/admin/settings/display-months", {"display_months": "3"}, "display-window"),
    ("/admin/settings/goal-band", {}, "goal-band"),
    ("/admin/settings/ceo-view", {}, "ceo-view"),
    ("/admin/settings/channels", {"telegram_bot_token": "123:abc"}, "telegram"),
    ("/admin/settings/channels", {"teams_webhook_url": "https://t.example"}, "teams"),
    ("/admin/settings/screensaver-toggle", {}, "screensaver"),
    ("/admin/settings/rotate-display-token", {}, "tv-display"),
    ("/admin/settings/demo-toggle", {}, "screenshot"),
    ("/admin/settings/switch/oto", {"on": "1"}, "oto"),
    ("/admin/settings/ceo-visibility", {"ceo_visibility": "everyone"}, "ceo-visibility"),
])
def test_every_settings_post_anchors_back(client, path, data, anchor):
    r = client.post(path, data=data, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/admin/settings?saved={anchor}#{anchor}"
    # And the row it points at is actually on the page.
    assert f'id="{anchor}"' in client.get("/admin/settings").text


def test_public_base_url_actually_persists(client):
    """The bug that started this: it silently did not."""
    assert setting("public_base_url") is None
    client.post("/admin/settings/nudges",
                data={"public_base_url": "https://score.example.com/",
                      "nudge_preset": "mon_tue"})
    assert setting("public_base_url") == "https://score.example.com"  # slash trimmed


def test_the_warning_shows_only_while_it_is_unset(client):
    """An unset web address is a breakage once reminders are on."""
    client.post("/admin/settings/switch/nudges", data={"on": "1"})
    assert "Reminder links need the web address." in client.get("/admin/settings").text
    client.post("/admin/settings/nudges",
                data={"public_base_url": "https://score.example.com",
                      "nudge_preset": "mon_tue"})
    assert "Reminder links need the web address." not in client.get("/admin/settings").text


@pytest.mark.parametrize("tab", ["", "display", "notify", "advanced"])
def test_a_plain_page_load_confirms_nothing(client, tab):
    assert ">Saved<" not in client.get(f"/admin/settings?tab={tab}").text


def test_every_anchor_is_rendered_exactly_once(client):
    """A row rendered nowhere is unreachable; one rendered twice would take a
    "Saved" it did not earn and break every #anchor link to it."""
    body = client.get("/admin/settings").text
    for anchor in SETTINGS_ANCHORS:
        assert body.count(f'id="{anchor}"') == 1, anchor


@pytest.mark.parametrize("tab,anchor", [("display", "g-tv"), ("notify", "g-rem"),
                                        ("advanced", "g-shot")])
def test_old_tab_links_land_on_their_group(client, tab, anchor):
    body = client.get(f"/admin/settings?tab={tab}").text
    assert f'id="old-tab" data-anchor="{anchor}"' in body
    assert 'id="old-tab"' not in client.get("/admin/settings?tab=nonsense").text


def test_saving_one_channel_keeps_the_others(client):
    """Each channel is its own form now; saving Teams must not blank the
    Telegram token it never sent."""
    client.post("/admin/settings/channels", data={"telegram_bot_token": "123:abc"})
    client.post("/admin/settings/channels", data={"teams_webhook_url": "https://t.example"})
    assert setting("telegram_bot_token") == "123:abc"
    assert setting("teams_webhook_url") == "https://t.example"


def test_saving_the_schedule_keeps_the_address(client):
    client.post("/admin/settings/nudges", data={"public_base_url": "https://s.example"})
    client.post("/admin/settings/nudges", data={"nudge_preset": "tue"})
    assert setting("public_base_url") == "https://s.example"
    assert setting("nudge_preset") == "tue"


def test_more_channels_actually_saves(client):
    """It used to 500: the handler was async, so it ran on the event loop while
    its SQLite connection had been opened in a worker thread, and sqlite3
    refuses to be used across the two. Every save of this panel failed."""
    r = client.post("/admin/settings/channels",
                    data={"teams_webhook_url": "https://teams.example.com/hook",
                          "telegram_bot_token": "123:abc"}, follow_redirects=False)
    assert r.status_code == 303
    assert setting("teams_webhook_url") == "https://teams.example.com/hook"
    assert setting("telegram_bot_token") == "123:abc"
