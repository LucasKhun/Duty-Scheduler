"""Export the schedule for a given session in a spreadsheet-like format."""
import sqlite3

conn = sqlite3.connect(":memory:")
conn.execute("PRAGMA foreign_keys = ON;")


# Get the spreadsheet view back
cols = ",\n".join(
    f"MAX(CASE WHEN r.name = '{n}' THEN st.name END) AS \"{n}\"" for n in role_names)

grid_sql = f"""
SELECT s.date, {cols}
FROM Shift s
JOIN ShiftRole sr ON sr.shift_id = s.id
JOIN Role r ON r.id = sr.role_id
LEFT JOIN StaffShift ss ON ss.shift_id = sr.shift_id AND ss.role_id = sr.role_id
LEFT JOIN Staff st ON st.id = ss.staff_id
WHERE s.session_id = ?
GROUP BY s.id
ORDER BY s.date
"""
for row in conn.execute(grid_sql, (session_id,)):
    print(row)