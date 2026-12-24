import subprocess
from pathlib import Path
import os

AGENTS_DIR = Path("agents").resolve()
IMAGE = "python:3.12-slim"
RUNTIME = os.environ.get("SANDBOX_RUNTIME")

def run_agent(task_id, wt: Path, scenario: str, path="", timeout=60):
    name = f"agent-{task_id}"
    cmd = ["docker", "run", "--rm", "--name", name,
           "--network=none", "--user", f"{os.getuid()}:{os.getgid()}",
           "--memory=256m", "--cpus=0.5", "--pids-limit=128",
           "--read-only", "--tmpfs", "/tmp",
           "-v", f"{wt}:/workspace",
           "-v", f"{wt}/.git:/workspace/.git:ro",
           "-v", f"{AGENTS_DIR}:/agents:ro",
           "-e", f"TASK_PATH={path}",          # tells the agent which folder it owns
           "-w", "/workspace"]

    if RUNTIME:
        cmd += ["--runtime", RUNTIME]
    cmd += [IMAGE, "python", f"/agents/{scenario}.py"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "kill", name], capture_output=True)
        return -1, "timeout"