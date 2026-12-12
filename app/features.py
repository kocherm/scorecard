"""Product switches the UX rework reads from several places.

One home for each switch so the board, nav, alerts and admin pages cannot
drift apart on what "on" means. Settings keys are listed here and nowhere
else is allowed to read them raw.
"""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Optional

from . import db as dbm
from . import weeks as wk

# --- 1-3-1 ------------------------------------------------------------------
# OFF by default: most teams never run 1-3-1s. When off, a red number just
# shows red and who owns it; nothing on a staff screen or in a DM asks for one.
OTO_KEY = "oto_enabled"


def oto_enabled(con: sqlite3.Connection) -> bool:
    return dbm.get_setting(con, OTO_KEY, "0") == "1"


# --- CEO metrics visibility ---------------------------------------------------
# 'admins' (default): admins plus anyone with users.can_see_ceo = 1.
# 'everyone': every signed-in user.
CEO_VIS_KEY = "ceo_visibility"


def ceo_visibility(con: sqlite3.Connection) -> str:
    v = dbm.get_setting(con, CEO_VIS_KEY, "admins")
    return v if v in ("admins", "everyone") else "admins"


def can_see_ceo(con: sqlite3.Connection, user: Optional[sqlite3.Row]) -> bool:
    if user is None:
        return False
    if user["role"] == "admin":
        return True
    if ceo_visibility(con) == "everyone":
        return True
    try:
        return bool(user["can_see_ceo"])
    except (IndexError, KeyError):
        return False


# --- Screenshot mode (was "demo data") ----------------------------------------
# The real DB owns the toggle. It switches itself off at the next midnight in
# the business timezone. It only changes what the Board and the TV SHOW:
# My numbers, catch-up and Slack replies always write the real DB.
DEMO_KEY = "display_demo_data"
DEMO_UNTIL_KEY = "display_demo_data_until"


def next_midnight(now: datetime) -> datetime:
    local = now.astimezone(wk.BUSINESS_TZ)
    return datetime.combine(local.date() + timedelta(days=1), time(0, 0),
                            tzinfo=wk.BUSINESS_TZ)


def screenshot_mode_on(con: sqlite3.Connection, now: datetime) -> bool:
    """True while screenshot mode is on and not past its midnight cut-off.
    A toggle left on past midnight reads as off (and is switched off the next
    time anything writes settings; reading never writes)."""
    if dbm.get_setting(con, DEMO_KEY, "0") != "1":
        return False
    until = dbm.get_setting(con, DEMO_UNTIL_KEY)
    if not until:
        return True  # legacy toggle set before the cut-off existed
    try:
        return now < datetime.fromisoformat(until)
    except ValueError:
        return True


def set_screenshot_mode(con: sqlite3.Connection, on: bool, now: datetime) -> None:
    dbm.set_setting(con, DEMO_KEY, "1" if on else "0")
    dbm.set_setting(con, DEMO_UNTIL_KEY, next_midnight(now).isoformat() if on else "")


# --- Reminder pause (per person) ----------------------------------------------
def reminders_paused(user: sqlite3.Row, today: date) -> bool:
    """users.reminders_paused_until is an ISO date; reminders resume ON it."""
    try:
        until = user["reminders_paused_until"]
    except (IndexError, KeyError):
        return False
    if not until:
        return False
    try:
        return today < date.fromisoformat(until)
    except ValueError:
        return False
