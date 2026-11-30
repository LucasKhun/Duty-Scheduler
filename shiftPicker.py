"""
Phase-based, round-robin shift draft.

People take turns in pick order (PickOrder), wrapping around. In the current
phase, a person's turn goes to their highest-ranked preference that is
eligible. If nothing on their list is eligible but other eligible dates
exist, the draft PAUSES for that person to choose one (submit_pick) or skip
(pass_turn). Roles are filled in role-id order by the StaffShiftAuto view.

A phase (see Phase / PhaseShiftType) controls what is eligible:
    shift_types  only shifts of these types
    exclusive    only shifts nobody is assigned to yet
    max_picks    most shifts one person may take in the phase

Turn order across phases
    The rotation is a single circle. A phase ends once everyone has had a turn
    since the last pick and nobody could pick, which leaves the pointer on the
    person right after the last person to pick. The next phase continues from
    there, so people who didn't get a turn's worth of picks earlier go first
    and shift counts stay as even as possible. A phase with reset_order set
    starts again from the first person in the pick order instead.

When a phase ends the draft stops with status 'phase_done' until
advance_phase() opens the next one; after the last phase it is 'done'.

Every function returns a dict:
    {"status": "waiting",    "phase": {...}, "staff_id": 3,
     "open_shifts": [{"shift_id": 12, "date": "2027-01-06"}, ...]}
    {"status": "phase_done", "phase": {...}, "next_staff_id": 4}
    {"status": "done",       "phase": {...}}
    {"status": "not_started"}                 (draft_status only)

Public functions
    start_draft(conn, session_id, restart=False)
    draft_status(conn, session_id)
    submit_pick(conn, session_id, staff_id, shift_id)
    pass_turn(conn, session_id, staff_id)
    advance_phase(conn, session_id, force=False)

The connection must not have an open transaction when these are called; each
one takes the write lock itself (BEGIN IMMEDIATE) so concurrent requests are safe.
"""
from contextlib import contextmanager


@contextmanager
def tx(conn):
    conn.execute("BEGIN IMMEDIATE")           # take the write lock up front
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# ----------------------------------------------------------------------
# Phase rules
# ----------------------------------------------------------------------
def _load_phase(conn, session_id, position):
    row = conn.execute(
        "SELECT name, max_picks, exclusive, reset_order FROM Phase "
        "WHERE session_id = ? AND position = ?", (session_id, position)).fetchone()
    if row is None:
        raise ValueError(f"Phase {position} is not defined for this session")
    types = [r[0] for r in conn.execute(
        "SELECT shift_type FROM PhaseShiftType WHERE session_id = ? AND phase_position = ? "
        "ORDER BY shift_type", (session_id, position))]
    total = conn.execute("SELECT COUNT(*) FROM Phase WHERE session_id = ?", (session_id,)).fetchone()[0]
    nxt = conn.execute("SELECT name, reset_order FROM Phase WHERE session_id = ? AND position = ?",
                       (session_id, position + 1)).fetchone()
    return {"position": position, "name": row[0], "max_picks": row[1], "exclusive": bool(row[2]),
            "reset_order": bool(row[3]), "shift_types": types, "total": total,
            "next_name": nxt[0] if nxt else None,
            "next_reset_order": bool(nxt[1]) if nxt else False}


def _eligible(phase):
    """SQL condition (on Shift aliased `s`) plus its parameters: the shifts a
    person (:staff_id) may take in `phase`. This is the one place phase rules
    are applied, so automatic picks and the choose-a-date list always agree."""
    marks = ", ".join(f":t{i}" for i in range(len(phase["shift_types"])))
    params = {f"t{i}": t for i, t in enumerate(phase["shift_types"])}
    clause = f"""
        s.session_id = :session_id
        AND s.shift_type IN ({marks})
        AND NOT EXISTS (SELECT 1 FROM StaffShift me
                        WHERE me.shift_id = s.id AND me.staff_id = :staff_id)
        AND EXISTS (SELECT 1 FROM ShiftRole sr
                    WHERE sr.shift_id = s.id
                      AND (SELECT COUNT(*) FROM StaffShift ss
                           WHERE ss.shift_id = sr.shift_id
                             AND ss.role_id = sr.role_id) < sr.max_count)"""
    if phase["exclusive"]:
        clause += """
        AND NOT EXISTS (SELECT 1 FROM StaffShift x WHERE x.shift_id = s.id)"""
    return clause, params


def _args(session_id, staff_id, params):
    return {**params, "session_id": session_id, "staff_id": staff_id}


