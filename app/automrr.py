"""MRR that adds itself up from the clients.

One setting turns a point-in-time total (the Revenue tile's metric, e.g. "Current
MRR") from a number somebody types into the sum of its parts - the clients linked
to it as a breakdown (ceo.breakdown). Three things follow, all worked out HERE,
when a number is read, and none of them stored:

- carried: a client with nothing typed for a week keeps its last amount. A
  retainer does not change because nobody retyped it.
- total:   the clients added up.
- change:  optionally, a second metric ("New MRR added") = this week's total
  minus last week's.

Nothing before `since` is touched. Those weeks keep what a person typed, even
where it disagrees with the clients: rewriting history is a person's decision.

Computed on read because a stored sum drifts: it needs a job every Monday, a
rewrite after every correction, and is silently wrong whenever either is missed.
The cost is that every reader of `entries` must come through fill()/overlay().
A query that reads the table directly sees a blank MRR.

Which weeks a client counts for is the board's own rule (scoring.cell_state):
from its start week, up to but not including the week it was archived. So
archiving a client that leaves keeps it in the weeks it paid for; UNLINKING one
takes it out of every week since `since`.

Settings live beside the slot mapping, in whichever database holds the metrics:
they are metric ids, so screenshot mode's copy has none and this is off there.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional

from . import ceo as ceom
from . import db as dbm
from . import weeks as wk

SLOT = "revenue"
SINCE_KEY = "mrr_auto_since"      # Monday it starts from; '' = off
TOTAL_KEY = "mrr_auto_total"      # metric id, pinned when switched on
CHANGE_KEY = "mrr_auto_change"    # metric id, '' = not worked out

CARRIED, TOTAL, CHANGE = "carried", "total", "change"
COMPUTED = (TOTAL, CHANGE)        # nobody can type these


class Computed(ValueError):
    """A write to a number that works itself out. The message is showable."""


@dataclass(frozen=True)
class Client:
    id: int
    name: str
    start: date
    archived: Optional[date]      # Monday of the archive week

    def counts(self, week: date) -> bool:
        return self.start <= week and (self.archived is None or week < self.archived)


@dataclass(frozen=True)
class Config:
    since: date
    total_id: int
    change_id: Optional[int]
    clients: tuple


@dataclass(frozen=True)
class Filled:
    value: float
    kind: str                     # CARRIED | TOTAL | CHANGE
    since: Optional[date] = None  # CARRIED: the week the amount was typed for


def _int(raw: Optional[str]) -> Optional[int]:
    return int(raw) if raw and raw.strip().isdigit() else None


def _live_numeric(con: sqlite3.Connection, mid: Optional[int]) -> bool:
    return mid is not None and con.execute(
        "SELECT 1 FROM metrics WHERE id = ? AND archived_at IS NULL "
        "AND metric_type = 'numeric'", (mid,)).fetchone() is not None


def _clients(con: sqlite3.Connection) -> tuple:
    """Every linked client, archived ones included: breakdown_ids drops those,
    which would take a client that left out of the months it paid for."""
    raw = dbm.get_setting(con, ceom.breakdown_key(SLOT)) or ""
    ids = [int(p) for p in raw.split(",") if p.strip().isdigit()]
    if not ids:
        return ()
    rows = {r["id"]: r for r in con.execute(
        f"""SELECT id, name, start_week, archived_at FROM metrics
            WHERE metric_type = 'numeric' AND id IN ({','.join('?' * len(ids))})""", ids)}
    return tuple(
        Client(i, rows[i]["name"], date.fromisoformat(rows[i]["start_week"]),
               wk.monday_of(date.fromisoformat(rows[i]["archived_at"][:10]))
               if rows[i]["archived_at"] else None)
        for i in dict.fromkeys(ids) if i in rows)


def config(con: sqlite3.Connection) -> Optional[Config]:
    """The live setup, or None when it is off (or its total is gone)."""
    raw = dbm.get_setting(con, SINCE_KEY)
    if not raw:
        return None
    total = _int(dbm.get_setting(con, TOTAL_KEY))
    if not _live_numeric(con, total):
        return None
    clients = tuple(c for c in _clients(con) if c.id != total)
    if not clients:
        return None
    change = _int(dbm.get_setting(con, CHANGE_KEY))
    if change == total or not _live_numeric(con, change):
        change = None
    return Config(date.fromisoformat(raw), total, change, clients)


def fill(con: sqlite3.Connection, now: datetime) -> dict[tuple[int, str], Filled]:
    """(metric id, week) -> the number that week has without anybody typing it,
    from `since` to the week in progress. Empty when this is off. A client's
    typed week is not in here: the entry itself is the number."""
    cfg = config(con)
    if cfg is None:
        return {}
    cur = wk.current_week(now)
    out = _fill(con, cfg, cur)
    # A $0 change in a week that is not over is "nothing yet", not a result.
    # Shown, it would turn a "New MRR" goal red every Tuesday and take last
    # week's real number off the TV.
    change = out.get((cfg.change_id, cur.isoformat()))
    if change and change.value == 0:
        del out[(cfg.change_id, cur.isoformat())]
    return out


def _fill(con: sqlite3.Connection, cfg: Config,
          end: date) -> dict[tuple[int, str], Filled]:
    ids = [c.id for c in cfg.clients]
    typed: dict[int, list[tuple[date, float]]] = {i: [] for i in ids}
    for e in con.execute(
            f"""SELECT metric_id, week_start, value_numeric FROM entries
                WHERE value_numeric IS NOT NULL
                  AND metric_id IN ({','.join('?' * len(ids))})
                ORDER BY week_start""", ids):
        typed[e["metric_id"]].append((date.fromisoformat(e["week_start"]),
                                      e["value_numeric"]))
    before = con.execute(
        "SELECT value_numeric FROM entries WHERE metric_id = ? AND week_start = ?",
        (cfg.total_id, (cfg.since - timedelta(days=7)).isoformat())).fetchone()
    last_total = before["value_numeric"] if before else None

    out: dict[tuple[int, str], Filled] = {}
    week = cfg.since
    while week <= end:
        key, amounts = week.isoformat(), []
        for c in cfg.clients:
            if not c.counts(week):
                continue
            newest = next(((w, v) for w, v in reversed(typed[c.id]) if w <= week), None)
            if newest is None:
                continue          # no amount yet: listed as such, never a zero
            amounts.append(newest[1])
            if newest[0] != week:
                out[(c.id, key)] = Filled(newest[1], CARRIED, newest[0])
        total = round(sum(amounts), 2)
        out[(cfg.total_id, key)] = Filled(total, TOTAL)
        if cfg.change_id is not None and last_total is not None:
            out[(cfg.change_id, key)] = Filled(round(total - last_total, 2), CHANGE)
        last_total = total
        week += timedelta(days=7)
    return out


def overlay(con: sqlite3.Connection, now: datetime, metric_id: int,
            values: dict[str, float]) -> dict[str, float]:
    """One metric's typed numbers (week -> value) with the worked-out ones on
    top - what a reader of a single metric's history wants."""
    return values | {w: f.value for (mid, w), f in fill(con, now).items()
                     if mid == metric_id}


