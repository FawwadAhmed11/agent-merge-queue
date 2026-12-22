import subprocess

# Applied to EVERY git call: no hooks, fixed author.
SAFE = ["-c", "core.hooksPath=/dev/null",
        "-c", "user.name=agent", "-c", "user.email=agent@local"]

class GitError(Exception):
    pass

def git(repo, *args, check=True):
    cmd = ["git", "-C", str(repo), *SAFE, *args]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()