def _next_ranked(conn, session_id, staff_id, phase):
    clause, params = _eligible(phase)
    return conn.execute(
        f"""SELECT s.id
            FROM Preference pr JOIN Shift s ON s.id = pr.shift_id
            WHERE pr.session_id = :session_id AND pr.staff_id = :staff_id AND {clause}
            ORDER BY pr.rank LIMIT 1""",
        _args(session_id, staff_id, params)).fetchone()


def _open_shifts(conn, session_id, staff_id, phase):
    clause, params = _eligible(phase)
    return conn.execute(
        f"SELECT s.id, s.date FROM Shift s WHERE {clause} ORDER BY s.date",
        _args(session_id, staff_id, params)).fetchall()


def _picks_used(conn, session_id, staff_id, phase):
    return conn.execute(
        """SELECT COUNT(*) FROM StaffShift ss JOIN Shift s ON s.id = ss.shift_id
           WHERE s.session_id = ? AND ss.staff_id = ? AND ss.phase_position = ?""",
        (session_id, staff_id, phase["position"])).fetchone()[0]


# ----------------------------------------------------------------------
# State machine
# ----------------------------------------------------------------------
def _state(conn, session_id):
    return conn.execute(
        "SELECT status, phase_position, next_position, idle_turns "
        "FROM DraftState WHERE session_id = ?", (session_id,)).fetchone()


def _order_size(conn, session_id):
    return conn.execute("SELECT COUNT(*) FROM PickOrder WHERE session_id = ?",
                        (session_id,)).fetchone()[0]


def _turn_done(conn, session_id, picked):
    """End the current person's turn: move the pointer on (wrapping around) and
    track the run of consecutive turns that produced no pick."""
    conn.execute(
        "UPDATE DraftState SET next_position = (next_position % ?) + 1, "
        "idle_turns = CASE WHEN ? THEN 0 ELSE idle_turns + 1 END WHERE session_id = ?",
        (_order_size(conn, session_id), 1 if picked else 0, session_id))


def _record_pick(conn, session_id, staff_id, shift_id, phase):
    conn.execute("INSERT INTO StaffShiftAuto (shift_id, staff_id, phase_position) VALUES (?, ?, ?)",
                 (shift_id, staff_id, phase["position"]))
    _turn_done(conn, session_id, picked=True)


def _phase_end_result(conn, session_id, status, phase):
    result = {"status": status, "phase": phase}
    if status == "phase_done":                    # who will open the next phase
        pos = 1 if phase["next_reset_order"] else _state(conn, session_id)[2]
        result["next_staff_id"] = conn.execute(
            "SELECT staff_id FROM PickOrder WHERE session_id = ? AND position = ?",
            (session_id, pos)).fetchone()[0]
    return result


def _advance(conn, session_id):
    """Auto-pick from ranked lists until someone must choose or the phase ends."""
    phase = _load_phase(conn, session_id, _state(conn, session_id)[1])
    n = _order_size(conn, session_id)

    while True:
        _, _, pos, idle = _state(conn, session_id)
        if idle >= n:                                         # a full circle with no pick
            status = "done" if phase["position"] >= phase["total"] else "phase_done"
            conn.execute("UPDATE DraftState SET status = ? WHERE session_id = ?",
                         (status, session_id))
            return _phase_end_result(conn, session_id, status, phase)

        staff_id = conn.execute(
            "SELECT staff_id FROM PickOrder WHERE session_id = ? AND position = ?",
            (session_id, pos)).fetchone()[0]

        if (phase["max_picks"] is not None
                and _picks_used(conn, session_id, staff_id, phase) >= phase["max_picks"]):
            _turn_done(conn, session_id, picked=False)        # already has their share
            continue

        ranked = _next_ranked(conn, session_id, staff_id, phase)
        if ranked:                                            # automatic pick from their list
            _record_pick(conn, session_id, staff_id, ranked[0], phase)
            continue

        open_shifts = _open_shifts(conn, session_id, staff_id, phase)
        if not open_shifts:                                   # nothing they could take
            _turn_done(conn, session_id, picked=False)
            continue

        conn.execute("UPDATE DraftState SET status = 'waiting' WHERE session_id = ?", (session_id,))
        return {"status": "waiting", "phase": phase, "staff_id": staff_id,
                "open_shifts": [{"shift_id": i, "date": d} for i, d in open_shifts]}