def parts(con: sqlite3.Connection, now: datetime,
          week: date) -> list[tuple[Client, Optional[float]]]:
    """The clients behind one week's total, with the amount each counted for
    (None: never had one). What "adds up from your clients" is made of."""
    cfg = config(con)
    if cfg is None:
        return []
    key, filled = week.isoformat(), fill(con, now)
    typed = {r["metric_id"]: r["value_numeric"] for r in con.execute(
        "SELECT metric_id, value_numeric FROM entries WHERE week_start = ?", (key,))}
    return [(c, filled[(c.id, key)].value if (c.id, key) in filled else typed.get(c.id))
            for c in cfg.clients if c.counts(week)]


def settled(con: sqlite3.Connection, week: date) -> set[int]:
    """Metrics nobody has to type for `week`: they work themselves out, or
    carry an amount forward. Everything that ASKS for numbers (My numbers, the
    nudges, the Wednesday late list, Slack replies) leaves these out. A client
    that has never had an amount is not here, so it is still asked for."""
    cfg = config(con)
    if cfg is None or week < cfg.since:
        return set()
    ids = {mid for mid, w in _fill(con, cfg, week) if w == week.isoformat()}
    # The change has no value in a first week with nothing to compare with,
    # and is still nobody's to type.
    return ids | {cfg.total_id} | ({cfg.change_id} if cfg.change_id else set())


