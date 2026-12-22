import sqlite3

DB_PATH = "coordinator.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id            TEXT PRIMARY KEY,          -- e.g. 'task-1'
    prompt        TEXT NOT NULL,             -- what the agent should do
    scenario      TEXT NOT NULL,             -- which fake agent script to run
    scope         TEXT NOT NULL,             -- folder it may touch, e.g. 'site/pricing'
    status        TEXT NOT NULL DEFAULT 'queued',
    attempts      INTEGER NOT NULL DEFAULT 0,
    max_attempts  INTEGER NOT NULL DEFAULT 3,
    last_error_kind TEXT,                    -- conflict | test_fail | policy | timeout
    last_error    TEXT,
    created_at    TEXT DEFAULT (datetime('now')),
    updated_at    TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS leases (
    scope       TEXT PRIMARY KEY,            -- PRIMARY KEY = only one owner, enforced by the DB
    task_id     TEXT NOT NULL,
    acquired_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS merge_queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,  -- arrival order
    task_id     TEXT NOT NULL,
    priority    INTEGER NOT NULL DEFAULT 0,         -- bumped after a conflict
    enqueued_at TEXT DEFAULT (datetime('now'))
);
"""

def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row             # rows act like dicts: row["status"]
    conn.execute("PRAGMA journal_mode=WAL")    # readers don't block the writer
    return conn

def init_db():
    with connect() as conn:
        conn.executescript(SCHEMA)

def create_task(task_id, prompt, scenario, scope):
    with connect() as conn:
        conn.execute(
            "INSERT INTO tasks (id, prompt, scenario, scope) VALUES (?, ?, ?, ?)",
            (task_id, prompt, scenario, scope),
        )

def set_status(task_id, status, error_kind=None, error=None):
    with connect() as conn:
        conn.execute(
            """UPDATE tasks SET status=?, last_error_kind=?, last_error=?,
               updated_at=datetime('now') WHERE id=?""",
            (status, error_kind, error, task_id),
        )

def enqueue_merge(task_id, priority=0):
    with connect() as conn:
        conn.execute("INSERT INTO merge_queue (task_id, priority) VALUES (?, ?)",
                     (task_id, priority))
        conn.execute("UPDATE tasks SET status='in_queue' WHERE id=?", (task_id,))

def pop_next_merge():
    """Only ONE merge worker calls this, so no race. Highest priority first, then FIFO."""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM merge_queue ORDER BY priority DESC, id ASC LIMIT 1"
        ).fetchone()
        if row:
            conn.execute("DELETE FROM merge_queue WHERE id=?", (row["id"],))
        return row

def acquire_lease(task_id, scope) -> bool:
    # True if this task now owns the scope, False if someone else has it
    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO leases (scope, task_id) VALUES (?, ?)",
                (scope, task_id),
            )
        return True 
    except sqlite3.IntegrityError:
        return False 

def release_lease(scope):
    with connect() as conn:
        conn.execute("DELETE FROM leases WHERE scope=?", (scope,))
        return True 

def get_task(task_id):
    with connect() as conn:
        return conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()

def increment_attempts(task_id):
    with connect() as conn:
        conn.execute("UPDATE tasks SET attempts = attempts + 1 WHERE id=?", (task_id,))