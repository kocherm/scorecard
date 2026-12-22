"""Assemble the scorecard view model. One code path feeds the TV page,
the edit grid, and the JSON API."""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import partial
from typing import Optional

from . import automrr
from . import scoring as sc
from . import weeks as wk


@dataclass
class Cell:
    week: date
    state: sc.CellState
    display: str          # formatted value or ""
    raw: Optional[float | str]
    is_current: bool
    editable: bool        # current or past week, metric live
    # The week's OWN quarter target and, for the in-progress week, the pace
    # fraction it was scored on - so the cell hint (app/hints.py) and the CSV
    # export state exactly what cell_state compared against.
    target: Optional[float] = None
    pace: Optional[float] = None
    # Set when nobody typed this number (app/automrr.py): 'carried' from
    # auto_since, or worked out as the 'total' or the week's 'change'.
    auto: str = ""
    auto_since: Optional[date] = None


@dataclass
class Row:
    metric_id: int
    last_state: str  # cell state of the last closed week, for the row dot
    is_key: bool     # leading indicator: bolded and starred
    name: str
    metric_type: str
    rollup: Optional[str]
    direction: str
    unit: Optional[str]
    dri_name: str
    dri_user_id: Optional[int]
    cells: list[Cell]
    band_subtotals: list[Optional[float | str]]  # one per month band
    target_display: str
    actual_display: str   # latest closed week's value
    spark: list[dict]     # last 4 closed weeks: {state, value}
    red_streak: int
    escalation: int
    has_131: bool
    latest_131_week: Optional[str]
    hide_on_tv: bool = False  # off the TV only; everywhere else as normal


@dataclass
class SectionVM:
    id: int
    name: str
    icon: str
    rows: list[Row] = field(default_factory=list)


@dataclass
class Summary:
    green: int = 0
    yellow: int = 0
    red: int = 0
    stale: int = 0
    pending: int = 0
    other: int = 0
    red_names: list[str] = field(default_factory=list)    # "Metric (DRI)"
    stale_names: list[str] = field(default_factory=list)  # "Metric (DRI)"


def summarize(rows) -> Summary:
    """Count rows by last closed week's state. One counter for the board and
    the TV, so the TV - which leaves out hide_on_tv rows - counts the same way
    over a shorter list rather than with a second set of rules."""
    s = Summary()
    for r in rows:
        owned_name = f"{r.name} ({r.dri_name})" if r.dri_name != "-" else r.name
        if r.last_state == "green":
            s.green += 1
        elif r.last_state == "yellow":
            s.yellow += 1
        elif r.last_state == "red":
            s.red += 1
            s.red_names.append(owned_name)
        elif r.last_state == "stale":
            s.stale += 1
            s.stale_names.append(owned_name)
        elif r.last_state == "pending":
            s.pending += 1
        else:
            s.other += 1
    return s


@dataclass
class GridVM:
    weeks: list[date]
    bands: list[wk.MonthBand]
    current_week: date
    last_closed: date
    sections: list[SectionVM]
    quarter_label: str
    summary: Summary


def fmt_value(metric_type: str, unit: Optional[str], value) -> str:
    if value is None:
        return ""
    if metric_type == "status":
        return {"G": "G", "Y": "Y", "R": "R"}.get(value, "")
    if metric_type == "binary":
        return "Yes" if value else "No"
    v = float(value)
    s = f"{v:,.0f}" if v == int(v) else f"{v:,.2f}"
    if unit == "$":
        return f"${s}"
    if unit == "%":
        return f"{s}%"
    return s


