"""
Command-line interface for the shift scheduler.

Typical flow:
    python scheduler.py init
    python scheduler.py create-session --name "Winter 2027" --start 2027-01-01 --end 2027-03-31 --holidays holidays.csv
    python scheduler.py import-staff  -s 1 ranking.csv
    python scheduler.py import-prefs  -s 1 ranking.csv
    python scheduler.py load-phases   -s 1 phases.json
    python scheduler.py start         -s 1
    python scheduler.py pick          -s 1 --staff someone@uci.edu --date 1/12     # when the draft pauses
    python scheduler.py pass          -s 1 --staff someone@uci.edu
    python scheduler.py advance       -s 1                                         # open the next phase
    python scheduler.py status        -s 1
    python scheduler.py export        -s 1 schedule.csv                            # any time, even mid-draft

All commands accept --db (default scheduler.db). Dates may be M/D, M/D/YYYY or YYYY-MM-DD.
"""
import argparse
import re
import sqlite3
import sys
from datetime import date

import shiftPicker
from createSession import create_session, read_holidays
from exportSchedule import export_schedule
from importPreferences import import_preferences, parse_date
from importStaff import import_staff
from loadPhases import load_phases
from models import Models

DEFAULT_DB = "scheduler.db"


def connect(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")      # off by default in SQLite, per connection
    return conn


# ----------------------------------------------------------------------
# Lookups
# ----------------------------------------------------------------------
def _session(conn, session_id):
    row = conn.execute("SELECT name, start_date, end_date FROM Session WHERE id = ?",
                       (session_id,)).fetchone()
    if row is None:
        raise ValueError(f"Session {session_id} does not exist")
    return row


def _staff_id(conn, session_id, email):
    row = conn.execute(
        "SELECT s.id FROM Staff s JOIN PickOrder p ON p.staff_id = s.id "
        "WHERE p.session_id = ? AND s.email = ?", (session_id, email.strip().lower())).fetchone()
    if row is None:
        raise ValueError(f"{email} is not in this session's pick order")
    return row[0]


def _shift_id(conn, session_id, text):
    _, start, end = _session(conn, session_id)
    text = text.strip()
    iso = text if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) else parse_date(
        text, date.fromisoformat(start), date.fromisoformat(end))
    row = conn.execute("SELECT id FROM Shift WHERE session_id = ? AND date = ?",
                       (session_id, iso)).fetchone()
    if row is None:
        raise ValueError(f"No shift on {text} in this session")
    return row[0]


def _fmt_date(iso):
    d = date.fromisoformat(iso)
    return f"{d:%a} {d.month}/{d.day}"


# ----------------------------------------------------------------------
# Output
# ----------------------------------------------------------------------
def render(conn, session_id, result, db):
    cmd = "python scheduler.py" + (f" --db {db}" if db != DEFAULT_DB else "")
    print(f"Session {session_id}: {_session(conn, session_id)[0]}")
    status = result["status"]
    if status == "not_started":
        print(f"The draft has not started. Run: {cmd} start -s {session_id}")
        return

    ph = result["phase"]
    label = f"Phase {ph['position']} of {ph['total']} ({ph['name']})"
    if status == "waiting":
        name, email = conn.execute("SELECT name, email FROM Staff WHERE id = ?",
                                   (result["staff_id"],)).fetchone()
        print(f"{label}: waiting for {name} <{email}> to choose a date")
        print("  Open dates: " + ", ".join(_fmt_date(o["date"]) for o in result["open_shifts"]))
        print(f"  Pick: {cmd} pick -s {session_id} --staff {email} --date <date>")
        print(f"  Skip: {cmd} pass -s {session_id} --staff {email}")
    elif status == "phase_done":
        print(f"{label} is complete.")
        starter = conn.execute("SELECT name FROM Staff WHERE id = ?",
                               (result["next_staff_id"],)).fetchone()[0]
        verb = "restarts the pick order with" if ph["next_reset_order"] else "continues the pick order with"
        print(f"  Phase {ph['position'] + 1} {verb} {starter}.")
        print(f"  Next: {cmd} advance -s {session_id}   "
              f"(Phase {ph['position'] + 1}: {ph['next_name']})")
    else:
        print(f"{label} is complete. The draft is finished.")

    total = conn.execute(
        "SELECT COALESCE(SUM(sr.max_count), 0) FROM ShiftRole sr JOIN Shift s ON s.id = sr.shift_id "
        "WHERE s.session_id = ?", (session_id,)).fetchone()[0]
    filled = conn.execute(
        "SELECT COUNT(*) FROM StaffShift ss JOIN Shift s ON s.id = ss.shift_id "
        "WHERE s.session_id = ?", (session_id,)).fetchone()[0]
    print(f"Slots filled: {filled} of {total}")


# ----------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------
def cmd_init(conn, args):
    Models.create_all(conn)
    print(f"Database ready: {args.db}")


