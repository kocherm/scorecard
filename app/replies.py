"""Typed-reply handling shared by every two-way channel (Slack DM, Telegram,
Twilio SMS/WhatsApp). Deliberately AI-free: the nudge message numbers the
user's missing metrics and pins that exact list (slack_prompts, named for the
first channel but shared by all); replies like "1: 42, 2: G" resolve indices
against the pinned list and write through entry_ops.save_value.

The numbering is fixed for the WEEK (pin_numbers): the first nudge numbers
what is missing, later nudges keep those numbers and only add new ones at the
end. Renumbering Tuesday's shorter list from 1 meant a reply to Monday's
message could write a number into the wrong metric.

Transport-free: build_reply_response returns the text to send back, and each
channel module delivers it its own way. Always the REAL database - a typed
reply is a real business act, whatever the demo-data display toggle says."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Optional

from . import automrr
from . import entry_ops
from . import grid as gridm
from . import scoring as sc
from . import weeks as wk

# "1: 42" / "2 = G" / "3. 1500" / "#4) yes" / "5 - 12" / "6 12".
# The index needs a separator or whitespace so a stray "142" can never
# half-match as index 14, value 2. Dot, paren and dash additionally require a
# space after them, so "1.5" stays the number 1.5 rather than item 1 value 5.
_ITEM_RE = re.compile(r"""^\s*\#?\s*(\d+)\s*
                          (?: [:=]\s*
                            | [.)\]\-–—]\s+
                            | \s+ )
                          (.+?)\s*$""", re.VERBOSE)

# Split on newlines and semicolons always, and on commas except the ones
# inside a number - "1: $1,500" is one item, not "1: $1" and a stray "500".
_SPLIT_RE = re.compile(r"[;\n]|,(?!\d{3}(?!\d))")

# One bare value as thumbs type it: 8, 1.5, $1,500, 12%, 1.5k, G, yes. Strict
# on purpose - "1." or "1)" is an index, not a value, and must not make a
# numbered reply look like a bare list.
_VALUE_RE = re.compile(r"""^(?: \$?-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?[kK%]?
                              | \$?-?\.\d+[kK%]?
                              | [gyrGYR] | (?i:yes|no|y|n) )$""", re.VERBOSE)
_K_RE = re.compile(r"^\$?(-?(?:\d+(?:\.\d+)?|\.\d+))[kK]$")

# Example values for "Or reply here, like: 8, 12, 9, 250" - one per item.
_EXAMPLES = ("8", "12", "9", "250", "5", "30", "14", "3", "60", "7")


def expand_k(raw: str) -> str:
    """'1.5k' -> '1500'. Replies only: entry_ops.save_value is shared with the
    web forms and keeps its own rules, so the shorthand is unpacked here,
    before it gets there."""
    m = _K_RE.match(raw.strip().replace(",", ""))
    if not m:
        return raw
    v = float(m.group(1)) * 1000
    return f"{v:.0f}" if v == int(v) else f"{v}"


def parse_reply_ex(text: str, expected: int | None = None
                   ) -> tuple[list[tuple[int, str]], bool] | str:
    """(items, in_order) or a user-showable error string.

    in_order=True means the reply was a plain list of values with exactly
    `expected` of them, separated by spaces, commas or both ("8 12 9 250",
    "8, 12, 9, 250"); the indices are then POSITIONS 1..expected in the open
    list, which the caller maps to the person's fixed numbers. Requiring the
    exact count is what keeps that unambiguous: a short list would be guessing
    which metrics were answered.

    Otherwise each item is 'index<sep>value' in any of the forms above, and
    the index is the number shown in the DM."""
    parts = [p.strip() for p in _SPLIT_RE.split(text) if p.strip()]
    if not parts:
        return "I could not find any numbers in that message."
    tokens = [t for p in parts for t in p.split()]
    bare = all(_VALUE_RE.match(t) for t in tokens)
    if expected and len(tokens) == expected and bare:
        return list(enumerate(tokens, 1)), True
    if (expected and bare and len(tokens) > 2
            and (len(parts) == 1 or all(len(p.split()) == 1 for p in parts))):
        # "8 12 9" for four items: a list, one short. Reading it as "item 8 is
        # '12 9'" would be the parser guessing; say what is wrong instead.
        return (f"I got {len(tokens)} numbers, but you have {expected} to add. "
                "Send one for each, in order.")
    items: list[tuple[int, str]] = []
    unindexed: list[str] = []
    for p in parts:
        m = _ITEM_RE.match(p)
        if m:
            items.append((int(m.group(1)), m.group(2)))
        else:
            unindexed.append(p)
    if not items and unindexed:
        if expected is not None and len(unindexed) == expected:
            return list(enumerate(unindexed, 1)), True
        return (f'I could not read "{unindexed[0]}".' if expected is None else
                f'I could not read "{unindexed[0]}". Send one number for each '
                f"item, in order, or number them like \"1: 12\".")
    if unindexed:
        return (f'I could not read "{unindexed[0]}". The rest of that message '
                "was numbered, so give this one a number too.")
    return items, False


def parse_reply(text: str, expected: int | None = None) -> list[tuple[int, str]] | str:
    """Items or an error string; see parse_reply_ex for the grammar."""
    out = parse_reply_ex(text, expected)
    return out if isinstance(out, str) else out[0]


# ------------------------------------------------------------ numbering
def pin_numbers(con: sqlite3.Connection, user_id: int, week: date,
                missing: list[sqlite3.Row], *, pin: bool = True
                ) -> list[tuple[int, sqlite3.Row]]:
    """The person's missing metrics with the numbers they keep all week.

    The first nudge of a week numbers what is missing, in board order, and
    pins that list (slack_prompts). Later nudges reuse it - so on Tuesday the
    two still missing are still "3." and "4." - and anything newly missing is
    added at the END, never in the middle. pin=False (a one-way channel, which
    cannot take replies) numbers without writing."""
    row = con.execute("SELECT week_start, metric_ids FROM slack_prompts "
                      "WHERE user_id = ?", (user_id,)).fetchone()
    ids: list[int] = []
    if row is not None and row["week_start"] == week.isoformat():
        ids = list(json.loads(row["metric_ids"]))
    ids += [m["id"] for m in missing if m["id"] not in ids]
    if pin:
        con.execute(
            """INSERT INTO slack_prompts (user_id, week_start, metric_ids, sent_at)
               VALUES (?,?,?,datetime('now'))
               ON CONFLICT(user_id) DO UPDATE SET week_start = excluded.week_start,
                 metric_ids = excluded.metric_ids, sent_at = excluded.sent_at""",
            (user_id, week.isoformat(), json.dumps(ids)))
    by_id = {m["id"]: m for m in missing}
    return [(i, by_id[mid]) for i, mid in enumerate(ids, 1) if mid in by_id]


def goal_text(con: sqlite3.Connection, m: sqlite3.Row, week: date) -> Optional[str]:
    """The week's goal as a person reads it: '10', '$1,500', 'G', 'yes'."""
    if m["metric_type"] == "status":
        return "G"
    y, q = wk.quarter_of(week)
    t = con.execute(
        "SELECT baseline_value, stretch_value FROM targets "
        "WHERE metric_id=? AND year=? AND quarter=?", (m["id"], y, q)).fetchone()
    tv = sc.target_for_week(
        week, sc.QuarterTargets(t["baseline_value"], t["stretch_value"]) if t else None)
    if tv is None:
        return None
    if m["metric_type"] == "binary":
        return "yes" if tv else "no"
    return gridm.fmt_value("numeric", m["unit"], tv)


