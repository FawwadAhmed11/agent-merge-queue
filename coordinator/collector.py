from pathlib import Path
from coordinator.gitutil import git

def collect(task_id, wt: Path):
    """Commit the agent's changes. Returns the commit id, or None if nothing changed."""
    # 1. Safety check: the .git pointer must still point at this task's drawer
    pointer = (wt / ".git").read_text().strip()
    if not pointer.endswith(f"worktrees/{task_id}"):
        raise RuntimeError(f"{task_id}: .git pointer tampered: {pointer}")

    # 2. YOUR TURN: if the agent changed nothing, return None
    #    Hint: git(wt, "status", "--porcelain") returns "" when there are no changes
    changes = git(wt, "status", "--porcelain")
    if not changes:
        return None 
    
    # 3. Save the work
    git(wt, "add", "-A")
    git(wt, "commit", "-m", f"{task_id}: agent changes")
    return git(wt, "rev-parse", "HEAD")      # the new commit's id