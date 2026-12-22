"""Aprendio Scorecard - FastAPI app: TV display, edit grid, admin, API, scheduler."""
from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import mimetypes
import re
import secrets
import sqlite3
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date, datetime, time as dt_time, timedelta, timezone
from urllib.parse import quote, quote_plus, unquote, urlencode, urlsplit
from functools import partial, wraps
from pathlib import Path
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import (BackgroundTasks, Body, Depends, FastAPI, Form,
                     HTTPException, Request, Response)
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, RedirectResponse)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import Headers

from migrate import add_admin_scope, channel_rollup, oto_revisions, slack_two_way
from migrate import passkeys as passkeys_migration
from migrate import token_cleared
from migrate import sweep_error
from migrate import session_scope
from migrate import ux_simplify

from . import (admin_ops, alerts, automrr, ceo as ceom, channels, db as dbm, demo, entry_ops,
               features, grid as gridm, passkeys, readiness, weeks as wk)
from . import export as exportm, hints
from . import features
from .api import router as api_router
from .api_docs import router as api_docs_router
from .mcp import router as mcp_router
from .inbound import router as inbound_router
from .slack import router as slack_router
from .auth import (RESET_LINK_HOURS, ROTATE_GRACE_DAYS, ROTATE_GRACE_MAX,
                   SESSION_COOKIE, complete_password_reset, consume_magic_link,
                   create_reset_link,
                   create_session, destroy_session, hash_password, new_api_token,
                   rotate_api_token,
                   require_admin, require_editor, require_self, require_viewer,
                   session_hash, user_from_request, verify_password)
from .db import db_dep
from .auth import (CHECKIN_SCOPE, full_login_required, had_session, is_limited,
                   session_ttl)
from . import features

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("scorecard")

BASE = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE / "templates"))
templates.env.filters["qlabel"] = lambda w: wk.quarter_label(
    w if isinstance(w, date) else wk.parse_week(w))
# Owner initials, the same way the TV derives them - one rule, so a person is
# not "MK" on the board and "M" on the television.
templates.env.filters["initials"] = gridm._initials
# "Nov 30": the one way staff screens name a week (never Q4-W9).
templates.env.filters["short_date"] = lambda w: gridm.short_date(
    w if isinstance(w, date) else wk.parse_week(w))
# A number the way it must appear inside an <input type=number>: no $,
# no thousands separators, and no 5.0 where a person typed 5.
templates.env.filters["plain"] = gridm.plain_value
# "Why is this red?" - the title/aria-label sentence on each board cell.
templates.env.globals["cell_hint"] = hints.cell_hint
templates.env.filters["month_label"] = lambda k: datetime.strptime(k, "%Y-%m").strftime("%b %Y")


def _nav_can_see_ceo(user) -> bool:
    """Whether the nav offers CEO metrics. Its own short read of the REAL db
    (settings and the user row live there), because base.html renders for
    every page and not every route holds a connection to pass in."""
    if user is None:
        return False
    if user["role"] == "admin":
        return True
    with dbm.get_db() as con:
        return features.can_see_ceo(con, user)


templates.env.globals["nav_can_see_ceo"] = _nav_can_see_ceo

def _day_label(v) -> str:
    """"Dec 11" from a date, a datetime or an ISO string ("2026-12-11" or a
    "2026-12-11 14:03:00" timestamp). Staff screens never show ISO dates."""
    if isinstance(v, (date, datetime)):
        return v.strftime("%b %-d")
    try:
        return date.fromisoformat(str(v)[:10]).strftime("%b %-d")
    except ValueError:
        return str(v)


templates.env.filters["day_label"] = _day_label
# Cache-buster: changes whenever any hand-written static asset does, so a
# browser never serves a stale scorecard.css or passkey.js after a deploy.
templates.env.globals["static_v"] = str(int(max(
    (BASE / "static" / f).stat().st_mtime
    for f in ("scorecard.css", "passkey.js"))))

# The default misfire grace is ONE SECOND: a scheduler that is up but late
# (a long GC, a laptop asleep, the pool busy) silently drops that week's
# Tuesday sweeps. Four hours keeps a late run useful the same morning, and
# coalesce folds a backlog into one run. A restart is a different case -
# a fresh job's next run is computed from boot, so nothing missed is ever
# replayed - and alerts.catch_up_sweeps covers it at startup.
scheduler = BackgroundScheduler(job_defaults={"misfire_grace_time": 4 * 3600,
                                              "coalesce": True})


def _add_column(con: sqlite3.Connection, ddl: str) -> None:
    """One additive `ALTER TABLE ... ADD COLUMN`, safe to replay on every boot.
    Only "duplicate column name" means already migrated. Anything else -
    "database is locked" from a backup or a second process, a typo - must stop
    the boot: swallowing it starts the app on a schema missing the column, and
    the first query that names it fails far from the cause."""
    try:
        con.execute(ddl)
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e).lower():
            raise


@asynccontextmanager
async def lifespan(app: FastAPI):
    with dbm.get_db() as con:
        dbm.init_db(con)
        # migration for DBs created before the is_key column existed
        _add_column(con, "ALTER TABLE metrics ADD COLUMN is_key INTEGER NOT NULL DEFAULT 0")
        _add_column(con, "ALTER TABLE metrics ADD COLUMN hide_on_tv INTEGER NOT NULL DEFAULT 0")
        # migration for DBs created before api_tokens.scope allowed 'admin'
        if add_admin_scope.needs_migration(con):
            add_admin_scope.migrate(con)
            log.info("Migrated api_tokens.scope to allow 'admin'")
        # additive columns for DBs created before view-as-user / channels
        for ddl in ("ALTER TABLE sessions ADD COLUMN "
                    "impersonate_user_id INTEGER REFERENCES users(id)",
                    "ALTER TABLE users ADD COLUMN notify_channel TEXT",
                    "ALTER TABLE users ADD COLUMN notify_address TEXT",
                    # token rotation (grace window + lineage)
                    "ALTER TABLE api_tokens ADD COLUMN expires_at TEXT",
                    "ALTER TABLE api_tokens ADD COLUMN "
                    "rotated_from_id INTEGER REFERENCES api_tokens(id)"):
            _add_column(con, ddl)
        # migrations for DBs created before two-way Slack existed
        if slack_two_way.needs_entries_migration(con):
            slack_two_way.migrate_entries(con)
            log.info("Migrated entries.source to allow 'slack'")
        if slack_two_way.needs_alerts_migration(con):
            slack_two_way.migrate_alerts(con)
            log.info("Migrated alerts_sent.alert_type to allow nudges")
        # slack_threads is a new table and arrives with init_db above; only
        # sweep_runs' CHECK needs rebuilding for the summary sweep.
        if channel_rollup.needs_migration(con):
            channel_rollup.migrate(con)
            log.info("Migrated sweep_runs.kind to allow the summary sweep")
        if sweep_error.needs_migration(con):
            sweep_error.migrate(con)
            log.info("Migrated sweep_runs.outcome to allow 'error'")
        if oto_revisions.needs_migration(con):
            oto_revisions.migrate(con)
            log.info("Migrated one_three_ones to allow revisions")
        # magic_links.purpose + users.webauthn_handle for DBs that predate
        # password-reset links and passkeys. init_db above already made the two
        # new tables (they are IF NOT EXISTS); columns need this.
        for line in passkeys_migration.migrate(con):
            log.info("Migration: %s", line)
        for line in token_cleared.migrate(con):
            log.info("Migration: %s", line)
        # sessions.scope: check-in links sign in with a LIMITED session
        for line in session_scope.migrate(con):
            log.info("Migration: %s", line)
        # users.can_see_ceo + users.reminders_paused_until (UX rework)
        for line in ux_simplify.migrate(con):
            log.info("Migration: %s", line)
        if dbm.get_setting(con, "display_token") is None:
            dbm.set_setting(con, "display_token", secrets.token_urlsafe(24))
    # #scorecard's whole week: the Tuesday summary of the closed week, then the
    # escalations that thread under it, then Wednesday's chase for what is
    # still blank. Two top-level posts, everything else in their threads.
    # Every sweep goes through alerts.guarded: one at a time, and a crash is
    # recorded in sweep_runs (outcome 'error') on its own connection instead
    # of vanishing with the sweep's rolled-back transaction.
    # These times must match alerts.SCHEDULE, which the boot catch-up reads.
    scheduler.add_job(alerts.guarded("summary", alerts.summary_sweep), CronTrigger(
        day_of_week="tue", hour=8, minute=0, timezone="America/Chicago"),
        id="summary_sweep", replace_existing=True)
    # Five minutes after the summary, not alongside it: red_sweep replies into
    # that morning's thread, so the parent has to exist first. Concurrent cron
    # jobs on the same minute would race for it and lose the thread.
    scheduler.add_job(alerts.guarded("red", alerts.red_sweep), CronTrigger(
        day_of_week="tue", hour=8, minute=5, timezone="America/Chicago"),
        id="red_sweep", replace_existing=True)
    scheduler.add_job(alerts.guarded("stale", alerts.stale_sweep), CronTrigger(
        day_of_week="wed", hour=8, minute=0, timezone="America/Chicago"),
        id="stale_sweep", replace_existing=True)
    # Make up this week's summary/red/stale if a restart skipped their slot.
    # Once, on the scheduler's thread rather than boot's (it may call Slack),
    # and 30s out on purpose: a lifespan that ends sooner - a test client, a
    # crash-looping container - shuts the scheduler down before it fires, so
    # it never runs against a database that is already gone.
    scheduler.add_job(alerts.catch_up_sweeps, "date",
                      run_date=datetime.now(timezone.utc) + timedelta(seconds=30),
                      id="catch_up_sweeps", replace_existing=True)
    # Check-in nudge DMs. Always registered; enable/preset are checked inside
    # the job (same pattern as alerts_enabled) so settings changes need no
    # rescheduling. Monday 16:00 = "due tonight"; Tuesday 09:00 = last call
    # before the Wednesday 08:00 stale sweep.
    scheduler.add_job(alerts.guarded("nudge1", partial(alerts.nudge_sweep, "nudge1")),
                      CronTrigger(
        day_of_week="mon", hour=16, minute=0, timezone="America/Chicago"),
        id="nudge1", replace_existing=True)
    scheduler.add_job(alerts.guarded("nudge2", partial(alerts.nudge_sweep, "nudge2")),
                      CronTrigger(
        day_of_week="tue", hour=9, minute=0, timezone="America/Chicago"),
        id="nudge2", replace_existing=True)

    def prune_sessions():
        with dbm.get_db() as con:
            now_iso = datetime.now(timezone.utc).isoformat()
            con.execute("DELETE FROM sessions WHERE expires_at < ?", (now_iso,))
            con.execute("DELETE FROM magic_links WHERE expires_at < ?", (now_iso,))
            # Sweep history is a log, not state: the status page only ever reads
            # the latest run per kind, so old rows would grow forever unwatched.
            readiness.prune_sweep_runs(con)

    scheduler.add_job(prune_sessions, CronTrigger(
        day_of_week="sun", hour=3, minute=0, timezone="America/Chicago"),
        id="prune_sessions", replace_existing=True)
    scheduler.start()
    yield
    scheduler.shutdown(wait=False)


# openapi_url=None: the default schema described every route (admin forms,
# login, webhooks). The API's own schema and docs page come from app/api_docs.py.
app = FastAPI(title="Aprendio Scorecard", lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)
# Python's mimetypes table has no .webmanifest entry, so StaticFiles would serve
# the manifest as text/plain and Firefox would refuse to parse it.
mimetypes.add_type("application/manifest+json", ".webmanifest")
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")
app.include_router(api_router)
app.include_router(api_docs_router)
app.include_router(mcp_router)
app.include_router(slack_router)
app.include_router(inbound_router)


# ---------------------------------------------------------------- CSRF guard
# Machine endpoints authenticate with a bearer token or a request signature,
# never the session cookie, so a cross-site form gains nothing there - and
# their callers (Slack, Telegram, Twilio, MCP clients) are not browsers.
_CSRF_EXEMPT_PREFIXES = ("/api/v1/", "/mcp/")
_CSRF_EXEMPT_PATHS = {"/mcp", "/slack/events", "/telegram/webhook", "/twilio/webhook"}
_CSRF_UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def _cross_site(scope) -> bool:
    """True when the BROWSER says this request came from another site.
    Sec-Fetch-Site is authoritative when present; otherwise Origin must name
    this host. A request carrying neither (curl, n8n, TestClient) passes: it
    is not a browser, so it holds no victim's cookie to ride on."""
    h = Headers(scope=scope)
    site = h.get("sec-fetch-site")
    if site is not None:
        return site not in ("same-origin", "none")
    origin = h.get("origin")
    if origin is None:
        return False
    return urlsplit(origin).netloc.lower() != h.get("host", "").lower()


class CrossSiteGuard:
    """Refuse unsafe methods sent cross-site. SameSite=Lax already keeps the
    session cookie off a cross-site POST in current browsers; this is the
    belt to that, and it also covers same-SITE subdomains, which Lax does not."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] == "http" and scope["method"] in _CSRF_UNSAFE
                and scope["path"] not in _CSRF_EXEMPT_PATHS
                and not scope["path"].startswith(_CSRF_EXEMPT_PREFIXES)
                and _cross_site(scope)):
            await PlainTextResponse("Cross-site request refused.\n",
                                    status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


app.add_middleware(CrossSiteGuard)


# ---------------------------------------------------------------- access log
# Several URLs carry a credential: /checkin?t=, /reset?t=, /display?token=,
# /display/body?token= and the MCP connector's /mcp/t/<token>. uvicorn's
# access log would write each one to disk; keep the path, drop the secret.
_LOG_SECRET_QUERY = re.compile(r"([?&](?:t|token)=)[^&#\s\"]*")
_LOG_SECRET_PATH = re.compile(r"(/mcp/t/)[^/?#\s\"]+")


def _redact_credentials(s: str) -> str:
    return _LOG_SECRET_PATH.sub(r"\1[redacted]",
                                _LOG_SECRET_QUERY.sub(r"\1[redacted]", s))


class RedactCredentialsFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_credentials(a) if isinstance(a, str) else a
                                for a in record.args)
        elif isinstance(record.msg, str):
            record.msg = _redact_credentials(record.msg)
        return True


_access_log = logging.getLogger("uvicorn.access")
if not any(type(f).__name__ == "RedactCredentialsFilter" for f in _access_log.filters):
    _access_log.addFilter(RedactCredentialsFilter())


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    """Browsers and link unfurlers ask for /favicon.ico at the root whatever the
    <link> tags say; the TV kiosk logs a 404 on every cold boot otherwise."""
    return FileResponse(BASE / "static" / "favicon.ico")


# One-shot messages that survive a redirect ("Password saved." on the page a
# password change lands on). The cookie carries a fixed CODE, never text, so
# nothing outside this map can ever be printed; base.html shows `flash`.
FLASH_COOKIE = "scorecard_flash"
FLASH_CODES = {"pw": "Password saved."}


def _flash_after_redirect(resp: Response, request: Request, code: str) -> Response:
    resp.set_cookie(FLASH_COOKIE, code, max_age=60, httponly=True, samesite="lax",
                    secure=request.url.scheme == "https")
    return resp


# A one-shot SENTENCE that survives a redirect or an htmx HX-Refresh ("Saved:
# Revenue $64,000 for week of Dec 7"): set on the response that saves, shown
# and cleared by the next render(). It carries text, so it is SIGNED with a
# per-process key - a cookie planted from a sibling subdomain cannot make this
# page print words of its choosing. A restart drops a pending message, which
# costs one sentence. Jinja escapes it on the way out as well.
NOTE_COOKIE = "scorecard_note"
_NOTE_KEY = secrets.token_bytes(32)


def _note_sig(payload: str) -> str:
    return hmac.new(_NOTE_KEY, payload.encode(), "sha256").hexdigest()[:32]


def set_flash(resp: Response, text: str) -> Response:
    payload = quote(text[:300], safe="")
    resp.set_cookie(NOTE_COOKIE, f"{_note_sig(payload)}.{payload}", max_age=60,
                    path="/", httponly=True, samesite="lax")
    return resp


def _read_note(raw: Optional[str]) -> Optional[str]:
    sig, _, payload = (raw or "").partition(".")
    if payload and hmac.compare_digest(sig, _note_sig(payload)):
        return unquote(payload)
    return None


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    code = request.cookies.get(FLASH_COOKIE)
    if code and not ctx.get("flash") and code in FLASH_CODES:
        ctx["flash"], ctx["flash_kind"] = FLASH_CODES[code], "ok"
    raw = request.cookies.get(NOTE_COOKIE)
    note = _read_note(raw)
    if note and not ctx.get("flash"):
        ctx["flash"] = note
    # Full pages carry the screenshot-mode banner (base.html includes it), so
    # they need to know whether it is on. Partials ("_x.html", htmx swaps)
    # never show it, so they skip the read.
    if not name.startswith("_") and not hasattr(request.state, "screenshot_mode"):
        request.state.screenshot_mode = _screenshot_mode_now()
    resp = templates.TemplateResponse(request, name, ctx)
    if code:
        resp.delete_cookie(FLASH_COOKIE)
    if raw:
        resp.delete_cookie(NOTE_COOKIE, path="/")
    return resp


# ---------------------------------------------------------- screenshot mode
def _shot_on(con: sqlite3.Connection) -> bool:
    """Screenshot mode (was "demo data"), past its midnight cut-off reading
    as off. Every read goes through features; the settings key is not read
    raw anywhere else."""
    return features.screenshot_mode_on(con, datetime.now(timezone.utc))


def _screenshot_mode_now() -> bool:
    """For the banner. render() has no connection to hand, so this opens its
    own: READ-ONLY, on this thread, closed before returning. It is not a
    request connection (db_dep's one-per-request rule is about those), so it
    deliberately does not go through dbm.connect, and a SELECT under WAL never
    waits on the request's write lock."""
    try:
        uri = Path(dbm.DB_PATH).resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error:
        return False
    try:
        con.row_factory = sqlite3.Row
        return _shot_on(con)
    except sqlite3.Error:
        return False
    finally:
        con.close()


def data_db_dep(con: sqlite3.Connection = Depends(db_dep)):
    """Connection the board surfaces (grid, TV, cells, 1-3-1s) read AND write.
    Normally the real DB; the throwaway demo DB while Screenshot mode is
    on. Auth, admin pages, alerts, and the JSON API always use db_dep - the
    toggle itself lives in the real DB, so real data can never be touched
    through a demo surface.

    Built ON TOP of db_dep so FastAPI's per-request dependency cache hands out
    the SAME real connection the auth guard already used. A second connection
    here would deadlock: the auth guard's last_seen_at update holds the write
    lock until its dependency teardown, which only runs after the response."""
    if not _shot_on(con):
        yield con
        return
    months = dbm.get_setting(con, "display_months", "2")
    with demo.demo_db(datetime.now(timezone.utc), months) as dcon:
        yield dcon


def _real_actor(request: Request, user: sqlite3.Row) -> sqlite3.Row:
    """The account actually driving the browser: the impersonating admin when
    view-as is active, else the session user. Audit rows always name them."""
    return getattr(request.state, "impersonator", None) or user


def _data_actor_id(con: sqlite3.Connection, user: sqlite3.Row) -> Optional[int]:
    """Audit attribution that also works while writes land in the demo DB,
    whose users table differs from the real one the session user lives in."""
    if con.execute("SELECT 1 FROM users WHERE id = ?", (user["id"],)).fetchone():
        return user["id"]
    row = con.execute(
        "SELECT id FROM users ORDER BY role = 'admin' DESC, id LIMIT 1").fetchone()
    return row["id"] if row else None


# Machine paths keep FastAPI's JSON errors: their callers read the body.
_JSON_ERROR_PREFIXES = ("/api/", "/mcp", "/slack/", "/inbound/", "/display", "/tv")


def _wants_page(request: Request) -> bool:
    """A person in a browser who followed a link: show words, not JSON."""
    return (request.method in ("GET", "HEAD")
            and not request.headers.get("HX-Request")
            and not request.url.path.startswith(_JSON_ERROR_PREFIXES))


@app.exception_handler(HTTPException)
async def redirect_handler(request: Request, exc: HTTPException):
    if exc.status_code == 303 and exc.headers and "Location" in exc.headers:
        return RedirectResponse(exc.headers["Location"], status_code=303)
    if exc.status_code == 403 and _wants_page(request):
        # A viewer who taps a link meant for editors (a 1-3-1 in Slack, say)
        # gets a sentence and a way back, not {"detail": "Insufficient role"}.
        msg = ("You can look at this board, not change it."
               if exc.detail in (None, "", "Insufficient role", "Forbidden")
               else str(exc.detail))
        resp = render(request, "denied.html", message=msg)
        resp.status_code = 403
        return resp
    from fastapi.exception_handlers import http_exception_handler
    return await http_exception_handler(request, exc)


# ---------------------------------------------------------------- health check
@app.get("/healthz")
def healthz():
    """Liveness for docker-compose and uptime monitors. Unauthenticated, so the
    body is three fixed words and nothing else: no version, path, error text
    or count. 503 only when the database cannot answer; a stopped scheduler is
    reported (alerts have quietly died) but the app still serves the board.
    Opens its own connection rather than Depends(db_dep), so a database that
    will not open is a 503 here instead of a 500 from the dependency."""
    db_ok = False
    try:
        con = dbm.connect()
        try:
            db_ok = con.execute("SELECT 1").fetchone()[0] == 1
        finally:
            con.close()
    except Exception:
        log.exception("healthz: database check failed")
    return JSONResponse(
        {"ok": db_ok, "db": "ok" if db_ok else "error",
         "scheduler": "running" if scheduler.running else "stopped"},
        status_code=200 if db_ok else 503)


# ---------------------------------------------------------------- auth pages
# Login banners, keyed by a FIXED code in ?why= - the text is never read
# from the URL, or /login would print whatever a link told it to.
LOGIN_WHY = {
    "expired": "That link is too old. Use the link in this week's Slack "
               "message, or sign in below.",
    "full": "Your Slack link only opens your own numbers. Sign in to do more.",
}
_NEXT_METRIC = re.compile(r"^/(?:m|131)/(\d+)(?:[/?.]|$)")


def _safe_next(target: str) -> str:
    """next= as a redirect target, or '' - local paths only, and never back to
    the sign-in pages themselves."""
    if not target or not _is_local_path(target):
        return ""
    if target.split("?")[0] in ("/login", "/logout"):
        return ""
    return target


def _next_heading(request: Request, con: sqlite3.Connection, nxt: str) -> Optional[str]:
    """'Sign in to see Calls' when next= is a metric (or its 1-3-1) and this
    browser held a session - see auth.had_session for why a stranger only ever
    gets 'Sign in to keep going.'"""
    m = _NEXT_METRIC.match(nxt or "")
    if not m:
        return None
    if had_session(request, con):
        row = con.execute("SELECT name FROM metrics WHERE id = ?",
                          (int(m.group(1)),)).fetchone()
        if row is not None:
            return f"Sign in to see {row['name']}"
    return "Sign in to keep going."


def _login_render(request: Request, con: sqlite3.Connection,
                  error: Optional[str], nxt: Optional[str] = None) -> HTMLResponse:
    # The passkey button is hidden until at least one exists anywhere: on a
    # fresh instance it could only ever pop an empty authenticator prompt.
    nxt = _safe_next(request.query_params.get("next", "") if nxt is None else nxt)
    return render(request, "login.html", error=error,
                  passkeys_on=passkeys.any_registered(con), next=nxt,
                  why=LOGIN_WHY.get(request.query_params.get("why", "")),
                  heading=_next_heading(request, con, nxt))


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, con: sqlite3.Connection = Depends(db_dep)):
    return _login_render(request, con, None)


