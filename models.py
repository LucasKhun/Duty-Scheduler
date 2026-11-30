"""
Database schema for the shift scheduling application (SQLite).

Create everything on a fresh database with:

    conn = sqlite3.connect("scheduler.db")
    conn.execute("PRAGMA foreign_keys = ON")      # per-connection, off by default
    Models.create_all(conn)

CREATE TABLE IF NOT EXISTS never alters an existing table, so after changing
this file, delete the old .db file (or migrate it by hand).
"""


class Models:
    """
    Table, view and trigger definitions.

    Layers of rules:
      * Constraints and triggers here keep the things that must ALWAYS be true
        (role capacity, one slot per person per date, valid dates, ...).
      * Which dates are open *right now* is decided by the Phase tables and
        the draft code in shiftPicker.py, not by triggers.
    """

    # ------------------------------------------------------------------
    # Core tables
    # ------------------------------------------------------------------
    session = """
    CREATE TABLE IF NOT EXISTS Session (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        start_date DATE NOT NULL
            CHECK (start_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                   AND date(start_date) = start_date),
        end_date DATE NOT NULL
            CHECK (end_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                   AND date(end_date) = end_date),
        CHECK (end_date >= start_date)
    );
    """

    # One shift per date. shift_type ('weekday', '24h', ...) decides which
    # phases can open the shift. UNIQUE (id, session_id) lets Preference use a
    # composite foreign key that pins a preference to the right session.
    shift = """
    CREATE TABLE IF NOT EXISTS Shift (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL,
        date DATE NOT NULL
            CHECK (date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                   AND date(date) = date),
        shift_type TEXT NOT NULL,
        UNIQUE (session_id, date),
        UNIQUE (id, session_id),
        FOREIGN KEY (session_id) REFERENCES Session(id) ON DELETE CASCADE
    );
    """

    role = """
    CREATE TABLE IF NOT EXISTS Role (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE
    );
    """

    shift_role = """
    CREATE TABLE IF NOT EXISTS ShiftRole (
        shift_id INTEGER NOT NULL,
        role_id INTEGER NOT NULL,
        max_count INTEGER NOT NULL CHECK (max_count >= 0),
        PRIMARY KEY (shift_id, role_id),
        FOREIGN KEY (shift_id) REFERENCES Shift(id) ON DELETE CASCADE,
        FOREIGN KEY (role_id) REFERENCES Role(id)
    );
    """

    staff = """
    CREATE TABLE IF NOT EXISTS Staff (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL
    );
    """

    # phase_position records which draft phase made the assignment
    # (NULL for assignments entered by hand).
    staff_shift = """
    CREATE TABLE IF NOT EXISTS StaffShift (
        shift_id INTEGER NOT NULL,
        staff_id INTEGER NOT NULL,
        role_id INTEGER NOT NULL,
        phase_position INTEGER,
        PRIMARY KEY (shift_id, staff_id),
        FOREIGN KEY (shift_id) REFERENCES Shift(id) ON DELETE CASCADE,
        FOREIGN KEY (staff_id) REFERENCES Staff(id),
        FOREIGN KEY (shift_id, role_id) REFERENCES ShiftRole(shift_id, role_id)
    );
    """

    staff_shift_index = """
    CREATE INDEX IF NOT EXISTS idx_staffshift_shift_role
    ON StaffShift (shift_id, role_id);
    """

    # ------------------------------------------------------------------
    # Draft configuration and state
    # ------------------------------------------------------------------
    # One row per phase of the draft, in order.
    #   max_picks:   most shifts a person may take in this phase (NULL = no limit)
    #   exclusive:   1 = only shifts nobody is assigned to yet may be chosen
    #   reset_order: 1 = this phase starts again from the first person in the pick
    #                order; 0 = it continues with whoever is next after the last
    #                pick of the previous phase (keeps shift counts within 1)
    phase = """
    CREATE TABLE IF NOT EXISTS Phase (
        session_id INTEGER NOT NULL,
        position INTEGER NOT NULL CHECK (position >= 1),
        name TEXT NOT NULL,
        max_picks INTEGER CHECK (max_picks IS NULL OR max_picks >= 1),
        exclusive INTEGER NOT NULL DEFAULT 0 CHECK (exclusive IN (0, 1)),
        reset_order INTEGER NOT NULL DEFAULT 0 CHECK (reset_order IN (0, 1)),
        PRIMARY KEY (session_id, position),
        FOREIGN KEY (session_id) REFERENCES Session(id) ON DELETE CASCADE
    );
    """

    # Which shift types a phase opens.
    phase_shift_type = """
    CREATE TABLE IF NOT EXISTS PhaseShiftType (
        session_id INTEGER NOT NULL,
        phase_position INTEGER NOT NULL,
        shift_type TEXT NOT NULL,
        PRIMARY KEY (session_id, phase_position, shift_type),
        FOREIGN KEY (session_id, phase_position)
            REFERENCES Phase(session_id, position) ON DELETE CASCADE
    );
    """

    # Round-robin pick order (position 1 picks first).
    pick_order = """
    CREATE TABLE IF NOT EXISTS PickOrder (
        session_id INTEGER NOT NULL,
        position INTEGER NOT NULL CHECK (position >= 1),
        staff_id INTEGER NOT NULL,
        PRIMARY KEY (session_id, position),
        UNIQUE (session_id, staff_id),
        FOREIGN KEY (session_id) REFERENCES Session(id) ON DELETE CASCADE,
        FOREIGN KEY (staff_id) REFERENCES Staff(id) ON DELETE CASCADE
    );
    """

    # Ranked shifts per person (rank 1 = best).
    preference = """
    CREATE TABLE IF NOT EXISTS Preference (
        session_id INTEGER NOT NULL,
        staff_id INTEGER NOT NULL,
        rank INTEGER NOT NULL CHECK (rank >= 1),
        shift_id INTEGER NOT NULL,
        PRIMARY KEY (session_id, staff_id, rank),
        UNIQUE (session_id, staff_id, shift_id),
        FOREIGN KEY (session_id, staff_id)
            REFERENCES PickOrder(session_id, staff_id) ON DELETE CASCADE,
        FOREIGN KEY (shift_id, session_id)
            REFERENCES Shift(id, session_id) ON DELETE CASCADE
    );
    """

    # Where the draft is. A row exists only once the draft has started.
    #   next_position : whose turn it is (a PickOrder position); wraps around
    #   idle_turns    : consecutive turns that produced no pick. A phase ends when
    #                   this reaches the number of people, i.e. a full circle in
    #                   which nobody could pick.
    #   status 'waiting'    : someone must choose (their turn is next_position)
    #   status 'phase_done' : phase finished; run advance to open the next one
    #   status 'done'       : last phase finished
    draft_state = """
    CREATE TABLE IF NOT EXISTS DraftState (
        session_id INTEGER PRIMARY KEY,
        status TEXT NOT NULL CHECK (status IN ('waiting', 'phase_done', 'done')),
        phase_position INTEGER NOT NULL DEFAULT 1,
        next_position INTEGER NOT NULL DEFAULT 1,
        idle_turns INTEGER NOT NULL DEFAULT 0,
        FOREIGN KEY (session_id) REFERENCES Session(id) ON DELETE CASCADE
    );
    """

    # ------------------------------------------------------------------
    # Views and triggers
    # ------------------------------------------------------------------
    # Insert (shift_id, staff_id[, phase_position]) and the database picks the
    # first role that still has room, in role id order.
    staff_shift_auto_view = """
    CREATE VIEW IF NOT EXISTS StaffShiftAuto AS
    SELECT shift_id, staff_id, phase_position FROM StaffShift;
    """

    staff_shift_auto_trigger = """
    CREATE TRIGGER IF NOT EXISTS trg_staffshiftauto_insert
    INSTEAD OF INSERT ON StaffShiftAuto
    BEGIN
        SELECT RAISE(ABORT, 'No open role for this shift')
        WHERE NOT EXISTS (
            SELECT 1 FROM ShiftRole sr
            WHERE sr.shift_id = NEW.shift_id
              AND (SELECT COUNT(*) FROM StaffShift ss
                   WHERE ss.shift_id = sr.shift_id AND ss.role_id = sr.role_id) < sr.max_count
        );

        INSERT INTO StaffShift (shift_id, staff_id, role_id, phase_position)
        SELECT sr.shift_id, NEW.staff_id, sr.role_id, NEW.phase_position
        FROM ShiftRole sr
        WHERE sr.shift_id = NEW.shift_id
          AND (SELECT COUNT(*) FROM StaffShift ss
               WHERE ss.shift_id = sr.shift_id AND ss.role_id = sr.role_id) < sr.max_count
        ORDER BY sr.role_id ASC
        LIMIT 1;
    END;
    """

    # Block inserts that would exceed the role's max_count for that shift
    staff_shift_insert_trigger = """
    CREATE TRIGGER IF NOT EXISTS trg_staffshift_insert_role_capacity
    BEFORE INSERT ON StaffShift
    BEGIN
        SELECT RAISE(ABORT, 'Role is already at max_count for this shift')
        WHERE (SELECT COUNT(*) FROM StaffShift
               WHERE shift_id = NEW.shift_id AND role_id = NEW.role_id)
              >= (SELECT max_count FROM ShiftRole
                  WHERE shift_id = NEW.shift_id AND role_id = NEW.role_id);
    END;
    """

    # Block moving an assignment into a (shift, role) that is already full
    staff_shift_update_trigger = """
    CREATE TRIGGER IF NOT EXISTS trg_staffshift_update_role_capacity
    BEFORE UPDATE OF shift_id, role_id ON StaffShift
    WHEN NEW.shift_id <> OLD.shift_id OR NEW.role_id <> OLD.role_id
    BEGIN
        SELECT RAISE(ABORT, 'Role is already at max_count for this shift')
        WHERE (SELECT COUNT(*) FROM StaffShift
               WHERE shift_id = NEW.shift_id AND role_id = NEW.role_id)
              >= (SELECT max_count FROM ShiftRole
                  WHERE shift_id = NEW.shift_id AND role_id = NEW.role_id);
    END;
    """

    # Block lowering max_count below the number already assigned
    shift_role_update_trigger = """
    CREATE TRIGGER IF NOT EXISTS trg_shiftrole_max_count_update
    BEFORE UPDATE OF max_count ON ShiftRole
    BEGIN
        SELECT RAISE(ABORT, 'max_count is less than the number of staff already in this role')
        WHERE NEW.max_count < (SELECT COUNT(*) FROM StaffShift
                               WHERE shift_id = NEW.shift_id AND role_id = NEW.role_id);
    END;
    """

    @classmethod
    def all_statements(cls):
        """Every definition, in an order that satisfies the dependencies."""
        return [
            cls.session, cls.shift, cls.role, cls.shift_role, cls.staff,
            cls.staff_shift, cls.staff_shift_index,
            cls.phase, cls.phase_shift_type, cls.pick_order, cls.preference,
            cls.draft_state,
            cls.staff_shift_auto_view,
            cls.staff_shift_insert_trigger, cls.staff_shift_update_trigger,
            cls.shift_role_update_trigger, cls.staff_shift_auto_trigger,
        ]

    @classmethod
    def create_all(cls, conn):
        for statement in cls.all_statements():
            conn.execute(statement)
        conn.commit()
