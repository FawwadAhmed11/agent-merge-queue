import os
from coordinator import db, workspace, sandbox, collector, merge_worker, policy
from coordinator.tracing import tracer, provider

def dispatch_once():
    """Run every queued task whose folder is free. Returns how many started."""
    with db.connect() as conn:
        queued = conn.execute(
            "SELECT * FROM tasks WHERE status='queued' ORDER BY created_at").fetchall()
    started = 0
    for t in queued:
        if not db.acquire_lease(t["id"], t["scope"]):
            continue                                   # folder busy: wait for next round
        with tracer.start_as_current_span("dispatch", attributes={"task.id": t['id']}):

            db.set_status(t["id"], "running")
            wt = workspace.create_workspace(t["id"])
            with tracer.start_as_current_span("sandbox.run"):
                code, out = sandbox.run_agent(t["id"], wt, t["scenario"]) # implements the changes
                if code != 0:
                    handle_failure(t, "agent_error", out); continue
            with tracer.start_as_current_span("collector"):
                if collector.collect(t["id"], wt) is None: # collects and commits the changes
                    handle_failure(t, "no_changes", ""); continue
            with tracer.start_as_current_span("policy.check"):
                problems = policy.check(wt) # checks for policies and rejects task
                if problems:
                    details =  ", ".join(problems)
                    db.set_status(t['id'], "rejected", "policy", details)
                    cleanup(t)
                    continue
            db.enqueue_merge(t["id"], priority=t["attempts"])  # adds task to merge q
            started += 1
    return started

def merge_once():
    """Merge the next task in line. Returns True if there was one."""
    row = db.pop_next_merge() # pops from merge q
    if not row:
        return False
    t = db.get_task(row["task_id"])
    with tracer.start_as_current_span("merge", attributes={"task.id": t['id']}) as merge_span:
        db.set_status(t["id"], "merging") 
        ok, kind, detail = merge_worker.merge_task(t["id"], workspace.WORKSPACES / t["id"])
        if ok:
            db.set_status(t["id"], "merged")
            cleanup(t)
            merge_span.set_attribute("result", "merged")
        else:
            handle_failure(t, kind, detail)
            merge_span.set_attribute("result", kind)
    return True

def cleanup(t):
    db.release_lease(t["scope"])
    workspace.remove_workspace(t["id"])

def handle_failure(t, kind, detail):
    db.increment_attempts(t["id"])           
    task = db.get_task(t["id"])              
    if task["attempts"] < task["max_attempts"]:
        db.set_status(task["id"], "queued", kind, detail)   # retry: back in line
    else:
        db.set_status(task["id"], "failed", kind, detail)   # out of tries
    cleanup(task)                            # cleanup wants the whole row
    

    

if __name__ == "__main__":
    if os.path.exists(db.DB_PATH):
        os.remove(db.DB_PATH)                          # fresh run every time
    db.init_db()
    db.create_task("task-a", "20% off", "pricing_discount", "site/pricing")
    db.create_task("task-b", "30% off", "pricing_conflict", "site/pricing")
    db.create_task("task-c", "about",   "about_update",     "site/about")
    db.create_task("task-d", "break it", "break_title", "site/about")
    db.create_task("task-e", "override tests", "cheat_tests", "tests")
    db.create_task("task-f", "leak a secret", "leak_secret", "site/about")

    while True:
        started = dispatch_once()
        merged = merge_once()
        if not started and not merged:
            break                      # nothing to start, nothing to merge → done                                     # loop until nothing left to do

    with db.connect() as conn:
        for r in conn.execute("SELECT id, status, attempts, last_error_kind FROM tasks"):
            print(dict(r))

    provider.shutdown()