def plain_value(value) -> str:
    """A stored value as a person would TYPE it back: 5, not 5.0; 3.5 stays
    3.5; a status stays its letter. fmt_value is for reading - it adds the $
    and the thousands separators, which is exactly what a number input must
    not be pre-filled with."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    v = float(value)
    return str(int(v)) if v == int(v) else str(v)


def _metric_info(m: sqlite3.Row) -> sc.MetricInfo:
    archived_week = None
    if m["archived_at"]:
        archived_week = wk.monday_of(date.fromisoformat(m["archived_at"][:10]))
    return sc.MetricInfo(
        id=m["id"], metric_type=m["metric_type"], direction=m["direction"],
        start_week=date.fromisoformat(m["start_week"]), archived_week=archived_week,
        rollup=m["rollup"],
    )


# The edit-grid window, in calendar months; Admin > Settings offers exactly
# these. One month is not among them: before that month's first Monday it
# holds no weeks at all.
DISPLAY_MONTHS = (2, 3, 4)


def clamp_display_months(n: int) -> int:
    return max(DISPLAY_MONTHS[0], min(DISPLAY_MONTHS[-1], n))


def _target_display(metric_type: str, unit: Optional[str], target: Optional[float]) -> str:
    if target is not None:
        return fmt_value("numeric", unit, target)
    return "G" if metric_type == "status" else "-"


def closed_states_desc(info: sc.MetricInfo, last_closed: date, entry_at, target_at,
                       now: datetime, tz=wk.BUSINESS_TZ, n: int = 8) -> list[sc.CellState]:
    """States of the last `n` closed weeks, newest first, stopping at the
    metric's start - the input to the red streak.

    `target_at(week)` must return THAT week's target, from its own quarter:
    a streak that walks back across a quarter boundary judges each week by the
    target it was set, not by this quarter's. The board and /m/{id} both call
    this, so the two can never count a different streak."""
    out = []
    for i in range(n):
        w = last_closed - timedelta(days=7 * i)
        if w < info.start_week:
            break
        out.append(sc.cell_state(info, w, entry_at(w), target_at(w), now, tz))
    return out


def build_grid(con: sqlite3.Connection, now: datetime,
               include_archived: bool = False, hidden: bool = False) -> GridVM:
    """`hidden=True` builds the HIDDEN sections instead of the visible ones -
    only for the CEO view, whose slots may point into a section kept off the
    board (see ceo_rows). Everything else reads the visible board."""
    tz = wk.BUSINESS_TZ
    today = now.astimezone(tz).date()
    from .db import get_setting
    try:
        months = clamp_display_months(int(get_setting(con, "display_months", "2")))
    except (TypeError, ValueError):
        months = 2
    cur_week = wk.monday_of(today)
    # Never an empty window: everything below indexes weeks[0].
    weeks = wk.window_weeks(today, months=months) or [cur_week]
    bands = wk.month_bands(weeks)
    week_keys = [w.isoformat() for w in weeks]

    sections = con.execute(
        "SELECT * FROM sections WHERE is_enabled = ? ORDER BY sort_order, id",
        (0 if hidden else 1,)).fetchall()
    metrics_sql = """SELECT m.*, u.display_name AS dri_name FROM metrics m
                     LEFT JOIN users u ON u.id = m.dri_user_id
                     WHERE m.section_id = ? {arch} ORDER BY m.sort_order, m.id"""
    arch_clause = "" if include_archived else "AND m.archived_at IS NULL"

    entries = {}
    for e in con.execute(
        f"SELECT * FROM entries WHERE week_start IN ({','.join('?' * len(week_keys))})",
        week_keys,
    ):
        entries[(e["metric_id"], e["week_start"])] = e

    # Also need entries slightly before the window for streaks/sparklines.
    prior_weeks = [(weeks[0] - timedelta(days=7 * i)).isoformat() for i in range(1, 9)]
    for e in con.execute(
        f"SELECT * FROM entries WHERE week_start IN ({','.join('?' * len(prior_weeks))})",
        prior_weeks,
    ):
        entries[(e["metric_id"], e["week_start"])] = e

    # Numbers nobody types: MRR added up from its clients (app/automrr.py).
    filled = automrr.fill(con, now)
    for key, f in filled.items():
        entries[key] = {"value_numeric": f.value, "value_status": None}

    targets: dict[tuple[int, int, int], sc.QuarterTargets] = {}
    for t in con.execute("SELECT * FROM targets"):
        targets[(t["metric_id"], t["year"], t["quarter"])] = sc.QuarterTargets(
            baseline=t["baseline_value"], stretch=t["stretch_value"])

    otos = {(o["metric_id"], o["week_start"]) for o in con.execute(
        "SELECT metric_id, week_start FROM one_three_ones")}

    def entry_info(mid: int, w: date) -> Optional[sc.EntryInfo]:
        e = entries.get((mid, w.isoformat()))
        if e is None:
            return None
        return sc.EntryInfo(value_numeric=e["value_numeric"], value_status=e["value_status"])

    def target_for(mid: int, w: date) -> Optional[float]:
        y, q = wk.quarter_of(w)
        return sc.target_for_week(w, targets.get((mid, y, q)))

    section_vms: list[SectionVM] = []
    for s in sections:
        vm = SectionVM(id=s["id"], name=s["name"], icon=s["icon"] or "chart")
        for m in con.execute(metrics_sql.format(arch=arch_clause), (s["id"],)):
            info = _metric_info(m)
            cells = []
            for w in weeks:
                ei = entry_info(m["id"], w)
                state = sc.cell_state(info, w, ei, target_for(m["id"], w), now, tz)
                raw = None
                if ei is not None:
                    raw = ei.value_status if m["metric_type"] == "status" else ei.value_numeric
                auto = filled.get((m["id"], w.isoformat()))
                cells.append(Cell(
                    week=w, state=state,
                    display=fmt_value(m["metric_type"], m["unit"], raw),
                    raw=raw, is_current=(w == cur_week),
                    editable=(state != sc.CellState.NA),
                    target=target_for(m["id"], w),
                    pace=(sc.pace_fraction(w, now, tz) if w == cur_week else None),
                    auto=auto.kind if auto else "",
                    auto_since=auto.since if auto else None,
                ))
            band_subs = []
            for b in bands:
                vals = [entry_info(m["id"], w) for w in b.weeks]
                sub = sc.month_subtotal(m["metric_type"], m["rollup"], vals)
                if isinstance(sub, float):
                    sub = fmt_value("numeric", m["unit"], sub)
                band_subs.append(sub)

            # Streak over closed weeks, newest first, back 8 weeks.
            closed = wk.last_closed_week(now, tz)
            states_desc = closed_states_desc(
                info, closed, partial(entry_info, m["id"]), partial(target_for, m["id"]),
                now, tz)
            streak = sc.consecutive_red_weeks(states_desc)

            spark = []
            for i in range(3, -1, -1):
                w = closed - timedelta(days=7 * i)
                ei = entry_info(m["id"], w)
                st = sc.cell_state(info, w, ei, target_for(m["id"], w), now, tz)
                val = (ei.value_numeric if ei and m["metric_type"] != "status" else None)
                # Bar height as % of target for numeric metrics (trajectory read).
                pct = None
                tgt = target_for(m["id"], w)
                if (m["metric_type"] == "numeric" and val is not None
                        and tgt is not None and tgt > 0):
                    if m["direction"] == "down":
                        ratio = 1.0 if val <= tgt else tgt / val
                    else:
                        ratio = val / tgt
                    pct = int(max(0.15, min(1.0, ratio)) * 100)
                spark.append({"state": st.value, "value": val, "pct": pct})

            # The target printed beside actual_display (the closed week's
            # value) is the CLOSED week's: at a quarter start the current week
            # is already next quarter's, and at quarter-week 7 it is stretch
            # while the number beside it was judged on baseline.
            closed_target = target_for(m["id"], closed)
            closed_entry = entry_info(m["id"], closed)
            actual_raw = None
            if closed_entry:
                actual_raw = (closed_entry.value_status if m["metric_type"] == "status"
                              else closed_entry.value_numeric)

            closed_state = sc.cell_state(info, closed, closed_entry,
                                         target_for(m["id"], closed), now, tz)

            has_131 = (m["id"], closed.isoformat()) in otos
            vm.rows.append(Row(
                metric_id=m["id"], last_state=closed_state.value,
                is_key=bool(m["is_key"]),
                name=m["name"], metric_type=m["metric_type"],
                rollup=m["rollup"], direction=m["direction"], unit=m["unit"],
                dri_name=m["dri_name"] or "-", dri_user_id=m["dri_user_id"],
                cells=cells, band_subtotals=band_subs,
                target_display=_target_display(m["metric_type"], m["unit"],
                                               closed_target),
                actual_display=fmt_value(m["metric_type"], m["unit"], actual_raw) or "-",
                spark=spark, red_streak=streak,
                escalation=sc.escalation_level(streak), has_131=has_131,
                latest_131_week=closed.isoformat() if streak >= 1 else None,
                hide_on_tv=bool(m["hide_on_tv"]),
            ))
        section_vms.append(vm)

    return GridVM(weeks=weeks, bands=bands, current_week=cur_week,
                  last_closed=wk.last_closed_week(now, tz),
                  sections=section_vms, quarter_label=wk.quarter_label(cur_week),
                  summary=summarize(r for v in section_vms for r in v.rows))


# ---------------------------------------------------------------- TV view model
@dataclass
class ActionItem:
    kind: str        # 'red' | 'stale'
    badge: str       # 'RED WK 2' / 'NO DATA'
    metric_id: int
    week: str        # last closed week, for the 1-3-1 link
    has_131: bool
    name: str
    value_display: str
    target_display: str
    dri_name: str
    initials: str
    next_step: str


@dataclass
class BoardRow:
    metric_id: int
    name: str
    metric_type: str
    is_key: bool
    dri_name: str
    dri_first: str
    initials: str
    latest_display: str   # this week if entered, else last closed week
    latest_state: str
    week_note: str        # 'this week' | 'last week' | ''
    cur_state: str        # current-week cell state, drives the trend ring
    target_display: str
    spark: list           # last 4 closed weeks: {state, value, pct}
    red_streak: int
    section: str
    # The number behind latest_display and the target behind target_display -
    # the target of the SAME week as that number - for views that derive (a
    # ratio, a share of target).
    # None when the metric is not numeric or nothing is entered.
    latest_raw: Optional[float] = None
    target_raw: Optional[float] = None
    direction: str = "up"
    unit: Optional[str] = None
    hide_on_tv: bool = False


@dataclass
class BoardSection:
    name: str
    rows: list
    hidden: list = field(default_factory=list)  # folded rows behind the "+N" summary
    overflow_state: str = ""                    # worst hidden state, colors the +N chip
    overflow_label: str = ""                    # e.g. "all green" / "3 green · 1 no data"
    subcols: int = 1                            # rows flow across this many sub-columns


@dataclass
class MrrHud:
    value_display: str
    asof_label: str            # "wk of Jun 15" (week of the newest entry)
    asof_stale: bool           # newest entry is older than the last closed week
    pace_display: str          # this week's ramp target, '-' if none
    pace_pct: Optional[float]  # pace position on the goal track, 0-100
    pace_state: str            # green/yellow/red of value vs pace
    delta_display: str         # signed gap to pace
    goal_display: str
    fill_pct: float
    milestones: list           # [{pct, label}]
    dri_name: str
    initials: str


@dataclass
class TvVM:
    vm: GridVM
    mrr: Optional[MrrHud]
    columns: list        # 1-2 lists of BoardSection, balanced by row count
    board_rows: int      # rows in the fullest column (drives the vh type scale)
    board_secs: int      # section labels in the fullest column
    actions: list        # top escalations for the footer line
    more_actions: int
    # Every live row, unfolded and unfiltered - the goal metric and folded
    # greens are removed from `columns`, but a view that looks rows up by id
    # (the CEO view) needs the whole board.
    rows: list = field(default_factory=list)
    ceo: Optional["CeoVM"] = None
    # The "Clients" view: every row of every roster section (all R/Y/G),
    # worst-first and never folded, with the tile-grid column count that
    # fills a 16:9 panel for this many tiles.
    roster: list = field(default_factory=list)
    roster_cols: int = 1
    roster_rotates: bool = False  # set by main._tv_view: Clients is in rotation
    # "Needs you": people first. `needs_people` is the strip on the board (one
    # entry per owner with a red or missing number), `needs` the cards of the
    # Needs-you view (reds one per metric, missing numbers grouped by owner)
    # and `needs_more` how many numbers did not fit on those cards.
    needs_people: list = field(default_factory=list)
    needs_more_people: int = 0
    needs: list = field(default_factory=list)
    needs_more: int = 0
    oto: bool = False             # the 1-3-1 is switched on (features.oto_enabled)


def _initials(name: str) -> str:
    parts = [p for p in name.split() if p]
    return (parts[0][0] + (parts[1][0] if len(parts) > 1 else "")).upper() if parts else "?"


NEXT_STEP = {
    1: "file a 1-3-1 before sync",
    2: "15-min 1:1 this week",
    3: "structural conversation",
}


# ---- board layout: the type scale never shrinks below legibility to absorb
# an unbounded list. Status-only sections (client health) sort worst-first.
# When a column would exceed COL_CAP_UNITS, the largest status section in it
# first WIDENS - its rows flow into up to MAX_SUBCOLS narrow sub-columns, which
# is cheap for a status row (a colour, a name, a trend; no number or target) -
# and only once that is exhausted do its greenest tail rows fold into one "+N"
# summary cell. Widening comes first because a folded client is one nobody in
# the room can see; a narrower name costs nothing. Curated numeric sections
# never widen or fold, and the edit grid always shows the complete list.
HDR_UNITS = 0.6       # a section label costs this fraction of a row's height
COL_CAP_UNITS = 11.0  # ~10 rows + labels per column, keeps rows >= ~6.4vh
MAX_SUBCOLS = 3       # a board column is ~46vw; a third of it still fits a name

_SEVERITY = {"red": 0, "yellow": 1, "stale": 2, "pending": 3, "green": 5}

_STATE_WORD = {"red": "red", "yellow": "close", "stale": "late",
               "pending": "not in yet", "green": "green"}


def _severity_key(r: BoardRow) -> tuple[int, int]:
    # An active red streak outranks everything, even when this week's cell
    # is still awaiting entry (streaks skip stale/pending weeks by design).
    if r.red_streak > 0:
        return (0, -r.red_streak)
    return (_SEVERITY.get(r.latest_state, 4), 0)


def _lines(g: BoardSection) -> int:
    """Row-heights the section's cells occupy: the "+N" summary is a cell
    like any other, so it shares a line when there is room beside it."""
    cells = len(g.rows) + (1 if g.hidden else 0)
    return -(-cells // g.subcols)


def _units(g: BoardSection) -> float:
    return _lines(g) + HDR_UNITS


def _overflow_label(hidden: list) -> str:
    counts: dict[str, int] = {}
    for r in sorted(hidden, key=_severity_key):
        word = _STATE_WORD.get(r.latest_state, "no target")
        counts[word] = counts.get(word, 0) + 1
    if set(counts) == {"green"}:
        return "all green"
    return " · ".join(f"{n} {w}" for w, n in counts.items())


def _is_status(g: BoardSection) -> bool:
    return bool(g.rows) and all(r.metric_type == "status" for r in g.rows)


def _widen_one(groups: list[BoardSection]) -> bool:
    """Give the tallest widenable status section one more sub-column."""
    target = None
    for g in groups:
        if (_is_status(g) and g.subcols < MAX_SUBCOLS and _lines(g) > 1
                and (target is None or _lines(g) > _lines(target))):
            target = g
    if target is None:
        return False
    target.subcols += 1
    return True


def _fold_one(groups: list[BoardSection]) -> bool:
    """Hide the greenest row of the largest foldable status section."""
    target = None
    for g in groups:
        if (len(g.rows) > 1 and _is_status(g)
                and (target is None or len(g.rows) > len(target.rows))):
            target = g
    if target is None:
        return False
    target.hidden.append(target.rows.pop())
    target.overflow_state = min(target.hidden, key=_severity_key).latest_state
    target.overflow_label = _overflow_label(target.hidden)
    return True


def _split_columns(groups: list[BoardSection]) -> list[list[BoardSection]]:
    if not groups:
        return []
    if len(groups) == 1 and len(groups[0].rows) > 8:
        g = groups[0]
        half = (len(g.rows) + 1) // 2
        return [[BoardSection(g.name, g.rows[:half], subcols=g.subcols)],
                [BoardSection("", g.rows[half:], hidden=g.hidden,
                              overflow_state=g.overflow_state,
                              overflow_label=g.overflow_label,
                              subcols=g.subcols)]]
    if len(groups) == 1:
        return [groups]
    best_k, best_gap = 1, None
    for k in range(1, len(groups)):
        gap = abs(sum(map(_units, groups[:k])) - sum(map(_units, groups[k:])))
        if best_gap is None or gap < best_gap:
            best_k, best_gap = k, gap
    return [groups[:best_k], groups[best_k:]]


ROSTER_TILE_RATIO = 3.0  # tile width : height that fits a name and a trend


def _roster_cols(n: int) -> int:
    """Columns for n tiles on the Clients view. The panel below the header is
    about 1920x940, so tiles of ROSTER_TILE_RATIO come out when
    rows / cols = ratio * 940 / 1920; solve for cols. 8 clients get 3
    columns, 30 get 5, 60 get 7 - the grid grows with the list, never scrolls,
    never folds."""
    if n <= 1:
        return 1
    rows_per_col = ROSTER_TILE_RATIO * 940 / 1920
    return max(2, math.ceil(math.sqrt(n / rows_per_col)))


def _layout_board(groups: list[BoardSection]) -> tuple[list, int, int]:
    for g in groups:
        if _is_status(g):
            g.rows.sort(key=_severity_key)
    while True:
        columns = _split_columns(groups)
        worst = max(columns, key=lambda col: sum(map(_units, col)), default=[])
        if sum(map(_units, worst)) <= COL_CAP_UNITS:
            break
        # Act on the overfull column first; its sections are the originals
        # except in the one-section split, whose copies the fallback covers.
        own = [g for g in groups if any(g is s for s in worst)]
        if not (_widen_one(own) or _widen_one(groups)
                or _fold_one(own) or _fold_one(groups)):
            break
    board_rows = max((sum(_lines(g) for g in col) for col in columns), default=1)
    board_secs = max((sum(1 for g in col if g.name) for col in columns), default=0)
    return columns, max(board_rows, 1), board_secs


def build_actions(con: sqlite3.Connection, vm: GridVM) -> list[ActionItem]:
    """The last closed week's reds and stales as decision cards: the escalation
    step it has reached, who owns it, and the number that earned it.

    ONE builder, shared by the TV's "Act on this" view and the board page. It
    reads a GridVM that is already built rather than re-querying, so the cards
    can never disagree with the grid under them - and it lives here, not in
    build_tv, because the board needed this layer as much as the television did
    and had no way to get it.

    Reds first, then stales, each alphabetical: an order that does not depend on
    the clock, so a card cannot move between two polls of the same board."""
    # Every card - red or stale - is about the last closed week, so every card
    # carries that week's target (Row.target_display), never the current one.
    actions: list[ActionItem] = []
    for section in vm.sections:
        for row in section.rows:
            closed = next((c for c in row.cells if c.week == vm.last_closed), None)
            if row.red_streak >= 1:
                lvl = min(row.red_streak, 3)
                step = NEXT_STEP[lvl]
                if lvl == 1 and row.has_131:
                    step = "1-3-1 filed - review in sync"
                actions.append(ActionItem(
                    kind="red", badge=f"RED WK {row.red_streak}",
                    metric_id=row.metric_id, name=row.name,
                    value_display=(closed.display if closed and closed.display else "R"),
                    target_display=row.target_display,
                    dri_name=row.dri_name, initials=_initials(row.dri_name),
                    has_131=row.has_131,
                    week=vm.last_closed.isoformat(),
                    next_step=step))
            elif row.last_state == "stale":
                actions.append(ActionItem(
                    kind="stale", badge="NO DATA",
                    metric_id=row.metric_id, name=row.name, value_display="-",
                    target_display=row.target_display,
                    dri_name=row.dri_name, initials=_initials(row.dri_name),
                    has_131=row.has_131,
                    week=vm.last_closed.isoformat(),
                    next_step="enter last week's number"))
    actions.sort(key=lambda a: (a.kind != "red", a.name))
    return actions


# ------------------------------------------------- the board page's own layer
def board_weeks(con: sqlite3.Connection, now: datetime) -> list[date]:
    """The weeks the board shows, the same window build_grid draws. The quick
    editor must offer every one of them: a cell click names its week, and a
    week the dialog cannot offer would silently open a different one."""
    from .db import get_setting
    today = now.astimezone(wk.BUSINESS_TZ).date()
    try:
        months = clamp_display_months(int(get_setting(con, "display_months", "2")))
    except (TypeError, ValueError):
        months = 2
    return wk.window_weeks(today, months=months) or [wk.monday_of(today)]


def short_date(d: date) -> str:
    """'Nov 30' - the one way staff screens name a week."""
    return f"{d.strftime('%b')} {d.day}"


@dataclass
class Lede:
    """The board's one sentence, as counts over last week's states."""
    week: date
    total: int
    on_goal: int
    red: int
    not_in: int       # pending: before the Wednesday deadline
    late: int         # stale: after it
    need_131: int     # only read when the 1-3-1 is switched on


def build_lede(vm: GridVM, oto_on: bool = False) -> Lede:
    s = vm.summary
    total = s.green + s.yellow + s.red + s.stale + s.pending + s.other
    need = 0
    if oto_on:
        need = sum(1 for sec in vm.sections for r in sec.rows
                   if r.red_streak >= 1 and r.last_state == "red" and not r.has_131)
    return Lede(week=vm.last_closed, total=total, on_goal=s.green, red=s.red,
                not_in=s.pending, late=s.stale, need_131=need)


# The 1-3-1 ladder in plain words, for when the 1-3-1 is switched on.
OTO_STEP = {
    1: "Write a 1-3-1 before the team meeting.",
    2: "Talk 1-on-1 for 15 minutes this week.",
    3: "Time for a bigger talk about this number.",
}


@dataclass
class NeedCard:
    """One "Needs you" card: a number that went red, or one not in yet."""
    kind: str            # 'red' | 'notin' | 'late'
    metric_id: int
    name: str
    week: date           # last week - the week the card is about
    value_display: str   # '-' when nothing came in
    goal_display: str    # '' when there is no goal
    why: str             # one short sentence
    owner_name: str
    owner_first: str
    mine: bool
    owner_out: bool      # the owner paused their reminders
    action: str          # 'add' | 'see' | 'oto' | 'wait'
    action_label: str
    action_href: str = ""
    oto_step: str = ""


def _status_word(v) -> str:
    return {"G": "Green", "Y": "Yellow", "R": "Red"}.get(v, v or "")


def build_needs(vm: GridVM, actor_id: Optional[int], *, oto_on: bool = False,
                can_edit: bool = False, out_ids: frozenset = frozenset()
                ) -> list[NeedCard]:
    """The board's "Needs you" cards, for ONE viewer.

    Reads the GridVM already built, never a second query, so a card cannot
    disagree with the row under it. Only last week counts: a red number, or a
    number not in yet (Late once the Wednesday deadline passed). The viewer's
    own cards come first - the person reading is the one who can act - then
    red before missing, then by name. The order never reads the clock, so a
    card does not move between two loads of the same board.

    Each card carries the one thing to do about it: your missing number gets
    "Add it", someone else's says who it is waiting on, and a red number links
    to its page. With the 1-3-1 switched on, a red card says today's step."""
    cards: list[NeedCard] = []
    for section in vm.sections:
        for row in section.rows:
            closed = next((c for c in row.cells if c.week == vm.last_closed), None)
            if closed is None:
                continue
            mine = actor_id is not None and row.dri_user_id == actor_id
            first = row.dri_name.split()[0] if row.dri_name != "-" else ""
            out = row.dri_user_id in out_ids if row.dri_user_id is not None else False
            goal = row.target_display if row.target_display != "-" else ""
            if row.metric_type == "status":
                goal = _status_word(goal)
            common = dict(metric_id=row.metric_id, name=row.name, week=vm.last_closed,
                          goal_display=goal, owner_name=row.dri_name,
                          owner_first=first, mine=mine, owner_out=out)
            if row.last_state == "red":
                n = row.red_streak
                why = (f"Red {n} weeks in a row." if n >= 2 else "Went red last week.")
                value = (_status_word(closed.raw) if row.metric_type == "status"
                         else (closed.display or "Red"))
                card = NeedCard(kind="red", value_display=value, why=why,
                                action="see", action_label="See why",
                                action_href=f"/m/{row.metric_id}", **common)
                if oto_on and n >= 1:
                    card.action = "oto"
                    card.oto_step = OTO_STEP[min(n, 3)]
                    if row.has_131:
                        card.oto_step = "The 1-3-1 is written. Talk it through at the meeting."
                        card.action_label = "See the 1-3-1"
                    elif mine and can_edit:
                        card.action_label = "Write the 1-3-1"
                    else:
                        card.action_label = "See the 1-3-1"
                    card.action_href = f"/131/{row.metric_id}/{vm.last_closed.isoformat()}"
                cards.append(card)
            elif row.last_state in ("pending", "stale"):
                kind = "notin" if row.last_state == "pending" else "late"
                why = f"No number for the week of {short_date(vm.last_closed)}."
                if mine and can_edit:
                    action, label = "add", "Add it"
                elif first:
                    action = "wait"
                    label = f"{first} is out" if out else f"Waiting on {first}"
                else:
                    action, label = "wait", "No owner yet"
                cards.append(NeedCard(kind=kind, value_display="\u2013", why=why,
                                      action=action, action_label=label, **common))
    cards.sort(key=lambda c: (not c.mine, c.kind != "red", c.name.lower()))
    return cards


