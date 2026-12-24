from pathlib import Path
from coordinator.gitutil import git
import threading
GIT_LOCK = threading.Lock()
DEMO_REPO = Path("../demo-site").resolve()
WORKSPACES = Path("../workspaces").resolve()

def create_workspace(task_id) -> Path:
    with GIT_LOCK:
        wt = WORKSPACES / task_id
        git(DEMO_REPO, "worktree", "add", str(wt), "-b", f"agent/{task_id}", "main")
        return wt

def remove_workspace(task_id):
    with GIT_LOCK:
        target = WORKSPACES / task_id
        if not target.is_dir():
            print("task doesn't exist")
            return False 
        git(DEMO_REPO, "worktree", "remove", "--force", str(target))
        git(DEMO_REPO, "branch", "-D", f"agent/{task_id}")
        return True 

    
    
    
    
    

    # YOUR TURN: two git calls on DEMO_REPO
    # 1. remove the worktree folder:  worktree remove --force <path>
    # 2. delete the branch:           branch -D agent/<task_id>
    ...