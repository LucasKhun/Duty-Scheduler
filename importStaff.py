"""
Import staff and their round-robin pick order from a CSV file.

CSV format (no header needed):
    column 1: staff name
    column 2: staff email
Row order is the pick order. A header row is skipped automatically.

Usage as a script:
    python importStaff.py scheduler.db 1 staff.csv

Usage as a module:
    from importStaff import import_staff
    summary = import_staff(conn, session_id, "staff.csv")
"""
import csv
import sqlite3
import sys
from contextlib import closing

_EMAIL_HEADERS = {"email", "e-mail", "email address"}
_OFFSET = 1_000_000  # parks positions out of the way while re-ordering


def read_staff_csv(path):
    """Return [(name, email), ...] in file order, validated."""
    # utf-8-sig strips the BOM that Excel / Google Sheets exports often add
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = [r for r in csv.reader(f) if any(c.strip() for c in r)]

    # Skip a header row such as "name,email"
    if rows and len(rows[0]) >= 2 and rows[0][1].strip().lower() in _EMAIL_HEADERS:
        rows = rows[1:]

    staff, seen = [], set()
    for line_no, row in enumerate(rows, start=1):
        if len(row) < 2:
            raise ValueError(f"Row {line_no}: expected name and email")
        name, email = row[0].strip(), row[1].strip().lower()
        if not name:
            raise ValueError(f"Row {line_no}: name is empty")
        if "@" not in email:
            raise ValueError(f"Row {line_no}: '{row[1].strip()}' is not a valid email")
        if email in seen:
            raise ValueError(f"Row {line_no}: {email} appears more than once")
        seen.add(email)
        staff.append((name, email))

    if not staff:
        raise ValueError("The file contains no staff")
    return staff


def import_staff(conn, session_id, path):
    """
    Upsert the staff in the CSV (matched by email) and make the file's row
    order the pick order for the session. Runs in one transaction, so a bad
    file changes nothing.

    - People already in the session keep their ranked preferences, even if
      their position changes.
    - People in the session but missing from the file are removed from its
      pick order, which also deletes their preferences.
    - Refuses to run once the draft has started.

    Returns {"added": n, "updated": n, "removed": n, "total": n}.
    """
    staff = read_staff_csv(path)

    with conn:
        if conn.execute("SELECT 1 FROM Session WHERE id = ?", (session_id,)).fetchone() is None:
            raise ValueError(f"Session {session_id} does not exist")
        if conn.execute("SELECT 1 FROM DraftState WHERE session_id = ?", (session_id,)).fetchone():
            raise ValueError("The draft has already started for this session")

        # 1. Upsert staff and collect their ids in file order
        ids = []
        for name, email in staff:
            conn.execute(
                "INSERT INTO Staff (email, name) VALUES (?, ?) "
                "ON CONFLICT(email) DO UPDATE SET name = excluded.name",
                (email, name))
            ids.append(conn.execute("SELECT id FROM Staff WHERE email = ?", (email,)).fetchone()[0])

        # 2. Remove people no longer in the file from this session's order
        existing = {r[0] for r in conn.execute(
            "SELECT staff_id FROM PickOrder WHERE session_id = ?", (session_id,))}
        keep = set(ids)
        removed = existing - keep
        for staff_id in removed:
            conn.execute("DELETE FROM PickOrder WHERE session_id = ? AND staff_id = ?",
                         (session_id, staff_id))     # cascades to Preference

        # 3. Re-number. Park everyone at high positions first so the
        #    (session_id, position) primary key never collides mid-update.
        conn.execute("UPDATE PickOrder SET position = position + ? WHERE session_id = ?",
                     (_OFFSET, session_id))
        for position, staff_id in enumerate(ids, start=1):
            cur = conn.execute(
                "UPDATE PickOrder SET position = ? WHERE session_id = ? AND staff_id = ?",
                (position, session_id, staff_id))
            if cur.rowcount == 0:
                conn.execute("INSERT INTO PickOrder (session_id, position, staff_id) VALUES (?, ?, ?)",
                             (session_id, position, staff_id))

    return {
        "added": len(keep - existing),
        "updated": len(keep & existing),
        "removed": len(removed),
        "total": len(ids),
    }


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("Usage: python importStaff.py <database> <session_id> <staff.csv>")
    db_path, session_id, csv_path = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            print(import_staff(connection, session_id, csv_path))
        except ValueError as e:
            sys.exit(f"Import failed: {e}")