def _after_login(con: sqlite3.Connection, row: sqlite3.Row, nxt: str) -> str:
    """Where a fresh full session lands. A forced password change wins over
    everything; then the page the person was trying to reach; then My numbers
    if any of theirs are missing; else the board."""
    if row["must_change_password"]:
        return "/account"
    nxt = _safe_next(nxt)
    if nxt:
        return nxt
    return "/checkin" if _numbers_missing(con, row) else "/"


def _numbers_missing(con: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """DRIs with numbers still missing for the due week. Not suppressed in
    screenshot mode: that mode changes only what the Board and TV show, and
    My numbers always reads and writes the real DB."""
    return (row["role"] != "viewer"
            and bool(entry_ops.missing_due_metrics(con, row["id"],
                                                   datetime.now(timezone.utc))))


# Simple in-memory login throttle: 5 failures per identity per 15 minutes.
_login_failures: dict[str, list[float]] = {}
# Verified against when no account matches, so a wrong email costs the same
# argon2 work as a wrong password. Random input: it can never match anything.
_DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))
_LOCKOUT_N, _LOCKOUT_WINDOW = 5, 900.0


def _throttled(key: str) -> bool:
    import time
    now = time.monotonic()
    hits = [t for t in _login_failures.get(key, []) if now - t < _LOCKOUT_WINDOW]
    _login_failures[key] = hits
    return len(hits) >= _LOCKOUT_N


def _record_failure(key: str) -> None:
    import time
    _login_failures.setdefault(key, []).append(time.monotonic())


def _clear_throttle(email: str) -> None:
    """Drop every login-failure bucket for this identity, across all IPs.

    Both reset paths must call this, or the recovery flow silently undoes
    itself. The person who resets a password is BY DEFINITION the person who
    just burned through the attempt limit - that is what "I forgot my
    password" looks like from the server - and _throttled runs before the
    password is ever verified, so the correct new password gets rejected
    exactly like the forgotten one. The symptom is maddening: passkey sign-in
    works (no throttle on that path) while the password you just set does not.

    Safe to clear: reaching either caller means control of the account was
    already proven - a reset token delivered to a private channel, or an
    admin. Keyed by IP and email, so every bucket for the email goes: the
    reset is often finished on a different device than the failed attempts."""
    suffix = f":{email.strip().lower()}"
    for k in [k for k in _login_failures if k.endswith(suffix)]:
        _login_failures.pop(k, None)


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...),
          next: str = Form(""), con: sqlite3.Connection = Depends(db_dep)):
    key = f"{(request.client.host if request.client else '?')}:{email.strip().lower()}"
    if _throttled(key):
        return _login_render(request, con,
                             "Too many attempts. Wait 15 minutes and try again.", next)
    row = con.execute("SELECT * FROM users WHERE email = ? AND is_active = 1",
                      (email.strip(),)).fetchone()
    # No such account still pays for one argon2 verify, so the response time
    # does not say whether the email exists.
    ok = verify_password(password, row["password_hash"] if row is not None
                         else _DUMMY_PASSWORD_HASH)
    if row is None or not ok:
        _record_failure(key)
        return _login_render(request, con, "Wrong email or password.", next)
    _login_failures.pop(key, None)
    token = create_session(con, row["id"])
    resp = RedirectResponse(_after_login(con, row, next), status_code=303)
    resp.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax",
                    max_age=30 * 86400, secure=request.url.scheme == "https")
    return resp


@app.post("/logout")
def logout(request: Request, con: sqlite3.Connection = Depends(db_dep)):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        destroy_session(con, token)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


# ------------------------------------------------------- forgotten passwords
PASSWORD_MIN = 10

# What every /forgot POST says, whatever happened. Saying "no such account"
# would turn the form into a list of who works here, and saying "sent!" only on
# success would say the same thing more quietly.
FORGOT_SENT = ("If that address has an account with a message channel set up, "
               f"a reset link is on its way. It expires in {RESET_LINK_HOURS} hours.")


def _secret_base_url(con: sqlite3.Connection) -> str:
    """Base URL for a message that carries a credential - the configured
    setting ONLY, never request.base_url.

    Everywhere else, falling back to the request's own address is a
    convenience. Here it would be host-header injection: the app also binds
    the LAN directly, so anyone who can reach it can send a request with a
    Host of their choosing and have the reset link in someone's DM point at
    their server. An unset public base URL means no reset link goes out, which
    Admin > Setup & status reports rather than leaving to a log line."""
    return (dbm.get_setting(con, "public_base_url") or "").rstrip("/")


def _send_reset_link(con: sqlite3.Connection,
                     target: sqlite3.Row) -> tuple[bool, str]:
    """Mint a reset link and deliver it. Returns (ok, channel-or-reason).

    Delivery is Slack DM / Telegram / SMS, never Teams or Google Chat: those
    are shared-space webhooks, so a link posted there is a link the whole team
    can use (channels.deliver_secret). One helper for both callers - the
    self-serve /forgot page and the admin button - so there is one message and
    one set of preconditions rather than two that drift."""
    if not channels.deliver_secret(con, target):
        return False, ("has no private message channel set up, so a reset link "
                       "cannot be delivered")
    base = _secret_base_url(con)
    if not base:
        # No public base URL means no clickable link to send. Covered by the
        # reset_delivery readiness check; the caller says so out loud.
        return False, "cannot be sent until the public base URL is set in Settings"
    token = create_reset_link(con, target["id"])
    ch = channels.user_channel(target)
    url = f"{base}/reset?t={token}"
    text = (f"Password reset for the Company Scorecard. "
            f"{channels.link(ch, url, 'Set a new password')}\n"
            f"The link works for {RESET_LINK_HOURS} hours. "
            f"If you did not ask for this, ignore it - "
            f"your current password still works.")
    if not alerts.send_direct(con, target, text):
        return False, f"{channels.LABELS[ch]} would not accept the message"
    return True, ch


def _deliver_reset(user_id: int) -> None:
    """Background half of /forgot. Opens its own connection: the request's is
    closed by dependency teardown before background tasks run (same reason
    slack.handle_dm does)."""
    with dbm.get_db() as con:
        target = con.execute("SELECT * FROM users WHERE id = ? AND is_active = 1",
                             (user_id,)).fetchone()
        if target is None:
            return
        ok, why = _send_reset_link(con, target)
        if not ok:
            log.warning("password reset for user %s not sent: %s", user_id, why)


@app.get("/forgot", response_class=HTMLResponse)
def forgot_page(request: Request):
    return render(request, "forgot.html", error=None, sent=None)


@app.post("/forgot", response_class=HTMLResponse)
def forgot_send(request: Request, background: BackgroundTasks,
                email: str = Form(...),
                con: sqlite3.Connection = Depends(db_dep)):
    """Ask for a reset link. Answers the same way whoever you ask about.

    The send is deferred to a background task and nothing about it is awaited,
    because delivery is an HTTP call to Slack/Telegram/Twilio: doing it inline
    made a known address answer hundreds of milliseconds slower than an unknown
    one, so the identical wording said nothing and the latency said everything.
    What is left in the request is one indexed SELECT, taken on every path.

    A user without a private channel gets no message and the same reply - the
    admin temp-password path on Admin > Users is still their way back in."""
    key = f"forgot:{(request.client.host if request.client else '?')}:{email.strip().lower()}"
    if _throttled(key):
        return render(request, "forgot.html", sent=None,
                      error="Too many requests. Wait 15 minutes and try again.")
    _record_failure(key)  # every attempt counts, not just the ones that miss

    row = con.execute("SELECT id FROM users WHERE email = ? AND is_active = 1",
                      (email.strip(),)).fetchone()
    if row is not None:
        background.add_task(_deliver_reset, row["id"])
    return render(request, "forgot.html", error=None, sent=FORGOT_SENT)


# The reset token, moved out of the URL on arrival. Same exchange the /checkin
# magic link does: the token has to travel in a link, but it does not have to
# stay in the address bar, the browser history, or every proxy access-log line
# for the page. Path-scoped so it is not attached to any other request.
RESET_COOKIE = "scorecard_reset"


def _reset_cookie(resp: Response, request: Request, token: str) -> None:
    resp.set_cookie(RESET_COOKIE, token, httponly=True, samesite="lax",
                    path="/reset", max_age=RESET_LINK_HOURS * 3600,
                    secure=request.url.scheme == "https")


@app.get("/reset", response_class=HTMLResponse)
def reset_page(request: Request, t: str = "",
               con: sqlite3.Connection = Depends(db_dep)):
    """Arrive with ?t=, continue without it.

    A valid token is stashed in a path-scoped cookie and the browser is sent to
    a clean /reset. The link stays multi-use until it expires, so Slack
    unfurling the URL before the human clicks it still cannot burn it."""
    if t:
        if consume_magic_link(con, t, purpose="reset") is None:
            return render(request, "reset.html", valid=False, error=None,
                          min_len=PASSWORD_MIN)
        resp = RedirectResponse("/reset", status_code=303)
        _reset_cookie(resp, request, t)
        return resp
    token = request.cookies.get(RESET_COOKIE, "")
    valid = bool(token) and consume_magic_link(con, token, purpose="reset") is not None
    return render(request, "reset.html", valid=valid, error=None,
                  min_len=PASSWORD_MIN)


@app.post("/reset", response_class=HTMLResponse)
def reset_submit(request: Request, new: str = Form(...),
                 con: sqlite3.Connection = Depends(db_dep)):
    uid = consume_magic_link(con, request.cookies.get(RESET_COOKIE, ""),
                             purpose="reset")
    if uid is None:
        return render(request, "reset.html", valid=False, min_len=PASSWORD_MIN,
                      error="That link has expired. Request a new one.")
    if len(new) < PASSWORD_MIN:
        return render(request, "reset.html", valid=True, min_len=PASSWORD_MIN,
                      error=f"Password must be {PASSWORD_MIN}+ characters.")
    complete_password_reset(con, uid, new)
    who = con.execute("SELECT email FROM users WHERE id = ?", (uid,)).fetchone()
    if who is not None:
        _clear_throttle(who["email"])
    # Signed in on the new password, after every other session was dropped,
    # and straight on to My numbers if any are missing (same rule as login).
    row = con.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    resp = RedirectResponse("/checkin" if _numbers_missing(con, row) else "/",
                            status_code=303)
    _flash_after_redirect(resp, request, "pw")
    resp.delete_cookie(RESET_COOKIE, path="/reset")
    resp.set_cookie(SESSION_COOKIE, create_session(con, uid), httponly=True,
                    samesite="lax", max_age=30 * 86400,
                    secure=request.url.scheme == "https")
    return resp


# ----------------------------------------------------------------- passkeys
def _passkey_json(fn):
    """Ceremony endpoints answer JSON, including on failure: the caller is
    fetch() inside passkey.js, which needs a message it can show rather than an
    HTML error page it would have to ignore. A handler that already built its
    own Response (to set the session cookie) is passed straight through.

    Sync, like every other route here, and the body arrives through Body()
    rather than `await request.json()`. That is not a style choice: db_dep
    hands out a plain sqlite3 connection, which may only be used on the thread
    that opened it. An async endpoint would run on the event loop while its
    dependency ran in the threadpool, and every query would raise."""
    @wraps(fn)   # keeps the signature FastAPI reads to build the dependencies
    def wrapped(*a, **kw):
        try:
            out = fn(*a, **kw)
        except passkeys.PasskeyError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return out if isinstance(out, Response) else JSONResponse(out)

    return wrapped


@app.post("/login/passkey/begin")
@_passkey_json
def passkey_login_begin(request: Request,
                        con: sqlite3.Connection = Depends(db_dep)):
    return json.loads(passkeys.begin_login(con, request))


@app.post("/login/passkey/finish")
@_passkey_json
def passkey_login_finish(request: Request, body: dict = Body(...), next: str = "",
                         con: sqlite3.Connection = Depends(db_dep)):
    # next= rides the query string, not the body: the body is the WebAuthn
    # assertion and passkeys.finish_login reads it whole.
    uid = passkeys.finish_login(con, request, body)
    token = create_session(con, uid)
    row = con.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    resp = JSONResponse({"ok": True, "next": _after_login(con, row, next)})
    resp.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax",
                    max_age=30 * 86400, secure=request.url.scheme == "https")
    return resp


@app.post("/account/passkeys/begin")
@_passkey_json
def passkey_register_begin(request: Request, user=Depends(require_self),
                           con: sqlite3.Connection = Depends(db_dep)):
    return json.loads(passkeys.begin_registration(con, request, user))


@app.post("/account/passkeys/finish")
@_passkey_json
def passkey_register_finish(request: Request, body: dict = Body(...),
                            user=Depends(require_self),
                            con: sqlite3.Connection = Depends(db_dep)):
    name = passkeys.finish_registration(con, request, user,
                                        body.get("credential") or {},
                                        body.get("name") or "")
    return {"ok": True, "name": name}


@app.post("/account/passkeys/{pk}/delete")
def passkey_delete(pk: int, user=Depends(require_self),
                   con: sqlite3.Connection = Depends(db_dep)):
    passkeys.delete_credential(con, user["id"], pk)
    return RedirectResponse("/account", status_code=303)


# When the reminders go out, in words. Must match the nudge CronTriggers in
# lifespan (Monday 16:00, Tuesday 09:00 business time) and the presets in
# alerts._NUDGE_KINDS_BY_PRESET.
NUDGE_WHEN = {
    "mon_tue": "Monday 4:00 PM. Again Tuesday 9:00 AM if any are still missing.",
    "mon": "Monday 4:00 PM",
    "tue": "Tuesday 9:00 AM",
}
PAUSE_MAX_DAYS = 366


def _business_today() -> date:
    return datetime.now(wk.BUSINESS_TZ).date()


def _next_monday(d: date) -> date:
    return d + timedelta(days=7 - d.weekday())


def _reminders(con: sqlite3.Connection, user: sqlite3.Row) -> dict:
    """The "My reminders" card: where and when nudges reach this person, and
    whether they are paused. Read-only except the pause - the channel itself
    is an admin setting (Admin > People), because it carries the address a
    sign-in link is sent to."""
    today = _business_today()
    on = (dbm.get_setting(con, "nudges_enabled", "0") == "1"
          and dbm.get_setting(con, "alerts_enabled", "0") == "1")
    preset = dbm.get_setting(con, "nudge_preset", "mon_tue") or "mon_tue"
    paused = features.reminders_paused(user, today)
    return {
        "where": channels.LABELS.get(channels.user_channel(user), "Slack"),
        "reachable": channels.ready(con, user),
        "when": NUDGE_WHEN.get(preset, NUDGE_WHEN["mon_tue"]) if on else None,
        "paused_until": (date.fromisoformat(user["reminders_paused_until"])
                         if paused else None),
        "week_until": _next_monday(today),
        "min_date": (today + timedelta(days=1)).isoformat(),
        "max_date": (today + timedelta(days=PAUSE_MAX_DAYS)).isoformat(),
    }


def _account_render(request: Request, con: sqlite3.Connection, user, **ctx):
    limited = is_limited(request)
    return render(request, "account.html", user=user, active="account",
                  min_len=PASSWORD_MIN, limited=limited,
                  rem=_reminders(con, user),
                  keys=[] if limited else passkeys.credentials_for(con, user["id"]),
                  **ctx)


@app.get("/account", response_class=HTMLResponse)
def account_page(request: Request, pick: str = "", user=Depends(require_viewer),
                 con: sqlite3.Connection = Depends(db_dep)):
    """Open to a Slack-link (limited) session too, for the reminder pause.
    Password and passkeys stay behind require_self, which refuses it.
    ?pick=date opens the "until a date" picker without any JavaScript."""
    return _account_render(request, con, user, pick_date=pick == "date")


@app.post("/account/reminders", response_class=HTMLResponse)
def pause_reminders(request: Request, pause: str = Form(...), until: str = Form(""),
                    user=Depends(require_viewer),
                    con: sqlite3.Connection = Depends(db_dep)):
    """I'm out: pause my nudges and red DMs until a date (they resume ON it).
    Allowed from a Slack-link session (auth.link_scope_allows) - the person
    who got the nudge is the one who is away - but only for yourself: never
    under view-as, where `user` is somebody else."""
    if getattr(request.state, "impersonator", None) is not None:
        raise HTTPException(403, "Exit view-as to change your own reminders")
    today = _business_today()
    if pause == "week":
        resume: Optional[date] = _next_monday(today)
    elif pause == "date":
        try:
            resume = date.fromisoformat(until)
        except ValueError:
            resume = None
        if resume is None or not (today < resume <= today + timedelta(days=PAUSE_MAX_DAYS)):
            return _account_render(request, con, user, flash_kind="err", pick_date=True,
                                   flash="Pick a day after today, up to a year out.")
    elif pause == "off":
        resume = None
    else:
        raise HTTPException(422, "Unknown choice")
    con.execute("UPDATE users SET reminders_paused_until = ? WHERE id = ?",
                (resume.isoformat() if resume else None, user["id"]))
    return RedirectResponse("/account", status_code=303)


@app.post("/account/password")
def change_password(request: Request, current: str = Form(...), new: str = Form(...),
                    user=Depends(require_self),
                    con: sqlite3.Connection = Depends(db_dep)):
    # require_self: a password is a credential, so view-as must not set one
    # for the account being viewed.
    if not verify_password(current, user["password_hash"]):
        return _account_render(request, con, user, pw_open=True,
                               flash="Current password is wrong.", flash_kind="err")
    if len(new) < PASSWORD_MIN:
        return _account_render(
            request, con, user, flash_kind="err", pw_open=True,
            flash=f"New password must be {PASSWORD_MIN}+ characters.")
    con.execute("UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
                (hash_password(new), user["id"]))
    # Changing a password is how you lock out whoever else has it: sign out
    # every OTHER session, keep this one.
    con.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                (user["id"], session_hash(request) or ""))
    resp = RedirectResponse("/checkin" if _numbers_missing(con, user) else "/",
                            status_code=303)
    return _flash_after_redirect(resp, request, "pw")