def _board_rows(con: sqlite3.Connection, vm: GridVM) -> list[BoardRow]:
    """The GridVM's rows as BoardRows: latest number, state, spark, target.
    Shared by build_tv and ceo_rows so a tile can never read differently from
    the same metric on the board."""
    def find_cell(row: Row, week: date) -> Optional[Cell]:
        return next((c for c in row.cells if c.week == week), None)

    rows: list[BoardRow] = []
    for section in vm.sections:
        for row in section.rows:
            cur = find_cell(row, vm.current_week)
            closed = find_cell(row, vm.last_closed)
            # Prefer this week's number; fall back to last closed week's.
            use, wnote = (cur, "this week")
            if cur is None or cur.raw is None:
                use, wnote = (closed, "last week")
            latest_raw = use.raw if use and use.raw is not None else None
            # The target is the shown week's own (Cell.target): last week's
            # number beside this week's target pairs a Q3 value with a Q4
            # target at a quarter start, and a baseline-judged week 6 with the
            # stretch target in week 7 - and the CEO ring is drawn from it.
            use_target = use.target if use else None
            rows.append(BoardRow(
                metric_id=row.metric_id, name=row.name,
                metric_type=row.metric_type, is_key=row.is_key,
                dri_name=row.dri_name,
                dri_first=(row.dri_name.split()[0] if row.dri_name != "-" else ""),
                initials=(_initials(row.dri_name) if row.dri_name != "-" else ""),
                latest_display=(use.display if use and use.display else "-"),
                latest_state=(use.state.value if use and use.raw is not None else
                              (closed.state.value
                               if closed and closed.state != sc.CellState.NA
                               else "pending")),
                week_note=(wnote if latest_raw is not None else ""),
                cur_state=(cur.state.value if cur else "pending"),
                target_display=_target_display(row.metric_type, row.unit, use_target),
                spark=row.spark, red_streak=row.red_streak,
                section=section.name,
                latest_raw=(float(latest_raw)
                            if row.metric_type == "numeric"
                            and isinstance(latest_raw, (int, float)) else None),
                target_raw=(use_target if row.metric_type == "numeric" else None),
                direction=row.direction, unit=row.unit, hide_on_tv=row.hide_on_tv))
    return rows


