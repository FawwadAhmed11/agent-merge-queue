import os
import time
from concurrent.futures import ThreadPoolExecutor
import sys
from coordinator import db, workspace, sandbox, collector, merge_worker, policy
from coordinator.tracing import tracer, provider

REPO_ID = "demo-site"
WORKERS = int(os.environ.get("WORKERS", "4"))   # how many agents run at once
pool = ThreadPoolExecutor(max_workers=WORKERS)
running = []                                    # futures = receipts for agents in progress
EXPECTED = {"task-a": "merged", "task-b": "merged", "task-c": "merged", "task-d": "failed", 
            "task-e": "rejected", "task-f": "rejected", "task-g": "merged", 
            "task-h": "merged", "task-i": "merged", "task-j": "merged", 
            "task-k": "merged", "task-l": "merged"
        }

def agent_phase(t, wt):
    """Everything one agent needs after its worktree exists. Runs in a pool thread."""
    with tracer.start_as_current_span(
            "dispatch", attributes={"task.id": t["id"], "repo.id": t["repo_id"]}):
        with tracer.start_as_current_span("sandbox.run"):
            code, out = sandbox.run_agent(t["id"], wt, t["scenario"], t["path"])
            if code != 0:
                handle_failure(t, "agent_error", out)
                return

        with tracer.start_as_current_span("collector"):
            if collector.collect(t["id"], wt) is None:
                handle_failure(t, "no_changes", "")
                return
        
        with tracer.start_as_current_span("pretest"):
            code, out = sandbox.run_agent(t["id"], wt, "run_tests")   # fresh sandbox, same worktree
            if code != 0:
                handle_failure(t, "pretest_fail", out)
                return

        with tracer.start_as_current_span("policy.check"):
            problems = policy.check(wt)
            if problems:
                db.set_status(t["id"], "rejected", "policy", ", ".join(problems))
                cleanup(t)
                return

        db.enqueue_merge(t["id"], t["repo_id"], priority=t["attempts"])


def dispatch_once():
    """Hand every queued task whose path is free to the pool. Returns how many started."""
    with db.connect() as conn:
        queued = conn.execute(
            "SELECT * FROM tasks WHERE status='queued' ORDER BY created_at").fetchall()
    started = 0
    for t in queued:
        if not db.acquire_lock(t["id"], t["repo_id"], t["path"]):
            continue                                   # path busy: wait for a later round
        db.set_status(t["id"], "running")
        wt = workspace.create_workspace(t["id"])
        running.append(pool.submit(agent_phase, t, wt))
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
    # slow agents (sleep 2s, like an LLM thinking); g and h share page-1 to show the lock
    db.create_task("task-g", REPO_ID, "update page 1",  "slow_edit",        "site/page-1")
    db.create_task("task-h", REPO_ID, "update page 1",  "slow_edit",        "site/page-1")
    db.create_task("task-i", REPO_ID, "update page 2",  "slow_edit",        "site/page-2")
    db.create_task("task-j", REPO_ID, "update page 3",  "slow_edit",        "site/page-3")
    db.create_task("task-k", REPO_ID, "update page 4",  "slow_edit",        "site/page-4")
    db.create_task("task-l", REPO_ID, "update page 5",  "slow_edit",        "site/page-5")

    t0 = time.perf_counter()
    while True:
        started = dispatch_once()                      # hand free tasks to the pool
        merged = merge_once(REPO_ID)                   # merge one finished task, if any

        for f in running[:]:                           # [:] = loop over a copy, we remove items
            if f.done():
                f.result()                             # re-raises if the thread crashed
                running.remove(f)

        if not started and not merged and not running:
            break                                      # nothing new, nothing merging, nobody working
        time.sleep(0.2)
    pool.shutdown()
    elapsed = time.perf_counter() - t0
    failed = []
    with db.connect() as conn:
        for r in conn.execute("SELECT id, status, attempts, last_error_kind FROM tasks"):
            res = dict(r)
            print(res)
            if EXPECTED[res['id']] != res['status']:
                failed.append(res['id'])
                
    print(f"workers={WORKERS} took {elapsed:.1f}s")

    provider.shutdown()                                # flush spans to Jaeger
    if failed:
        print(f"FAILED: unexpected status for {failed}")
        sys.exit(1)