# ---------------------------------------------------------------- scorecard
def _out_ids(con: sqlite3.Connection, now: datetime) -> frozenset:
    """Owners who paused their reminders (they show as "Out" on the board).
    Read from the connection the board itself reads, so the ids match its
    rows in screenshot mode too."""
    today = now.astimezone(wk.BUSINESS_TZ).date()
    return frozenset(u["id"] for u in con.execute("SELECT * FROM users")
                     if features.reminders_paused(u, today))


def _board_ctx(request: Request, con: sqlite3.Connection, user: sqlite3.Row,
               real: sqlite3.Connection, now: datetime) -> dict:
    """Who is looking, and what they may change - shared by the page and by
    every row a save re-renders, so the two can never disagree."""
    can_edit = user["role"] in ("editor", "admin")
    limited = is_limited(request)
    note = ""
    if not can_edit:
        note = "You can look, not change."
    elif limited:
        note = "You’re signed in from Slack. You can change your own numbers."
    return {"can_edit": can_edit, "limited": limited, "note": note,
            "actor_id": _data_actor_id(con, user),
            "out_ids": _out_ids(con, now),
            "oto_on": features.oto_enabled(real)}


def _needs(vm: gridm.GridVM, b: dict) -> list:
    return gridm.build_needs(vm, b["actor_id"], oto_on=b["oto_on"],
                             can_edit=b["can_edit"], out_ids=b["out_ids"])


@app.get("/", response_class=HTMLResponse)
def grid_page(request: Request, user=Depends(require_viewer),
              con: sqlite3.Connection = Depends(data_db_dep),
              real: sqlite3.Connection = Depends(db_dep)):
    now = datetime.now(timezone.utc)
    vm = gridm.build_grid(con, now)
    b = _board_ctx(request, con, user, real, now)
    shot = features.screenshot_mode_on(real, now)
    return render(request, "grid.html", user=user, vm=vm, active="grid",
                  lede=gridm.build_lede(vm, b["oto_on"]), needs=_needs(vm, b),
                  can_add=(user["role"] == "admin" and not shot
                           and not getattr(request.state, "impersonator", None)
                           and not b["limited"]),
                  display_token=dbm.get_setting(real, "display_token"), **b)


def require_ceo_viewer(user=Depends(require_viewer),
                       real: sqlite3.Connection = Depends(db_dep)):
    """/ceo is for admins and whoever features.can_see_ceo lets in."""
    if not features.can_see_ceo(real, user):
        raise HTTPException(404)
    return user


@app.get("/ceo", response_class=HTMLResponse)
def ceo_page(request: Request, rpe: str = "month", user=Depends(require_ceo_viewer),
             con: sqlite3.Connection = Depends(data_db_dep),
             real: sqlite3.Connection = Depends(db_dep)):
    """The seven CEO numbers as a page of their own, for everyone who can see
    the board. Same CeoVM the TV view renders (grid.build_ceo over the board's
    BoardRows, plus hidden-section slots via grid.ceo_rows), so the page and
    the screen on the wall cannot disagree. ?rpe=year shows revenue per
    employee annualized; it is a link, not a setting, so it can be shared."""
    now = datetime.now(timezone.utc)
    vm = gridm.build_grid(con, now)
    ceo, rows = gridm.ceo_for(con, now, gridm._board_rows(con, vm))
    # The week each tile SHOWS, so its pencil opens that week and not the
    # quick editor's default: a tile reading this week's number must not open
    # last week's.
    shown_week = {t.slot: (vm.current_week if t.row and t.row.week_note == "this week"
                           else vm.last_closed).isoformat()
                  for t in ceo.tiles.values()}
    return render(request, "ceo.html", user=user, vm=vm, active="ceo",
                  ceo=ceo, breakdowns=gridm.build_breakdowns(con, ceo, rows, now),
                  rpe=gridm.build_rpe(con, ceo, now, annual=(rpe == "year")),
                  breakdown_slots=ceom.BREAKDOWN_SLOTS, shown_week=shown_week,
                  can_edit=user["role"] in ("editor", "admin"),
                  demo_on=features.screenshot_mode_on(real, now),
                  display_token=dbm.get_setting(real, "display_token"))


@app.post("/ceo/{slot}/total")
def ceo_total_from_breakdown(slot: str, request: Request, week: str = Form(...),
                             user=Depends(require_editor),
                             con: sqlite3.Connection = Depends(data_db_dep)):
    """"Use the sum": write the tile's total as its categories added up, for
    one week. Recomputed here from the entries - never trusted from the form -
    and refused unless every category has a number, so a half-entered week
    cannot become a confidently wrong total."""
    if slot not in ceom.BREAKDOWN_SLOTS:
        raise HTTPException(404)
    w = wk.parse_week(week)
    ids = ceom.breakdown_ids(con, slot)
    parent_id = ceom.resolve_slots(con).get(slot)
    if not ids or parent_id is None:
        raise HTTPException(404)
    try:
        automrr.refuse_typed(con, parent_id, w)
    except automrr.Computed as e:
        raise HTTPException(409, str(e)) from None
    vals = [r["value_numeric"] for r in con.execute(
        f"""SELECT value_numeric FROM entries WHERE week_start = ?
            AND value_numeric IS NOT NULL AND metric_id IN ({','.join('?' * len(ids))})""",
        [w.isoformat(), *ids])]
    if len(vals) != len(ids):
        raise HTTPException(422, "Every category needs a number for that week first")
    actor = _data_actor_id(con, _real_actor(request, user))
    dbm.upsert_entry(con, parent_id, w, value_numeric=sum(vals),
                     source="manual", user_id=actor)
    return set_flash(RedirectResponse(f"/ceo#bd-{slot}", status_code=303),
                     _saved_line(con, _metric_or_404(con, parent_id), w))


def _metric_or_404(con: sqlite3.Connection, metric_id: int) -> sqlite3.Row:
    m = con.execute("SELECT * FROM metrics WHERE id = ?", (metric_id,)).fetchone()
    if m is None:
        raise HTTPException(404)
    return m


def _render_row(request: Request, con: sqlite3.Connection, user: sqlite3.Row,
                metric_id: int, *, real: sqlite3.Connection,
                saved_week: Optional[date] = None) -> HTMLResponse:
    """Everything one saved number changes, in one out-of-band response.

    The ROW, not the cell: a number moves the last-week chip, the month total,
    the trend and the streak badge, all sibling cells of the same <tr>. And
    the lede with it - "0 of 5 on goal" and a "Needs you" card asking for the
    number just added are the rows added up, so leaving them behind puts a
    sentence on screen that the row directly under it contradicts. Then a
    toast saying what was saved, and the My numbers badge.

    The SHAPE is load-bearing and easy to break. htmx picks its fragment parser
    from the response's first tag (makeFragment): lead with <tr> and it wraps
    the whole body in <table><tbody>, and the HTML parser silently drops any
    <div> sibling - the lede swap goes missing with no error anywhere. So the
    div comes first, which selects the generic parser, and the row travels
    inside its own <table> so it survives that parser in turn. Every piece is
    hx-swap-oob (htmx's OOB scan is a deep querySelectorAll, so nesting is
    fine), and what is left for the form's own target (#quickedit) is
    nothing at all."""
    now = datetime.now(timezone.utc)
    vm = gridm.build_grid(con, now)
    section, row = next(((s, r) for s in vm.sections for r in s.rows
                         if r.metric_id == metric_id), (None, None))
    if row is None:
        raise HTTPException(404)
    b = _board_ctx(request, con, user, real, now)
    saved = ""
    if saved_week is not None:
        cell = next((c for c in row.cells if c.week == saved_week), None)
        if cell is not None:
            shown = cell.display
            if row.metric_type == "status":
                shown = {"G": "Green", "Y": "Yellow", "R": "Red"}.get(cell.raw, shown)
            day = gridm.short_date(saved_week)
            # A cleared client goes back to carrying its last amount, so the
            # cell is not empty and nothing new was saved.
            saved = (f"Cleared: {row.name}, {day} keeps {shown}"
                     if cell.auto == automrr.CARRIED else
                     f"Saved: {row.name}, {day} = {shown}" if shown
                     else f"Cleared: {row.name}, {day}")
    # A client's amount also moves the MRR rows that add up from it.
    cfg = automrr.config(con)
    moved = ({cfg.total_id, cfg.change_id}
             if cfg and metric_id in {c.id for c in cfg.clients} else set())
    also = [(s, r) for s in vm.sections for r in s.rows if r.metric_id in moved]
    missing = None
    if user["role"] != "viewer":
        # The badge counts the REAL db, as every page load does.
        missing = len(entry_ops.missing_due_metrics(real, user["id"], now))
    html = templates.env.from_string(
        '{% from "_grid_table.html" import metric_row, show_sum %}'
        '{% from "_lede.html" import lede_block %}'
        '{% from "_nav_badge.html" import mynumbers_badge %}'
        '{% from "_icons.html" import icon %}'
        '<div id="board-lede" hx-swap-oob="true">{{ lede_block(lede, needs, b.oto_on, b.note) }}</div>'
        '<div id="quickedit" hx-swap-oob="innerHTML"></div>'
        '{% if saved %}<div id="toast" class="toast-mount" role="status" aria-live="polite"'
        ' hx-swap-oob="true"><div class="toast">{{ icon("ok") }}<span>{{ saved }}</span>'
        '</div></div>{% endif %}'
        '{% if missing is not none %}{{ mynumbers_badge(missing, true) }}{% endif %}'
        '<table hidden><tbody>'
        '{{ metric_row(vm, row, b, show_sum=(show_sum(section) == "1"),'
        ' oob=true, saved=(saved != "")) }}'
        '{% for s, r in also %}{{ metric_row(vm, r, b, show_sum=(show_sum(s) == "1"),'
        ' oob=true) }}{% endfor %}'
        '</tbody></table>'
    ).render(vm=vm, row=row, section=section, b=b, saved=saved, missing=missing,
             also=also,
             lede=gridm.build_lede(vm, b["oto_on"]), needs=_needs(vm, b))
    return HTMLResponse(html)


# ------------------------------------- own-metric writes for Slack-link sessions
def require_editor_own_metric(metric_id: int, request: Request,
                              user=Depends(require_editor),
                              con: sqlite3.Connection = Depends(data_db_dep)):
    """require_editor, plus: a Slack-link (limited) session may only touch a
    metric it OWNS. auth.link_scope_allows lets the path through; ownership
    needs the metric row, so it is checked here, as a dependency, so a route
    cannot forget it. A full session is unchanged. Same DRI rule as
    _link_session_owns on the 1-3-1 routes."""
    if is_limited(request):
        m = con.execute("SELECT dri_user_id FROM metrics WHERE id = ?",
                        (metric_id,)).fetchone()
        if m is None or m["dri_user_id"] != _data_actor_id(con, user):
            raise full_login_required(request)
    return user


# ------------------------------------------------- quick edit (board pencil)
# How much one tap of - / + moves a numeric value. One, because the job this
# exists for is "someone rang, that is one more": counts are what people carry
# off a call. A metric measured in thousands is typed, not tapped, and the
# field is right there.
QUICK_STEP = 1
# Pages other than the board that open the same dialog; a save from one of
# them reloads that page instead of swapping a board row.
QUICK_ORIGINS = ("ceo",)


def _quick_quarters(con: sqlite3.Connection, now: datetime) -> list[tuple[int, int]]:
    """Every quarter the board shows a week of, plus last week's and this
    week's. A cell click names its week, and a week the dialog cannot offer
    would silently fall back to a different one - so the dialog must reach
    every column the board draws, not just the current quarter."""
    weeks = list(gridm.board_weeks(con, now))
    weeks += [wk.last_closed_week(now), wk.current_week(now)]
    out: list[tuple[int, int]] = []
    for w in sorted(weeks):
        q = wk.quarter_of(w)
        if q not in out:
            out.append(q)
    return out


def _quick_points(con: sqlite3.Connection, metric_id: int, now: datetime):
    """(metric VM, every scored point by week, the weeks its quick editor can
    write - newest first).

    build_metric is reused rather than re-queried: it already scores a metric
    week by week WITH the target each week was judged against, so the dialog
    and /m/{id} cannot disagree about what a week was worth. Its default
    quarter is last week's; every other quarter the board window touches is
    fetched too (_quick_quarters), so any cell the board shows can be opened
    - including the current week in the first days of a new quarter."""
    mvm = gridm.build_metric(con, metric_id, now)
    if mvm is None:
        raise HTTPException(404)
    by_week = {p.week: p for p in mvm.points}
    for y, q in _quick_quarters(con, now):
        if (y, q) == (mvm.year, mvm.quarter):
            continue
        other = gridm.build_metric(con, metric_id, now, year=y, quarter=q)
        if other is not None:
            by_week.update({p.week: p for p in other.points})
    points = sorted((p for p in by_week.values() if p.editable),
                    key=lambda p: p.week, reverse=True)
    return mvm, by_week, points


def _point_word(m, p) -> str:
    if p is None or p.raw is None:
        return ""
    if m.metric_type == "status":
        return {"G": "Green", "Y": "Yellow", "R": "Red"}.get(p.raw, p.display)
    return p.display


def _quick_render(request: Request, con: sqlite3.Connection, user: sqlite3.Row,
                  metric_id: int, week: str, *, err: Optional[str] = None,
                  value: Optional[str] = None, origin: str = "") -> HTMLResponse:
    now = datetime.now(timezone.utc)
    mvm, by_week, points = _quick_points(con, metric_id, now)
    if not points:
        raise HTTPException(422, "This metric has no week to enter yet")
    sel = next((p for p in points if p.week == mvm.last_closed), points[0])
    if week:
        sel = next((p for p in points if p.week.isoformat() == week), sel)
    # "Week before 7": the number typed last time is what makes this one
    # easy to type. It may sit in the quarter before the window.
    prev_week = sel.week - timedelta(days=7)
    prev = by_week.get(prev_week)
    if prev is None:
        y, q = wk.quarter_of(prev_week)
        older = gridm.build_metric(con, metric_id, now, year=y, quarter=q)
        if older is not None:
            prev = next((p for p in older.points if p.week == prev_week), None)
    goal = sel.target_display if sel.target_display != "-" else ""
    if mvm.metric_type == "status" and goal in ("", "G"):
        goal = "Green"
    last = con.execute(
        "SELECT source FROM entry_audit WHERE metric_id = ? ORDER BY id DESC LIMIT 1",
        (metric_id,)).fetchone()
    computed = sel.auto in automrr.COMPUTED
    return render(request, "_quick_edit.html",
                  parts=[(c.id, c.name, gridm.fmt_value("numeric", mvm.unit, v) if v is not None
                          else "No amount yet") for c, v in automrr.parts(con, now, sel.week)]
                  if computed else None, m=mvm, sel=sel, points=points,
                  err=err, value=value, step=QUICK_STEP, origin=origin,
                  prev=prev if prev is not None and prev.raw is not None else None,
                  prev_display=_point_word(mvm, prev), goal_display=goal,
                  mine=(mvm.dri_user_id is not None
                        and mvm.dri_user_id == _data_actor_id(con, user)),
                  api_written=bool(last and last["source"] == "api"))


@app.get("/quick/{metric_id}", response_class=HTMLResponse)
def quick_edit_form(metric_id: int, request: Request, week: str = "",
                    origin: str = "", user=Depends(require_editor_own_metric),
                    con: sqlite3.Connection = Depends(data_db_dep)):
    return _quick_render(request, con, user, metric_id, week,
                         origin=origin if origin in QUICK_ORIGINS else "")


@app.post("/quick/{metric_id}/{week}", response_class=HTMLResponse)
def quick_edit_save(metric_id: int, week: str, request: Request,
                    value: str = Form(""), origin: str = Form(""),
                    user=Depends(require_editor_own_metric),
                    con: sqlite3.Connection = Depends(data_db_dep),
                    real: sqlite3.Connection = Depends(db_dep)):
    """Save and swap the row behind the dialog out of band.

    A bad number re-renders the DIALOG with the message rather than returning
    422: htmx does not swap a 4xx, so the person typing "twelve" would see
    nothing happen at all - the one outcome worse than an error."""
    m = _metric_or_404(con, metric_id)
    w = wk.parse_week(week)
    if w > wk.current_week(datetime.now(timezone.utc)):
        raise HTTPException(422, "Future week")
    actor = _data_actor_id(con, _real_actor(request, user))
    try:
        entry_ops.save_value(con, m, w, value, source="manual", user_id=actor)
    except ValueError as e:
        origin = origin if origin in QUICK_ORIGINS else ""
        return _quick_render(request, con, user, metric_id, week, err=str(e),
                             value=value, origin=origin)
    con.commit()
    if origin in QUICK_ORIGINS:
        # Not the board: there is no row to swap, and a CEO metric may sit in
        # a hidden section _render_row cannot find. One number moves a ring,
        # a ratio, the margin and the bars, so the page simply reloads - and
        # the reload says what was saved (HX-Refresh drops any state, so the
        # message rides a one-shot cookie).
        resp = HTMLResponse("", headers={"HX-Refresh": "true"})
        return set_flash(resp, _saved_line(con, m, w))
    # Empty body for #quickedit (the dialog goes away) plus the refreshed row,
    # the lede, a toast and the badge, which land by id.
    return _render_row(request, con, user, metric_id, real=real, saved_week=w)


def _saved_line(con: sqlite3.Connection, m: sqlite3.Row, w: date) -> str:
    """"Saved: Revenue $64,000 for week of Dec 7" - read back from the entry,
    so it states what was stored, not what was typed."""
    e = con.execute("SELECT value_numeric, value_status FROM entries "
                    "WHERE metric_id = ? AND week_start = ?",
                    (m["id"], w.isoformat())).fetchone()
    if e is None:
        return f"Cleared: {m['name']} for week of {w.strftime('%b %-d')}"
    raw = e["value_status"] if m["metric_type"] == "status" else e["value_numeric"]
    return (f"Saved: {m['name']} {gridm.fmt_value(m['metric_type'], m['unit'], raw)} "
            f"for week of {w.strftime('%b %-d')}")


# ---------------------------------------------------------------- my numbers
# My numbers and catch-up read and write the REAL db, always: db_dep, never
# data_db_dep. Screenshot mode changes what the Board and the TV SHOW. A
# number typed here is a real number, and the Slack nudge keeps asking for
# the real one, so saving it into the throwaway copy was a write that
# vanished at midnight while the person believed they were done.

_STATE_WORD = {"G": "Green", "Y": "Yellow", "R": "Red"}


def _say_value(row, cell) -> str:
    """A cell's value in words a person reads: Green, not G."""
    if row.metric_type == "status":
        return _STATE_WORD.get(cell.raw, "")
    return cell.display


def _ck_context(row, sel, prev, label: str) -> list[str]:
    """The small line under a name: 'Week before 7 · Goal 6', as its parts
    (each is kept whole when the line wraps). The number they
    gave last time is the context that makes this one quick to type, and for
    a point-in-time metric (MRR) it is usually the answer. The goal is the
    SELECTED week's own target (Cell.target), never the current week's."""
    if sel is not None and sel.auto == automrr.CARRIED:
        # Already filled in: say why, or a box nobody typed in looks odd.
        return [f"Same as {gridm.short_date(sel.auto_since)}. Change it only if it changed"]
    parts = []
    if prev is not None and prev.state != "na":
        if prev.raw is not None:
            parts.append(f"{label} {_say_value(row, prev)}")
        elif prev.state == "stale":
            parts.append(f"{label}: late")
        elif prev.state == "pending":
            parts.append(f"{label}: not in yet")
    if (sel is not None and sel.target is not None
            and row.metric_type == "numeric"):
        parts.append("Goal " + gridm.fmt_value(row.metric_type, row.unit, sel.target))
    return parts


def _ck_error(metric: sqlite3.Row) -> str:
    """What a bad value says. entry_ops' own message ("Not a number: '12
    posts'") is for the API; a person needs to be told what to type."""
    if metric["metric_type"] == "status":
        return "Pick Green, Yellow or Red"
    if metric["metric_type"] == "binary":
        return "Pick Yes or No"
    return "Type just the number, like 12"