def _current_targets(con: sqlite3.Connection, vm: GridVM) -> dict[int, Optional[float]]:
    out: dict[int, Optional[float]] = {}
    for t in con.execute("SELECT metric_id, year, quarter, baseline_value, stretch_value FROM targets"):
        if (t["year"], t["quarter"]) == wk.quarter_of(vm.current_week):
            out[t["metric_id"]] = sc.target_for_week(
                vm.current_week, sc.QuarterTargets(t["baseline_value"], t["stretch_value"]))
    return out


def ceo_rows(con: sqlite3.Connection, now: datetime, rows: list[BoardRow]) -> list[BoardRow]:
    """`rows` plus any CEO-slot metric that lives in a HIDDEN section.

    Hiding a section keeps it off the board, the check-in page and the
    nudges; it does not mean the CEO cannot see it. Companies park revenue,
    expenses and profit in a hidden section precisely because they are not
    board material for everyone, and the CEO view is where they are read.
    The hidden grid is built only when a slot actually points there."""
    from . import ceo as ceom
    have = {r.metric_id for r in rows}
    wanted = {mid for mid in ceom.resolve_slots(con).values() if mid is not None}
    for ids in ceom.all_breakdown_ids(con).values():
        wanted.update(ids)
    missing = wanted - have
    if not missing:
        return rows
    hvm = build_grid(con, now, hidden=True)
    return rows + [r for r in _board_rows(con, hvm) if r.metric_id in missing]


# ---------------------------------------------------------- "Needs you"
TV_NEEDS_CARDS = 6      # cards on the Needs-you view, the "+N more" card included
TV_NEEDS_PEOPLE = 4     # names in the board's strip before "+N more"
_TV_MISSING_WORD = {"pending": "not in yet", "stale": "late"}


@dataclass
class TvNeed:
    kind: str            # 'red' | 'missing'
    badge: str           # "Red last week" / "Red 2 weeks in a row" / "Not in yet"
    title: str           # the metric (red) or the owner (missing)
    owner: str           # first name, "" when unowned
    value_display: str = ""
    target_display: str = ""
    step: str = ""       # what happens next; never mentions a 1-3-1 when it is off
    names: list = field(default_factory=list)   # missing: the metrics, in order
    count: int = 1       # numbers this card stands for
    streak: int = 0      # red: weeks in a row


def _tv_first(name: str) -> str:
    return name.split()[0] if name and name != "-" else ""