def item_line(con: sqlite3.Connection, n: int, m: sqlite3.Row, week: date) -> str:
    """'3. Calls (goal 10)' - one line of a numbered list."""
    g = goal_text(con, m, week)
    return f"{n}. {m['name']}" + (f" (goal {g})" if g else "")


def example(metrics: list[sqlite3.Row]) -> str:
    """'8, 12, 9, 250' - one made-up value per item, typed the way a bare-list
    reply must be: one value each, in order."""
    out = []
    for i, m in enumerate(metrics):
        out.append("G" if m["metric_type"] == "status" else
                   "yes" if m["metric_type"] == "binary" else
                   _EXAMPLES[i % len(_EXAMPLES)])
    return ", ".join(out)


def _week_words(week: date) -> str:
    return f"the week of {week.strftime('%b %-d')}"


# ------------------------------------------------------------ replies
def _open_items(con: sqlite3.Connection, ids: list[int], week: date
                ) -> list[tuple[int, sqlite3.Row]]:
    """Pinned items still without a number this week, with their fixed
    numbers. Archived metrics drop out."""
    out = []
    settled = automrr.settled(con, week)
    for i, mid in enumerate(ids, 1):
        m = con.execute("SELECT * FROM metrics WHERE id = ? AND archived_at IS NULL",
                        (mid,)).fetchone()
        if m is None or mid in settled:
            continue
        if not con.execute("SELECT 1 FROM entries WHERE metric_id=? AND week_start=?",
                           (mid, week.isoformat())).fetchone():
            out.append((i, m))
    return out