def _checkin_items(con: sqlite3.Connection, uid: Optional[int], now: datetime,
                   sel_week: Optional[date] = None):
    """The user's owned metrics as check-in rows, focused on ONE week: `sel`
    is the cell being entered, `prev` the week before it, and `earlier` the
    remaining editable weeks, for catch-up.

    The page is week-major because the job is: Monday's task is "last week, all
    of them", not "this metric, all its weeks". Selecting the current week
    instead is what early entry became - one control at the top rather than a
    second field on all eleven rows.

    Order is the board's own order - section, then sort_order - not
    missing-first. The list is short enough to see whole, and one that
    reshuffles itself every week is one nobody learns the shape of; emphasis is
    carried by state, not position. Every save is audited like any other write."""
    vm = gridm.build_grid(con, now)
    due = vm.last_closed
    sel_week = sel_week or due
    prev_week = sel_week - timedelta(days=7)
    label = "Last week" if sel_week == vm.current_week else "Week before"
    items = []
    for s in vm.sections:
        for r in s.rows:
            if r.dri_user_id != uid:
                continue
            by_week = {c.week: c for c in r.cells}
            sel = by_week.get(sel_week)
            prev = by_week.get(prev_week)
            due_cell = by_week.get(due)
            # Works itself out this week, so it is not on the list or in its
            # counts. Its weeks from before that are still typed ones, and
            # catch-up is where they are corrected.
            computed = sel is not None and sel.auto in automrr.COMPUTED
            earlier = [c for c in r.cells
                       if c.week < due and c.week != sel_week and c.editable
                       and c.auto not in automrr.COMPUTED]
            earlier.reverse()
            items.append({
                "row": r, "section": s.name, "computed": computed,
                "sel": sel, "prev": prev,
                "context": _ck_context(r, sel, prev, label),
                "missing": bool(sel and sel.raw is None and sel.editable),
                "due_missing": bool(due_cell and due_cell.editable
                                    and due_cell.raw is None),
                "earlier": earlier,
                "earlier_missing": sum(1 for c in earlier if c.raw is None),
            })
    return vm, items


def _checkin_groups(items):
    """Items grouped into (section name, rows) runs, preserving board order."""
    groups = []
    for i in items:
        if i["computed"]:
            continue
        if not groups or groups[-1][0] != i["section"]:
            groups.append((i["section"], []))
        groups[-1][1].append(i)
    return groups


def _checkin_progress(items) -> dict:
    """Counts for the header: how much of the selected week's job is done, and
    how much history is still open. `total` counts only cells that can actually
    be entered, so a metric that started mid-quarter - or was archived - never
    leaves the week permanently unfinishable. `due_missing` is the DUE week's
    count whichever tab is open: the early tab points back at it."""
    live = [i for i in items if i["sel"] and i["sel"].editable and not i["computed"]]
    return {
        "total": len(live),
        "entered": sum(1 for i in live if i["sel"].raw is not None),
        "missing": sum(1 for i in live if i["sel"].raw is None),
        "gaps": sum(i["earlier_missing"] for i in items),
        "due_missing": sum(1 for i in items if i["due_missing"] and not i["computed"]),
    }


def _checkin_ctx(vm, items, sel_week: date) -> dict:
    """What the page header, the links under the list and every save's
    out-of-band swaps are drawn from - one place, so the page and a save
    cannot disagree about whether you are done."""
    prog = _checkin_progress(items)
    is_early = sel_week == vm.current_week
    return {"vm": vm, "prog": prog, "sel_week": sel_week, "is_early": is_early,
            "due_week": vm.last_closed,
            "due_done": prog["due_missing"] == 0,
            # The done moment: the due week, every number in. Never on the
            # early tab - a week that is not over yet is not finished.
            "done": (not is_early and prog["total"] > 0
                     and prog["entered"] == prog["total"])}


@app.get("/checkin", response_class=HTMLResponse)
def checkin_page(request: Request, t: str = "", saved: str = "", week: str = "",
                 next: str = "",
                 con: sqlite3.Connection = Depends(db_dep),
                 real: sqlite3.Connection = Depends(db_dep)):
    """One focused page: enter your own numbers. Reached from the nav, the
    post-login redirect, or a Slack magic link (?t=) that signs the DRI in.
    A link may carry next= (the red DM's /m/<id> or /131/...), where the
    browser goes once signed in."""
    user = user_from_request(request, real)
    if t:
        dest = _link_next(next)
        if user is not None:
            # Already signed in: just go where the link points, and drop the
            # token from the address bar.
            return RedirectResponse(dest, status_code=303)
        uid = consume_magic_link(real, t)
        if uid is None:
            # Expired, replaced or mistyped: say so, and keep the destination.
            params = {"why": "expired"}
            if dest != "/checkin":
                params["next"] = dest
            return RedirectResponse("/login?" + urlencode(params), status_code=303)
        # LIMITED session (auth.CHECKIN_SCOPE): your own numbers, your own
        # 1-3-1s, read the board - for 12 hours. Never the owner's full role:
        # an admin's nudge must not be an admin session.
        token = create_session(real, uid, scope=CHECKIN_SCOPE)
        resp = RedirectResponse(dest, status_code=303)  # clean URL
        resp.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax",
                        max_age=int(session_ttl(CHECKIN_SCOPE).total_seconds()),
                        secure=request.url.scheme == "https")
        return resp
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if user["role"] == "viewer":
        raise HTTPException(403, "Viewers have no numbers to enter")
    now = datetime.now(timezone.utc)
    # Only the two weeks the tabs offer are selectable here; anything else is
    # catch-up, which has its own page. An unparseable ?week= falls back to the
    # due week rather than 404ing a bookmarked link.
    cur = wk.current_week(now)
    sel = cur if week == cur.isoformat() else None
    vm, items = _checkin_items(con, user["id"], now, sel)
    ctx = _checkin_ctx(vm, items, sel or vm.last_closed)
    n = saved if saved.isdigit() else ""
    # A finished week reads back as a list of answers with a Change button
    # each, not as a form still waiting for input.
    return render(request, "checkin.html", user=user, groups=_checkin_groups(items),
                  active="checkin", summary=ctx["done"], **ctx,
                  flash=(f"Added {n} number{'' if n == '1' else 's'}."
                         if n else None))


@app.post("/checkin/{metric_id}/{week}", response_class=HTMLResponse)
def checkin_save(metric_id: int, week: str, request: Request, value: str = Form(""),
                 view: str = Form(""), user=Depends(require_editor),
                 con: sqlite3.Connection = Depends(db_dep)):
    """Save one number and answer with what it changed.

    A bad value answers 200 with the row re-rendered around the TYPED text, a
    red box and what to type instead, and nothing is saved - the quick
    editor's rule: htmx does not swap a 4xx, so a 422 here was a box that
    silently kept "12 posts" and saved nothing. `view=catchup` answers with
    the catch-up page's row shape instead of the weekly one."""
    m = _metric_or_404(con, metric_id)
    # Yours only. This is the route a Slack-link session writes through, and
    # the save used to land BEFORE the ownership check found no row to show.
    if m["dri_user_id"] != user["id"]:
        raise HTTPException(403, "Not your metric")
    w = wk.parse_week(week)
    now = datetime.now(timezone.utc)
    if w > wk.current_week(now):
        raise HTTPException(422, "Future week")
    err = None
    try:
        entry_ops.save_value(con, m, w, value, source="manual",
                             user_id=_real_actor(request, user)["id"])
    except automrr.Computed as e:
        raise HTTPException(409, str(e)) from None
    except ValueError:
        err = _ck_error(m)
    else:
        con.commit()
    # Re-render for the week that was just written, so the swapped row and the
    # counter both describe the tab the person is actually looking at.
    vm, items = _checkin_items(con, user["id"], now, w)
    item = next((i for i in items if i["row"].metric_id == metric_id), None)
    if item is None:
        raise HTTPException(404)
    typed = value if err else None
    if view == "catchup":
        html = templates.env.from_string(
            '{% from "_checkin_row.html" import cu_row %}'
            '{{ cu_row(item, item.sel, err=err, typed=typed) }}').render(
            item=item, err=err, typed=typed)
        return HTMLResponse(html)
    if err:
        html = templates.env.from_string(
            '{% from "_checkin_row.html" import checkin_row %}'
            '{{ checkin_row(item, err=err, typed=typed) }}').render(
            item=item, err=err, typed=typed)
        return HTMLResponse(html)
    # One row swaps; the header (counter, tabs, or the "you're done" card),
    # the links under the list and the nav badge ride along out of band. They
    # are the only things outside the row that a single save changes.
    ctx = _checkin_ctx(vm, items, w)
    badge = len(entry_ops.missing_due_metrics(con, user["id"], now))
    html = templates.env.from_string(
        '{% from "_checkin_row.html" import checkin_row, ck_top, ck_links, nav_badge %}'
        '{{ checkin_row(item) }}'
        '<div id="ck-top" hx-swap-oob="innerHTML">{{ ck_top(ctx) }}</div>'
        '<div id="ck-links" hx-swap-oob="innerHTML">{{ ck_links(ctx) }}</div>'
        '{{ nav_badge(badge, oob=true) }}').render(item=item, ctx=ctx, badge=badge)
    return HTMLResponse(html)


# Where a check-in link may send you once it has signed you in: My numbers,
# a metric page, or a 1-3-1 - the pages a limited session can open. Anything
# else falls back to /checkin rather than bouncing off the scope check.
_LINK_NEXT = re.compile(r"^/(?:checkin(?:/[\w-]*)?|m/\d+|131/\d+/\d{4}-\d{2}-\d{2})$")


def _link_next(target: str) -> str:
    if target and _is_local_path(target) and _LINK_NEXT.match(target):
        return target
    return "/checkin"


# ------------------------------------------------------- catch up on gaps
def _catchup_render(request: Request, con: sqlite3.Connection, user: sqlite3.Row,
                    *, typed: Optional[dict] = None, bad: frozenset = frozenset(),
                    flash: Optional[str] = None) -> HTMLResponse:
    now = datetime.now(timezone.utc)
    vm, items = _checkin_items(con, user["id"], now)
    prog = _checkin_progress(items)          # counted before the filter below
    items = [i for i in items if i["earlier"]]
    weeks = sorted({c.week for i in items for c in i["earlier"]}, reverse=True)
    cells = {(i["row"].metric_id, c.week): c for i in items for c in i["earlier"]}
    # The job, one box per row: only the weeks with nothing in them. Board
    # order, newest week first within a metric. Every week stays reachable
    # behind "Show all weeks", for a correction.
    blanks = [(i, c) for i in items for c in i["earlier"] if c.raw is None]
    return render(request, "checkin_catchup.html", user=user, vm=vm,
                  active="checkin", items=items, weeks=weeks, cells=cells,
                  blanks=blanks, prog=prog, typed=typed or {}, bad=bad,
                  open_all=bool(bad), flash=flash, flash_kind="err")


@app.get("/checkin/catch-up", response_class=HTMLResponse)
def checkin_catchup(request: Request, user=Depends(require_editor),
                    con: sqlite3.Connection = Depends(db_dep)):
    """Older weeks, in a room of their own: a list of just the empty boxes,
    each saving on its own like /checkin. It is deliberately NOT on /checkin:
    a gap from two months ago reopening the weekly page every Monday is how
    the weekly page became unusable."""
    return _catchup_render(request, con, user)


async def raw_form(request: Request) -> dict:
    """Raw form fields, for the routes whose field NAMES are data: the catch-up
    matrix posts one field per metric-week, the targets page one pair per
    metric. Async on purpose - request.form() has to be awaited, while the
    endpoints stay sync so their sqlite connection keeps to the thread that
    opened it. Field names are data, never authorisation: both callers
    re-check what the person may write."""
    return {k: v for k, v in (await request.form()).multi_items()
            if isinstance(v, str)}


@app.post("/checkin/catch-up")
def checkin_catchup_save(request: Request, user=Depends(require_editor),
                         form: dict = Depends(raw_form),
                         con: sqlite3.Connection = Depends(db_dep)):
    """The "Show all weeks" matrix: save every CHANGED cell. Unchanged fields
    are skipped rather than re-saved: a no-op write would still land in
    entry_audit, and an audit trail padded with rows that changed nothing is
    one nobody reads. A bad box re-renders the page (200) with everything the
    person typed still in it; the good boxes are saved."""
    now = datetime.now(timezone.utc)
    actor = _real_actor(request, user)["id"]
    owned = {m["id"] for m in con.execute(
        "SELECT id FROM metrics WHERE dri_user_id = ? AND archived_at IS NULL",
        (user["id"],))}
    saved, bad = 0, set()
    for key, value in form.items():
        if not key.startswith("v:"):
            continue
        _, mid, week = key.split(":", 2)
        # The original is posted alongside so "unchanged" is decided on what the
        # person was actually shown, not on a re-read that a concurrent write
        # (an API writer, say) may already have moved.
        if value.strip() == form.get(f"o:{mid}:{week}", "").strip():
            continue
        if int(mid) not in owned:
            raise HTTPException(403, "Not your metric")
        m = _metric_or_404(con, int(mid))
        w = wk.parse_week(week)
        if w > wk.current_week(now):
            raise HTTPException(422, "Future week")
        try:
            entry_ops.save_value(con, m, w, value, source="manual", user_id=actor)
            saved += 1
        except ValueError:
            bad.add(key)
    con.commit()
    if bad:
        n = len(bad)
        return _catchup_render(
            request, con, user, typed=form, bad=frozenset(bad),
            flash=(f"{n} box{'' if n == 1 else 'es'} need{'s' if n == 1 else ''} "
                   "just a number, like 12. The rest are saved."))
    # Back to the weekly page once the backfill lands: catching up is a job you
    # finish and leave, not a place to stay.
    return RedirectResponse(f"/checkin?saved={saved}", status_code=303)


# ------------------------------------------------------------- metric page
# :int so "/m/5.csv" falls through to metric_csv below instead of failing
# validation here.
@app.get("/m/{metric_id:int}", response_class=HTMLResponse)
def metric_page(metric_id: int, request: Request, year: int = 0, quarter: int = 0,
                user=Depends(require_viewer),
                con: sqlite3.Connection = Depends(data_db_dep),
                real: sqlite3.Connection = Depends(db_dep)):
    """Everything about one metric, in one place: the quarter week by week
    against its target, who owns it, every write with its source, and the
    1-3-1s it has caused. Reads the same scoring path as the board."""
    now = datetime.now(timezone.utc)
    mvm = gridm.build_metric(con, metric_id, now,
                             year or None, quarter or None)
    if mvm is None:
        raise HTTPException(404)
    oto = features.oto_enabled(real)
    otos = [] if not oto else con.execute(
        """SELECT o.*, u.display_name AS author FROM one_three_ones o
           LEFT JOIN users u ON u.id = o.created_by
           WHERE o.metric_id = ? ORDER BY o.week_start DESC""",
        (metric_id,)).fetchall()
    # Audit rows live in the same db as the entries they describe, so demo mode
    # shows the demo copy's history rather than the real company's.
    # "Enter" is only offered to the person whose page it would actually work
    # on: /checkin lists the metrics you own, so an editor who is not the DRI
    # would follow the link and find the metric missing.
    demo_on = features.screenshot_mode_on(real, now)
    # Admins re-own the metric right here, where its owner is shown. Not in
    # demo mode: the page reads the demo db, and its ids mean nothing in the real one.
    owners = (real.execute("SELECT id, display_name FROM users WHERE is_active = 1 "
                           "ORDER BY display_name").fetchall()
              if user["role"] == "admin" and not demo_on and not mvm.archived else None)
    return render(request, "metric.html", user=user, active="grid", m=mvm,
                  audit=_audit_items(con, metric_id, limit=40), otos=otos,
                  owners=owners,
                  can_edit=user["role"] in ("editor", "admin"),
                  can_enter=(user["role"] != "viewer" and not mvm.archived
                             and mvm.dri_user_id == _data_actor_id(con, user)),
                  oto=oto, demo_on=demo_on)


# ---------------------------------------------------------------- CSV export
def _csv_response(body: bytes, filename: str) -> Response:
    return Response(body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"',
                             "Cache-Control": "no-store"})


@app.get("/export.csv")
def board_csv(user=Depends(require_viewer),
              con: sqlite3.Connection = Depends(data_db_dep)):
    """The board's window as rows: what anyone who can see the board can see,
    hidden sections left out exactly as the board leaves them out."""
    vm = gridm.build_grid(con, datetime.now(timezone.utc))
    name = f"scorecard-{vm.weeks[0].isoformat()}-to-{vm.weeks[-1].isoformat()}.csv"
    return _csv_response(exportm.to_csv(exportm.BOARD_HEADER, exportm.board_rows(vm)),
                         name)


@app.get("/m/{metric_id:int}.csv")
def metric_csv(metric_id: int, user=Depends(require_viewer),
               con: sqlite3.Connection = Depends(data_db_dep)):
    """One metric, every week since it started - readable by anyone who can
    open its /m page."""
    m = _metric_or_404(con, metric_id)
    rows = exportm.history_rows(con, m, datetime.now(timezone.utc))
    return _csv_response(exportm.to_csv(exportm.HISTORY_HEADER, rows),
                         f"{exportm.filename_slug(m['name'])}-history.csv")


# ---------------------------------------------------------------- 1-3-1
def _link_session_owns(request: Request, con: sqlite3.Connection, user,
                       m: sqlite3.Row) -> None:
    """A check-in-link session may file a 1-3-1 only for a metric it owns -
    the same DRI rule /checkin applies. auth's allowlist lets /131/ through;
    ownership needs the metric row, so it is checked here."""
    if is_limited(request) and m["dri_user_id"] != _data_actor_id(con, user):
        raise full_login_required(request)


def _oto_or_404(real: sqlite3.Connection) -> None:
    """The 1-3-1 is a setting, off by default (features.oto_enabled). Off, its
    pages do not exist: a link from an old DM lands on a 404, not a form."""
    if not features.oto_enabled(real):
        raise HTTPException(404)


def _oto_back(nxt: str) -> str:
    """Where a filed 1-3-1 returns to: the page it was opened from when that
    is a local path, else the board."""
    return nxt if nxt and _is_local_path(nxt) else "/"


@app.get("/131/{metric_id}/{week}", response_class=HTMLResponse)
def one_three_one_page(metric_id: int, week: str, request: Request,
                       next: str = "",
                       user=Depends(require_editor),
                       con: sqlite3.Connection = Depends(data_db_dep),
                       real: sqlite3.Connection = Depends(db_dep)):
    _oto_or_404(real)
    m = _metric_or_404(con, metric_id)
    _link_session_owns(request, con, user, m)
    w = wk.parse_week(week)
    dri = con.execute(
        "SELECT display_name FROM users WHERE id = ?", (m["dri_user_id"],)
    ).fetchone() if m["dri_user_id"] else None
    existing = con.execute(
        """SELECT o.*, u.display_name AS author FROM one_three_ones o
           JOIN users u ON u.id = o.created_by
           WHERE o.metric_id = ? AND o.week_start = ?
             AND o.superseded_at IS NULL""",
        (metric_id, week)).fetchone()
    superseded = con.execute(
        """SELECT o.*, u.display_name AS author FROM one_three_ones o
           JOIN users u ON u.id = o.created_by
           WHERE o.metric_id = ? AND o.week_start = ?
             AND o.superseded_at IS NOT NULL
           ORDER BY o.id DESC""", (metric_id, week)).fetchall()
    # The evidence, above the form. Whoever files this has to reconstruct the
    # metric's last two months from memory otherwise, in another tab.
    mvm = gridm.build_metric(con, metric_id, datetime.now(timezone.utc))
    # "Red last week" only when that week really was red: a 1-3-1 opened for
    # a week that is not (an old link, a revision) must not say so.
    pt = {p.week: p for p in mvm.points}.get(w)
    return render(request, "onethreeone.html", user=user, active="grid",
                  metric=m, dri_name=dri["display_name"] if dri else None,
                  week=week, week_date=w, existing=existing, m=mvm,
                  week_red=bool(pt and pt.state == "red"),
                  back=_oto_back(next),
                  superseded=[dict(r, options=json.loads(r["options_json"]))
                              for r in (dict(x) for x in superseded)],
                  revise=bool(request.query_params.get("revise")),
                  existing_options=json.loads(existing["options_json"]) if existing else [])