def _tv_plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _tv_red_step(streak: int, has_131: bool, oto: bool) -> str:
    """The next step at each rung of the red ladder, in plain words. A red
    first week asks for a 1-3-1 only when the 1-3-1 is switched on; off, the
    card just says the number went red and whose it is."""
    if streak >= 3:
        return "Time for a bigger talk about this number."
    if streak == 2:
        return "Book a 15-minute talk this week."
    if oto:
        return ("1-3-1 written. Talk it over at the team meeting." if has_131
                else "Write a 1-3-1 before the team meeting.")
    return ""


def _tv_needs(vm: GridVM, off_tv: set, oto: bool):
    """People first: who owes the room something about last week.

    Reads the GridVM the board was drawn from (never a second query): a red
    streak is a card of its own, and a last-week number that is not in yet (or
    late) is grouped under its owner, because "Riley: 4 numbers" is one thing
    to do, not four. Order is fixed by the data, never the clock, so a card
    cannot jump between two polls."""
    reds, missing = [], {}
    people: dict[str, dict] = {}
    for section in vm.sections:
        for row in section.rows:
            if row.metric_id in off_tv:
                continue
            owner = _tv_first(row.dri_name)
            if row.red_streak >= 1:
                closed = next((c for c in row.cells if c.week == vm.last_closed), None)
                n = row.red_streak
                reds.append(TvNeed(
                    kind="red",
                    badge=("Red last week" if n == 1 else f"Red {n} weeks in a row"),
                    title=row.name, owner=owner,
                    # A status row's "R" says nothing the badge does not.
                    value_display=("" if row.metric_type == "status" else
                                   closed.display if closed and closed.display else ""),
                    target_display=(row.target_display
                                    if row.metric_type == "numeric" else "-"),
                    step=_tv_red_step(n, row.has_131, oto), streak=n))
                if owner:
                    people.setdefault(owner, {"red": [], "pending": 0, "stale": 0})
                    people[owner]["red"].append(row.name)
            elif row.last_state in _TV_MISSING_WORD:
                key = owner or ""
                g = missing.setdefault(key, {"names": [], "pending": 0, "stale": 0})
                g["names"].append(row.name)
                g[row.last_state] += 1
                if owner:
                    people.setdefault(owner, {"red": [], "pending": 0, "stale": 0})
                    people[owner][row.last_state] += 1
    reds.sort(key=lambda c: (-c.streak, c.title))

    groups = []
    for owner, g in missing.items():
        n = len(g["names"])
        word = "late" if g["stale"] and not g["pending"] else "not in yet"
        groups.append(TvNeed(
            kind="missing", badge=word[0].upper() + word[1:],
            title=owner or "No owner", owner=owner,
            step=f"{_tv_plural(n, 'number')} {word}", names=g["names"], count=n))
    groups.sort(key=lambda c: (-c.count, c.owner == "", c.title))

    cards = reds + groups
    more = 0
    if len(cards) > TV_NEEDS_CARDS:
        more = sum(c.count for c in cards[TV_NEEDS_CARDS - 1:])
        cards = cards[:TV_NEEDS_CARDS - 1]

    strip = []
    for owner, p in people.items():
        reds_n, late, pend = len(p["red"]), p["stale"], p["pending"]
        if sum(map(bool, (reds_n, late, pend))) == 1:
            if reds_n == 1 and len(p["red"][0]) <= 26:
                line = f"{p['red'][0]} is red"
            elif reds_n:
                line = f"{_tv_plural(reds_n, 'number')} red"
            elif late:
                line = f"{_tv_plural(late, 'number')} late"
            else:
                line = f"{_tv_plural(pend, 'number')} not in yet"
        else:
            line = " · ".join(part for part in (
                f"{reds_n} red" if reds_n else "",
                f"{late} late" if late else "",
                f"{pend} not in yet" if pend else "") if part)
        strip.append({"name": owner, "line": line, "reds": reds_n,
                      "count": reds_n + late + pend})
    strip.sort(key=lambda d: (-d["reds"], -d["count"], d["name"]))
    return cards, more, strip[:TV_NEEDS_PEOPLE], max(0, len(strip) - TV_NEEDS_PEOPLE)


def build_tv(con: sqlite3.Connection, now: datetime, oto: bool = False) -> TvVM:
    """`oto` is features.oto_enabled, read by the caller from the REAL db:
    settings never live in the demo copy this connection may be."""
    from .db import get_setting
    vm = build_grid(con, now)

    rows = _board_rows(con, vm)
    targets_by_metric = _current_targets(con, vm)

    # hide_on_tv (a client on maintenance, say) leaves the TV entirely: its
    # row, its card in "Act on this" and its dot in the header counts. It
    # stays in `rows`, which the CEO view looks slots up in, and everywhere
    # off the TV - board, check-in, nudges, sums.
    off_tv = {r.metric_id for s in vm.sections for r in s.rows if r.hide_on_tv}
    if off_tv:
        vm.summary = summarize(r for s in vm.sections for r in s.rows
                               if r.metric_id not in off_tv)
    actions = [a for a in build_actions(con, vm) if a.metric_id not in off_tv]

    # ---- goal band: explicit setting wins, else detect a metric named "MRR"
    mrr = None
    mrr_metric_id = None
    mid_s = get_setting(con, "hud_mrr_metric_id")
    if mid_s:
        try:
            mrr_metric_id = int(mid_s)
        except ValueError:
            mrr_metric_id = None
    if mrr_metric_id is None:
        m = con.execute(
            """SELECT id FROM metrics WHERE archived_at IS NULL
               AND metric_type = 'numeric' AND lower(name) LIKE '%mrr%'
               AND lower(name) NOT LIKE '%new%' ORDER BY id LIMIT 1""").fetchone()
        mrr_metric_id = m["id"] if m else None

    if mrr_metric_id is not None:
        try:
            goal = float(get_setting(con, "mrr_goal") or 100000)
        except (TypeError, ValueError):
            goal = 100000.0
        values = automrr.overlay(con, now, mrr_metric_id, {
            r["week_start"]: r["value_numeric"] for r in con.execute(
                "SELECT week_start, value_numeric FROM entries "
                "WHERE metric_id = ? AND value_numeric IS NOT NULL", (mrr_metric_id,))})
        newest = max(values, default=None)
        d = con.execute(
            """SELECT u.display_name AS dri FROM metrics m
               LEFT JOIN users u ON u.id = m.dri_user_id WHERE m.id = ?""",
            (mrr_metric_id,)).fetchone()
        if newest and goal > 0:
            val = values[newest]
            week_e = date.fromisoformat(newest)
            pace = targets_by_metric.get(mrr_metric_id)
            pace_pct, pace_state, delta_display = None, "no-target", "-"
            if pace and pace > 0:
                pace_pct = max(0.0, min(100.0, pace / goal * 100))
                ratio = val / pace
                pace_state = ("green" if ratio >= 1.0 else
                              "yellow" if ratio >= sc.YELLOW_FLOOR else "red")
                gap = val - pace
                delta_display = ("+" if gap >= 0 else "-") + fmt_value("numeric", "$", abs(gap))
            miles = []
            for part in (get_setting(con, "mrr_milestones", "") or "").split(";"):
                if ":" in part:
                    amt, label = part.split(":", 1)
                    try:
                        miles.append({"pct": min(99.0, float(amt) / goal * 100),
                                      "label": label.strip()})
                    except ValueError:
                        continue
            dri_name = d["dri"] if d and d["dri"] else "-"
            mrr = MrrHud(
                value_display=fmt_value("numeric", "$", val),
                asof_label="wk of " + week_e.strftime("%b %-d"),
                asof_stale=week_e < vm.last_closed,
                pace_display=(fmt_value("numeric", "$", pace) if pace else "-"),
                pace_pct=pace_pct, pace_state=pace_state, delta_display=delta_display,
                goal_display=fmt_value("numeric", "$", goal),
                fill_pct=max(1.5, min(100.0, val / goal * 100)),
                milestones=miles, dri_name=dri_name,
                initials=(_initials(dri_name) if dri_name != "-" else ""))

    # ---- group into sections and lay out two balanced columns; worst-first
    # sort and green-overflow folding happen in _layout_board. The goal
    # metric keeps its row only when the band cannot render.
    board = [r for r in rows if r.metric_id not in off_tv
             and not (mrr and r.metric_id == mrr_metric_id)]
    groups: list[BoardSection] = []
    for r in board:
        if not groups or groups[-1].name != r.section:
            groups.append(BoardSection(name=r.section, rows=[]))
        groups[-1].rows.append(r)
    roster = sorted((r for g in groups if _is_status(g) for r in g.rows),
                    key=_severity_key)
    columns, board_rows, board_secs = _layout_board(groups)

    needs, needs_more, people, more_people = _tv_needs(vm, off_tv, oto)
    ceo, _ = ceo_for(con, now, rows)
    return TvVM(vm=vm, mrr=mrr, columns=columns,
                board_rows=board_rows, board_secs=board_secs,
                actions=actions[:3], more_actions=max(0, len(actions) - 3),
                rows=rows,
                ceo=ceo,
                roster=roster, roster_cols=_roster_cols(len(roster)),
                needs_people=people, needs_more_people=more_people,
                needs=needs, needs_more=needs_more, oto=oto)


