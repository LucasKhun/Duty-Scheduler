"""
Import ranked shift-date preferences from the shift-ranking spreadsheet.

Expected CSV: one row per person. Headers are matched loosely (case and column
order don't matter), but each needs an email column plus one column per entry
in COLUMNS below:

    Name,Email,Weekday shifts,24-hour Shifts
    Peter,ptanteater@uci.edu,"1/6,1/13,1/20","1/9,1/16,1/23"

Each list cell holds comma-separated dates, best choice first, written M/D
(the year is worked out from the session's date range) or M/D/YYYY.

Each date must be a shift of the matching type: a date in the Weekday column
must be a weekday shift, a date in the 24-hour column must be a 24-hour shift
(holidays included). Mismatches are reported, not silently moved.

Run importStaff first: everyone in the file must already be in the session's
pick order.

Usage as a script:
    python importPreferences.py scheduler.db 1 preferences.csv

Usage as a module:
    from importPreferences import import_preferences
    summary = import_preferences(conn, session_id, "preferences.csv")
"""
import csv
import re
import sqlite3
import sys
from datetime import date
from contextlib import closing

# (text the header must contain, shift_type stored on Shift rows, label for messages)
# Rank order follows this list: everything in the first column outranks the
# second. Phases that only open one type never compare across lists.
COLUMNS = [
    ("weekday", "weekday", "weekday"),
    ("24", "24h", "24-hour"),
]

_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?")


def parse_date(token, start, end):
    """'1/6' or '1/6/2027' -> '2027-01-06', using the session range to pick the year."""
    m = _DATE_RE.fullmatch(token)
    if not m:
        raise ValueError(f"'{token}' is not a date (expected M/D)")
    month, day, year = int(m[1]), int(m[2]), m[3]
    if year:
        years = [int(year) + (2000 if len(year) == 2 else 0)]
    else:
        years = range(start.year, end.year + 1)    # handles sessions that span New Year

    real = []
    for y in years:
        try:
            real.append(date(y, month, day))
        except ValueError:
            pass
    if not real:
        raise ValueError(f"'{token}' is not a real calendar date")
    for d in real:
        if start <= d <= end:
            return d.isoformat()
    raise ValueError(f"{token} is outside the session dates ({start} to {end})")


def _cell(row, idx):
    return row[idx].strip() if idx < len(row) else ""


def import_preferences(conn, session_id, path):
    """
    Replace the ranked preferences of everyone listed in the file; people not
    in the file keep what they have. All problems are collected and raised
    together in one ValueError, and nothing is written unless the whole file
    is valid. Refuses to run once the draft has started.

    Returns {"staff": n, "preferences": n, "without_preferences": [emails]}.
    "Row N" in error messages is the row number in the spreadsheet (header = 1).
    """
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    if not rows:
        raise ValueError("The file is empty")

    header = [h.strip().lower() for h in rows[0]]
    email_col = next((i for i, h in enumerate(header) if "email" in h), None)
    if email_col is None:
        raise ValueError(f"No Email column found (headers: {rows[0]})")
    list_cols = []
    for key, shift_type, label in COLUMNS:
        idx = next((i for i, h in enumerate(header) if key in h), None)
        if idx is None:
            raise ValueError(f"No {label} column found (headers: {rows[0]})")
        list_cols.append((idx, shift_type, label))
    label_of = {shift_type: label for _, shift_type, label in list_cols}

    with conn:
        session = conn.execute("SELECT start_date, end_date FROM Session WHERE id = ?",
                               (session_id,)).fetchone()
        if session is None:
            raise ValueError(f"Session {session_id} does not exist")
        start, end = date.fromisoformat(session[0]), date.fromisoformat(session[1])
        if conn.execute("SELECT 1 FROM DraftState WHERE session_id = ?", (session_id,)).fetchone():
            raise ValueError("The draft has already started for this session")

        shifts = {}                                       # iso date -> (shift_id, shift_type)
        for shift_id, d, shift_type in conn.execute(
                "SELECT id, date, shift_type FROM Shift WHERE session_id = ?", (session_id,)):
            if d in shifts:
                raise ValueError(f"Session has more than one shift on {d}; "
                                 "date-based import would be ambiguous")
            shifts[d] = (shift_id, shift_type)

        staff_by_email = {email: staff_id for staff_id, email in conn.execute(
            "SELECT s.id, s.email FROM PickOrder p JOIN Staff s ON s.id = p.staff_id "
            "WHERE p.session_id = ?", (session_id,))}

        # Validate the whole file first, collecting every problem
        errors, parsed, seen_emails = [], [], set()
        for line_no, row in enumerate(rows[1:], start=2):
            if not any(c.strip() for c in row):
                continue                                  # blank row
            email = _cell(row, email_col).lower()
            if email not in staff_by_email:
                errors.append(f"Row {line_no}: {email or '(blank)'} is not in this session's "
                              "pick order (run importStaff first)")
                continue
            if email in seen_emails:
                errors.append(f"Row {line_no}: {email} appears more than once")
                continue
            seen_emails.add(email)

            ranked, seen_shifts = [], set()
            for idx, shift_type, label in list_cols:
                for token in (t.strip() for t in _cell(row, idx).split(",")):
                    if not token:
                        continue
                    try:
                        iso = parse_date(token, start, end)
                    except ValueError as e:
                        errors.append(f"Row {line_no} ({email}): {e}")
                        continue
                    if iso not in shifts:
                        errors.append(f"Row {line_no} ({email}): {token} is not a shift in this session")
                        continue
                    shift_id, actual = shifts[iso]
                    if actual != shift_type:
                        errors.append(f"Row {line_no} ({email}): {token} is a "
                                      f"{label_of.get(actual, actual)} shift but is listed under {label}")
                    elif shift_id in seen_shifts:
                        errors.append(f"Row {line_no} ({email}): {token} is listed twice")
                    else:
                        seen_shifts.add(shift_id)
                        ranked.append(shift_id)
            parsed.append((staff_by_email[email], ranked))

        if errors:
            raise ValueError("\n".join(errors))

        # Write: replace each listed person's preferences
        total = 0
        for staff_id, shift_ids in parsed:
            conn.execute("DELETE FROM Preference WHERE session_id = ? AND staff_id = ?",
                         (session_id, staff_id))
            conn.executemany(
                "INSERT INTO Preference (session_id, staff_id, rank, shift_id) VALUES (?, ?, ?, ?)",
                [(session_id, staff_id, rank, sid) for rank, sid in enumerate(shift_ids, start=1)])
            total += len(shift_ids)

        without = [r[0] for r in conn.execute(
            "SELECT s.email FROM PickOrder p JOIN Staff s ON s.id = p.staff_id "
            "WHERE p.session_id = ? AND NOT EXISTS "
            "(SELECT 1 FROM Preference pr WHERE pr.session_id = p.session_id "
            " AND pr.staff_id = p.staff_id) ORDER BY p.position", (session_id,))]

    return {"staff": len(parsed), "preferences": total, "without_preferences": without}


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("Usage: python importPreferences.py <database> <session_id> <preferences.csv>")
    db_path, session_id, csv_path = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            print(import_preferences(connection, session_id, csv_path))
        except ValueError as e:
            sys.exit(f"Import failed: {e}")
