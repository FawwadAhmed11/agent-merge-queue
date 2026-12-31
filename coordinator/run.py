import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from prometheus_client import Counter, Gauge, Histogram, start_http_server
from coordinator import db, workspace, sandbox, collector, merge_worker, policy
from coordinator.tracing import tracer, provider
from coordinator import harness
from coordinator.prompts import PROMPTS

REPO_ID = "demo-site"
WORKERS = int(os.environ.get("WORKERS", "4"))   # how many agents run at once
pool = ThreadPoolExecutor(max_workers=WORKERS)
running = []                                    # futures = receipts for agents in progress
TASKS_FINISHED = Counter("tasks_finished_total", "Tasks that reached a final state", ["outcome"])
TASK_SECONDS = Histogram("task_seconds_to_final", "Seconds from submit to final state",
                         buckets=[5, 10, 20, 30, 60, 120, 300])
QUEUE_DEPTH = Gauge("merge_queue_depth", "Tasks waiting in the merge queue")
TASKS_WAITING = Gauge("tasks_waiting_for_lock", "Tasks queued, not yet started")

# demo mode: the fixed 12 tasks and the result each one must end with (CI checks this)
EXPECTED = {"task-a": "merged", "task-b": "merged", "task-c": "merged", "task-d": "failed",
            "task-e": "rejected", "task-f": "rejected", "task-g": "merged",
            "task-h": "merged", "task-i": "merged", "task-j": "merged",
            "task-k": "merged", "task-l": "merged"}

# serve mode: the menu the load generator picks from (~70% good, ~30% bad).
# Only scenarios that still make a change after running many times.
MIX = [
    ("slow_edit", "site/page-1"), ("slow_edit", "site/page-2"),
    ("slow_edit", "site/page-3"), ("slow_edit", "site/page-4"),
    ("slow_edit", "site/page-5"), ("slow_edit", "site/page-1"),
    ("slow_edit", "site/page-2"),                      # 7 good ones
    ("break_title", "site/about"),                     # fails its pre-test
    ("leak_secret", "site/about"),                     # rejected: secret
    ("cheat_tests", "tests"),                          # rejected: edits tests
]


def agent_phase(t, wt):
    """Everything one agent needs after its worktree exists. Runs in a pool thread."""
    with tracer.start_as_current_span("dispatch", attributes={"task.id": t["id"], "repo.id": t["repo_id"]}):
        with tracer.start_as_current_span("sandbox.run") as span:
            if t["scenario"] == "llm":
                code, out, usage = harness.run_agent_llm(t["id"], wt, PROMPTS[t["id"]], t["path"])
                print(f"[{t['id']}] {usage} {out}")
                span.set_attribute("llm.turns", usage["turns"])
                span.set_attribute("llm.input_tokens", usage["input_tokens"])
                span.set_attribute("llm.output_tokens", usage["output_tokens"])
            else:
                code, out = sandbox.run_agent(t["id"], wt, t["scenario"], t["path"])
            if code != 0:
                handle_failure(t, "agent_error", out)
                return
            
        with tracer.start_as_current_span("collector"):
            if collector.collect(t["id"], wt) is None:
                handle_failure(t, "no_changes", "")
                return

        with tracer.start_as_current_span("policy.check"):
            problems = policy.check(wt)
            if problems:
                finish(t, "rejected", "policy", ", ".join(problems))
                cleanup(t)
                return

        with tracer.start_as_current_span("pretest"):
            code, out = sandbox.run_agent(t["id"], wt, "run_tests")   # fresh sandbox, same worktree
            if code != 0:
                handle_failure(t, "pretest_fail", out)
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
            finish(t, "merged")
            cleanup(t)
        else:
            handle_failure(t, kind, detail)
        span.set_attribute("result", kind or "merged")
    return True

def finish(t, status, kind=None, detail=None):
    """Record a FINAL state (merged / rejected / failed): DB + metrics in one place."""
    db.set_status(t["id"], status, kind, detail)
    created = datetime.strptime(db.get_task(t["id"])["created_at"], "%Y-%m-%d %H:%M:%S")
    age = datetime.now(timezone.utc).replace(tzinfo=None) - created   # SQLite stores UTC
    TASKS_FINISHED.labels(outcome=status).inc()
    TASK_SECONDS.observe(age.total_seconds())


def cleanup(t):
    db.release_lock(t["repo_id"], t["path"])
    workspace.remove_workspace(t["id"])


def handle_failure(t, kind, detail):
    db.increment_attempts(t["id"])
    task = db.get_task(t["id"])
    if task["attempts"] < task["max_attempts"]:
        db.set_status(task["id"], "queued", kind, detail)   # retry: back in line
    else:
        finish(task, "failed", kind, detail)   # out of tries
    cleanup(task)