# ---------------------------------------------------- the CEO view model
@dataclass
class CeoTile:
    slot: str
    number: str          # "01".."07", the order the template names them in
    label: str
    row: Optional[BoardRow]   # None = slot not mapped to any live metric
    pct: Optional[float]      # share of target 0-100, drives the ring
    pct_display: str          # "82%" / ""
    dash: Optional[float]     # stroke-dasharray length for a r=45 ring
    pct_note: str             # "of goal" / "on budget" / ""
    # False when the metric sits in a HIDDEN section: nobody is asked for it
    # in My numbers or a nudge, so an empty tile must not wear an owner's face.
    asked: bool = True


@dataclass
class CeoVM:
    tiles: dict           # slot -> CeoTile, all seven always present
    mapped: int           # how many slots found a live metric
    close_rate: str       # conversions / leads, "" when either is missing
    per_conversion: str   # revenue / conversions
    margin: str           # profit / revenue
    margin_state: str
    bars: list            # bottom-line bars: {label, display, pct, cls}
    bars_note: str        # which week the bars read from
    numbers: int = 0      # tiles that show a number; the TV wants 4 or more


@dataclass
class BreakdownItem:
    row: BoardRow
    counted: bool          # has a number for the tile's week
    share_pct: float       # of the categories' sum, 0 when not counted
    share_display: str


@dataclass
class Breakdown:
    slot: str
    label: str
    week_note: str         # the week every number in the panel is read for
    week: str              # its Monday, for "use the sum"
    items: list            # BreakdownItem, in saved order
    sum_display: str
    sum_raw: Optional[float]
    complete: bool         # every category has a number for that week
    total_display: str     # the tile's own number, '' when not entered
    mismatch: bool         # complete, total entered, and they disagree


_RING = 2 * 3.14159265 * 45   # circumference of the r=45 ring in _view_ceo.html


def _share_of_target(r: BoardRow) -> Optional[float]:
    """0-100: how much of the week's target this number is. A lower-is-better
    metric inverts, so 'under budget' reads as full, not as empty."""
    if r.latest_raw is None or not r.target_raw or r.target_raw <= 0:
        return None
    if r.direction == "down":
        ratio = 1.0 if r.latest_raw <= r.target_raw else r.target_raw / r.latest_raw
    else:
        ratio = r.latest_raw / r.target_raw
    return max(0.0, min(100.0, ratio * 100))


def build_breakdowns(con: sqlite3.Connection, ceo: "CeoVM", rows: list[BoardRow],
                     now: datetime) -> dict:
    """slot -> Breakdown for every tile that has categories.

    Every number is read for ONE week - the week the tile itself shows - so
    shares and the sum-vs-total check never mix this week's tax with last
    week's contractors. A category not entered for that week is listed but not
    counted, and the sum is marked incomplete rather than quietly low."""
    from . import ceo as ceom
    by_id = {r.metric_id: r for r in rows}
    out = {}
    for slot, ids in ceom.all_breakdown_ids(con).items():
        tile = ceo.tiles.get(slot)
        cats = [by_id[i] for i in ids if i in by_id]
        if tile is None or tile.row is None or not cats:
            continue
        parent = tile.row
        note = parent.week_note or "last week"
        week = (wk.current_week(now) if note == "this week" else wk.last_closed_week(now))
        counted = [r for r in cats if r.week_note == note and r.latest_raw is not None]
        total = sum(r.latest_raw for r in counted) if counted else None
        items = []
        for r in cats:
            ok = r in counted
            pct = (abs(r.latest_raw) / sum(abs(c.latest_raw) for c in counted) * 100
                   if ok and total and any(c.latest_raw for c in counted) else 0.0)
            items.append(BreakdownItem(row=r, counted=ok, share_pct=round(pct, 1),
                                       share_display=(f"{pct:.0f}%" if ok else "")))
        complete = len(counted) == len(cats)
        has_total = parent.latest_raw is not None and parent.week_note == note
        out[slot] = Breakdown(
            slot=slot, label=tile.label, week_note=note, week=week.isoformat(),
            items=items,
            sum_display=(fmt_value("numeric", parent.unit, total) if total is not None else "-"),
            sum_raw=total, complete=complete,
            total_display=(parent.latest_display if has_total else ""),
            mismatch=bool(complete and has_total and total is not None
                          and abs(parent.latest_raw - total) >= 0.5))
    return out


def build_ceo(con: sqlite3.Connection, rows: list[BoardRow],
              not_asked: frozenset | set = frozenset()) -> CeoVM:
    """Arrange the board's rows into the seven CEO slots (app/ceo.py owns the
    slots and the mapping). Derived numbers - close rate, revenue per new
    customer, margin - are computed here at render time and never stored, and
    only when both inputs come from the SAME week: a close rate of this week's
    leads over last week's conversions is a number nobody asked for."""
    from . import ceo as ceom
    by_id = {r.metric_id: r for r in rows}
    mapping = ceom.resolve_slots(con)
    tiles: dict[str, CeoTile] = {}
    for i, slot in enumerate(ceom.SLOTS, start=1):
        r = by_id.get(mapping.get(slot.key) or -1)
        pct = _share_of_target(r) if r else None
        note = ""
        if pct is not None:
            note = ("on budget" if r.direction == "down" and pct >= 100
                    else "of budget" if r.direction == "down" else "of goal")
        tiles[slot.key] = CeoTile(
            slot=slot.key, number=f"{i:02d}", label=slot.label, row=r, pct=pct,
            pct_display=(f"{pct:.0f}%" if pct is not None else ""),
            dash=(round(pct / 100 * _RING, 1) if pct is not None else None),
            pct_note=note, asked=not (r and r.metric_id in not_asked))

    def same_week(*keys: str) -> Optional[list[BoardRow]]:
        rs = [tiles[k].row for k in keys]
        if any(r is None or r.latest_raw is None for r in rs):
            return None
        if len({r.week_note for r in rs}) != 1:
            return None
        return rs

    close_rate = per_conversion = margin = ""
    margin_state = ""
    pair = same_week("leads", "conversions")
    if pair and pair[0].latest_raw > 0:
        close_rate = f"{pair[1].latest_raw / pair[0].latest_raw * 100:.1f}%"
    pair = same_week("conversions", "revenue")
    if pair and pair[0].latest_raw > 0:
        per_conversion = fmt_value("numeric", pair[1].unit,
                                   round(pair[1].latest_raw / pair[0].latest_raw))
    pair = same_week("revenue", "profit")
    if pair and pair[0].latest_raw > 0:
        m = pair[1].latest_raw / pair[0].latest_raw * 100
        margin = f"{m:.0f}%"
        margin_state = pair[1].latest_state

    # Bottom-line bars scale to the biggest of the three so revenue is the
    # full width and expenses/profit read as shares of it.
    bars, bars_note = [], ""
    trio = [tiles[k].row for k in ("revenue", "expenses", "profit")]
    live = [r for r in trio if r is not None and r.latest_raw is not None]
    if len(live) >= 2 and len({r.week_note for r in live}) == 1:
        top = max(abs(r.latest_raw) for r in live) or 1.0
        for key, r in zip(("revenue", "expenses", "profit"), trio):
            if r is None or r.latest_raw is None:
                continue
            cls = key if key != "profit" else (r.latest_state or "no-target")
            bars.append({"label": r.name, "display": r.latest_display,
                         "pct": round(max(1.5, abs(r.latest_raw) / top * 100), 1),
                         "cls": cls, "negative": r.latest_raw < 0})
        bars_note = live[0].week_note

    return CeoVM(tiles=tiles, mapped=sum(1 for t in tiles.values() if t.row),
                 close_rate=close_rate, per_conversion=per_conversion,
                 margin=margin, margin_state=margin_state,
                 bars=bars, bars_note=bars_note,
                 numbers=sum(1 for t in tiles.values()
                             if t.row and t.row.latest_display != "-"))


def ceo_for(con: sqlite3.Connection, now: datetime, rows: list[BoardRow]):
    """The CeoVM for the board `rows`, plus every row it drew from (hidden-
    section slots included). Tiles whose metric lives in a hidden section are
    marked not asked: no nudge or My numbers page ever asks for them."""
    all_rows = ceo_rows(con, now, rows)
    have = {r.metric_id for r in rows}
    return build_ceo(con, all_rows,
                     not_asked={r.metric_id for r in all_rows
                                if r.metric_id not in have}), all_rows


