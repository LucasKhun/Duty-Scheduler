"""
Export a session's schedule as a CSV in the same layout as the original sheet:
one row per date, a Date column, then one column per role in fill order.
Each cell holds the name of whoever has that role that day, blank if it is
still open.

    Date,Dispatcher,Back Up 1,Back Up 2,Back Up 3,Back Up 4
    1/6/2027,Peter,Amy,,,
    1/7/2027,,,,,

It works at any point in the draft, so a partial schedule can be shared too.
If a role has more than one seat on a date, those names share the cell,
separated by ", ".

Usage as a script:
    python exportSchedule.py scheduler.db 1 schedule.csv [--overwrite]

Usage as a module:
    from exportSchedule import export_schedule
    summary = export_schedule(conn, session_id, "schedule.csv")
"""
import csv
import os
import sqlite3
import sys
from contextlib import closing
from datetime import date


def build_schedule(conn, session_id):
    """Return (header, rows, filled, total) for the session. Dates are written M/D/YYYY."""
    if conn.execute("SELECT 1 FROM Session WHERE id = ?", (session_id,)).fetchone() is None:
        raise ValueError(f"Session {session_id} does not exist")

    roles = conn.execute(
        """SELECT DISTINCT r.id, r.name
           FROM ShiftRole sr JOIN Shift s ON s.id = sr.shift_id JOIN Role r ON r.id = sr.role_id
           WHERE s.session_id = ? ORDER BY r.id""", (session_id,)).fetchall()
    shifts = conn.execute("SELECT id, date FROM Shift WHERE session_id = ? ORDER BY date",
                          (session_id,)).fetchall()
    if not shifts:
        raise ValueError("This session has no shifts to export")

    names = {}                                    # (shift_id, role_id) -> [names, in assignment order]
    filled = 0
    for shift_id, role_id, name in conn.execute(
            """SELECT ss.shift_id, ss.role_id, st.name
               FROM StaffShift ss JOIN Shift s ON s.id = ss.shift_id
               JOIN Staff st ON st.id = ss.staff_id
               WHERE s.session_id = ? ORDER BY ss.rowid""", (session_id,)):
        names.setdefault((shift_id, role_id), []).append(name)
        filled += 1
    total = conn.execute(
        "SELECT COALESCE(SUM(sr.max_count), 0) FROM ShiftRole sr JOIN Shift s ON s.id = sr.shift_id "
        "WHERE s.session_id = ?", (session_id,)).fetchone()[0]

    header = ["Date"] + [name for _, name in roles]
    rows = []
    for shift_id, iso in shifts:
        d = date.fromisoformat(iso)
        rows.append([f"{d.month}/{d.day}/{d.year}"]
                    + [", ".join(names.get((shift_id, role_id), [])) for role_id, _ in roles])
    return header, rows, filled, total


def export_schedule(conn, session_id, path, overwrite=False):
    """
    Write the session's schedule to `path` as CSV (UTF-8, Windows line endings
    like a spreadsheet export). Refuses to replace an existing file unless
    overwrite=True.

    Returns {"path", "rows", "filled", "total"}.
    """
    header, rows, filled, total = build_schedule(conn, session_id)
    if os.path.exists(path) and not overwrite:
        raise ValueError(f"{path} already exists (use --overwrite to replace it)")
    try:
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            writer.writerows(rows)
    except OSError as e:
        raise ValueError(f"Couldn't write {path}: {e.strerror or e}")
    return {"path": path, "rows": len(rows), "filled": filled, "total": total}


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--overwrite"]
    if len(args) != 3:
        sys.exit("Usage: python exportSchedule.py <database> <session_id> <output.csv> [--overwrite]")
    with closing(sqlite3.connect(args[0])) as connection:
        try:
            print(export_schedule(connection, int(args[1]), args[2],
                                  overwrite="--overwrite" in sys.argv))
        except ValueError as e:
            sys.exit(f"Export failed: {e}")
