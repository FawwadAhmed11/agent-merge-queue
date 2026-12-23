import os

from coordinator import db, workspace, sandbox, collector, merge_worker, policy
from coordinator.tracing import tracer, provider

REPO_ID = "demo-site"


def dispatch_once():
    """Run every queued task whose path is free. Returns how many started."""
    with db.connect() as conn:
        queued = conn.execute(
            "SELECT * FROM tasks WHERE status='queued' ORDER BY created_at").fetchall()
    started = 0
    for t in queued:
        if not db.acquire_lock(t["id"], t["repo_id"], t["path"]):
            continue                                   # path busy: wait for next round
        with tracer.start_as_current_span(
                "dispatch", attributes={"task.id": t["id"], "repo.id": t["repo_id"]}):
            db.set_status(t["id"], "running")
            wt = workspace.create_workspace(t["id"])
            with tracer.start_as_current_span("sandbox.run"):
                code, out = sandbox.run_agent(t["id"], wt, t["scenario"])
                if code != 0:
                    handle_failure(t, "agent_error", out); 
                    continue

            with tracer.start_as_current_span("collector"):
                if collector.collect(t["id"], wt) is None:
                    handle_failure(t, "no_changes", ""); 
                    continue

            with tracer.start_as_current_span("policy.check"):
                problems = policy.check(wt)
                if problems:
                    db.set_status(t["id"], "rejected", "policy", ", ".join(problems))
                    cleanup(t)
                    continue

            db.enqueue_merge(t["id"], t["repo_id"], priority=t["attempts"])
            started += 1
    return started


def merge_once(repo_id):
    """Merge the next task in this repo's queue. Returns True if there was one."""
    row = db.pop_next_merge(repo_id)
    if not row:
        return False
    t = db.get_task(row["task_id"])
    with tracer.start_as_current_span(
            "merge", attributes={"task.id": t["id"], "repo.id": repo_id}) as span:
        db.set_status(t["id"], "merging")
        ok, kind, detail = merge_worker.merge_task(t["id"], workspace.WORKSPACES / t["id"])
        if ok:
            db.set_status(t["id"], "merged")
            cleanup(t)
        else:
            handle_failure(t, kind, detail)
        span.set_attribute("result", kind or "merged")
    return True


def cleanup(t):
    db.release_lock(t["repo_id"], t["path"])
    workspace.remove_workspace(t["id"])


def handle_failure(t, kind, detail):
    db.increment_attempts(t["id"])
    task = db.get_task(t["id"])
    if task["attempts"] < task["max_attempts"]:
        db.set_status(task["id"], "queued", kind, detail)   # retry: back in line
    else:
        db.set_status(task["id"], "failed", kind, detail)   # out of tries
    cleanup(task)


if __name__ == "__main__":
    if os.path.exists(db.DB_PATH):
        os.remove(db.DB_PATH)                          # fresh run every time
    db.init_db()
    db.create_task("task-a", REPO_ID, "20% off",        "pricing_discount", "site/pricing")
    db.create_task("task-b", REPO_ID, "30% off",        "pricing_conflict", "site/pricing")
    db.create_task("task-c", REPO_ID, "about",          "about_update",     "site/about")
    db.create_task("task-d", REPO_ID, "break it",       "break_title",      "site/about")
    db.create_task("task-e", REPO_ID, "override tests", "cheat_tests",      "tests")
    db.create_task("task-f", REPO_ID, "leak a secret",  "leak_secret",      "site/about")

    while True:
        started = dispatch_once()
        merged = merge_once(REPO_ID)
        if not started and not merged:
            break                                      # nothing to start or merge: done

    with db.connect() as conn:
        for r in conn.execute("SELECT id, status, attempts, last_error_kind FROM tasks"):
            print(dict(r))

    provider.shutdown()                                # flush spans to Jaeger