# ------------------------------------------- revenue per employee, monthly
RPE_MONTHS = 12   # months in the trend
WEEKS_PER_MONTH = 52 / 12


@dataclass
class RpeMonth:
    year: int
    month: int
    label: str                 # "Sep"
    long_label: str            # "September 2026"
    revenue: Optional[float]   # the month's revenue, by the metric's rollup
    headcount: Optional[float]
    value: Optional[float]     # revenue / headcount, per MONTH
    weeks_entered: int
    weeks_expected: int
    partial: bool              # a summed month with weeks missing (scaled up)
    revenue_display: str = "-"
    value_display: str = "-"   # per employee, annualized when the view is


@dataclass
class RpeVM:
    annual: bool               # display x12; the months always hold monthly values
    months: list               # RpeMonth, oldest first, the trend window
    latest: Optional[RpeMonth]  # newest closed month with a value
    unit: Optional[str]
    has_revenue: bool          # the Revenue slot is mapped
    weekly: bool               # revenue is a weekly sum, normalised per month
    has_headcount: bool
    value_display: str
    revenue_display: str
    headcount_display: str
    mom: Optional[float]       # % change on the month before
    yoy: Optional[float]       # % change on the same month a year earlier
    bars: list                 # {label, display, pct, partial, latest, tip}


def _pct_change(new: Optional[float], old: Optional[float]) -> Optional[float]:
    if new is None or old is None or old <= 0:
        return None
    return (new - old) / old * 100


def build_rpe(con: sqlite3.Connection, ceo: CeoVM, now: datetime,
              annual: bool = False) -> RpeVM:
    """Revenue per employee, one number per CLOSED month: the Revenue tile's
    metric over the weeks whose Monday falls in the month, divided by the
    headcount in effect that month (ceo.headcount_for). A weekly-summed
    metric counts as its average week x 52/12, so four- and five-Monday
    months compare fairly; a point-in-time MRR is averaged as it stands.
    The month in progress is left out.

    A summed month with weeks missing is scaled from the weeks entered and
    marked partial, so nobody mistakes an estimate for a total. Annualized
    is the monthly figure x 12 - a run rate, said as one - applied at
    display only, so both views are the same data."""
    from . import ceo as ceom
    fx = 12 if annual else 1
    row = ceo.tiles["revenue"].row
    hist = ceom.headcount_history(con)
    last = wk.last_closed_month(now)
    # One month further back than the window, for the year-on-year change.
    span = wk.months_ending(last, RPE_MONTHS + 1)
    months: list[RpeMonth] = []
    unit = row.unit if row else "$"
    m = (con.execute("SELECT rollup, start_week FROM metrics WHERE id = ?",
                     (row.metric_id,)).fetchone() if row else None)
    vals: dict[str, float] = {}
    if m:
        first = wk.mondays_in_month(*span[0])[0].isoformat()
        vals = {e["week_start"]: e["value_numeric"] for e in con.execute(
            """SELECT week_start, value_numeric FROM entries
               WHERE metric_id = ? AND week_start >= ? AND value_numeric IS NOT NULL""",
            (row.metric_id, first))}
        vals = automrr.overlay(con, now, row.metric_id, vals)
    for ym in span:
        mondays = wk.mondays_in_month(*ym)
        expected = [d for d in mondays
                    if m is None or d.isoformat() >= m["start_week"]]
        got = [sc.EntryInfo(vals[d.isoformat()], None)
               for d in mondays if d.isoformat() in vals]
        # A summed metric is normalised to the AVERAGE week x 52/12. Months
        # are the Mondays in them, so some hold five weeks and some four,
        # and a plain sum swings 25% on the calendar alone; averaging also
        # keeps a month with a week missing from reading as a slump.
        # A point-in-time metric (MRR) is already a monthly figure.
        revenue = None
        if m and got:
            mean = sc.month_subtotal("numeric", "average", got)
            revenue = (mean if m["rollup"] == "average"
                       else mean * WEEKS_PER_MONTH)
        hc = ceom.headcount_for(hist, ym)
        months.append(RpeMonth(
            year=ym[0], month=ym[1], label=date(*ym, 1).strftime("%b"),
            long_label=date(*ym, 1).strftime("%B %Y"),
            revenue=revenue, headcount=hc,
            value=(revenue / hc if revenue is not None and hc else None),
            weeks_entered=len(got), weeks_expected=len(expected),
            partial=bool(m and m["rollup"] != "average" and got
                         and len(got) < len(expected))))

    def money(v: Optional[float]) -> str:
        return fmt_value("numeric", unit, round(v)) if v is not None else "-"

    for x in months:
        x.revenue_display = money(x.revenue)
        x.value_display = money(x.value * fx) if x.value is not None else "-"

    by_ym = {(x.year, x.month): x for x in months}
    window = months[1:]
    latest = next((x for x in reversed(window) if x.value is not None), None)
    mom = yoy = None
    if latest:
        ym = (latest.year, latest.month)
        prev = by_ym.get(wk.month_shift(ym, -1))
        ago = by_ym.get(wk.month_shift(ym, -12))
        mom = _pct_change(latest.value, prev.value if prev else None)
        yoy = _pct_change(latest.value, ago.value if ago else None)

    top = max((x.value for x in window if x.value is not None), default=0) or 1.0
    bars = []
    for x in window:
        if x.value is None:
            why = ("no revenue entered" if x.revenue is None else "no headcount")
            bars.append({"label": x.label, "display": "", "pct": 0, "partial": False,
                         "latest": False, "empty": True,
                         "tip": f"{x.long_label}: {why}"})
            continue
        tip = (f"{x.long_label}: {x.value_display} per employee"
               f"{' per year' if annual else ''} - {money(x.revenue)} revenue"
               f" / {x.headcount:g} {'employee' if x.headcount == 1 else 'employees'}"
               f"{' x 12' if annual else ''}")
        if x.partial:
            tip += f" (from {x.weeks_entered} of {x.weeks_expected} weeks)"
        bars.append({"label": x.label, "display": x.value_display,
                     "pct": round(max(2.0, x.value / top * 100), 1),
                     "partial": x.partial, "latest": x is latest, "empty": False,
                     "tip": tip})

    return RpeVM(
        annual=annual, months=window, latest=latest, unit=unit,
        has_revenue=row is not None, has_headcount=bool(hist),
        weekly=bool(m and m["rollup"] != "average"),
        value_display=latest.value_display if latest else "-",
        revenue_display=latest.revenue_display if latest else "-",
        headcount_display=f"{latest.headcount:g}" if latest else "-",
        mom=mom, yoy=yoy, bars=bars)


# ---------------------------------------------------- one metric, in full
@dataclass
class MetricPoint:
    week: date
    label: str            # "Q3-W6"
    date_label: str       # "Aug 10"
    state: str
    display: str
    raw: Optional[float | str]
    target: Optional[float]
    target_display: str
    editable: bool
    is_current: bool
    auto: str = ""                     # as Cell.auto
    auto_since: Optional[date] = None


@dataclass
class MetricVM:
    metric_id: int
    name: str
    section: str
    metric_type: str
    rollup: Optional[str]
    direction: str
    unit: Optional[str]
    is_key: bool
    archived: bool
    dri_name: str
    dri_user_id: Optional[int]
    quarter_label: str
    year: int
    quarter: int
    points: list[MetricPoint]     # every week of the quarter to date
    last_closed: date
    current_week: date
    latest: Optional[MetricPoint]  # the last closed week
    baseline: Optional[float]
    stretch: Optional[float]
    red_streak: int
    escalation: int
    quarter_total_display: str
    hit_weeks: int                # closed weeks scored green
    scored_weeks: int             # closed weeks with a number and a target


