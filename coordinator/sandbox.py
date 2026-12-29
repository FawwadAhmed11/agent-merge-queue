import subprocess
from pathlib import Path
import os
import time 
JOB_TEMPLATE = Path("k8s/sandbox-job.yaml")

AGENTS_DIR = Path("agents").resolve()
IMAGE = "python:3.12-slim"
RUNTIME = os.environ.get("SANDBOX_RUNTIME")


def kubectl(*args, input=None):
    """Run kubectl, return (returncode, stdout+stderr).."""
    r = subprocess.run(["kubectl", *args], input=input, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr

def run_agent_k8s(task_id, wt: Path, scenario: str, path="", timeout=60):
    job = f"agent-{task_id}"

    manifest = JOB_TEMPLATE.read_text()
    for key, value in {
        "__JOB__": job,
        "__ROOT__": str(wt.parent.parent),
        "__TASK__": wt.name,
        "__AGENTS__": str(AGENTS_DIR),
        "__UID__": str(os.getuid()),
        "__SCENARIO__": scenario,
        "__PATH__": path,
        "__TIMEOUT__": str(timeout),
    }.items():
        manifest = manifest.replace(key, value)

    code, out = kubectl("apply", "-f", "-", input=manifest)
    if code != 0:
        return code, out

    # A finished Job can have several True conditions, e.g. "SuccessCriteriaMet Complete",
    # so check whether the word is IN the list, not whether it EQUALS it.
    start = time.monotonic()
    status = ""
    while "Complete" not in status.split() and "Failed" not in status.split():
        if time.monotonic() - start > timeout + 30:     # safety net only
            break
        time.sleep(1)
        _, status = kubectl("get", "job", job, "-o",
                            "jsonpath={.status.conditions[?(@.status=='True')].type}")

    _, logs = kubectl("logs", f"job/{job}")
    _, reason = kubectl("get", "job", job, "-o",
                        "jsonpath={.status.conditions[?(@.type=='Failed')].reason}")
    kubectl("delete", "job", job, "--wait=true")

    if "Complete" in status.split():
        return 0, logs
    if reason == "DeadlineExceeded" or "Failed" not in status.split():
        return -1, "timeout"
    return 1, logs




def run_agent(task_id, wt: Path, scenario: str, path="", timeout=60):
    if RUNTIME == "k8s":
        return run_agent_k8s(task_id, wt, scenario, path, timeout)
    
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