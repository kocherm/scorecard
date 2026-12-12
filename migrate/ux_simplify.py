"""Add the per-person columns the UX rework needs:

- users.can_see_ceo: lets a non-admin see CEO metrics while the instance
  setting keeps them admin-only.
- users.reminders_paused_until: ISO date; nudges skip the person until then.

Additive and nullable/defaulted, so safe on a live DB. Idempotent.

    uv run python -m migrate.ux_simplify
"""
from __future__ import annotations

import sys

from app import db as dbm

COLUMNS = {
    "can_see_ceo": "ALTER TABLE users ADD COLUMN can_see_ceo INTEGER NOT NULL DEFAULT 0",
    "reminders_paused_until": "ALTER TABLE users ADD COLUMN reminders_paused_until TEXT",
}


def migrate(con) -> list[str]:
    have = {r["name"] for r in con.execute("PRAGMA table_info(users)").fetchall()}
    done = []
    for name, ddl in COLUMNS.items():
        if name not in have:
            con.execute(ddl)
            done.append(f"users.{name} added.")
    return done


def main() -> int:
    with dbm.get_db() as con:
        done = migrate(con)
        for line in done:
            print(line)
        if not done:
            print("Already migrated.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