def cmd_create_session(conn, args):
    holidays = read_holidays(args.holidays, args.start, args.end) if args.holidays else ()
    summary = create_session(conn, args.name, args.start, args.end, holidays)
    print(f"Created session {summary['session_id']}: {summary['shifts']} shifts "
          f"({summary['weekday']} weekday, {summary['24h']} 24-hour; "
          f"{summary['holiday_overrides']} holiday(s) made 24-hour)")


def cmd_import_staff(conn, args):
    r = import_staff(conn, args.session, args.file)
    print(f"Imported {r['total']} staff in pick order "
          f"({r['added']} new, {r['updated']} existing, {r['removed']} removed).")


def cmd_import_prefs(conn, args):
    summary = import_preferences(conn, args.session, args.file)
    print(f"Imported {summary['preferences']} preferences for {summary['staff']} people.")
    if summary["without_preferences"]:
        print("No preferences yet (they will be asked to choose when it's their turn): "
              + ", ".join(summary["without_preferences"]))


def cmd_load_phases(conn, args):
    for p in load_phases(conn, args.session, args.file):
        limit = "no limit" if p["max_picks"] is None else f"max {p['max_picks']}"
        extra = ", exclusive dates" if p["exclusive"] else ""
        order = ", restarts the pick order" if p["reset_order"] and p["position"] > 1 else ""
        print(f"Phase {p['position']}: {p['name']} - {'/'.join(p['shift_types'])}, {limit}{extra}{order}")


def cmd_start(conn, args):
    render(conn, args.session, shiftPicker.start_draft(conn, args.session, restart=args.restart), args.db)


def cmd_status(conn, args):
    render(conn, args.session, shiftPicker.draft_status(conn, args.session), args.db)


def cmd_pick(conn, args):
    staff_id = _staff_id(conn, args.session, args.staff)
    shift_id = _shift_id(conn, args.session, args.date)
    render(conn, args.session, shiftPicker.submit_pick(conn, args.session, staff_id, shift_id), args.db)


def cmd_pass(conn, args):
    staff_id = _staff_id(conn, args.session, args.staff)
    render(conn, args.session, shiftPicker.pass_turn(conn, args.session, staff_id), args.db)


def cmd_export(conn, args):
    r = export_schedule(conn, args.session, args.file, overwrite=args.overwrite)
    print(f"Wrote {r['rows']} dates to {r['path']} ({r['filled']} of {r['total']} slots filled).")


def cmd_advance(conn, args):
    render(conn, args.session, shiftPicker.advance_phase(conn, args.session, force=args.force), args.db)


# ----------------------------------------------------------------------
# Argument parsing
# ----------------------------------------------------------------------
def build_parser():
    # --db works before or after the command. The subcommand copy uses SUPPRESS so
    # that, when omitted there, it doesn't overwrite a value given before the command.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS,
                        help=f"database file (default {DEFAULT_DB})")

    parser = argparse.ArgumentParser(description="Shift scheduling draft")
    parser.add_argument("--db", default=DEFAULT_DB, help=f"database file (default {DEFAULT_DB})")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, func, help_, session=True):
        p = sub.add_parser(name, parents=[common], help=help_)
        if session:
            p.add_argument("-s", "--session", type=int, required=True, help="session id")
        p.set_defaults(func=func)
        return p

    add("init", cmd_init, "create the database tables", session=False)

    p = add("create-session", cmd_create_session, "create a session and its shifts", session=False)
    p.add_argument("--name", required=True)
    p.add_argument("--start", required=True, help="first date (YYYY-MM-DD or M/D/YYYY)")
    p.add_argument("--end", required=True, help="last date")
    p.add_argument("--holidays", help="CSV of holiday dates to make 24-hour shifts")

    p = add("import-staff", cmd_import_staff, "import staff; row order = pick order")
    p.add_argument("file")
    p = add("import-prefs", cmd_import_prefs, "import ranked date preferences")
    p.add_argument("file")
    p = add("load-phases", cmd_load_phases, "load the draft phases from JSON")
    p.add_argument("file")

    p = add("start", cmd_start, "start the draft at phase 1")
    p.add_argument("--restart", action="store_true", help="wipe all assignments and start over")
    add("status", cmd_status, "show who is up and what they can choose")
    p = add("pick", cmd_pick, "record the waiting person's chosen date")
    p.add_argument("--staff", required=True, help="their email")
    p.add_argument("--date", required=True)
    p = add("pass", cmd_pass, "skip the waiting person's turn")
    p.add_argument("--staff", required=True, help="their email")
    p = add("export", cmd_export, "write the schedule as a CSV (Date + one column per role)")
    p.add_argument("file", help="output CSV path")
    p.add_argument("--overwrite", action="store_true", help="replace the file if it already exists")
    p = add("advance", cmd_advance, "open the next phase")
    p.add_argument("--force", action="store_true", help="end the current phase early")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    conn = connect(args.db)
    try:
        args.func(conn, args)
    except (ValueError, sqlite3.Error) as e:
        sys.exit(f"Error: {e}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
