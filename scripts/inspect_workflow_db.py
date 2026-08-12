from __future__ import annotations

import os
import sqlite3

connection = sqlite3.connect(os.environ["DBP"])
connection.row_factory = sqlite3.Row
print("tables", [row[0] for row in connection.execute("select name from sqlite_master where type='table' order by name")])
for table in ("workflow_logs", "logs", "runtime_events", "agent_session_turns"):
    try:
        rows = connection.execute(
            f"select * from {table} where workflow_id=? order by rowid desc limit 20",
            (os.environ["WORKFLOW_ID"],),
        ).fetchall()
    except sqlite3.OperationalError:
        continue
    print("TABLE", table)
    for row in rows:
        value = dict(row)
        for key, item in list(value.items()):
            if isinstance(item, str) and len(item) > 1000:
                value[key] = item[:1000] + "..."
        print(value)
