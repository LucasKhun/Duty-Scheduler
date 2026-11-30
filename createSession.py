"""
Create a session and one shift per date in its range.

Shift types
    Friday and Saturday shifts are '24h'; every other day is 'weekday'.
    Holidays that fall on a weekday can be listed in a CSV and become '24h'
    shifts instead. Everything else (preference validation, phases) follows
    from the shift_type stored on each Shift row.

Holidays CSV (header optional, name optional):
    date,name
    1/18,MLK Day
    2/15,Presidents' Day

Roles
    ROLES_BY_TYPE lists the role slots created for each shift type, in the
    order they are filled (Dispatcher first, then Back Up 1, ...). Edit it if
    the two shift types need different roles or head counts.

Usage as a script:
    python createSession.py scheduler.db "Winter 2027" 2027-01-01 2027-03-31 [holidays.csv]

Usage as a module:
    from createSession import create_session, read_holidays
    summary = create_session(conn, "Winter 2027", "2027-01-01", "2027-03-31",
                             holidays=read_holidays("holidays.csv", "2027-01-01", "2027-03-31"))
"""
import csv
import sqlite3
import sys
from datetime import datetime, timedelta
from contextlib import closing

from importPreferences import parse_date

# These strings must match the shift types in importPreferences.COLUMNS
# and in phases.json.
WEEKDAY = "weekday"
FULL_DAY = "24h"

FULL_DAY_WEEKDAYS = {4, 5}          # Monday = 0 ... Friday = 4, Saturday = 5, Sunday = 6

DEFAULT_ROLES = [("Dispatcher", 1), ("Back Up 1", 1), ("Back Up 2", 1),
                 ("Back Up 3", 1), ("Back Up 4", 1)]
ROLES_BY_TYPE = {WEEKDAY: DEFAULT_ROLES, FULL_DAY: DEFAULT_ROLES}


def _to_date(value):
    if hasattr(value, "isoformat") and not isinstance(value, str):
        return value
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(str(value).strip(), fmt).date()
        except ValueError:
            pass
    raise ValueError(f"'{value}' is not a date (use YYYY-MM-DD or M/D/YYYY)")


def read_holidays(path, start, end):
    """Read the holidays CSV and return a set of ISO dates inside [start, end]."""
    start, end = _to_date(start), _to_date(end)
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = [r for r in csv.reader(f) if any(c.strip() for c in r)]
    if rows and rows[0][0].strip().lower() == "date":
        rows = rows[1:]

    holidays, errors = set(), []
    for line_no, row in enumerate(rows, start=1):
        try:
            holidays.add(parse_date(row[0].strip(), start, end))
        except ValueError as e:
            errors.append(f"Holiday row {line_no}: {e}")
    if errors:
        raise ValueError("\n".join(errors))
    return holidays


def _ensure_roles(conn, roles_by_type):
    """Create missing roles; return {name: id}. The auto-assigner fills the lowest
    role id first, so each type's roles must have ids in the order listed."""
    names = []
    for roles in roles_by_type.values():
        for name, _ in roles:
            if name not in names:
                names.append(name)
    for name in names:
        conn.execute("INSERT OR IGNORE INTO Role (name) VALUES (?)", (name,))
    ids = {name: rid for rid, name in conn.execute("SELECT id, name FROM Role")}
    for shift_type, roles in roles_by_type.items():
        seq = [ids[name] for name, _ in roles]
        if seq != sorted(seq):
            raise ValueError(
                f"Existing Role ids would fill the {shift_type} roles out of order "
                f"({[n for n, _ in roles]}). Fix the Role table or the order in ROLES_BY_TYPE.")
    return ids


def create_session(conn, name, start, end, holidays=(), roles_by_type=None):
    """
    Create the session, its shifts and each shift's role slots in one
    transaction. `holidays` is a collection of ISO dates to make 24-hour shifts.

    Returns {"session_id", "shifts", "weekday", "24h", "holiday_overrides"}.
    """
    roles_by_type = roles_by_type or ROLES_BY_TYPE
    start, end = _to_date(start), _to_date(end)
    if end < start:
        raise ValueError("End date is before start date")
    if not name.strip():
        raise ValueError("Session name is empty")
    holidays = {_to_date(h).isoformat() for h in holidays}
    outside = sorted(h for h in holidays if not start <= _to_date(h) <= end)
    if outside:
        raise ValueError(f"Holidays outside the session dates: {', '.join(outside)}")

    counts = {WEEKDAY: 0, FULL_DAY: 0}
    overrides = 0
    with conn:
        role_ids = _ensure_roles(conn, roles_by_type)
        session_id = conn.execute(
            "INSERT INTO Session (name, start_date, end_date) VALUES (?, ?, ?)",
            (name.strip(), start.isoformat(), end.isoformat())).lastrowid

        day = start
        while day <= end:
            iso = day.isoformat()
            if day.weekday() in FULL_DAY_WEEKDAYS:
                shift_type = FULL_DAY
            elif iso in holidays:
                shift_type = FULL_DAY
                overrides += 1
            else:
                shift_type = WEEKDAY
            shift_id = conn.execute(
                "INSERT INTO Shift (session_id, date, shift_type) VALUES (?, ?, ?)",
                (session_id, iso, shift_type)).lastrowid
            conn.executemany(
                "INSERT INTO ShiftRole (shift_id, role_id, max_count) VALUES (?, ?, ?)",
                [(shift_id, role_ids[r], n) for r, n in roles_by_type[shift_type]])
            counts[shift_type] += 1
            day += timedelta(days=1)

    return {"session_id": session_id, "shifts": counts[WEEKDAY] + counts[FULL_DAY],
            WEEKDAY: counts[WEEKDAY], FULL_DAY: counts[FULL_DAY], "holiday_overrides": overrides}


if __name__ == "__main__":
    if len(sys.argv) not in (5, 6):
        sys.exit('Usage: python createSession.py <database> "<name>" <start> <end> [holidays.csv]')
    db_path, session_name, start_arg, end_arg = sys.argv[1:5]
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            holiday_dates = read_holidays(sys.argv[5], start_arg, end_arg) if len(sys.argv) == 6 else ()
            print(create_session(connection, session_name, start_arg, end_arg, holiday_dates))
        except ValueError as e:
            sys.exit(f"Failed: {e}")
    