def kind_of(cfg: Optional[Config], metric_id: int, week: date) -> str:
    """TOTAL or CHANGE when this number works itself out that week, else ''."""
    if cfg is None or week < cfg.since:
        return ""
    return {cfg.total_id: TOTAL, cfg.change_id: CHANGE}.get(metric_id, "")


def refuse_typed(con: sqlite3.Connection, metric_id: int, week: date) -> None:
    """Raise Computed when `metric_id` cannot be typed for `week`. Every write
    path calls this: a number accepted and then ignored is worse than a no."""
    kind = kind_of(config(con), metric_id, week)
    if kind == TOTAL:
        raise Computed("This number adds up from your clients. "
                       "Change a client's amount instead.")
    if kind == CHANGE:
        raise Computed("This number is this week's MRR minus last week's. "
                       "Change a client's amount instead.")


# ------------------------------------------------------------------ setup
def unlinked(con: sqlite3.Connection, total_id: Optional[int],
             change_id: Optional[int]) -> list[sqlite3.Row]:
    """Live rows that look like clients but are not counted: beside the total,
    in its unit, higher-is-better. This is the one way the sum goes quietly
    short - somebody adds the new client's row and never links it."""
    total = con.execute("SELECT * FROM metrics WHERE id = ?", (total_id or 0,)).fetchone()
    if total is None:
        return []
    linked = {c.id for c in _clients(con)} | {total_id, change_id}
    return [m for m in con.execute(
        """SELECT id, name FROM metrics WHERE section_id = ? AND archived_at IS NULL
           AND metric_type = 'numeric' AND direction = ? AND unit IS ?
           ORDER BY sort_order, id""",
        (total["section_id"], total["direction"], total["unit"]))
        if m["id"] not in linked and "new" not in m["name"].lower().split()]


def without_amount(con: sqlite3.Connection, now: datetime) -> list[Client]:
    """Clients counted this week that have never had an amount."""
    week = wk.current_week(now)
    return [c for c in _clients(con) if c.counts(week) and con.execute(
        "SELECT 1 FROM entries WHERE metric_id = ? AND value_numeric IS NOT NULL",
        (c.id,)).fetchone() is None]


def turn_on(con: sqlite3.Connection, now: datetime,
            change_id: Optional[int] = None) -> Config:
    """Start from the last closed week; every earlier week stays as typed.
    Already on: only the change metric is updated, `since` never moves.
    Raises ValueError with a showable message."""
    running = config(con)
    total_id = running.total_id if running else ceom.resolve_slots(con).get(SLOT)
    if total_id is None:
        raise ValueError("Pick a number for the Revenue tile first.")
    total = con.execute("SELECT * FROM metrics WHERE id = ?", (total_id,)).fetchone()
    if total["rollup"] != "average":
        # Carrying a WEEKLY amount forward would invent sales nobody made.
        raise ValueError(f"{total['name']} is counted week by week. This only works for "
                         "a monthly number like MRR.")
    clients = [c for c in _clients(con) if c.id != total_id]
    if not any(con.execute("SELECT 1 FROM entries WHERE metric_id = ? AND value_numeric "
                           "IS NOT NULL", (c.id,)).fetchone() for c in clients):
        raise ValueError("Add your clients as Revenue parts first, with an amount for "
                         "at least one.")
    if change_id is not None and (
            change_id == total_id or change_id in {c.id for c in clients}
            or not _live_numeric(con, change_id)):
        raise ValueError("Pick a different number for the weekly change.")
    if running is None:
        dbm.set_setting(con, SINCE_KEY, wk.last_closed_week(now).isoformat())
        dbm.set_setting(con, TOTAL_KEY, str(total_id))
    dbm.set_setting(con, CHANGE_KEY, str(change_id) if change_id else "")
    return config(con)


def turn_off(con: sqlite3.Connection, now: datetime, user_id: int) -> None:
    """Back to typing. What was showing is written down first, as ordinary
    audited entries, so the weeks it covered do not go blank."""
    filled = fill(con, now)
    for (mid, week), f in filled.items():
        old = con.execute("SELECT value_numeric FROM entries WHERE metric_id = ? "
                          "AND week_start = ?", (mid, week)).fetchone()
        if old is None or old["value_numeric"] != f.value:
            dbm.upsert_entry(con, mid, date.fromisoformat(week), value_numeric=f.value,
                             source="manual", user_id=user_id)
    for key in (SINCE_KEY, TOTAL_KEY, CHANGE_KEY):
        dbm.set_setting(con, key, "")
