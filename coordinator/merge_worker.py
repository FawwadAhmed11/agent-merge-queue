from coordinator.gitutil import git, GitError
from coordinator.workspace import DEMO_REPO
from coordinator import sandbox

def merge_task(task_id, wt):
    """Returns (ok, error_kind, detail)."""
    # 1. Rebase: replay the agent's commit on top of the latest main
    try:
        git(wt, "rebase", "main")
    except GitError as e:
        git(wt, "rebase", "--abort", check=False)   # undo the half-done rebase
        return False, "conflict", str(e)

    # 2. Re-test the combined code, inside the sandbox
    code, output = sandbox.run_agent(task_id, wt, "run_tests")
    if code != 0:
        return False, "test_fail", output

    # 3. Move main forward (refuses if main changed since the rebase)
    git(DEMO_REPO, "merge", "--ff-only", f"agent/{task_id}")
    return True, None, None