def help_text(con: sqlite3.Connection, prompt: sqlite3.Row) -> str:
    ids = json.loads(prompt["metric_ids"])
    week = wk.parse_week(prompt["week_start"])
    open_ = _open_items(con, ids, week)
    if not open_:
        return (f"All done for {_week_words(week)}. Thanks!\n"
                'To change one, reply with its number, like "2: 14".')
    lines = [f"Still missing for {_week_words(week)}:"]
    lines += [item_line(con, n, m, week) for n, m in open_]
    lines += ["", f"Reply like: {example([m for _, m in open_])}",
              f'Or add just one, like "{open_[0][0]}: 12".']
    return "\n".join(lines)


def _state_word(state: sc.CellState) -> str:
    return {sc.CellState.GREEN: "green", sc.CellState.YELLOW: "yellow",
            sc.CellState.RED: "red"}.get(state, "")


def _friendly(m: sqlite3.Row, err: ValueError) -> str:
    if isinstance(err, automrr.Computed):
        return str(err)
    if m["metric_type"] == "status":
        return "Type G, Y or R."
    return "Type just the number, like 12."


def build_reply_response(con: sqlite3.Connection, u: sqlite3.Row, text: str, *,
                         source: str, now: datetime) -> str:
    """Process one matched user's typed reply and describe the outcome.
    Saves happen here (source tags the channel); the caller sends the text."""
    prompt = con.execute(
        "SELECT * FROM slack_prompts WHERE user_id = ?", (u["id"],)).fetchone()
    if (prompt is None
            or wk.parse_week(prompt["week_start"])
            < wk.last_closed_week(now) - timedelta(days=7)):
        return ("I have no numbers waiting for you right now. Add them on the "
                "scorecard website, or wait for next week's message.")
    if text.strip().lower() in ("help", "?"):
        return help_text(con, prompt)

    ids = json.loads(prompt["metric_ids"])
    week = wk.parse_week(prompt["week_start"])
    open_ = _open_items(con, ids, week)
    parsed = parse_reply_ex(text, expected=len(open_) or len(ids))
    if isinstance(parsed, str):
        return parsed + "\n\n" + help_text(con, prompt)
    items, in_order = parsed
    if in_order:
        # Positions in the open list -> the person's fixed numbers. With
        # nothing open, a full list re-enters every item in order.
        nums = [n for n, _ in open_] if open_ else list(range(1, len(ids) + 1))
        items = [(nums[pos - 1], raw) for pos, raw in items]

    saved: list[str] = []
    problems: list[str] = []
    for idx, raw in items:
        if not 1 <= idx <= len(ids):
            problems.append(f"Your list goes 1 to {len(ids)}. "
                            f"There is no number {idx}.")
            continue
        m = con.execute("SELECT * FROM metrics WHERE id = ? AND archived_at IS NULL",
                        (ids[idx - 1],)).fetchone()
        if m is None:
            problems.append(f"{idx}: that one was removed from the board.")
            continue
        value = expand_k(raw) if m["metric_type"] != "status" else raw
        try:
            entry_ops.save_value(con, m, week, value, source=source, user_id=u["id"])
        except ValueError as e:
            problems.append(f"{idx} ({m['name']}): {_friendly(m, e)}")
            continue
        state = entry_ops.state_for(con, m, week, now)
        shown = value.strip().upper() if m["metric_type"] == "status" else raw.strip()
        word = _state_word(state)
        saved.append(f"{m['name']} {shown}" + (f" ({word})" if word else ""))
    con.commit()

    lines = []
    if saved:
        lines.append(f"Saved for {_week_words(week)}: " + ", ".join(saved) + ".")
    lines += problems
    still = _open_items(con, ids, week)
    total = len(ids)
    done = total - len(still)
    if still:
        lines.append(f"Got {done} of {total}. Still missing: "
                     + ", ".join(str(n) for n, _ in still) + ".")
    else:
        lines.append(f"Got {total} of {total}. All done for {_week_words(week)}. Thanks!")
    return "\n".join(lines)
