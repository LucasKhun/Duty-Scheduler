"""
Load the draft's phases from a JSON file into the Phase tables.

phases.json:
    [
      {"name": "Unique weekday dates",     "shift_types": ["weekday"], "max_picks": 1,    "exclusive": true},
      {"name": "Remaining weekday shifts", "shift_types": ["weekday"], "max_picks": null, "exclusive": false},
      {"name": "24-hour shifts",           "shift_types": ["24h"],     "max_picks": null, "exclusive": false}
    ]

Fields
    name         label shown in status output
    shift_types  shift types this phase opens (must exist in the session)
    max_picks    most shifts one person may take in this phase; null = no limit
    exclusive    true = only shifts nobody is assigned to yet may be chosen
                 (optional, default false)

Reloading
    Before the draft starts, the whole list can be replaced. Once it has
    started, phases that have begun are locked: the file must repeat them
    unchanged, but later phases can be changed, added or removed.

Usage as a script:
    python loadPhases.py scheduler.db 1 phases.json

Usage as a module:
    from loadPhases import load_phases
    load_phases(conn, session_id, "phases.json")
"""
import json
import sqlite3
import sys
from contextlib import closing


def _parse(path, known_types):
    """Validate the JSON file; return [(name, max_picks, exclusive, (types...)), ...]."""
    with open(path, encoding="utf-8-sig") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError as e:
            raise ValueError(f"{path} is not valid JSON: {e}")
    if not isinstance(data, list) or not data:
        raise ValueError("The file must contain a non-empty list of phases")

    phases, errors = [], []
    for i, item in enumerate(data, start=1):
        where = f"Phase {i}"
        if not isinstance(item, dict):
            errors.append(f"{where}: expected an object")
            continue
        name = item.get("name")
        types = item.get("shift_types")
        max_picks = item.get("max_picks")
        exclusive = item.get("exclusive", False)

        if not isinstance(name, str) or not name.strip():
            errors.append(f"{where}: 'name' is required")
        else:
            where = f"Phase {i} ({name.strip()})"
        if (not isinstance(types, list) or not types
                or not all(isinstance(t, str) for t in types)):
            errors.append(f"{where}: 'shift_types' must be a non-empty list of strings")
            types = []
        for t in types:
            if t not in known_types:
                errors.append(f"{where}: unknown shift type '{t}' "
                              f"(this session has: {', '.join(sorted(known_types)) or 'none'})")
        if max_picks is not None and (isinstance(max_picks, bool)
                                      or not isinstance(max_picks, int) or max_picks < 1):
            errors.append(f"{where}: 'max_picks' must be null or a whole number >= 1")
        if not isinstance(exclusive, bool):
            errors.append(f"{where}: 'exclusive' must be true or false")

        if isinstance(name, str):
            phases.append((name.strip(), max_picks, bool(exclusive) if isinstance(exclusive, bool) else False,
                           tuple(sorted(set(types)))))
    if errors:
        raise ValueError("\n".join(errors))
    return phases


def _existing(conn, session_id):
    rows = []
    for position, name, max_picks, exclusive in conn.execute(
            "SELECT position, name, max_picks, exclusive FROM Phase "
            "WHERE session_id = ? ORDER BY position", (session_id,)):
        types = tuple(r[0] for r in conn.execute(
            "SELECT shift_type FROM PhaseShiftType WHERE session_id = ? AND phase_position = ? "
            "ORDER BY shift_type", (session_id, position)))
        rows.append((name, max_picks, bool(exclusive), types))
    return rows


def load_phases(conn, session_id, path):
    """
    Replace the session's phases (or, once the draft has started, only the
    phases that haven't begun). Runs in one transaction.

    Returns [{"position", "name", "shift_types", "max_picks", "exclusive"}, ...].
    """
    with conn:
        if conn.execute("SELECT 1 FROM Session WHERE id = ?", (session_id,)).fetchone() is None:
            raise ValueError(f"Session {session_id} does not exist")
        known = {r[0] for r in conn.execute(
            "SELECT DISTINCT shift_type FROM Shift WHERE session_id = ?", (session_id,))}
        new = _parse(path, known)

        locked = 0
        state = conn.execute("SELECT status, phase_position FROM DraftState WHERE session_id = ?",
                             (session_id,)).fetchone()
        if state:
            status, current = state
            if status == "done":
                raise ValueError("The draft is finished; phases can no longer be changed")
            locked = current                      # phases 1..current have started
            old = _existing(conn, session_id)
            if new[:locked] != old[:locked]:
                raise ValueError(
                    f"Phases 1-{locked} have already started and can't be changed. "
                    "The file must repeat them exactly; later phases can differ.")

        conn.execute("DELETE FROM Phase WHERE session_id = ? AND position > ?",
                     (session_id, locked))        # cascades to PhaseShiftType
        for position, (name, max_picks, exclusive, types) in enumerate(new, start=1):
            if position <= locked:
                continue
            conn.execute("INSERT INTO Phase (session_id, position, name, max_picks, exclusive) "
                         "VALUES (?, ?, ?, ?, ?)", (session_id, position, name, max_picks, int(exclusive)))
            conn.executemany("INSERT INTO PhaseShiftType (session_id, phase_position, shift_type) "
                             "VALUES (?, ?, ?)", [(session_id, position, t) for t in types])

    return [{"position": i, "name": n, "shift_types": list(t), "max_picks": m, "exclusive": e}
            for i, (n, m, e, t) in enumerate(new, start=1)]


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("Usage: python loadPhases.py <database> <session_id> <phases.json>")
    with closing(sqlite3.connect(sys.argv[1])) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            for phase in load_phases(connection, int(sys.argv[2]), sys.argv[3]):
                print(phase)
        except ValueError as e:
            sys.exit(f"Failed:\n{e}")

