from coordinator.gitutil import git
import subprocess

PROTECTED = (".github/", "tests/", ".gitattributes", ".gitmodules")

def check(wt):
    """Return a list of problems with the agent's changes. Empty list = OK."""
    problems = []
    # --raw lists each changed file with its mode: ":100644 120000 abc def A\tpath"
    raw = git(wt, "diff", "--raw", "--no-renames", "main...HEAD")
    for line in raw.splitlines():
        meta, path = line.split("\t", 1)
        new_mode = meta.split()[1]
        if new_mode == "120000":
            problems.append(f"symlink: {path}")
        if new_mode == "160000":
            problems.append(f"submodule: {path}")
        if path.startswith(PROTECTED):
            problems.append(f"protected path: {path}")


        # Secrets: scan only the commits this branch added
    r = subprocess.run(
        ["gitleaks", "git", "--no-banner", "--log-opts=main..HEAD", str(wt)],
        capture_output=True, text=True)
    if r.returncode == 1:
        problems.append("secret detected")
    elif r.returncode != 0:
        problems.append(f"secret scan failed to run: {r.stderr.strip()[:200]}")
    return problems