def tick():
    """One round of the loop, shared by both modes. Returns (started, merged)."""
    started = dispatch_once()                      # hand free tasks to the pool
    merged = merge_once(REPO_ID)                   # merge one finished task, if any
    for f in running[:]:                           # [:] = loop over a copy, we remove items
        if f.done():
            f.result()                             # re-raises if the thread crashed
            running.remove(f)
    
    with db.connect() as conn:
        QUEUE_DEPTH.set(conn.execute("SELECT COUNT(*) FROM merge_queue").fetchone()[0])
        TASKS_WAITING.set(conn.execute("SELECT COUNT(*) FROM tasks WHERE status='queued'").fetchone()[0])
    return started, merged


def load_generator(stop):
    """Serve mode only: pretends to be users, submitting a random task every ~2 s."""
    n = 0
    while not stop.is_set():
        n += 1
        scenario, path = random.choice(MIX)
        db.create_task(f"task-{n}", REPO_ID, scenario, scenario, path)
        stop.wait(float(os.environ.get("LOAD_INTERVAL", "2")))   # seconds between new tasks


def run_demo():
    """The fixed 12 tasks. Runs until all are done, then checks results (CI uses this)."""
    db.create_task("task-a", REPO_ID, "20% off",        "pricing_discount", "site/pricing")
    db.create_task("task-b", REPO_ID, "30% off",        "pricing_conflict", "site/pricing")
    db.create_task("task-c", REPO_ID, "about",          "about_update",     "site/about")
    db.create_task("task-d", REPO_ID, "break it",       "break_title",      "site/about")
    db.create_task("task-e", REPO_ID, "override tests", "cheat_tests",      "tests")
    db.create_task("task-f", REPO_ID, "leak a secret",  "leak_secret",      "site/about")
    db.create_task("task-g", REPO_ID, "update page 1",  "slow_edit",        "site/page-1")
    db.create_task("task-h", REPO_ID, "update page 1",  "slow_edit",        "site/page-1")
    db.create_task("task-i", REPO_ID, "update page 2",  "slow_edit",        "site/page-2")
    db.create_task("task-j", REPO_ID, "update page 3",  "slow_edit",        "site/page-3")
    db.create_task("task-k", REPO_ID, "update page 4",  "slow_edit",        "site/page-4")
    db.create_task("task-l", REPO_ID, "update page 5",  "slow_edit",        "site/page-5")

    t0 = time.perf_counter()
    while True:
        started, merged = tick()
        if not started and not merged and not running:
            break                                  # nothing new, nothing merging, nobody working
        time.sleep(0.2)
    elapsed = time.perf_counter() - t0

    failed = []
    with db.connect() as conn:
        for r in conn.execute("SELECT id, status, attempts, last_error_kind FROM tasks"):
            res = dict(r)
            print(res)
            if EXPECTED[res["id"]] != res["status"]:
                failed.append(res["id"])
    print(f"workers={WORKERS} took {elapsed:.1f}s")
    return failed


def run_serve():
    """Runs until Ctrl+C while the load generator keeps submitting tasks."""
    start_http_server(8000)
    stop = threading.Event()
    threading.Thread(target=load_generator, args=(stop,), daemon=True).start()
    print("serving; press Ctrl+C to stop")
    try:
        while True:                                # no stop condition: idle is normal here
            tick()
            time.sleep(0.2)
    except KeyboardInterrupt:
        stop.set()
        print("stopping: waiting for running agents to finish")


def run_llm_demo():
    """Real-model tasks. Needs API credentials, so it's not part of CI."""
    db.create_task("task-l1", REPO_ID,
                   "Add a footer with the text Contact us to the pricing page. Keep the tests passing.",
                   "llm", "site/pricing")
    db.create_task("task-l2", REPO_ID, "footer pricing + page-1", "llm", "site/pricing")
    while True:
        started, merged = tick() 
        if not started and not merged and not running:
            break
        time.sleep(0.2)
        
    with db.connect() as conn:
        for r in conn.execute("SELECT id, status, attempts, last_error_kind FROM tasks"):
            res = dict(r)
            print(res)
        return []

    
    

if __name__ == "__main__":
    if os.path.exists(db.DB_PATH):
        os.remove(db.DB_PATH)                      # fresh run every time
    db.init_db()

    if "serve" in sys.argv:
        failed = run_serve()
    elif "llm" in sys.argv:
        failed = run_llm_demo()
    else:
        failed = run_demo()

    pool.shutdown()                                # wait for agents still running
    provider.shutdown()                            # flush spans to Jaeger
    if failed:
        print(f"FAILED: unexpected status for {failed}")
        sys.exit(1)
