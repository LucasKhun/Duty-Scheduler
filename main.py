"""
Guided, logged front end for the shift scheduler.

Run it and answer the prompts:

    python main.py                       # uses scheduler.db, new log in logs/
    python main.py --db winter.db
    python main.py --log logs/winter.log # keep appending to one log across runs

It walks through: session dates and holidays -> staff file -> preferences
file -> phases file -> the round-robin draft, pausing for you to type a date
whenever someone has nothing left on their ranked list. Type 'export' at a pick
prompt or a phase break (or say yes when the draft finishes) to save the
schedule so far as a CSV in the same layout as the original sheet. Everything is saved
in the database as it happens, so you can type 'quit' at any prompt (or press
Ctrl-C) and run it again later to pick up where you left off.

Every action goes through the scheduler.py command-line interface, and the
log records the equivalent command for each one, so the log doubles as a
replayable record. The log file contains everything that was shown, asked
and answered, every command and its output, every assignment, the SHA-256 of
each imported file, and any errors. It includes names and emails, so store it
accordingly.
"""
import argparse
import contextlib
import hashlib
import io
import logging
import os
import re
import shlex
import sqlite3
from datetime import date, datetime

import scheduler
import shiftPicker

log = logging.getLogger("shift_scheduler")


class Quit(Exception):
    """Raised to leave the program cleanly (user typed quit, or input ended)."""


