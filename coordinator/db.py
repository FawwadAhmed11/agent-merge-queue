import sqlite3

DB_PATH = "coordinator.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id              TEXT PRIMARY KEY,          -- e.g. 'task-1'
    repo_id         TEXT NOT NULL,             -- which repo, e.g. 'demo-site'
    prompt          TEXT NOT NULL,             -- what the agent should do
    scenario        TEXT NOT NULL,             -- which agent script to run
    path            TEXT NOT NULL,             -- folder it may touch, e.g. 'site/pricing'
    status          TEXT NOT NULL DEFAULT 'queued',
    attempts        INTEGER NOT NULL DEFAULT 0,
    max_attempts    INTEGER NOT NULL DEFAULT 3,
    last_error_kind TEXT,                      -- conflict | test_fail | policy | agent_error | no_changes
    last_error      TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS path_locks (
    repo_id     TEXT NOT NULL,
    path        TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    acquired_at TEXT DEFAULT (datetime('now')),
    expires_at  TEXT NOT NULL,                 -- a crashed owner can't hold it forever
    PRIMARY KEY (repo_id, path)                -- one owner per folder per repo
);

CREATE TABLE IF NOT EXISTS merge_queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,  -- arrival order (ticket number)
    repo_id     TEXT NOT NULL,                      -- one merge worker per repo
    task_id     TEXT NOT NULL,
    priority    INTEGER NOT NULL DEFAULT 0,         -- bumped on retries
    enqueued_at TEXT DEFAULT (datetime('now'))
);
"""


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)  # wait up to 10s if another writer holds the DB
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with connect() as conn:
        conn.executescript(SCHEMA)


# ---------- tasks ----------

def create_task(task_id, repo_id, prompt, scenario, path):
    with connect() as conn:
        conn.execute(
            "INSERT INTO tasks (id, repo_id, prompt, scenario, path) VALUES (?, ?, ?, ?, ?)",
            (task_id, repo_id, prompt, scenario, path),
        )


def get_task(task_id):
    with connect() as conn:
        return conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()


def set_status(task_id, status, error_kind=None, error=None):
    with connect() as conn:
        conn.execute(
            """UPDATE tasks SET status=?, last_error_kind=?, last_error=?,
               updated_at=datetime('now') WHERE id=?""",
            (status, error_kind, error, task_id),
        )


def increment_attempts(task_id):
    with connect() as conn:
        conn.execute("UPDATE tasks SET attempts = attempts + 1 WHERE id=?", (task_id,))


# ---------- path locks ----------

def acquire_lock(task_id, repo_id, path, ttl_seconds=600) -> bool:
    """True if this task now owns (repo_id, path). TTL must exceed the longest task."""
    with connect() as conn:
        # clear this path's lock if its owner's time ran out (e.g. coordinator crashed)
        conn.execute(
            "DELETE FROM path_locks WHERE repo_id=? AND path=? AND expires_at < datetime('now')",
            (repo_id, path),
        )
    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO path_locks (repo_id, path, task_id, expires_at) "
                "VALUES (?, ?, ?, datetime('now', ?))",
                (repo_id, path, task_id, f"+{ttl_seconds} seconds"),
            )
        return True
    except sqlite3.IntegrityError:
        return False


def release_lock(repo_id, path):
    with connect() as conn:
        conn.execute("DELETE FROM path_locks WHERE repo_id=? AND path=?", (repo_id, path))


# ---------- merge queue ----------

def enqueue_merge(task_id, repo_id, priority=0):
    with connect() as conn:
        conn.execute(
            "INSERT INTO merge_queue (task_id, repo_id, priority) VALUES (?, ?, ?)",
            (task_id, repo_id, priority),
        )
        conn.execute("UPDATE tasks SET status='in_queue' WHERE id=?", (task_id,))


def pop_next_merge(repo_id):
    """One merge worker per repo calls this. Highest priority first, then oldest."""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM merge_queue WHERE repo_id=? ORDER BY priority DESC, id ASC LIMIT 1",
            (repo_id,),
        ).fetchone()
        if row:
            conn.execute("DELETE FROM merge_queue WHERE id=?", (row["id"],))
        return row