@app.post("/131/{metric_id}/{week}")
def one_three_one_save(metric_id: int, week: str, request: Request,
                       problem: str = Form(...), option1: str = Form(...),
                       option2: str = Form(...), option3: str = Form(...),
                       recommendation: str = Form(...), next: str = Form(""),
                       user=Depends(require_editor),
                       con: sqlite3.Connection = Depends(data_db_dep),
                       real: sqlite3.Connection = Depends(db_dep)):
    _oto_or_404(real)
    m = _metric_or_404(con, metric_id)
    _link_session_owns(request, con, user, m)
    wk.parse_week(week)
    # Supersede rather than overwrite, and never silently drop the write: the
    # old INSERT OR IGNORE discarded a second filing without a word, which is
    # the one place in this app where a write vanished without saying so.
    con.execute(
        """UPDATE one_three_ones SET superseded_at = datetime('now')
           WHERE metric_id = ? AND week_start = ? AND superseded_at IS NULL""",
        (metric_id, week))
    con.execute(
        """INSERT INTO one_three_ones
           (metric_id, week_start, problem, options_json, recommendation, created_by)
           VALUES (?,?,?,?,?,?)""",
        (metric_id, week, problem, json.dumps([option1, option2, option3]),
         recommendation, _data_actor_id(con, _real_actor(request, user))))
    return set_flash(
        RedirectResponse(_oto_back(next), status_code=303),
        f"Saved your 1-3-1 for {m['name']}. Bring it to the team meeting.")


# ---------------------------------------------------------------- TV display
def _check_display_token(con: sqlite3.Connection, token: str) -> None:
    expected = dbm.get_setting(con, "display_token") or ""
    if not token or not expected or not hmac.compare_digest(
            token.encode(), expected.encode()):
        raise HTTPException(403, "Bad display token")


def _on_local_network(request: Request) -> bool:
    """True when the caller is on a private, loopback or link-local address.
    Behind the reverse proxy this is the forwarded client address (uvicorn
    --proxy-headers), so internet visitors arrive as public IPs; a kiosk on the
    office network reaches the app through the router and shows up private."""
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local


_TV_REFUSED = ("The TV link is only available on the office network. An admin "
               "can copy the display link from Admin > Settings.\n")


@app.get("/tv")
def tv_shortcut(request: Request, view: str = "",
                con: sqlite3.Connection = Depends(db_dep)):
    """Typeable shortcut for a TV/kiosk browser: looks up the current display
    token server-side and 302-redirects to /display. 302 (not 301/308) so the
    redirect is never cached and keeps working after the token is rotated.
    /tv?view=ceo is a screen that holds one view instead of rotating.

    It hands out the display credential, so it answers the LOCAL network only:
    the public site proxies every path, and an unguarded /tv made the whole
    board public to anyone who guessed the URL."""
    if not _on_local_network(request):
        return PlainTextResponse(_TV_REFUSED, status_code=403)
    token = dbm.get_setting(con, "display_token") or ""
    pin = f"&view={view}" if view in TV_VIEWS else ""
    return RedirectResponse(f"/display?token={token}{pin}", status_code=302)


def _tv_context(con: sqlite3.Connection, real: sqlite3.Connection):
    """`con` is the data db (the demo copy in screenshot mode); every switch
    is read from `real`, where settings live."""
    now = datetime.now(timezone.utc)
    return (gridm.build_tv(con, now, oto=features.oto_enabled(real)),
            now.astimezone(wk.BUSINESS_TZ).strftime("%-I:%M %p"))


def _screensaver_active(con: sqlite3.Connection, now: datetime) -> bool:
    """Settings live in the REAL db (`con` must not be the demo copy)."""
    if dbm.get_setting(con, "screensaver_enabled", "0") != "1":
        return False
    return wk.in_nightly_window(
        now,
        dbm.get_setting(con, "screensaver_start", "21:00") or "",
        dbm.get_setting(con, "screensaver_end", "06:00") or "")


# ---- switchable TV views
# Rebuilt server-side after the five client-switched views were removed in
# 71944be. The board stays the default and the others are built from the SAME
# TvVM that gridm.build_tv already returns - a view is a different arrangement
# of the one board, never a second query path.
TV_VIEWS = ("board", "act", "key", "ceo", "clients")
TV_VIEW_LABELS = {"board": "Full board",
                  "act": "Needs you",
                  "key": "Key numbers",
                  "ceo": "CEO metrics",
                  "clients": "Clients"}
TV_ROTATE_DEFAULT = 45
CEO_TV_MIN_NUMBERS = 4
# The poll is the only thing that advances a rotation, so a period shorter than
# it would just be the poll interval with extra steps.
TV_ROTATE_MIN = 10


def _enabled_views(con: sqlite3.Connection) -> list[str]:
    raw = dbm.get_setting(con, "display_views", "board") or ""
    views = [v.strip() for v in raw.split(",") if v.strip() in TV_VIEWS]
    return views or ["board"]


def _view_has_content(view: str, tv) -> bool:
    """Whether a view has anything to say right now.

    Rotation skips the ones that do not. An unattended TV showing an empty
    panel for 45 seconds reads as broken, and 'Act on this' is empty exactly
    when the company is doing well - the best case must not look like a
    fault."""
    if view == "act":
        return bool(tv.needs)
    if view == "key":
        return any(r.is_key for col in tv.columns for sec in col for r in sec.rows)
    if view == "ceo":
        # Mostly-empty tiles are a setup screen, not a board: the view earns
        # its turn once four of the seven show a number.
        return bool(tv.ceo and tv.ceo.numbers >= CEO_TV_MIN_NUMBERS)
    if view == "clients":
        return bool(tv.roster)
    return True


def _tv_view(con: sqlite3.Connection, tv, now: datetime, override: str = "") -> str:
    """The view this render shows: an explicit ?view= if it is enabled and has
    content, otherwise the clock-driven rotation over the enabled views."""
    enabled = _enabled_views(con)
    seconds = _rotate_seconds(con)
    # The one view that enrols itself: once the board has had to fold clients
    # away, the Clients wall joins a rotating TV, so the list can outgrow the
    # board without anyone revisiting Settings or anyone being off screen for
    # good. Unticked, it leaves again as soon as everyone fits.
    if (seconds > 0 and "board" in enabled and "clients" not in enabled
            and any(sec.hidden for col in tv.columns for sec in col)):
        enabled = enabled + ["clients"]
    live = [v for v in enabled if _view_has_content(v, tv)]
    # The board's "+N" cell says where the rest went - only when true.
    tv.roster_rotates = seconds > 0 and "clients" in live and len(live) > 1
    # A pin (?view=) is a person's explicit choice - "Show on TV" on a page, or
    # a screen set up to hold one view - so it needs only to be a real view
    # with something on it. Settings decides what an UNATTENDED TV rotates
    # through; it does not veto a screen someone pointed at a view on purpose.
    if override in TV_VIEWS and _view_has_content(override, tv):
        return override
    return wk.rotation_pick(now, live or ["board"], seconds) or "board"


def _rotate_seconds(con: sqlite3.Connection) -> int:
    try:
        n = int(dbm.get_setting(con, "display_rotate_seconds",
                                str(TV_ROTATE_DEFAULT)) or 0)
    except ValueError:
        return TV_ROTATE_DEFAULT
    return 0 if n <= 0 else max(TV_ROTATE_MIN, n)


def _sleep_context(now: datetime) -> dict:
    local = now.astimezone(wk.BUSINESS_TZ)
    mins = local.hour * 60 + local.minute
    # A new spot every minute (the TV polls more often than that; the position
    # is a function of the minute, so it moves once a minute regardless), on two
    # different prime cycles so the pair doesn't retrace itself within a night.
    # 0-100 is safe at any font size: the clock offsets itself by its own
    # width/height, so it never hangs off an edge - see .tv-sleep-clock.
    return {"rendered_at": local.strftime("%-I:%M %p"),
            "top": (mins * 37) % 101, "left": (mins * 53) % 97}


@app.get("/display", response_class=HTMLResponse)
def display_page(request: Request, token: str = "", view: str = "",
                 real: sqlite3.Connection = Depends(db_dep),
                 con: sqlite3.Connection = Depends(data_db_dep)):
    _check_display_token(real, token)
    now = datetime.now(timezone.utc)
    if _screensaver_active(real, now):
        return render(request, "display.html", tv=None, token=token,
                      pinned="", sleep=_sleep_context(now))
    tv, rendered_at = _tv_context(con, real)
    # `pinned` rides into the poll URL so a human who chose a view keeps it;
    # the TV passes nothing and therefore rotates.
    return render(request, "display.html", tv=tv, token=token,
                  view=_tv_view(real, tv, now, view), pinned=view,
                  rendered_at=rendered_at,
                  screenshot_on=features.screenshot_mode_on(real, now))


@app.get("/display/body", response_class=HTMLResponse)
def display_body(request: Request, token: str = "", view: str = "",
                 real: sqlite3.Connection = Depends(db_dep),
                 con: sqlite3.Connection = Depends(data_db_dep)):
    _check_display_token(real, token)
    now = datetime.now(timezone.utc)
    if _screensaver_active(real, now):
        html = templates.env.get_template("_display_sleep.html").render(
            sleep=_sleep_context(now))
    else:
        tv, rendered_at = _tv_context(con, real)
        html = templates.env.get_template("_display_body.html").render(
            tv=tv, rendered_at=rendered_at,
            view=_tv_view(real, tv, now, view),
            screenshot_on=features.screenshot_mode_on(real, now))
    return HTMLResponse(f'<div class="board" id="tvroot">{html}</div>')


# ---------------------------------------------------------------- admin
@app.get("/admin", response_class=HTMLResponse)
def admin_root(user=Depends(require_admin),
               con: sqlite3.Connection = Depends(db_dep)):
    """Metrics is what an admin opens Admin for, week to week. Only when
    something is broken does Admin open on Settings instead, whose "Needs
    fixing" strip lists it with a Fix button per line. Local checks plus the
    cached Slack answers only: no network on the way in."""
    if readiness.needs_fixing(con, datetime.now(timezone.utc)):
        return RedirectResponse("/admin/settings", status_code=303)
    return RedirectResponse("/admin/metrics", status_code=303)


def _metric_writers(con: sqlite3.Connection) -> dict[int, dict]:
    """Who or what last wrote each metric, and whether an automation is
    involved at all.

    This is the page where the app's sharpest trap should become visible: a
    daily API writer upserts an ABSOLUTE value, so a number a person corrects
    on Tuesday is silently gone by Wednesday with nothing in the UI saying why.
    Finding that meant reading entry_audit for source='api'. Now the metric
    says so."""
    out: dict[int, dict] = {}
    for r in con.execute(
            """SELECT a.metric_id, a.source, a.changed_at,
                      u.display_name AS person, t.name AS token
               FROM entry_audit a
               LEFT JOIN users u ON u.id = a.actor_user_id
               LEFT JOIN api_tokens t ON t.id = a.actor_token_id
               ORDER BY a.id DESC"""):
        cur = out.setdefault(r["metric_id"], {"last": None, "by": None, "api": False})
        if cur["last"] is None:
            cur["last"] = r["changed_at"][:10]
            cur["by"] = r["person"] or r["token"] or "-"
            cur["source"] = r["source"]
        if r["source"] == "api":
            cur["api"] = True
            cur["api_token"] = r["token"] or "an API token"
    return out


@app.get("/admin/metrics", response_class=HTMLResponse)
def admin_metrics(request: Request, show_archived: int = 0,
                  template: str = "", created: int = 0, skipped: int = 0,
                  added: str = "", dup: str = "", add: int = 0,
                  done: str = "", m: int = 0, sec: int = 0,
                  user=Depends(require_admin),
                  con: sqlite3.Connection = Depends(db_dep)):
    writers = _metric_writers(con)
    # "done" + "m": the message that sits ON the row you just changed. Every
    # move, star, archive and save used to reload at the top of a long page.
    done_row = None
    if done in METRIC_DONE and m:
        row = con.execute("SELECT id, name, section_id, metric_type FROM metrics "
                          "WHERE id = ?", (m,)).fetchone()
        if row:
            done_row = {"id": row["id"], "name": row["name"], "kind": done,
                        "section_id": row["section_id"],
                        "numeric": row["metric_type"] == "numeric",
                        "text": METRIC_DONE[done]}
    sections, archived_total = [], 0
    for s in con.execute("SELECT * FROM sections ORDER BY sort_order, id"):
        rows = con.execute(
            """SELECT m.*, u.display_name AS dri_name FROM metrics m
               LEFT JOIN users u ON u.id = m.dri_user_id
               WHERE m.section_id = ? ORDER BY m.sort_order, m.id""", (s["id"],)).fetchall()
        live = [m for m in rows if not m["archived_at"]]
        arch = [m for m in rows if m["archived_at"]]
        archived_total += len(arch)
        # A section of R/Y/G rows is a roster (client health): adding to it is
        # a name and nothing else, so it gets its own one-field form with the
        # type fixed and the owner defaulted to whoever owns most of it.
        owners = Counter(m["dri_user_id"] for m in live if m["dri_user_id"])
        sections.append({**dict(s), "metrics": live, "archived": arch,
                         "is_roster": bool(live) and all(
                             m["metric_type"] == "status" for m in live),
                         "default_dri": owners.most_common(1)[0][0] if owners else None})
    users = con.execute(
        "SELECT * FROM users WHERE is_active = 1 ORDER BY display_name").fetchall()
    return render(request, "admin_metrics.html", user=user, active="metrics",
                  sections=sections, users=users, writers=writers,
                  archived_total=archived_total,
                  show_archived=bool(show_archived),
                  ceo_slots=ceom.SLOTS,
                  ceo_installed=(template == "ceo"),
                  ceo_created=created, ceo_skipped=skipped,
                  added=added, dup=dup, add_section=add, done=done_row,
                  sec_done=(done if done in SECTION_DONE and sec else ""),
                  sec_done_id=sec, section_done_text=SECTION_DONE.get(done, ""))


# What the row says after each action. Plain words, by the row.
METRIC_DONE = {
    "up": "Moved up.", "down": "Moved down.",
    "starred": "Starred. It is a key number now.", "unstarred": "Not a key number now.",
    "saved": "Saved.", "archived": "Archived. Its history is kept.",
    "restored": "Back on the board.",
    "added": "Added.",
}
SECTION_DONE = {"shown": "Section is on the board again.",
                "hidden": "Section hidden. It is off the board, My numbers and reminders."}


def _metric_back(metric_id: int, done: str) -> RedirectResponse:
    return RedirectResponse(f"/admin/metrics?done={done}&m={metric_id}#met-{metric_id}",
                            status_code=303)


@app.post("/admin/metrics/templates/ceo")
def install_ceo_template(user=Depends(require_admin),
                         con: sqlite3.Connection = Depends(db_dep)):
    """One click: the seven CEO metrics as ordinary rows in their own section,
    owned by whoever pressed the button (re-own them on Admin > Metrics).
    Slots that already resolve to a live metric are mapped, not duplicated -
    see ceo.install_template. The TV rotation is NOT touched: seven empty
    rows are not yet a board worth showing, and what the TV cycles through
    is a decision for Settings > TV views, never a side effect of adding
    metrics."""
    res = ceom.install_template(con, datetime.now(timezone.utc),
                                dri_user_id=user["id"])
    return RedirectResponse(
        f"/admin/metrics?template=ceo&created={len(res.created)}"
        f"&skipped={len(res.skipped)}", status_code=303)


@app.post("/admin/metrics/{metric_id}/move")
def move_metric(metric_id: int, dir: str = Form(...), user=Depends(require_admin),
                con: sqlite3.Connection = Depends(db_dep)):
    """Swap a metric with its neighbour inside its own section.

    sort_order has been in the schema from the start with no way to change it
    from the interface. Buttons rather than drag-and-drop: this is a rare,
    precise action, it has to work from a keyboard, and a swap of two rows is
    something a test can actually assert."""
    m = _metric_or_404(con, metric_id)
    rows = con.execute(
        "SELECT id, sort_order FROM metrics WHERE section_id = ? AND archived_at IS NULL "
        "ORDER BY sort_order, id", (m["section_id"],)).fetchall()
    ids = [r["id"] for r in rows]
    if metric_id not in ids:
        raise HTTPException(404)
    i = ids.index(metric_id)
    j = i - 1 if dir == "up" else i + 1
    if 0 <= j < len(ids):
        # Rewrite the whole section's order rather than swapping two values:
        # rows seeded with equal or NULL sort_order would otherwise swap into
        # a tie and stop moving.
        ids[i], ids[j] = ids[j], ids[i]
        for pos, mid in enumerate(ids):
            con.execute("UPDATE metrics SET sort_order = ? WHERE id = ?", (pos, mid))
    return _metric_back(metric_id, "up" if dir == "up" else "down")


@app.post("/admin/metrics/{metric_id}/key")
def toggle_key_metric(metric_id: int, user=Depends(require_admin),
                      con: sqlite3.Connection = Depends(db_dep)):
    m = _metric_or_404(con, metric_id)
    con.execute("UPDATE metrics SET is_key = 1 - is_key WHERE id = ?", (metric_id,))
    return _metric_back(metric_id, "unstarred" if m["is_key"] else "starred")


def _is_local_path(target: str) -> bool:
    """A redirect target that can only be a page of this app: one leading
    slash, never "//" (scheme-relative), never a backslash (browsers read
    "/\\host" as "//host"), and no whitespace or control characters, which
    browsers strip before parsing ("/\\t/host" is "//host" too)."""
    return (target.startswith("/") and not target.startswith("//")
            and "\\" not in target
            and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127
                        for ch in target))


@app.post("/admin/metrics/{metric_id}/owner")
def set_metric_owner(metric_id: int, dri_user_id: str = Form(""), next: str = Form(""),
                     user=Depends(require_admin),
                     con: sqlite3.Connection = Depends(db_dep)):
    """Reassign one metric from wherever it is shown, without the full edit
    form. Owning a metric is the most common change an admin makes, and it
    used to be reachable only behind Edit - where nobody looked for it."""
    m = _metric_or_404(con, metric_id)
    uid = int(dri_user_id) if dri_user_id else None
    # An inactive owner is a metric nobody is nudged about (see api._owner_or_422).
    if uid is not None and not con.execute(
            "SELECT 1 FROM users WHERE id = ? AND is_active = 1", (uid,)).fetchone():
        raise HTTPException(422, f"No active user {uid}")
    con.execute("UPDATE metrics SET dri_user_id = ? WHERE id = ?", (uid, metric_id))
    # Only ever back to a page of this app: never an open redirect.
    if not _is_local_path(next):
        next = f"/admin/metrics#sec-{m['section_id']}"
    return RedirectResponse(next, status_code=303)