# ----------------------------------------------------------------------
# Logging and terminal I/O (everything shown or typed goes through here)
# ----------------------------------------------------------------------
def setup_logging(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s"))
    log.setLevel(logging.DEBUG)
    log.propagate = False
    log.addHandler(handler)


def teardown_logging():
    for handler in list(log.handlers):
        handler.close()
        log.removeHandler(handler)


def say(text=""):
    print(text)
    for line in str(text).splitlines() or [""]:
        log.info("OUT   | %s", line)


def ask(prompt, default=None):
    shown = f"{prompt} [{default}]: " if default else f"{prompt}: "
    log.info("ASK   | %s", prompt)
    try:
        answer = input(shown).strip()
    except EOFError:
        log.info("INPUT | <end of input>")
        raise Quit("end of input")
    log.info("INPUT | %s", answer)
    if answer.lower() in ("quit", "exit"):
        raise Quit("user quit")
    return answer or (default or "")


def ask_yes_no(prompt, default=True):
    while True:
        answer = ask(f"{prompt} ({'Y/n' if default else 'y/N'})").lower()
        if answer == "":
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        say("  Please answer y or n.")


def parse_day(text):
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            pass
    return None


def ask_date(prompt, default=None, minimum=None):
    while True:
        text = ask(f"{prompt} (YYYY-MM-DD or M/D/YYYY)", default)
        day = parse_day(text)
        if day is None:
            say("  Please enter a date like 2027-01-01 or 1/1/2027.")
        elif minimum and day < minimum:
            say(f"  That is before the first date ({minimum}).")
        else:
            return day


def ask_path(prompt, purpose, default=None, optional=False):
    while True:
        text = ask(prompt + (" (blank to skip)" if optional and not default else ""), default)
        if not text and optional:
            return None
        path = os.path.expanduser(text.strip().strip("\"'"))
        if os.path.isfile(path):
            with open(path, "rb") as f:
                data = f.read()
            log.info("FILE  | %s: %s (%d bytes, sha256 %s)", purpose, os.path.abspath(path),
                     len(data), hashlib.sha256(data).hexdigest()[:16])
            return path
        say(f"  File not found: {path}")


def attempt(description, step, required=True):
    """Run step(); on failure show why and offer to try again (the step re-asks its questions)."""
    while True:
        try:
            return step()
        except (ValueError, sqlite3.Error) as e:
            log.warning("FAIL  | %s: %s", description, e)
            say(f"\n{description} failed:\n{e}\n")
            if not ask_yes_no("Try again?", True):
                if required:
                    raise Quit(f"{description} not completed")
                return None


# ----------------------------------------------------------------------
# Running scheduler.py commands in-process
# ----------------------------------------------------------------------
def run_command(conn, db, argv, echo=True):
    """Run one scheduler.py command through its own parser and handlers, logging the
    equivalent command line and its output. Raises ValueError/sqlite3.Error on failure."""
    argv = [str(a) for a in argv]
    log.info("CMD   | python scheduler.py %s", " ".join(shlex.quote(a) for a in argv))
    buffer = io.StringIO()
    try:
        args = scheduler.build_parser().parse_args(["--db", db] + argv)
        with contextlib.redirect_stdout(buffer):
            args.func(conn, args)
    except SystemExit as e:                      # argparse rejected the arguments
        log.warning("FAIL  | invalid command arguments")
        raise ValueError("Invalid command arguments") from e
    except (ValueError, sqlite3.Error) as e:
        log.warning("FAIL  | %s", " / ".join(str(e).splitlines()))
        raise
    output = buffer.getvalue().strip()
    for line in output.splitlines():
        log.info("RESULT| %s", line)
    if echo and output:
        print(output)
    return output


def max_rowid(conn):
    return conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM StaffShift").fetchone()[0]


def fmt_date(iso):
    d = date.fromisoformat(iso)
    return f"{d:%a} {d.month}/{d.day}"


def report_assignments(rows, chosen_staff_id=None):
    """Print and log the assignments an action produced, in the order they happened."""
    first_is_choice = chosen_staff_id is not None
    for _, staff_id, name, iso, role, phase in rows:
        how = "chosen" if first_is_choice and staff_id == chosen_staff_id else "from ranked list"
        first_is_choice = False
        say(f"  {name:<14} -> {fmt_date(iso):<9} as {role}   ({how})")
        log.info("ASSIGN| phase=%s staff=%s date=%s role=%s via=%s", phase, name, iso, role, how)


def act(conn, db, sid, argv, chosen_staff_id=None, from_zero=False):
    """Run a draft command, report the assignments it made, and return the new draft status."""
    after = 0 if from_zero else max_rowid(conn)       # StaffShift rowids only grow, except after a wipe
    run_command(conn, db, argv, echo=False)
    rows = conn.execute(
        """SELECT ss.rowid, ss.staff_id, st.name, s.date, r.name, ss.phase_position
           FROM StaffShift ss JOIN Shift s ON s.id = ss.shift_id
           JOIN Staff st ON st.id = ss.staff_id JOIN Role r ON r.id = ss.role_id
           WHERE s.session_id = ? AND ss.rowid > ? ORDER BY ss.rowid""", (sid, after)).fetchall()
    report_assignments(rows, chosen_staff_id)
    return shiftPicker.draft_status(conn, sid)


def slots(conn, sid):
    total = conn.execute("SELECT COALESCE(SUM(sr.max_count), 0) FROM ShiftRole sr "
                         "JOIN Shift s ON s.id = sr.shift_id WHERE s.session_id = ?", (sid,)).fetchone()[0]
    filled = conn.execute("SELECT COUNT(*) FROM StaffShift ss JOIN Shift s ON s.id = ss.shift_id "
                          "WHERE s.session_id = ?", (sid,)).fetchone()[0]
    return filled, total


# ----------------------------------------------------------------------
# Setup steps
# ----------------------------------------------------------------------
def step_create_session(conn, db, memo):
    name = ""
    while not name:
        name = ask("Session name (e.g. Winter 2027)", memo.get("name"))
    memo["name"] = name
    start = ask_date("First date of the session", memo.get("start"))
    memo["start"] = start.isoformat()
    end = ask_date("Last date of the session", memo.get("end"), minimum=start)
    memo["end"] = end.isoformat()
    holidays = ask_path("Holidays CSV (weekday dates that should be 24-hour shifts)", "holidays",
                        memo.get("holidays"), optional=True)
    memo["holidays"] = holidays

    argv = ["create-session", "--name", name, "--start", start.isoformat(), "--end", end.isoformat()]
    if holidays:
        argv += ["--holidays", holidays]
    run_command(conn, db, argv)
    return conn.execute("SELECT MAX(id) FROM Session").fetchone()[0]


def step_import_staff(conn, db, sid, memo):
    path = ask_path("Path to the staff CSV (Name, Email; row order = pick order)", "staff list",
                    memo.get("staff"))
    memo["staff"] = path
    run_command(conn, db, ["import-staff", "-s", sid, path])


def step_import_prefs(conn, db, sid, memo):
    path = ask_path("Path to the preferences CSV (Email + ranked Weekday / 24-hour dates)",
                    "preferences", memo.get("prefs") or memo.get("staff"))
    memo["prefs"] = path
    run_command(conn, db, ["import-prefs", "-s", sid, path])


def step_load_phases(conn, db, sid, memo):
    default = memo.get("phases") or ("phases.json" if os.path.isfile("phases.json") else None)
    path = ask_path("Path to the phases JSON", "phases", default)
    memo["phases"] = path
    run_command(conn, db, ["load-phases", "-s", sid, path])


def setup_session(conn, db, sid, memo):
    people = conn.execute("SELECT COUNT(*) FROM PickOrder WHERE session_id = ?", (sid,)).fetchone()[0]
    if people == 0 or ask_yes_no(f"{people} staff are already in the pick order. "
                                 "Import a different staff file?", False):
        attempt("Staff import", lambda: step_import_staff(conn, db, sid, memo))

    with_prefs = conn.execute("SELECT COUNT(DISTINCT staff_id) FROM Preference WHERE session_id = ?",
                              (sid,)).fetchone()[0]
    if with_prefs == 0 or ask_yes_no(f"{with_prefs} people already have preferences. "
                                     "Re-import preferences?", False):
        attempt("Preferences import", lambda: step_import_prefs(conn, db, sid, memo))

    phases = conn.execute("SELECT COUNT(*) FROM Phase WHERE session_id = ?", (sid,)).fetchone()[0]
    if phases == 0 or ask_yes_no(f"{phases} phases are already loaded. Load a different file?", False):
        attempt("Phases file", lambda: step_load_phases(conn, db, sid, memo))

    shifts = conn.execute("SELECT COUNT(*) FROM Shift WHERE session_id = ?", (sid,)).fetchone()[0]
    filled, total = slots(conn, sid)
    people = conn.execute("SELECT COUNT(*) FROM PickOrder WHERE session_id = ?", (sid,)).fetchone()[0]
    with_prefs = conn.execute("SELECT COUNT(DISTINCT staff_id) FROM Preference WHERE session_id = ?",
                              (sid,)).fetchone()[0]
    say("\nReady to start:")
    say(f"  {shifts} shifts, {total} role slots")
    say(f"  {people} staff in pick order, {with_prefs} with preferences")
    for position, name, max_picks, exclusive, reset_order in conn.execute(
            "SELECT position, name, max_picks, exclusive, reset_order FROM Phase "
            "WHERE session_id = ? ORDER BY position", (sid,)):
        types = "/".join(r[0] for r in conn.execute(
            "SELECT shift_type FROM PhaseShiftType WHERE session_id = ? AND phase_position = ? "
            "ORDER BY shift_type", (sid, position)))
        say(f"  Phase {position}: {name} ({types}; "
            f"{'no limit' if max_picks is None else f'max {max_picks} each'}"
            f"{'; unclaimed dates only' if exclusive else ''}"
            f"{'; restarts the pick order' if reset_order and position > 1 else ''})")


# ----------------------------------------------------------------------
# Export
# ----------------------------------------------------------------------
def default_export_name(conn, sid):
    name = conn.execute("SELECT name FROM Session WHERE id = ?", (sid,)).fetchone()[0]
    slug = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").lower() or f"session_{sid}"
    return f"schedule_{slug}.csv"


def do_export(conn, db, sid):
    """Ask where to save, then write the schedule CSV. Safe at any point in the draft:
    open slots are simply left blank."""
    def step():
        path = os.path.expanduser(ask("Save the schedule as", default_export_name(conn, sid))
                                  .strip().strip("\"'"))
        argv = ["export", "-s", sid, path]
        if os.path.exists(path):
            if not ask_yes_no(f"{path} already exists. Overwrite it?", False):
                say("Export cancelled.")
                return
            argv.append("--overwrite")
        run_command(conn, db, argv)
        with open(path, "rb") as f:
            data = f.read()
        log.info("FILE  | exported schedule: %s (%d bytes, sha256 %s)", os.path.abspath(path),
                 len(data), hashlib.sha256(data).hexdigest()[:16])
    attempt("Export", step, required=False)


# ----------------------------------------------------------------------
# The draft
# ----------------------------------------------------------------------
def print_options(options, columns=4):
    cells = [f"{i:>3}) {fmt_date(o['date']):<9}" for i, o in enumerate(options, start=1)]
    for i in range(0, len(cells), columns):
        say(("  " + "  ".join(cells[i:i + columns])).rstrip())


def banner(conn, sid, status):
    ph = status["phase"]
    filled, total = slots(conn, sid)
    say("")
    say("-" * 64)
    say(f"Phase {ph['position']} of {ph['total']}: {ph['name']}    (slots filled: {filled} of {total})")


def handle_waiting(conn, db, sid, status):
    staff_id, options = status["staff_id"], status["open_shifts"]
    name, email = conn.execute("SELECT name, email FROM Staff WHERE id = ?", (staff_id,)).fetchone()
    banner(conn, sid, status)
    say(f"{name}'s turn ({email}). Nothing on their ranked list is available, "
        "so they choose from the open dates:")
    print_options(options)
    log.info("TURN  | phase=%s staff=%s <%s> open_dates=%d", status["phase"]["position"],
             name, email, len(options))
    while True:
        choice = ask(f"{name}: enter a date (number or M/D), 'pass', 'list', or 'export'")
        lowered = choice.lower()
        if lowered in ("list", "l", "?"):
            print_options(options)
            continue
        if lowered == "export":
            do_export(conn, db, sid)
            continue
        if lowered in ("pass", "p"):
            say(f"  {name} passes (they will be asked again next lap).")
            log.info("PASS  | phase=%s staff=%s", status["phase"]["position"], name)
            return act(conn, db, sid, ["pass", "-s", sid, "--staff", email])
        if lowered.isdigit():
            index = int(lowered)
            if not 1 <= index <= len(options):
                say(f"  Choose a number from 1 to {len(options)}.")
                continue
            choice = options[index - 1]["date"]
        elif not choice:
            continue
        try:
            return act(conn, db, sid, ["pick", "-s", sid, "--staff", email, "--date", choice],
                       chosen_staff_id=staff_id)
        except (ValueError, sqlite3.Error) as e:
            say(f"  Couldn't record that pick: {e}")


def handle_phase_done(conn, db, sid, status, memo):
    while True:
        ph = status["phase"]
        banner(conn, sid, status)
        say(f"Phase {ph['position']} ({ph['name']}) is complete.")
        if ph["next_name"]:
            starter = conn.execute("SELECT name FROM Staff WHERE id = ?",
                                   (status["next_staff_id"],)).fetchone()[0]
            say(f"Next up: Phase {ph['position'] + 1} ({ph['next_name']}), "
                + (f"restarting the pick order with {starter}." if ph["next_reset_order"]
                   else f"continuing the pick order with {starter}."))
        else:
            say("There are no further phases; continuing will finish the draft.")
        choice = ask("Press Enter to continue, 'r' to reload the phases file first, 'export' to "
                     "save the schedule so far, or 'quit' to stop for now").lower()
        if choice in ("", "y", "yes"):
            say(f"\nOpening Phase {ph['position'] + 1}: {ph['next_name']}" if ph["next_name"]
                else "\nFinishing the draft.")
            return act(conn, db, sid, ["advance", "-s", sid])
        if choice in ("r", "reload"):
            attempt("Phases file", lambda: step_load_phases(conn, db, sid, memo), required=False)
            status = shiftPicker.draft_status(conn, sid)
            continue
        if choice == "export":
            do_export(conn, db, sid)
            continue
        say("  Press Enter, type 'r', 'export', or 'quit'.")


def finish(conn, db, sid):
    filled, total = slots(conn, sid)
    say("")
    say("=" * 64)
    say(f"The draft is complete. Slots filled: {filled} of {total}")
    say("Shifts per person:")
    for name, count in conn.execute(
            "SELECT st.name, (SELECT COUNT(*) FROM StaffShift ss JOIN Shift s ON s.id = ss.shift_id "
            "WHERE ss.staff_id = st.id AND s.session_id = p.session_id) "
            "FROM PickOrder p JOIN Staff st ON st.id = p.staff_id "
            "WHERE p.session_id = ? ORDER BY p.position", (sid,)):
        say(f"  {name:<20} {count}")
    log.info("DONE  | draft complete for session %s (%d of %d slots filled)", sid, filled, total)
    if ask_yes_no("\nExport the schedule to a CSV file now?", True):
        do_export(conn, db, sid)


def run_draft(conn, db, sid, memo):
    status = shiftPicker.draft_status(conn, sid)
    if status["status"] == "not_started":
        if not ask_yes_no("\nStart the draft now?", True):
            say("Okay. Run main.py again when you're ready.")
            return
        first = conn.execute("SELECT name FROM Phase WHERE session_id = ? AND position = 1",
                             (sid,)).fetchone()[0]
        say(f"\nStarting Phase 1: {first}")
        status = act(conn, db, sid, ["start", "-s", sid], from_zero=True)
    else:
        say(f"\nResuming the draft ({describe(conn, sid)}).")

    while True:
        if status["status"] == "waiting":
            status = handle_waiting(conn, db, sid, status)
        elif status["status"] == "phase_done":
            status = handle_phase_done(conn, db, sid, status, memo)
        else:
            finish(conn, db, sid)
            return


# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------
def describe(conn, sid):
    row = conn.execute("SELECT status, phase_position FROM DraftState WHERE session_id = ?",
                       (sid,)).fetchone()
    if row is None:
        return "draft not started"
    status, pos = row
    return {"waiting": f"draft in progress, phase {pos}",
            "phase_done": f"phase {pos} complete, ready to advance",
            "done": "draft finished"}[status]


def choose_session(conn, db, memo):
    sessions = conn.execute("SELECT id, name, start_date, end_date FROM Session ORDER BY id").fetchall()
    if not sessions:
        say("No sessions yet, so let's create one.\n")
        return attempt("Creating the session", lambda: step_create_session(conn, db, memo))

    say("Sessions in this database:")
    for sid, name, start, end in sessions:
        say(f"  {sid}) {name} ({start} to {end}) - {describe(conn, sid)}")
    valid = {str(s[0]) for s in sessions}
    while True:
        choice = ask("Enter a session number to continue, or 'new' to create one").lower()
        if choice in valid:
            return int(choice)
        if choice == "new":
            say("")
            return attempt("Creating the session", lambda: step_create_session(conn, db, memo))
        say("  Enter one of the listed numbers, or 'new'.")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Guided shift scheduling draft")
    parser.add_argument("--db", default=scheduler.DEFAULT_DB, help="database file")
    parser.add_argument("--log", help="log file to append to (default: logs/scheduler-<time>.log)")
    args = parser.parse_args(argv)

    log_path = args.log or os.path.join("logs", f"scheduler-{datetime.now():%Y%m%d-%H%M%S}.log")
    setup_logging(log_path)
    log.info("=== Run started: db=%s log=%s cwd=%s", os.path.abspath(args.db),
             os.path.abspath(log_path), os.getcwd())
    say(f"Shift scheduler. Database: {args.db}   Log: {log_path}")
    say("Type 'quit' at any prompt to stop; progress is saved.\n")

    conn, memo, code = None, {}, 0
    try:
        conn = scheduler.connect(args.db)
        run_command(conn, args.db, ["init"], echo=False)
        sid = choose_session(conn, args.db, memo)
        log.info("SESSION| using session %s", sid)
        if conn.execute("SELECT 1 FROM DraftState WHERE session_id = ?", (sid,)).fetchone() is None:
            setup_session(conn, args.db, sid, memo)
        run_draft(conn, args.db, sid, memo)
    except Quit as e:
        log.info("=== Stopped by user (%s)", e)
        say("\nStopping. Everything so far is saved; run main.py again to continue.")
    except KeyboardInterrupt:
        log.info("=== Interrupted (Ctrl-C)")
        say("\nInterrupted. Everything so far is saved; run main.py again to continue.")
    except Exception:
        log.exception("Unexpected error")
        say(f"\nSomething went wrong. Details are in {log_path}")
        code = 1
    finally:
        if conn is not None:
            conn.close()
        log.info("=== Run ended")
        teardown_logging()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