def build_metric(con: sqlite3.Connection, metric_id: int, now: datetime,
                 year: Optional[int] = None,
                 quarter: Optional[int] = None) -> Optional[MetricVM]:
    """One metric across one quarter: every week, its target, and how it scored.

    This is the address the product never had. "Why is this red?" used to mean
    reading the board, then Activity, then Targets, then the 1-3-1, and holding
    the four in your head. Scores through sc.cell_state exactly as the grid and
    the TV do - a metric that reads red here and green on the board would be
    worse than no page at all."""
    tz = wk.BUSINESS_TZ
    m = con.execute(
        """SELECT m.*, s.name AS section_name, u.display_name AS dri_name
           FROM metrics m
           JOIN sections s ON s.id = m.section_id
           LEFT JOIN users u ON u.id = m.dri_user_id
           WHERE m.id = ?""", (metric_id,)).fetchone()
    if m is None:
        return None

    today = now.astimezone(tz).date()
    cur_week = wk.monday_of(today)
    last_closed = wk.last_closed_week(now, tz)
    if year is None or quarter is None:
        year, quarter = wk.quarter_of(last_closed)

    # Every Monday of the quarter, stopping at the current week: a quarter that
    # has not happened yet is not evidence.
    start = wk.first_monday_of_quarter(year, quarter)
    weeks: list[date] = []
    w = start
    while wk.quarter_of(w) == (year, quarter) and w <= cur_week:
        weeks.append(w)
        w += timedelta(days=7)

    t = con.execute(
        """SELECT baseline_value, stretch_value FROM targets
           WHERE metric_id = ? AND year = ? AND quarter = ?""",
        (metric_id, year, quarter)).fetchone()
    qt = sc.QuarterTargets(t["baseline_value"], t["stretch_value"]) if t else None

    entries = {r["week_start"]: sc.EntryInfo(r["value_numeric"], r["value_status"])
               for r in con.execute(
                   "SELECT week_start, value_numeric, value_status FROM entries "
                   "WHERE metric_id = ?", (metric_id,))}
    filled = {w: f for (mid, w), f in automrr.fill(con, now).items() if mid == metric_id}
    entries |= {w: sc.EntryInfo(f.value, None) for w, f in filled.items()}
    info = _metric_info(m)

    points, values = [], []
    hit = scored = 0
    for w in weeks:
        ei = entries.get(w.isoformat())
        target = sc.target_for_week(w, qt)
        state = sc.cell_state(info, w, ei, target, now, tz)
        raw = None
        if ei is not None:
            raw = ei.value_status if m["metric_type"] == "status" else ei.value_numeric
        if w <= last_closed and raw is not None and target is not None:
            scored += 1
            if state == sc.CellState.GREEN:
                hit += 1
        if raw is not None and m["metric_type"] != "status":
            values.append(sc.EntryInfo(ei.value_numeric, None))
        points.append(MetricPoint(
            week=w, label=wk.quarter_label(w), date_label=w.strftime("%b %-d"),
            state=state.value,
            display=fmt_value(m["metric_type"], m["unit"], raw), raw=raw,
            target=target,
            target_display=(fmt_value("numeric", m["unit"], target)
                            if target is not None else
                            ("G" if m["metric_type"] == "status" else "-")),
            editable=(state != sc.CellState.NA), is_current=(w == cur_week),
            auto=(filled[w.isoformat()].kind if w.isoformat() in filled else ""),
            auto_since=(filled[w.isoformat()].since if w.isoformat() in filled else None)))

    # The streak walks back from the last closed week, possibly into an
    # earlier quarter than the one on the page: each week is judged by its OWN
    # quarter's target, exactly as the board does (closed_states_desc).
    all_targets = {
        (r["year"], r["quarter"]): sc.QuarterTargets(r["baseline_value"], r["stretch_value"])
        for r in con.execute("SELECT year, quarter, baseline_value, stretch_value "
                             "FROM targets WHERE metric_id = ?", (metric_id,))}
    states_desc = closed_states_desc(
        info, last_closed, lambda w: entries.get(w.isoformat()),
        lambda w: sc.target_for_week(w, all_targets.get(wk.quarter_of(w))), now, tz)
    streak = sc.consecutive_red_weeks(states_desc)

    total = sc.month_subtotal(m["metric_type"], m["rollup"], values)
    if isinstance(total, float):
        total = fmt_value("numeric", m["unit"], total)

    return MetricVM(
        metric_id=m["id"], name=m["name"], section=m["section_name"],
        metric_type=m["metric_type"], rollup=m["rollup"], direction=m["direction"],
        unit=m["unit"], is_key=bool(m["is_key"]), archived=bool(m["archived_at"]),
        dri_name=m["dri_name"] or "-", dri_user_id=m["dri_user_id"],
        quarter_label=f"Q{quarter} {year}", year=year, quarter=quarter,
        points=points, last_closed=last_closed, current_week=cur_week,
        latest=next((p for p in points if p.week == last_closed), None),
        baseline=(t["baseline_value"] if t else None),
        stretch=(t["stretch_value"] if t else None),
        red_streak=streak, escalation=sc.escalation_level(streak),
        quarter_total_display=(total if isinstance(total, str) else "-"),
        hit_weeks=hit, scored_weeks=scored)


# ------------------------------------------------- setting targets, with evidence
@dataclass
class TargetRow:
    metric: sqlite3.Row
    baseline: Optional[float]
    stretch: Optional[float]
    prev_label: str                  # "Q2 2026"
    prev_baseline_display: str
    prev_actual: Optional[float]
    prev_actual_display: str
    prev_delta_pct: Optional[int]    # actual vs baseline, signed
    hit_weeks: int
    scored_weeks: int


def build_target_rows(con: sqlite3.Connection, year: int, quarter: int,
                      now: datetime) -> list[TargetRow]:
    """Every numeric metric's target for one quarter, next to what actually
    happened last quarter.

    Setting a target is the most consequential thing an admin does - it defines
    red, yellow and green for thirteen weeks, for everyone - and the page for it
    used to be empty number boxes with no context at all. "You hit this 2 weeks
    out of 13" is the fact that should drive the number, and it is already in
    the database."""
    tz = wk.BUSINESS_TZ
    py, pq = (year - 1, 4) if quarter == 1 else (year, quarter - 1)
    prev_weeks = []
    w = wk.first_monday_of_quarter(py, pq)
    while wk.quarter_of(w) == (py, pq):
        prev_weeks.append(w)
        w += timedelta(days=7)
    last_closed = wk.last_closed_week(now, tz)

    metrics = con.execute(
        """SELECT m.*, s.name AS section_name, u.display_name AS dri_name
           FROM metrics m
           JOIN sections s ON s.id = m.section_id
           LEFT JOIN users u ON u.id = m.dri_user_id
           WHERE m.archived_at IS NULL AND m.metric_type = 'numeric'
           ORDER BY s.sort_order, m.sort_order""").fetchall()

    filled = automrr.fill(con, now)
    rows = []
    for m in metrics:
        t = con.execute(
            "SELECT * FROM targets WHERE metric_id=? AND year=? AND quarter=?",
            (m["id"], year, quarter)).fetchone()
        pt = con.execute(
            "SELECT * FROM targets WHERE metric_id=? AND year=? AND quarter=?",
            (m["id"], py, pq)).fetchone()
        pqt = (sc.QuarterTargets(pt["baseline_value"], pt["stretch_value"])
               if pt else None)
        entries = {r["week_start"]: sc.EntryInfo(r["value_numeric"], r["value_status"])
                   for r in con.execute(
                       "SELECT week_start, value_numeric, value_status FROM entries "
                       "WHERE metric_id = ?", (m["id"],))}
        entries |= {w: sc.EntryInfo(f.value, None)
                    for (mid, w), f in filled.items() if mid == m["id"]}
        info = _metric_info(m)

        vals, hit, scored = [], 0, 0
        for pw in prev_weeks:
            # Closed weeks only, for the mean as for the hit rate: planning
            # next quarter while this one runs, the in-progress week holds a
            # partial count and would drag the mean (and "Match") down.
            if pw > last_closed:
                continue
            ei = entries.get(pw.isoformat())
            if ei is not None and ei.value_numeric is not None:
                vals.append(ei.value_numeric)
            target = sc.target_for_week(pw, pqt)
            if ei is None or ei.value_numeric is None or target is None:
                continue
            scored += 1
            if sc.cell_state(info, pw, ei, target, now, tz) == sc.CellState.GREEN:
                hit += 1

        # The weekly MEAN, not the quarter total: a weekly target is compared
        # with a weekly number, whatever the metric rolls up to.
        actual = (sum(vals) / len(vals)) if vals else None
        pb = pt["baseline_value"] if pt else None
        delta = (round((actual - pb) / pb * 100) if actual is not None
                 and pb not in (None, 0) else None)

        rows.append(TargetRow(
            metric=m,
            baseline=(t["baseline_value"] if t else None),
            stretch=(t["stretch_value"] if t else None),
            prev_label=f"Q{pq} {py}",
            prev_baseline_display=(fmt_value("numeric", m["unit"], pb)
                                   if pb is not None else "-"),
            prev_actual=actual,
            prev_actual_display=(fmt_value("numeric", m["unit"], actual)
                                 if actual is not None else "-"),
            prev_delta_pct=delta, hit_weeks=hit, scored_weeks=scored))
    return rows