@app.post("/admin/sections")
def add_section(name: str = Form(...), icon: str = Form("chart"),
                user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    mx = con.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 AS n FROM sections").fetchone()["n"]
    con.execute("INSERT INTO sections (name, icon, sort_order) VALUES (?,?,?)", (name, icon, mx))
    return RedirectResponse("/admin/metrics", status_code=303)


@app.post("/admin/sections/{section_id}/toggle")
def toggle_section(section_id: int, user=Depends(require_admin),
                   con: sqlite3.Connection = Depends(db_dep)):
    con.execute("UPDATE sections SET is_enabled = 1 - is_enabled WHERE id = ?", (section_id,))
    row = con.execute("SELECT is_enabled FROM sections WHERE id = ?", (section_id,)).fetchone()
    if row is None:
        raise HTTPException(404)
    done = "shown" if row["is_enabled"] else "hidden"
    return RedirectResponse(f"/admin/metrics?done={done}&sec={section_id}#sec-{section_id}",
                            status_code=303)


@app.post("/admin/metrics")
def add_metric(section_id: int = Form(...), name: str = Form(...),
               metric_type: str = Form(...), rollup: str = Form("sum"),
               unit: str = Form(""), direction: str = Form("up"),
               dri_user_id: str = Form(""), again: str = Form(""),
               user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    name = admin_ops.clean_name(name)
    # The roster form keeps its focus so a batch of clients is name, Enter,
    # name, Enter - and lands back on the section it came from either way.
    def back(flash: str = "") -> RedirectResponse:
        q = "&".join(p for p in (flash, f"add={section_id}" if again else "") if p)
        return RedirectResponse(f"/admin/metrics{'?' + q if q else ''}#sec-{section_id}",
                                status_code=303)
    if not name:
        return back()
    try:
        new_id = admin_ops.create_metric(
            con, section_id, name, metric_type, rollup, direction, unit or None,
            int(dri_user_id) if dri_user_id else None,
            wk.current_week(datetime.now(timezone.utc)))
    except admin_ops.Conflict:
        return back(f"dup={quote_plus(name)}")
    if again:
        return back(f"added={quote_plus(name)}")
    # The New-metric form: land ON the new row, which says what to do next.
    return _metric_back(new_id, "added")


@app.get("/admin/metrics/{metric_id}", response_class=HTMLResponse)
def edit_metric_page(metric_id: int, request: Request, user=Depends(require_admin),
                     con: sqlite3.Connection = Depends(db_dep)):
    m = _metric_or_404(con, metric_id)
    section = con.execute("SELECT * FROM sections WHERE id = ?", (m["section_id"],)).fetchone()
    sections = con.execute("SELECT * FROM sections ORDER BY sort_order").fetchall()
    users = con.execute("SELECT * FROM users WHERE is_active = 1 ORDER BY display_name").fetchall()
    return render(request, "admin_metric_edit.html", user=user, active="metrics",
                  m=m, section=section, sections=sections, users=users)


@app.post("/admin/metrics/{metric_id}")
def edit_metric(request: Request, metric_id: int, section_id: int = Form(...),
                name: str = Form(...),
                metric_type: str = Form(...), rollup: str = Form("sum"),
                unit: str = Form(""), direction: str = Form("up"),
                dri_user_id: str = Form(""), start_week: str = Form(...),
                sort_order: int = Form(0), is_key: str = Form(""),
                hide_on_tv: str = Form(""),
                user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    """Through admin_ops, like the API: a type change on a metric with entries
    (every entry would stop scoring) and a second live name in the section are
    refused, and the form comes back with the reason instead of a 500."""
    m = _metric_or_404(con, metric_id)
    if metric_type not in ("numeric", "binary", "status"):
        raise HTTPException(422, f"Unknown metric type {metric_type!r}")
    start = wk.monday_of(date.fromisoformat(start_week))
    try:
        admin_ops.update_metric(
            con, metric_id, section_id=section_id, name=name, metric_type=metric_type,
            rollup=rollup, direction=direction, unit=unit or None,
            dri_user_id=int(dri_user_id) if dri_user_id else None,
            start_week=start, sort_order=sort_order, is_key=bool(is_key),
            hide_on_tv=bool(hide_on_tv))
    except ValueError as e:   # admin_ops.Conflict is a ValueError
        # Re-show what they typed, except the refused type.
        shown = {**dict(m), "section_id": section_id, "name": name, "unit": unit,
                 "rollup": rollup, "direction": direction,
                 "dri_user_id": int(dri_user_id) if dri_user_id else None,
                 "start_week": start.isoformat(), "sort_order": sort_order,
                 "is_key": 1 if is_key else 0, "hide_on_tv": 1 if hide_on_tv else 0}
        if admin_ops.type_change_refused(con, metric_id, m["metric_type"], metric_type):
            shown["metric_type"] = m["metric_type"]
        else:
            shown["metric_type"] = metric_type
        section = con.execute("SELECT * FROM sections WHERE id = ?",
                              (m["section_id"],)).fetchone()
        resp = render(request, "admin_metric_edit.html", user=user, active="metrics",
                      m=shown, section=section,
                      sections=con.execute("SELECT * FROM sections ORDER BY sort_order").fetchall(),
                      users=con.execute("SELECT * FROM users WHERE is_active = 1 "
                                        "ORDER BY display_name").fetchall(),
                      flash=str(e), flash_kind="err")
        resp.status_code = 409
        return resp
    return _metric_back(metric_id, "saved")


@app.post("/admin/metrics/{metric_id}/archive")
def archive_metric(metric_id: int, user=Depends(require_admin),
                   con: sqlite3.Connection = Depends(db_dep)):
    _metric_or_404(con, metric_id)
    con.execute("UPDATE metrics SET archived_at = datetime('now') WHERE id = ?", (metric_id,))
    # The row stays on the page as "Archived. Undo" until you leave.
    return _metric_back(metric_id, "archived")


@app.post("/admin/metrics/{metric_id}/unarchive")
def unarchive_metric(metric_id: int, user=Depends(require_admin),
                     con: sqlite3.Connection = Depends(db_dep)):
    _metric_or_404(con, metric_id)
    con.execute("UPDATE metrics SET archived_at = NULL WHERE id = ?", (metric_id,))
    return _metric_back(metric_id, "restored")


# ---------------- targets
def _targets_page(request: Request, con: sqlite3.Connection, user, year: int,
                  quarter: int, saved: int = 0, typed: Optional[dict] = None,
                  errors: Optional[dict] = None) -> HTMLResponse:
    now = datetime.now(timezone.utc)
    rows = gridm.build_target_rows(con, year, quarter, now)
    py, pq = (year - 1, 4) if quarter == 1 else (year, quarter - 1)
    # Last quarter's GOALS, raw, for "Fill blanks from last quarter" and for
    # +10% on a blank row. Plain numbers: they go into data- attributes.
    prev = {r["metric_id"]: (r["baseline_value"], r["stretch_value"])
            for r in con.execute(
                "SELECT metric_id, baseline_value, stretch_value FROM targets "
                "WHERE year = ? AND quarter = ?", (py, pq))}
    missing = sum(1 for r in rows if r.baseline is None)
    errors = errors or {}
    return render(request, "admin_targets.html", user=user, active="targets",
                  rows=rows, year=year, quarter=quarter, prev=prev,
                  typed=typed or {}, errors=errors,
                  missing=missing if missing else None,
                  flash=(f"Saved {saved} goal{'' if saved == 1 else 's'}."
                         if saved else None))


@app.get("/admin/targets", response_class=HTMLResponse)
def admin_targets(request: Request, year: Optional[int] = None, quarter: Optional[int] = None,
                  saved: int = 0,
                  user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    """Targets, with last quarter's evidence on the same row as the input."""
    y, q = wk.quarter_of(wk.current_week(datetime.now(timezone.utc)))
    return _targets_page(request, con, user, year or y, quarter or q, saved=saved)


@app.post("/admin/targets")
def save_targets(request: Request, year: int = Form(...), quarter: int = Form(...),
                 form: dict = Depends(raw_form),
                 user=Depends(require_admin),
                 con: sqlite3.Connection = Depends(db_dep)):
    """One save for the page. Targets are set in a single sitting, and a Save
    per row made it impossible to tell whether you had finished.

    "$1,500" and "12%" are numbers (admin_ops.parse_number). A half pair or a
    word re-renders the page - status 200, everything typed still in its box,
    the message by the row - and writes NOTHING: a page that saved the good
    rows and dropped the rest is a page you cannot trust to be finished. This
    used to be a raw JSON 422 that threw the whole sitting away."""
    live = {m["id"] for m in con.execute(
        "SELECT id FROM metrics WHERE archived_at IS NULL AND metric_type = 'numeric'")}
    typed: dict[int, tuple[str, str]] = {}
    pairs: dict[int, tuple[float, float]] = {}
    errors: dict[int, str] = {}
    for key, value in form.items():
        if not key.startswith("b:"):
            continue
        try:
            mid = int(key[2:])
        except ValueError:
            raise HTTPException(422, "Bad field")
        if mid not in live:
            raise HTTPException(403, "Not a live numeric metric")
        b, st = value, form.get(f"s:{mid}", "")
        typed[mid] = (b, st)
        pair, err = admin_ops.parse_target_pair(b, st)
        if err:
            errors[mid] = err
        elif pair:
            pairs[mid] = pair
    if errors:
        return _targets_page(request, con, user, year, quarter,
                             typed=typed, errors=errors)
    saved = sum(admin_ops.save_target(con, mid, year, quarter, bv, sv)
                for mid, (bv, sv) in pairs.items())
    con.commit()
    return RedirectResponse(
        f"/admin/targets?year={year}&quarter={quarter}&saved={saved}", status_code=303)


NOTIFY_CHANNELS = [("slack", "Slack"), ("telegram", "Telegram"), ("sms", "SMS"),
                   ("whatsapp", "WhatsApp"), ("teams", "Teams"),
                   ("gchat", "Google Chat")]


# ---------------- users
def _users_page(request: Request, con: sqlite3.Connection, user, sort: str = "",
                open_uid: int = 0, **ctx):
    # Metrics owned is the fact this page existed without: it is how you see
    # that one person carries most of the board, which is a management problem
    # the list of names alone will never show. Last entry answers the other
    # question people bring here - is this account actually being used?
    users = con.execute(
        """SELECT u.*,
                  (SELECT COUNT(*) FROM metrics m
                    WHERE m.dri_user_id = u.id AND m.archived_at IS NULL) AS owned,
                  (SELECT MAX(e.updated_at) FROM entries e
                    WHERE e.entered_by_user_id = u.id) AS last_entry
           FROM users u ORDER BY u.display_name""").fetchall()
    if sort == "owned":
        users = sorted(users, key=lambda u: (-u["owned"], u["display_name"]))
    # Which rows may be offered "Send reset link": a private channel, configured.
    # Computed here rather than in the template so the button cannot appear for
    # a Teams/Google Chat user, whose "DM" is the whole team's channel.
    for k in ("temp_password", "temp_user", "flash"):
        ctx.setdefault(k, None)
    total_owned = sum(u["owned"] for u in users)
    # Each drawer lists what that person owns, so their metrics can be re-owned
    # (one at a time, or all at once) where you decide what to do with them.
    owned_by: dict[int, list] = {}
    for m in con.execute(
            """SELECT m.id, m.name, m.dri_user_id, s.name AS section
               FROM metrics m JOIN sections s ON s.id = m.section_id
               WHERE m.archived_at IS NULL AND m.dri_user_id IS NOT NULL
               ORDER BY s.sort_order, m.sort_order, m.id"""):
        owned_by.setdefault(m["dri_user_id"], []).append(m)
    return render(request, "admin_users.html", user=user, active="users",
                  users=users, sort=sort, open_uid=open_uid,
                  role_labels=ROLE_LABELS,
                  ceo_by_person=features.ceo_visibility(con) == "admins",
                  can_match=bool(dbm.get_setting(con, "slack_bot_token")),
                  orphans=admin_ops.orphaned_metrics(con),
                  owned_by=owned_by,
                  active_users=[u for u in users if u["is_active"]],
                  total_owned=total_owned,
                  channel_labels=NOTIFY_CHANNELS,
                  reachable={u["id"] for u in users
                             if channels.deliver_secret(con, u)},
                  **ctx)


# Roles in what they let a person DO. The stored values stay admin/editor/viewer.
ROLE_LABELS = {"admin": "Can change setup", "editor": "Can enter numbers",
               "viewer": "Can only look"}
# The line a drawer shows after a save inside it, so you can see it landed.
PEOPLE_DONE = {"role": "Role saved.", "notify": "Saved. Reminders go there now.",
               "ceo": "Saved.", "active": "Saved."}


def _person_back(uid: int, done: str) -> RedirectResponse:
    return RedirectResponse(f"/admin/users?open={uid}&done={done}#usr-{uid}",
                            status_code=303)


@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(request: Request, sort: str = "", open: int = 0,
                handed: int = -1, to: int = 0, done: str = "",
                user=Depends(require_admin),
                con: sqlite3.Connection = Depends(db_dep)):
    ctx = {"drawer_msg": PEOPLE_DONE.get(done)}
    if handed >= 0:
        names = dict(con.execute("SELECT id, display_name FROM users "
                                 "WHERE id IN (?, ?)", (open, to)).fetchall())
        ctx["flash"] = (f"Handed {handed} metric{'' if handed == 1 else 's'} from "
                        f"{names.get(open, '?')} to {names.get(to, '?')}.")
    return _users_page(request, con, user, sort=sort, open_uid=open, **ctx)


@app.post("/admin/users/{uid}/handover")
def hand_over_metrics(uid: int, to_user_id: int = Form(...), user=Depends(require_admin),
                      con: sqlite3.Connection = Depends(db_dep)):
    """Give everything one person owns to someone else in one step - the job
    deactivating someone leaves behind, which used to be one Edit form per
    metric."""
    if to_user_id == uid:
        raise HTTPException(422, "Pick someone else")
    if not con.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone():
        raise HTTPException(404)
    if not con.execute("SELECT 1 FROM users WHERE id = ? AND is_active = 1",
                       (to_user_id,)).fetchone():
        raise HTTPException(422, f"No active user {to_user_id}")
    n = admin_ops.hand_over(con, uid, to_user_id)
    return RedirectResponse(
        f"/admin/users?open={uid}&handed={n}&to={to_user_id}#usr-{uid}", status_code=303)


@app.post("/admin/users", response_class=HTMLResponse)
def add_user(request: Request, display_name: str = Form(...), email: str = Form(...),
             role: str = Form("editor"), slack_member_id: str = Form(""),
             user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    if role not in ROLE_LABELS:
        raise HTTPException(422, "Unknown role")
    slack_id = slack_member_id.strip() or None
    if slack_id and not readiness.SLACK_ID_RE.match(slack_id):
        return _users_page(request, con, user, flash_kind="err",
                           flash=f"{slack_id} does not look like a Slack member ID "
                                 "(it starts with U, like U0123ABC). Nobody was added.")
    try:
        _, pw = admin_ops.create_user(con, display_name, email, role, slack_id)
    except admin_ops.Conflict:
        return _users_page(request, con, user,
                           flash=f"{email} already exists.", flash_kind="err")
    return _users_page(request, con, user,
                       temp_password=pw, temp_user=display_name)


@app.post("/admin/users/{uid}/role")
def set_role(uid: int, role: str = Form(...), user=Depends(require_admin),
             con: sqlite3.Connection = Depends(db_dep)):
    if uid == user["id"]:
        raise HTTPException(400, "Cannot change your own role")
    if role not in ROLE_LABELS:
        raise HTTPException(422, "Unknown role")
    con.execute("UPDATE users SET role = ? WHERE id = ?", (role, uid))
    return _person_back(uid, "role")


@app.post("/admin/users/{uid}/notify")
def set_notify(uid: int, notify_channel: str = Form("slack"), address: str = Form(""),
               user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    """One control per user: which channel nudges use and its address.
    Slack keeps its dedicated column; the rest share notify_address
    (Teams/Google Chat post to a shared webhook, so no address needed)."""
    if notify_channel not in channels.CHANNELS:
        raise HTTPException(422, "Unknown channel")
    addr = address.strip() or None
    if notify_channel == "slack":
        con.execute("UPDATE users SET notify_channel = 'slack', slack_member_id = ? "
                    "WHERE id = ?", (addr, uid))
    else:
        con.execute("UPDATE users SET notify_channel = ?, notify_address = ? "
                    "WHERE id = ?", (notify_channel, addr, uid))
    return _person_back(uid, "notify")


@app.post("/admin/users/{uid}/ceo")
def set_can_see_ceo(uid: int, can_see_ceo: str = Form(""), user=Depends(require_admin),
                    con: sqlite3.Connection = Depends(db_dep)):
    """users.can_see_ceo: the CEO metrics page for one person while visibility
    is "admins only" (features.can_see_ceo). An admin always sees it."""
    if con.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone() is None:
        raise HTTPException(404)
    con.execute("UPDATE users SET can_see_ceo = ? WHERE id = ?",
                (1 if can_see_ceo else 0, uid))
    return _person_back(uid, "ceo")


@app.post("/admin/users/{uid}/toggle")
def toggle_user(uid: int, user=Depends(require_admin),
                con: sqlite3.Connection = Depends(db_dep)):
    if uid == user["id"]:
        raise HTTPException(400, "Cannot deactivate yourself")
    target = con.execute("SELECT is_active FROM users WHERE id = ?", (uid,)).fetchone()
    if target is None:
        raise HTTPException(404)
    admin_ops.set_user_active(con, uid, not target["is_active"])
    return _person_back(uid, "active")


@app.post("/admin/users/{uid}/impersonate")
def impersonate_start(uid: int, request: Request, user=Depends(require_admin),
                      con: sqlite3.Connection = Depends(db_dep)):
    """View as user: this session renders as the target until exited. The
    session row keeps the admin as user_id; audit stays on the real admin."""
    target = con.execute(
        "SELECT id FROM users WHERE id = ? AND is_active = 1", (uid,)).fetchone()
    if target is None:
        raise HTTPException(404)
    con.execute("UPDATE sessions SET impersonate_user_id = ? WHERE token_hash = ?",
                (uid, session_hash(request)))
    return RedirectResponse("/", status_code=303)


@app.post("/impersonate/stop")
def impersonate_stop(request: Request, con: sqlite3.Connection = Depends(db_dep)):
    # No role guard: the effective user may be a viewer; the real admin must
    # always be able to exit. Clearing on a non-impersonating session is a no-op.
    con.execute("UPDATE sessions SET impersonate_user_id = NULL WHERE token_hash = ?",
                (session_hash(request),))
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{uid}/reset", response_class=HTMLResponse)
def reset_password(uid: int, request: Request, user=Depends(require_admin),
                   con: sqlite3.Connection = Depends(db_dep)):
    """Temp password read out loud. The fallback, kept because it is the only
    path that works for someone with no private channel - or when Slack is the
    thing that is broken."""
    target = con.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if target is None:
        raise HTTPException(404)
    pw = admin_ops.temp_password()
    con.execute("UPDATE users SET password_hash = ?, must_change_password = 1 WHERE id = ?",
                (hash_password(pw), uid))
    con.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
    _clear_throttle(target["email"])   # or the temp password is refused too
    return _users_page(request, con, user,
                       temp_password=pw, temp_user=target["display_name"])


@app.post("/admin/users/{uid}/reset-link", response_class=HTMLResponse)
def send_reset_link(uid: int, request: Request, user=Depends(require_admin),
                    con: sqlite3.Connection = Depends(db_dep)):
    """DM the user a reset link instead of minting a password to read out.

    Unlike the temp-password path this does NOT change the password or drop
    sessions: nothing has happened yet, and invalidating a working password on
    the strength of a message that may not arrive would be a lockout, not a
    reset. The user's own click is what changes anything."""
    target = con.execute("SELECT * FROM users WHERE id = ? AND is_active = 1",
                         (uid,)).fetchone()
    if target is None:
        raise HTTPException(404)
    # Synchronous, unlike /forgot: this route is behind require_admin, so it is
    # nobody's enumeration oracle, and the admin needs to be told whether it
    # actually went out.
    ok, detail = _send_reset_link(con, target)
    if not ok:
        return _users_page(
            request, con, user, flash_kind="err",
            flash=f"{target['display_name']} {detail}. Use Reset password "
                  "instead, or check Admin › Status.")
    return _users_page(
        request, con, user, flash_kind="ok",
        flash=f"Reset link sent to {target['display_name']} over "
              f"{channels.LABELS[detail]}. It expires in {RESET_LINK_HOURS} hours.")


# ---------------- API tokens
def _utc(ts: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(ts).replace(tzinfo=timezone.utc) if ts else None


def _token_view(t: sqlite3.Row, now: datetime,
                successor: Optional[sqlite3.Row] = None) -> dict:
    """Row plus the two things an admin actually needs while rotating: how long
    the old secret has left, and whether anything is still calling with it."""
    expires, used = _utc(t["expires_at"]), _utc(t["last_used_at"])
    if t["revoked_at"]:
        chip, status = "off", "revoked"
    elif expires is None:
        chip, status = "on", "active"
    elif expires <= now:
        chip, status = "off", "expired"
    else:
        left = expires - now
        chip, status = "pending", (f"expires in {left.days}d" if left.days
                                   else f"expires in {left.seconds // 3600}h")
    live = not t["revoked_at"] and (expires is None or expires > now)
    # Used since its replacement was minted => the integration still holds the
    # old secret. That is the signal that says "not safe to revoke yet", so the
    # comparison is inclusive: timestamps are second-resolution, and a tie in
    # the rotation second should read as "still in use" rather than "all clear".
    still_in_use = bool(live and successor is not None and used is not None
                        and used >= _utc(successor["created_at"]))
    return {"t": t, "chip": chip, "status": status, "live": live,
            "still_in_use": still_in_use}


def _token_lineages(rows, now: datetime) -> list[dict]:
    """Fold rotation chains together: one row per current token, with the
    secret it just replaced nested underneath. Generations further back are
    long dead, so they collapse to a count rather than growing the table."""
    by_id = {r["id"]: r for r in rows}
    superseded = {r["rotated_from_id"] for r in rows if r["rotated_from_id"]}
    groups = []
    for r in rows:  # rows arrive newest-first
        if r["id"] in superseded:
            continue
        prior = ([_token_view(by_id[r["rotated_from_id"]], now, successor=r)]
                 if r["rotated_from_id"] in by_id else [])
        retired, parent = 0, (by_id[r["rotated_from_id"]]["rotated_from_id"]
                              if prior else None)
        while parent in by_id:
            retired += 1
            parent = by_id[parent]["rotated_from_id"]
        head = _token_view(r, now)
        # A dead head whose previous secret is still in grace is not dead
        # history yet: clearing it would hide a secret that still authenticates.
        groups.append({"head": head, "prior": prior, "retired": retired,
                       "clearable": not head["live"]
                       and not any(p["live"] for p in prior)})
    return groups


# The SQL twin of auth.api_token_from_value's live test. Evaluated by SQLite
# against datetime('now') exactly as auth does, so the two cannot disagree
# about the second a grace window closes.
_TOKEN_DEAD = ("(revoked_at IS NOT NULL OR "
               "(expires_at IS NOT NULL AND expires_at <= datetime('now')))")


def _clear_chain(con: sqlite3.Connection, tid: int) -> tuple[list[int], str]:
    """The ids that clearing token `tid` must flag, or an error saying why not.

    Clearing takes the token's older generations with it. The page nests a
    lineage under its newest visible row, so clearing a previous secret alone
    would promote the one before it to a stray row of its own - the list would
    fill back up with the dead rows this exists to remove. Any live generation
    in the chain refuses the lot: only a secret that can no longer
    authenticate may leave the page, and the id in the URL is never trusted
    for that."""
    ids, seen, cur = [], set(), tid
    while cur is not None and cur not in seen:
        seen.add(cur)
        row = con.execute(
            f"SELECT id, name, rotated_from_id, cleared_at, {_TOKEN_DEAD} AS dead "
            "FROM api_tokens WHERE id = ?", (cur,)).fetchone()
        if row is None:
            if cur == tid:
                return [], "No such token."
            break
        if not row["dead"]:
            return [], (f"{row['name']} still authenticates - revoke it (or let "
                        "its grace period run out) before clearing it.")
        if row["cleared_at"] is None:
            ids.append(row["id"])
        cur = row["rotated_from_id"]
    return ids, ""


def _flag_cleared(con: sqlite3.Connection, ids: list[int]) -> None:
    # A flag rather than DELETE, and that is the whole design. entries
    # references the token by FK, so deleting one that ever wrote a surviving
    # number fails outright; entry_audit has no FK, so deleting one that only
    # wrote history succeeds and silently turns its writer into "-" on
    # Activity and "an API token" on the automated chip; and a rotated secret
    # is its successor's rotated_from_id. Keeping the row keeps its name on
    # every number it wrote. The `dead` re-check here is belt and braces: it
    # holds even if a caller skipped _clear_chain.
    con.executemany(
        f"UPDATE api_tokens SET cleared_at = datetime('now') "
        f"WHERE id = ? AND cleared_at IS NULL AND {_TOKEN_DEAD}",
        [(i,) for i in ids])


def _tokens_page(request: Request, user, con: sqlite3.Connection,
                 new_token=None, new_name=None, new_label=None, new_scope=None,
                 error=None,
                 cleared: int = 0):
    rows = con.execute("SELECT * FROM api_tokens WHERE cleared_at IS NULL "
                       "ORDER BY created_at DESC").fetchall()
    lineages = _token_lineages(rows, datetime.now(timezone.utc))
    # Rows "Clear revoked" would take off the page, so the button only shows
    # when it has something to do and says how much.
    dead = sum(1 + len(g["prior"]) if g["clearable"]
               else sum(not p["live"] for p in g["prior"]) if g["head"]["live"]
               else 0 for g in lineages)
    # The MCP connector URL carries the token in the path, and tokens are
    # hashed - so the only moment we can hand over a ready-to-paste URL is the
    # one time the raw value exists, right after create or rotate.
    base = (dbm.get_setting(con, "public_base_url")
            or str(request.base_url).rstrip("/")).rstrip("/")
    return render(request, "admin_tokens.html", user=user, active="tokens",
                  lineages=lineages, dead=dead, cleared=cleared,
                  grace_default=ROTATE_GRACE_DAYS, grace_max=ROTATE_GRACE_MAX,
                  mcp_base=base,
                  # /mcp/t/ accepts read-scoped tokens only (mcp.py), so a
                  # connector URL for any other scope would be one that 401s.
                  mcp_url=(f"{base}/mcp/t/{new_token}"
                           if new_token and new_scope == "read" else None),
                  new_token=new_token, new_name=new_name,
                  new_label=new_label, error=error)


@app.get("/admin/tokens", response_class=HTMLResponse)
def admin_tokens(request: Request, cleared: int = 0,
                 user=Depends(require_admin),
                 con: sqlite3.Connection = Depends(db_dep)):
    return _tokens_page(request, user, con, cleared=max(0, cleared))


@app.post("/admin/tokens", response_class=HTMLResponse)
def create_token(request: Request, name: str = Form(...), scope: str = Form("read"),
                 user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    raw = new_api_token(con, name.strip(), scope, user["id"])
    return _tokens_page(request, user, con, new_token=raw, new_name=name.strip(),
                        new_label="created", new_scope=scope)


@app.post("/admin/tokens/{tid}/rotate", response_class=HTMLResponse)
def rotate_token(request: Request, tid: int, grace_days: int = Form(ROTATE_GRACE_DAYS),
                 user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    row = con.execute("SELECT name, scope FROM api_tokens WHERE id = ?", (tid,)).fetchone()
    try:
        raw = rotate_api_token(con, tid, grace_days, user["id"])
    except ValueError as e:
        return _tokens_page(request, user, con, error=str(e))
    return _tokens_page(request, user, con, new_token=raw, new_name=row["name"],
                        new_label="rotated", new_scope=row["scope"])


@app.post("/admin/tokens/{tid}/revoke")
def revoke_token(tid: int, user=Depends(require_admin),
                 con: sqlite3.Connection = Depends(db_dep)):
    con.execute("UPDATE api_tokens SET revoked_at = datetime('now') WHERE id = ?", (tid,))
    return RedirectResponse("/admin/tokens", status_code=303)


@app.post("/admin/tokens/clear", response_class=HTMLResponse)
def clear_dead_tokens(user=Depends(require_admin),
                      con: sqlite3.Connection = Depends(db_dep)):
    """Every revoked or expired token off the page in one go. A lineage whose
    older secret is still in grace is skipped, not refused: the rest of the
    sweep is still what the admin asked for."""
    n = 0
    for r in con.execute(f"SELECT id FROM api_tokens WHERE cleared_at IS NULL "
                         f"AND {_TOKEN_DEAD} ORDER BY id DESC").fetchall():
        ids, err = _clear_chain(con, r["id"])
        if not err and ids:
            _flag_cleared(con, ids)
            n += len(ids)
    return RedirectResponse(f"/admin/tokens?cleared={n}", status_code=303)


@app.post("/admin/tokens/{tid}/delete", response_class=HTMLResponse)
def delete_token(request: Request, tid: int, user=Depends(require_admin),
                 con: sqlite3.Connection = Depends(db_dep)):
    ids, err = _clear_chain(con, tid)
    if err:
        return _tokens_page(request, user, con, error=err)
    _flag_cleared(con, ids)
    return RedirectResponse(f"/admin/tokens?cleared={len(ids)}", status_code=303)


# ---------------- activity (audit trail)
def _audit_value(mtype: Optional[str], unit: Optional[str],
                 numeric, status) -> str:
    if status is not None:
        return status
    if numeric is None:
        return ""
    return gridm.fmt_value(mtype or "numeric", unit, numeric)


def _audit_items(con: sqlite3.Connection, metric_id: Optional[int] = None,
                 limit: int = 200, *, who: Optional[int] = None,
                 source: str = "", late_only: bool = False) -> list[dict]:
    """Audit rows, formatted once. The global Activity page and a single
    metric's own history are the same list with a different WHERE - a second
    formatter here is how the two would start disagreeing about what "LATE"
    means.

    Every question anyone brings to this page is a filter: did the API
    overwrite someone's number, what changed after the deadline, what has this
    metric done. LATE is the one that cannot be a WHERE - it compares each row
    against its own week's Wednesday-8am deadline, which SQLite has no cheap
    way to compute - so it is applied after the fetch, over a wider window, and
    the page says when that window was the limit."""
    where, args = [], []
    if metric_id is not None:
        where.append("a.metric_id = ?")
        args.append(metric_id)
    if who is not None:
        where.append("a.actor_user_id = ?")
        args.append(who)
    if source:
        where.append("a.source = ?")
        args.append(source)
    # Scanning deeper only when the late filter needs it keeps the common
    # case one indexed read.
    fetch = limit * 5 if late_only else limit
    sql = """SELECT a.*, m.name AS metric_name, m.metric_type, m.unit,
                    u.display_name AS actor_name, t.name AS token_name
             FROM entry_audit a
             LEFT JOIN metrics m ON m.id = a.metric_id
             LEFT JOIN users u ON u.id = a.actor_user_id
             LEFT JOIN api_tokens t ON t.id = a.actor_token_id
             {where} ORDER BY a.id DESC LIMIT ?"""
    rows = con.execute(
        sql.format(where=("WHERE " + " AND ".join(where)) if where else ""),
        tuple(args) + (fetch,)).fetchall()
    items = []
    for a in rows:
        week = date.fromisoformat(a["week_start"])
        changed = datetime.fromisoformat(a["changed_at"]).replace(tzinfo=timezone.utc)
        items.append({
            "when": changed.astimezone(wk.BUSINESS_TZ).strftime("%b %-d, %-I:%M %p"),
            "metric": a["metric_name"] or f"(deleted #{a['metric_id']})",
            "week": week,
            "old": _audit_value(a["metric_type"], a["unit"],
                                a["old_numeric"], a["old_status"]),
            "new": _audit_value(a["metric_type"], a["unit"],
                                a["new_numeric"], a["new_status"]),
            "by": a["actor_name"] or a["token_name"] or "-",
            "source": a["source"],
            "source_label": AUDIT_SOURCES.get(a["source"], a["source"]),
            "late": changed >= wk.stale_at(week),
        })
    if late_only:
        items = [i for i in items if i["late"]]
    return items[:limit]


# One word per source, the same in the filter and in the chips.
AUDIT_SOURCES = {"manual": "by hand", "api": "automation", "slack": "Slack reply",
                 "telegram": "Telegram reply", "sms": "text reply",
                 "whatsapp": "WhatsApp reply"}


@app.get("/admin/activity", response_class=HTMLResponse)
def admin_activity(request: Request, who: str = "", metric: str = "",
                   source: str = "", late: int = 0,
                   user=Depends(require_admin),
                   con: sqlite3.Connection = Depends(db_dep)):
    """Every write, old value -> new value, who did it and when. Writes made
    after the week's Wednesday-8am staleness deadline carry a LATE chip, so
    quietly back-filling or 'correcting' history is always visible here."""
    LIMIT = 200
    items = _audit_items(con, int(metric) if metric.isdigit() else None,
                         limit=LIMIT,
                         who=int(who) if who.isdigit() else None,
                         source=source if source in AUDIT_SOURCES else "",
                         late_only=bool(late))
    return render(request, "admin_activity.html", user=user, active="activity",
                  items=items, limit=LIMIT, sources=AUDIT_SOURCES,
                  filtered=bool(who or metric or source or late),
                  who=who, metric=metric, source=source, late=bool(late),
                  people=con.execute(
                      "SELECT id, display_name FROM users ORDER BY display_name"
                  ).fetchall(),
                  metrics=con.execute(
                      "SELECT id, name FROM metrics ORDER BY name").fetchall())


# ---------------- setup & status
def _status_page(request: Request, user, con: sqlite3.Connection,
                 matched: str = "", proposal=None, proposal_error=None):
    now = datetime.now(timezone.utc)
    checks = readiness.sort_checks(readiness.local_checks(con, now))
    return render(request, "admin_status.html", user=user, active="status",
                  checks=checks,
                  network=readiness.network_checks(con, now),
                  sweeps=readiness.sweep_runs(con, now),
                  proposal=proposal, proposal_error=proposal_error,
                  matched=matched)


@app.get("/admin/status", response_class=HTMLResponse)
def admin_status(request: Request, matched: str = "", user=Depends(require_admin),
                 con: sqlite3.Connection = Depends(db_dep)):
    """Does this instance actually work? Local checks only on the way in -
    the Slack calls are behind the Re-check button, because an admin page that
    goes down when Slack does is a worse page."""
    return _status_page(request, user, con, matched=matched)


@app.post("/admin/status/recheck")
def admin_status_recheck(user=Depends(require_admin),
                         con: sqlite3.Connection = Depends(db_dep)):
    readiness.run_network_checks(con, datetime.now(timezone.utc))
    return RedirectResponse("/admin/status#verify", status_code=303)


@app.post("/admin/status/match-ids", response_class=HTMLResponse)
def admin_status_match_ids(request: Request, user=Depends(require_admin),
                           con: sqlite3.Connection = Depends(db_dep)):
    """Propose Slack member IDs by joining on email. Shows the diff; writes
    nothing until it is confirmed - the whole failure being fixed here is a
    plausible ID nobody ever checked."""
    rows, err = readiness.propose_member_ids(con)
    return _status_page(request, user, con, proposal=rows, proposal_error=err)


@app.post("/admin/status/match-ids/apply")
def admin_status_apply_ids(pair: list[str] = Form([]), user=Depends(require_admin),
                           con: sqlite3.Connection = Depends(db_dep)):
    n = readiness.apply_member_ids(con, pair)
    return RedirectResponse(f"/admin/status?matched={n}", status_code=303)


# ---------------- settings
# Settings is ONE page of groups (no tabs): a busy admin comes in for one
# thing, and the thing was always on the other tab. Every row has an id, and
# every save comes back to it with "Saved" beside it. Rows live in
# _settings_row.html when htmx re-renders them in place (switches, ticks,
# selects); the rest are plain forms that redirect back to their anchor.
SETTINGS_GROUPS = (
    ("g-tv", "TV"), ("g-ceo", "CEO metrics"), ("g-rem", "Reminders"),
    ("g-red", "Red numbers"), ("g-board", "Board"),
    ("g-shot", "Screenshot mode"), ("g-conn", "Connections"))
SETTINGS_ANCHORS = frozenset({
    "tv-display", "tv-views", "screensaver", "goal-band", "tv-preview",
    "ceo-visibility", "ceo-view", "ceo-breakdown", "mrr-auto", "ceo-headcount",
    "nudges", "late-list", "red-alert", "public-url", "test-reminder",
    "oto", "display-window", "screenshot",
    "slack", "channels", "teams", "twilio", "gchat", "telegram",
    "api-keys", "activity",
} | {g for g, _ in SETTINGS_GROUPS})
# The three old tabs, for ?tab= links still out there (bookmarks, /ceo).
SETTINGS_OLD_TABS = {"display": "g-tv", "notify": "g-rem", "advanced": "g-shot"}
# Old panel ids that were renamed.
SETTINGS_RENAMED = {"demo": "screenshot"}

# Switches that save on tap. name -> (row it lives on, settings key).
SETTINGS_SWITCHES = {
    "nudges": ("nudges", "nudges_enabled"),
    "alerts": ("late-list", "alerts_enabled"),
    "screensaver": ("screensaver", "screensaver_enabled"),
    "oto": ("oto", features.OTO_KEY),
}
# One switch can sit on two rows ("alerts" is both the Wednesday late list and
# the red-number alert - one setting gates every sweep), and the Monday row
# says when the master switch is off. A save re-renders every row it changes.
SWITCH_ROWS = {
    "nudges": ("nudges",),
    "alerts": ("late-list", "red-alert", "nudges"),
    "screensaver": ("screensaver",),
    "oto": ("oto",),
}

# "Send me a test reminder" result codes -> what the row says.
NUDGE_TEST = ("sent", "noid", "notready", "failed")


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _live_token_count(con: sqlite3.Connection) -> int:
    return con.execute(
        """SELECT COUNT(*) c FROM api_tokens WHERE revoked_at IS NULL
             AND (expires_at IS NULL OR expires_at > datetime('now'))""").fetchone()["c"]


def _connection_chips(con: sqlite3.Connection, slack_verify) -> dict[str, tuple[str, str]]:
    """Each Connections row's chip: (css modifier, word). Optional channels
    nobody set up are grey "Not used", never amber."""
    def g(k):
        return (dbm.get_setting(con, k) or "").strip()
    used, not_used, half = ("on", "Set up"), ("off", "Not used"), ("warn", "Needs setup")
    if slack_verify.state == readiness.BLOCKED:
        slack = ("blocked", "Needs fixing")
    elif g("slack_bot_token") or g("slack_webhook_url"):
        slack = ("on", "Connected")
    else:
        slack = half
    tw = [g("twilio_account_sid"), g("twilio_auth_token"), g("twilio_from")]
    return {
        "slack": slack,
        "teams": used if g("teams_webhook_url") else not_used,
        "twilio": used if all(tw) else (half if any(tw) else not_used),
        "gchat": used if g("gchat_webhook_url") else not_used,
        "telegram": used if g("telegram_bot_token") else not_used,
    }


def _nudge_test_text(code: str, me: sqlite3.Row) -> tuple[str, str]:
    """(ok|err, sentence) for the test-reminder row."""
    label = channels.LABELS[channels.user_channel(me)]
    return {
        "sent": ("ok", f"Sent to you in {label} just now"),
        "noid": ("err", "Not sent: you have no Slack ID. Add it in People"),
        "notready": ("err", f"Not sent: your {label} is not set up. Check People"),
        "failed": ("err", f"Not sent: {label} did not take it. See Status"),
    }.get(code, ("", ""))


def _mrr_auto_ctx(con: sqlite3.Connection, now: datetime) -> dict:
    cfg = automrr.config(con)
    total_id = cfg.total_id if cfg else ceom.resolve_slots(con).get(automrr.SLOT)
    change_id = cfg.change_id if cfg else None
    total = con.execute("SELECT name FROM metrics WHERE id = ?", (total_id or 0,)).fetchone()
    return {"cfg": cfg, "total_id": total_id, "change_id": change_id,
            "total_name": total["name"] if total else "",
            "clients": [c.name for c in cfg.clients if c.counts(wk.current_week(now))]
                       if cfg else [],
            "no_amount": automrr.without_amount(con, now) if cfg else [],
            "unlinked": automrr.unlinked(con, total_id, change_id)}


def _settings_ctx(request: Request, con: sqlite3.Connection, user,
                  saved: str = "") -> dict:
    now = datetime.now(timezone.utc)
    goal_metrics = con.execute(
        """SELECT m.id, m.name, s.name AS section FROM metrics m
           JOIN sections s ON s.id = m.section_id
           WHERE m.archived_at IS NULL AND m.metric_type = 'numeric'
           ORDER BY s.sort_order, m.sort_order""").fetchall()
    names = {gm["id"]: gm["name"] for gm in goal_metrics}
    slack_verify = _slack_verify(con)
    me = _real_actor(request, user)
    test_code = request.query_params.get("test", "")
    alerts_on = dbm.get_setting(con, "alerts_enabled", "0") == "1"
    nudges_on = dbm.get_setting(con, "nudges_enabled", "0") == "1"
    public_base_url = dbm.get_setting(con, "public_base_url") or ""
    return dict(
        user=user, active="settings", saved=SETTINGS_RENAMED.get(saved, saved),
        groups=SETTINGS_GROUPS,
        needs_fixing=readiness.needs_fixing(con, now),
        display_token=dbm.get_setting(con, "display_token"),
        slack_webhook_url=dbm.get_setting(con, "slack_webhook_url") or "",
        slack_bot_token=dbm.get_setting(con, "slack_bot_token") or "",
        slack_channel_id=dbm.get_setting(con, "slack_channel_id") or "",
        slack_signing_secret=dbm.get_setting(con, "slack_signing_secret") or "",
        alerts_enabled=alerts_on,
        nudges_enabled=nudges_on,
        nudge_preset=dbm.get_setting(con, "nudge_preset", "mon_tue"),
        public_base_url=public_base_url,
        # The same rule the Status page uses: a missing address is only a
        # breakage once reminders are on.
        public_url_blocked=nudges_on and not public_base_url.strip(),
        screensaver_enabled=dbm.get_setting(con, "screensaver_enabled", "0") == "1",
        screensaver_start=dbm.get_setting(con, "screensaver_start", "21:00"),
        screensaver_end=dbm.get_setting(con, "screensaver_end", "06:00"),
        view_labels=[(v, TV_VIEW_LABELS[v]) for v in TV_VIEWS],
        enabled_views=_enabled_views(con),
        rotate_seconds=_rotate_seconds(con),
        rotate_min=TV_ROTATE_MIN,
        screenshot_on=features.screenshot_mode_on(con, now),
        oto_on=features.oto_enabled(con),
        ceo_visibility=features.ceo_visibility(con),
        display_months=gridm.clamp_display_months(
            int(dbm.get_setting(con, "display_months", "2") or 2)),
        channel_settings={k: dbm.get_setting(con, k) or ""
                          for k in _CHANNEL_SETTING_KEYS},
        chips=_connection_chips(con, slack_verify),
        token_count=_live_token_count(con),
        goal_metrics=goal_metrics,
        ceo_slot_defs=ceom.SLOTS,
        ceo_slots=ceom.explicit_slots(con),
        ceo_breakdowns={k: [(i, names.get(i)) for i in ids]
                        for k, ids in ceom.all_breakdown_ids(con).items()},
        mrr_auto=_mrr_auto_ctx(con, now),
        mrr_auto_err=request.query_params.get("mrr_err", ""),
        ceo_breakdown_err=request.query_params.get("bd_err", ""),
        ceo_detected={k: names.get(v) for k, v in ceom.resolve_slots(con).items()},
        ceo_headcount=ceom.headcount_history(con),
        ceo_headcount_err=request.query_params.get("hc_err", ""),
        hud_mrr_metric_id=dbm.get_setting(con, "hud_mrr_metric_id") or "",
        mrr_goal=dbm.get_setting(con, "mrr_goal") or "",
        mrr_milestones=dbm.get_setting(con, "mrr_milestones") or "",
        slack_verify=slack_verify,
        test_result=_nudge_test_text(test_code, me) if test_code in NUDGE_TEST else None,
        my_people_url=readiness.person_url(me["id"]),
        base_url=str(request.base_url).rstrip("/"),
        old_tab_anchor=SETTINGS_OLD_TABS.get(request.query_params.get("tab", ""), ""),
    )


@app.get("/admin/settings", response_class=HTMLResponse)
def admin_settings(request: Request, saved: str = "",
                   user=Depends(require_admin),
                   con: sqlite3.Connection = Depends(db_dep)):
    # ?tab= is still accepted: the page scrolls to the group the old tab held
    # (the template does it, and only when the link carries no #anchor).
    return render(request, "admin_settings.html",
                  **_settings_ctx(request, con, user, saved=saved))


def _settings_rows(request: Request, con: sqlite3.Connection, user,
                   rows: tuple[str, ...], saved: str, **extra) -> HTMLResponse:
    """htmx answer for an in-place save: every row the save changed, each
    swapped by id (hx-swap-oob), so typing elsewhere on the page is never
    touched."""
    ctx = _settings_ctx(request, con, user, saved=saved)
    ctx.update(extra)
    return render(request, "_settings_rows.html", rows=rows, **ctx)


def _slack_verify(con: sqlite3.Connection) -> readiness.Check:
    """The cached token verification, rendered the same way the status page
    renders it, so "Saved." can say what was actually saved."""
    now = datetime.now(timezone.utc)
    return next(c for c in readiness.network_checks(con, now)
                if c.key == "slack_token")


def _settings_saved(section: str) -> RedirectResponse:
    """Back to the row you were working on, with "Saved" beside it.

    A bare redirect to /admin/settings scrolls to the top and looks identical
    whether or not anything was written - which is how a public base URL got
    filled in, discarded by a sibling toggle's reload, and reported as saved."""
    section = section if section in SETTINGS_ANCHORS else "g-tv"
    return RedirectResponse(
        f"/admin/settings?saved={section}#{section}", status_code=303)


def _settings_err(param: str, msg: str, anchor: str) -> RedirectResponse:
    return RedirectResponse(
        f"/admin/settings?{param}={quote_plus(msg)}#{anchor}", status_code=303)


@app.post("/admin/settings/switch/{name}")
def settings_switch(name: str, request: Request, on: str = Form(""),
                    row: str = Form(""), next: str = Form(""),
                    user=Depends(require_admin),
                    con: sqlite3.Connection = Depends(db_dep)):
    """One switch, one explicit value (never a flip: a double tap, or two
    tabs, must not undo itself). htmx gets the changed rows back; a plain
    form post goes back to the row."""
    want = on in ("1", "on", "true")
    if name == "screenshot":
        now = datetime.now(timezone.utc)
        if want and not features.screenshot_mode_on(con, now):
            demo.reset()  # fresh pretend company every time it is switched on
        features.set_screenshot_mode(con, want, now)
        # The banner's "Turn off now" sends you back to the page you were on.
        if next and _is_local_path(next):
            return RedirectResponse(next, status_code=303)
        return _settings_saved("screenshot")
    if name not in SETTINGS_SWITCHES:
        raise HTTPException(404)
    home, key = SETTINGS_SWITCHES[name]
    dbm.set_setting(con, key, "1" if want else "0")
    shown = row if row in SWITCH_ROWS[name] else home
    if _is_htmx(request):
        rows = (shown,) + tuple(r for r in SWITCH_ROWS[name] if r != shown)
        return _settings_rows(request, con, user, rows, saved=shown)
    return _settings_saved(shown)


@app.post("/admin/settings/ceo-visibility")
def save_ceo_visibility(request: Request, ceo_visibility: str = Form("admins"),
                        user=Depends(require_admin),
                        con: sqlite3.Connection = Depends(db_dep)):
    """Who sees the CEO metrics page: admins (plus anyone ticked on People)
    or everyone signed in. features.can_see_ceo reads it."""
    if ceo_visibility not in ("admins", "everyone"):
        raise HTTPException(422, "admins or everyone")
    dbm.set_setting(con, features.CEO_VIS_KEY, ceo_visibility)
    if _is_htmx(request):
        return _settings_rows(request, con, user, ("ceo-visibility",),
                              saved="ceo-visibility")
    return _settings_saved("ceo-visibility")


@app.post("/admin/settings/goal-band")
def save_goal_band(hud_mrr_metric_id: str = Form(""), mrr_goal: str = Form(""),
                   mrr_milestones: str = Form(""), user=Depends(require_admin),
                   con: sqlite3.Connection = Depends(db_dep)):
    dbm.set_setting(con, "hud_mrr_metric_id", hud_mrr_metric_id.strip())
    dbm.set_setting(con, "mrr_goal", mrr_goal.strip())
    dbm.set_setting(con, "mrr_milestones", mrr_milestones.strip())
    return _settings_saved("goal-band")


@app.post("/admin/settings/ceo-breakdown/{slot}/add")
def add_ceo_category(slot: str, name: str = Form(""), user=Depends(require_admin),
                     con: sqlite3.Connection = Depends(db_dep)):
    try:
        ceom.add_category(con, slot, name, datetime.now(timezone.utc))
    except ValueError as e:
        return _settings_err("bd_err", str(e), "ceo-breakdown")
    return _settings_saved("ceo-breakdown")


@app.post("/admin/settings/ceo-breakdown/{slot}/remove")
def remove_ceo_category(slot: str, metric_id: int = Form(...), user=Depends(require_admin),
                        con: sqlite3.Connection = Depends(db_dep)):
    ceom.remove_category(con, slot, metric_id)
    return _settings_saved("ceo-breakdown")


@app.post("/admin/settings/mrr-auto")
def save_mrr_auto(on: str = Form(""), change_metric_id: str = Form(""),
                  user=Depends(require_admin),
                  con: sqlite3.Connection = Depends(db_dep)):
    """Add MRR up from the clients, or go back to typing it (automrr)."""
    now = datetime.now(timezone.utc)
    if on != "1":
        automrr.turn_off(con, now, user["id"])
        return _settings_saved("mrr-auto")
    try:
        automrr.turn_on(con, now, int(change_metric_id) if change_metric_id.isdigit()
                        else None)
    except ValueError as e:
        return _settings_err("mrr_err", str(e), "mrr-auto")
    return _settings_saved("mrr-auto")


@app.post("/admin/settings/mrr-auto/count")
def count_mrr_client(metric_id: int = Form(...), user=Depends(require_admin),
                     con: sqlite3.Connection = Depends(db_dep)):
    """Link a row that is already there as one of the clients MRR adds up."""
    try:
        ceom.link_category(con, automrr.SLOT, metric_id)
    except ValueError as e:
        return _settings_err("mrr_err", str(e), "mrr-auto")
    return _settings_saved("mrr-auto")


@app.post("/admin/settings/ceo-headcount/add")
def add_ceo_headcount(month: str = Form(""), headcount: str = Form(""),
                      user=Depends(require_admin),
                      con: sqlite3.Connection = Depends(db_dep)):
    """Headcount from a month on, for revenue per employee (ceo.set_headcount
    says why it is a dated history and not a metric)."""
    try:
        ceom.set_headcount(con, month, headcount)
    except ValueError as e:
        return _settings_err("hc_err", str(e), "ceo-headcount")
    return _settings_saved("ceo-headcount")


@app.post("/admin/settings/ceo-headcount/remove")
def remove_ceo_headcount(month: str = Form(""), user=Depends(require_admin),
                         con: sqlite3.Connection = Depends(db_dep)):
    ceom.remove_headcount(con, month)
    return _settings_saved("ceo-headcount")


@app.post("/admin/settings/ceo-view")
def save_ceo_view(slot_revenue: str = Form(""), slot_expenses: str = Form(""),
                  slot_leads: str = Form(""), slot_conversions: str = Form(""),
                  slot_cac: str = Form(""), slot_retention: str = Form(""),
                  slot_profit: str = Form(""),
                  user=Depends(require_admin),
                  con: sqlite3.Connection = Depends(db_dep)):
    """Which metric fills each of the seven CEO slots. Declared fields, not
    `await request.form()`: routes stay sync (CLAUDE.md). ceo.save_slots
    stores '' (auto-detect) for anything that is not a live numeric metric."""
    ceom.save_slots(con, {
        "revenue": slot_revenue, "expenses": slot_expenses, "leads": slot_leads,
        "conversions": slot_conversions, "cac": slot_cac,
        "retention": slot_retention, "profit": slot_profit})
    return _settings_saved("ceo-view")


@app.post("/admin/settings/display-months")
def save_display_months(request: Request, display_months: int = Form(...),
                        user=Depends(require_admin),
                        con: sqlite3.Connection = Depends(db_dep)):
    # The form offers 2-4; one month left the window empty before the month's
    # first Monday.
    dbm.set_setting(con, "display_months", str(gridm.clamp_display_months(display_months)))
    if _is_htmx(request):
        return _settings_rows(request, con, user, ("display-window",),
                              saved="display-window")
    return _settings_saved("display-window")


@app.post("/admin/settings/tv-views")
def save_tv_views(request: Request, views: list[str] = Form([]),
                  rotate_seconds: int = Form(TV_ROTATE_DEFAULT),
                  user=Depends(require_admin),
                  con: sqlite3.Connection = Depends(db_dep)):
    """Which views the TV cycles through, and how long each is up.

    Unticking everything falls back to the full board rather than saving an
    empty rotation: the TV has no other screen to fall back to, and a blank
    one cannot be fixed from the TV itself."""
    chosen = [v for v in TV_VIEWS if v in views] or ["board"]
    dbm.set_setting(con, "display_views", ",".join(chosen))
    n = max(0, min(3600, rotate_seconds))
    dbm.set_setting(con, "display_rotate_seconds",
                    str(0 if n == 0 else max(TV_ROTATE_MIN, n)))
    if _is_htmx(request):
        return _settings_rows(request, con, user, ("tv-views",), saved="tv-views")
    return _settings_saved("tv-views")


@app.post("/admin/settings/rotate-display-token")
def rotate_display_token(user=Depends(require_admin),
                         con: sqlite3.Connection = Depends(db_dep)):
    dbm.set_setting(con, "display_token", secrets.token_urlsafe(24))
    return _settings_saved("tv-display")


@app.post("/admin/settings/demo-toggle")
def demo_toggle(user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    """The old flip, kept for anything that still posts it. The page uses
    /admin/settings/switch/screenshot, which takes an explicit value."""
    now = datetime.now(timezone.utc)
    turning_on = not features.screenshot_mode_on(con, now)
    if turning_on:
        demo.reset()  # fresh fictional data every time it is switched on
    features.set_screenshot_mode(con, turning_on, now)
    return _settings_saved("screenshot")


@app.post("/admin/settings/alerts-toggle")
def alerts_toggle(user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    cur = dbm.get_setting(con, "alerts_enabled", "0")
    dbm.set_setting(con, "alerts_enabled", "0" if cur == "1" else "1")
    return _settings_saved("late-list")


@app.post("/admin/settings/screensaver-toggle")
def screensaver_toggle(user=Depends(require_admin),
                       con: sqlite3.Connection = Depends(db_dep)):
    cur = dbm.get_setting(con, "screensaver_enabled", "0")
    dbm.set_setting(con, "screensaver_enabled", "0" if cur == "1" else "1")
    return _settings_saved("screensaver")


@app.post("/admin/settings/screensaver")
def save_screensaver(request: Request, screensaver_start: str = Form("21:00"),
                     screensaver_end: str = Form("06:00"),
                     user=Depends(require_admin),
                     con: sqlite3.Connection = Depends(db_dep)):
    # <input type=time> submits "HH:MM"; anything else falls back to defaults.
    for key, val, default in (("screensaver_start", screensaver_start, "21:00"),
                              ("screensaver_end", screensaver_end, "06:00")):
        try:
            dt_time.fromisoformat(val.strip())
            dbm.set_setting(con, key, val.strip())
        except ValueError:
            dbm.set_setting(con, key, default)
    if _is_htmx(request):
        return _settings_rows(request, con, user, ("screensaver",), saved="screensaver")
    return _settings_saved("screensaver")


def _save_slack_settings(con, webhook: str, bot: str, channel: str,
                         signing: str) -> None:
    dbm.set_setting(con, "slack_webhook_url", webhook.strip())
    dbm.set_setting(con, "slack_bot_token", bot.strip())
    dbm.set_setting(con, "slack_channel_id", channel.strip())
    dbm.set_setting(con, "slack_signing_secret", signing.strip())
    # Verify on save, and say which workspace the token is for. A bot token is
    # a long opaque string that looks identical whether it belongs to your
    # workspace or someone else's - which is exactly how one for an entirely
    # different workspace sat here looking fine. One call answers it, at the
    # only moment anyone is looking. No token: the same call, no network.
    con.commit()
    readiness.verify_token(con, datetime.now(timezone.utc))


@app.post("/admin/settings/slack")
def save_slack(slack_webhook_url: str = Form(""), slack_bot_token: str = Form(""),
               slack_channel_id: str = Form(""), slack_signing_secret: str = Form(""),
               user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    _save_slack_settings(con, slack_webhook_url, slack_bot_token, slack_channel_id,
                         slack_signing_secret)
    return _settings_saved("slack")


@app.post("/admin/settings/nudges")
def save_nudges(request: Request, public_base_url: Optional[str] = Form(None),
                nudge_preset: Optional[str] = Form(None),
                user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    """The web address and the reminder schedule. They live on different
    rows now, so each field is saved only when it was sent: posting the
    schedule must not blank the address."""
    if public_base_url is not None:
        dbm.set_setting(con, "public_base_url", public_base_url.strip().rstrip("/"))
    if nudge_preset in ("mon_tue", "mon", "tue"):
        dbm.set_setting(con, "nudge_preset", nudge_preset)
    if public_base_url is None and _is_htmx(request):
        return _settings_rows(request, con, user, ("nudges",), saved="nudges")
    return _settings_saved("public-url" if public_base_url is not None else "nudges")


_CHANNEL_SETTING_KEYS = ("teams_webhook_url", "gchat_webhook_url",
                         "twilio_account_sid", "twilio_auth_token",
                         "twilio_from", "telegram_bot_token")
# Which Connections row each field belongs to, for the anchor a save lands on.
_CHANNEL_ROW = {"teams_webhook_url": "teams", "gchat_webhook_url": "gchat",
                "twilio_account_sid": "twilio", "twilio_auth_token": "twilio",
                "twilio_from": "twilio", "telegram_bot_token": "telegram"}


def _save_channel_settings(con: sqlite3.Connection, form: dict) -> None:
    """Saves the fields that were SENT. Each channel is its own form now, and
    saving Teams must not blank the Telegram token it never showed."""
    for key in _CHANNEL_SETTING_KEYS:
        if form.get(key) is not None:
            dbm.set_setting(con, key, form[key].strip())


def _channel_form(teams_webhook_url: Optional[str] = Form(None),
                  gchat_webhook_url: Optional[str] = Form(None),
                  twilio_account_sid: Optional[str] = Form(None),
                  twilio_auth_token: Optional[str] = Form(None),
                  twilio_from: Optional[str] = Form(None),
                  telegram_bot_token: Optional[str] = Form(None)) -> dict:
    """Declared fields rather than `await request.form()`: an async endpoint
    runs on the event loop while Depends(db_dep) opened its SQLite connection
    in a worker thread, and sqlite3 refuses to be used across the two. Both
    handlers below 500'd on every save because of it."""
    return {"teams_webhook_url": teams_webhook_url,
            "gchat_webhook_url": gchat_webhook_url,
            "twilio_account_sid": twilio_account_sid,
            "twilio_auth_token": twilio_auth_token,
            "twilio_from": twilio_from,
            "telegram_bot_token": telegram_bot_token}


def _channel_anchor(form: dict) -> str:
    rows = {_CHANNEL_ROW[k] for k, v in form.items() if v is not None}
    return rows.pop() if len(rows) == 1 else "channels"


@app.post("/admin/settings/channels")
def save_channels(form: dict = Depends(_channel_form), user=Depends(require_admin),
                  con: sqlite3.Connection = Depends(db_dep)):
    _save_channel_settings(con, form)
    return _settings_saved(_channel_anchor(form))


@app.post("/admin/settings/telegram-register")
def telegram_register(request: Request, form: dict = Depends(_channel_form),
                      user=Depends(require_admin),
                      con: sqlite3.Connection = Depends(db_dep)):
    """Save the channel settings, then point the Telegram bot's webhook at
    this server (with a generated secret token) so typed replies work."""
    _save_channel_settings(con, form)
    token = (dbm.get_setting(con, "telegram_bot_token") or "").strip()
    base = (dbm.get_setting(con, "public_base_url")
            or str(request.base_url).rstrip("/"))
    secret = dbm.get_setting(con, "telegram_webhook_secret")
    if not secret:
        secret = secrets.token_urlsafe(24)
        dbm.set_setting(con, "telegram_webhook_secret", secret)
    con.commit()
    if token:
        try:
            import httpx
            r = httpx.post(f"https://api.telegram.org/bot{token}/setWebhook",
                           json={"url": f"{base}/telegram/webhook",
                                 "secret_token": secret,
                                 "allowed_updates": ["message"]}, timeout=10)
            log.info("telegram setWebhook: %s %s", r.status_code, r.text[:200])
        except Exception as e:  # network failure must not 500 the settings page
            log.warning("telegram setWebhook failed: %s", e)
    return _settings_saved("telegram")


@app.post("/admin/settings/nudges-toggle")
def nudges_toggle(user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    cur = dbm.get_setting(con, "nudges_enabled", "0")
    dbm.set_setting(con, "nudges_enabled", "0" if cur == "1" else "1")
    return _settings_saved("nudges")


def _send_test_nudge(request: Request, con: sqlite3.Connection, me) -> str:
    """Message the admin their own reminder, over their chosen channel,
    exactly as owners will get it. No alerts_sent rows, so it can be re-sent
    any number of times. Returns a NUDGE_TEST code: the row says what really
    happened, never "Saved." when nothing was sent."""
    if not channels.ready(con, me):
        if channels.user_channel(me) == "slack" and not (me["slack_member_id"] or "").strip():
            return "noid"
        return "notready"
    base = (dbm.get_setting(con, "public_base_url")
            or str(request.base_url).rstrip("/"))
    now = datetime.now(timezone.utc)
    ok = alerts.compose_and_send_nudge(con, me, base, now)
    if not ok:
        ok = alerts.send_direct(con, me, "Test reminder: all your numbers are in. "
                                         "Nothing is due right now.")
    return "sent" if ok else "failed"


@app.post("/admin/settings/nudge-test")
def nudge_test(request: Request, user=Depends(require_admin),
               con: sqlite3.Connection = Depends(db_dep)):
    me = _real_actor(request, user)
    code = _send_test_nudge(request, con, me)
    if _is_htmx(request):
        return _settings_rows(request, con, user, ("test-reminder",),
                              saved="", test_result=_nudge_test_text(code, me))
    return RedirectResponse(f"/admin/settings?test={code}#test-reminder",
                            status_code=303)


@app.post("/admin/settings/slack-test")
def slack_test(slack_webhook_url: str = Form(""), slack_bot_token: str = Form(""),
               slack_channel_id: str = Form(""), slack_signing_secret: str = Form(""),
               user=Depends(require_admin), con: sqlite3.Connection = Depends(db_dep)):
    _save_slack_settings(con, slack_webhook_url, slack_bot_token, slack_channel_id,
                         slack_signing_secret)
    con.commit()
    msg = "Aprendio Scorecard: test message. Alerts are wired up."
    if slack_webhook_url.strip():
        alerts.post_channel(slack_webhook_url.strip(), msg)
    elif slack_bot_token.strip() and slack_channel_id.strip():
        alerts.post_channel_bot(slack_bot_token.strip(), slack_channel_id.strip(), msg,
                                icon=alerts.bot_icon_url(con))
    return _settings_saved("slack")
