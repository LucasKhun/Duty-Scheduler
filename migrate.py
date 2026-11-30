migrate_statement = """
ALTER TABLE Phase ADD COLUMN reset_order INTEGER NOT NULL DEFAULT 0 CHECK (reset_order IN (0, 1));
ALTER TABLE DraftState RENAME COLUMN picks_this_lap TO idle_turns;
UPDATE DraftState
SET next_position = CASE WHEN next_position > (SELECT COUNT(*) FROM PickOrder p WHERE p.session_id = DraftState.session_id)
                         THEN 1 ELSE next_position END,
    idle_turns = 0;
"""

if __name__ == "__main__":
    import sqlite3
    import sys

    if len(sys.argv) < 2:
        sys.exit("Usage: python migrate.py <database_file>")

    db_path = sys.argv[1]
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.executescript(migrate_statement)
        conn.commit()
    except sqlite3.Error as e:
        sys.exit(f"Migration failed:\n{e}")
    finally:
        conn.close()
    print("Migration completed successfully.")