def _check_turn(conn, session_id, staff_id):
    """Raise unless the draft is waiting on this person; return the current phase."""
    state = _state(conn, session_id)
    if state is None:
        raise ValueError("The draft has not started")
    status, phase_position, pos, _ = state
    if status != "waiting":
        raise ValueError("The draft is not waiting for a pick")
    current = conn.execute("SELECT staff_id FROM PickOrder WHERE session_id = ? AND position = ?",
                           (session_id, pos)).fetchone()[0]
    if current != staff_id:
        raise ValueError("It is not this person's turn")
    return _load_phase(conn, session_id, phase_position)


# ----------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------
def start_draft(conn, session_id, restart=False):
    """Start the draft at phase 1 and run until someone must choose or the phase ends.
    Refuses to overwrite a draft that has started unless restart=True, which
    clears the session's assignments."""
    with tx(conn):
        if conn.execute("SELECT 1 FROM Session WHERE id = ?", (session_id,)).fetchone() is None:
            raise ValueError(f"Session {session_id} does not exist")
        if conn.execute("SELECT COUNT(*) FROM Phase WHERE session_id = ?", (session_id,)).fetchone()[0] == 0:
            raise ValueError("No phases are defined for this session (load them first)")
        if _order_size(conn, session_id) == 0:
            raise ValueError("No staff are in this session's pick order (import staff first)")
        if _state(conn, session_id) and not restart:
            raise ValueError("The draft has already started. To wipe all assignments and begin "
                             "again, pass restart=True (--restart on the command line)")
        conn.execute("DELETE FROM StaffShift WHERE shift_id IN "
                     "(SELECT id FROM Shift WHERE session_id = ?)", (session_id,))
        conn.execute("INSERT OR REPLACE INTO DraftState "
                     "(session_id, status, phase_position, next_position, idle_turns) "
                     "VALUES (?, 'waiting', 1, 1, 0)", (session_id,))
        return _advance(conn, session_id)


def draft_status(conn, session_id):
    """Where the draft stands: who is up and what they may choose, or the phase result."""
    with tx(conn):
        state = _state(conn, session_id)
        if state is None:
            return {"status": "not_started"}
        status, phase_position, pos, _ = state
        phase = _load_phase(conn, session_id, phase_position)
        if status != "waiting":
            return _phase_end_result(conn, session_id, status, phase)
        staff_id = conn.execute("SELECT staff_id FROM PickOrder WHERE session_id = ? AND position = ?",
                                (session_id, pos)).fetchone()[0]
        rows = _open_shifts(conn, session_id, staff_id, phase)
        return {"status": "waiting", "phase": phase, "staff_id": staff_id,
                "open_shifts": [{"shift_id": i, "date": d} for i, d in rows]}


def submit_pick(conn, session_id, staff_id, shift_id):
    """Record the waiting person's chosen shift, then continue the draft."""
    with tx(conn):
        phase = _check_turn(conn, session_id, staff_id)
        allowed = {i for i, _ in _open_shifts(conn, session_id, staff_id, phase)}
        if shift_id not in allowed:
            raise ValueError("That date is not available to this person in this phase")
        _record_pick(conn, session_id, staff_id, shift_id, phase)
        return _advance(conn, session_id)


def pass_turn(conn, session_id, staff_id):
    """Skip the waiting person's turn (they are asked again next time round)."""
    with tx(conn):
        _check_turn(conn, session_id, staff_id)
        _turn_done(conn, session_id, picked=False)
        return _advance(conn, session_id)


def advance_phase(conn, session_id, force=False):
    """Open the next phase. Normally allowed only once the current phase is
    complete; force=True ends the current phase early, skipping any waiting pick.
    The rotation continues where it stopped unless the next phase has reset_order."""
    with tx(conn):
        state = _state(conn, session_id)
        if state is None:
            raise ValueError("The draft has not started")
        status, position, _, _ = state
        if status == "done":
            raise ValueError("The draft is already finished")
        if status == "waiting" and not force:
            raise ValueError("The current phase still has picks to make "
                             "(use force to end it early)")
        phase = _load_phase(conn, session_id, position)
        if position >= phase["total"]:
            conn.execute("UPDATE DraftState SET status = 'done' WHERE session_id = ?", (session_id,))
            return {"status": "done", "phase": phase}
        if phase["next_reset_order"]:
            conn.execute("UPDATE DraftState SET phase_position = ?, next_position = 1, "
                         "idle_turns = 0, status = 'waiting' WHERE session_id = ?",
                         (position + 1, session_id))
        else:                                     # keep next_position: carry the rotation over
            conn.execute("UPDATE DraftState SET phase_position = ?, idle_turns = 0, "
                         "status = 'waiting' WHERE session_id = ?", (position + 1, session_id))
        return _advance(conn, session_id)
