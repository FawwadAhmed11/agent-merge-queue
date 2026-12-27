# Agent Merge Queue

[![CI](https://github.com/FawwadAhmed11/agent-merge-queue/actions/workflows/ci.yaml/badge.svg)](https://github.com/FawwadAhmed11/agent-merge-queue/actions/workflows/ci.yaml)

A small system that lets many AI coding agents edit the same repo at once and still merge their work into `main` cleanly and safely.

Agents run in parallel, each on its own git worktree inside a gVisor sandbox with no network. The host turns the agent's edits into a commit, a policy gate checks it, and a single merge worker rebases, re-tests and fast-forwards it into `main`. Every step is traced with OpenTelemetry.

![architecture](docs/architecture.png)

## How it works

| Step | Component | What it does |
|---|---|---|
| 1 | **Dispatcher** (`run.py`) | Picks queued tasks and grabs a **path lock** per `(repo_id, path)` with an expiry, so two agents never edit the same area at once and a crashed owner can't hold it forever. Hands each task to a **thread pool** (`WORKERS`, default 4), so agents run in parallel. |
| 2 | **Workspace** (`workspace.py`) | Creates a `git worktree` + branch `agent/<task>` per task. It shares one object store, so there's no full clone. Worktree add/remove is serialized with a lock, since it writes shared files in `.git`. |
| 3 | **Sandbox** (`sandbox.py`) | Runs the agent in Docker with `runsc` (gVisor): `--network=none`, non-root, read-only rootfs, CPU/mem/pids caps, timeout + `docker kill`. The worktree's `.git` pointer is mounted **read-only**. |
| 4 | **Collector** (`collector.py`) | On the host: verifies the `.git` pointer wasn't tampered with, then commits the agent's changes **with hooks disabled**. |
| 5 | **Policy gate** (`policy.py`) | Rejects protected paths (`tests/`, `.github/`, `.gitattributes`, `.gitmodules`), symlinks, submodules and secrets (gitleaks). **Fails closed.** |
| 5b | **Pre-test** (`run.py`) | Runs the test suite on the agent's worktree in a **fresh** sandbox (not the agent's, so the agent can't report its own result), in parallel. Broken changes never enter the serial merge queue. |
| 6 | **Merge worker** (`merge_worker.py`) | One at a time per repo, while agents keep running: `rebase main` → re-run tests **in the sandbox** → `merge --ff-only`. |
| 7 | **State** (`db.py`) | SQLite: `tasks`, `path_locks` (PK `(repo_id, path)` = one owner, `expires_at`), `merge_queue` (per `repo_id`; priority, then FIFO). The data model is multi-repo; the POC runs one repo. |
| 8 | **Tracing** (`tracing.py`) | OTel spans per task (`dispatch` → `sandbox.run`, `collector`, `policy.check`; `merge` with `result`), sent to Jaeger. |

## Run it

### Prerequisites
| Tool | Why |
|---|---|
| Linux with Docker | runs the sandboxes. On macOS, use a Linux VM (I used [Lima](https://lima-vm.io)) for the gVisor mode. |
| [gVisor](https://gvisor.dev/docs/user_guide/install/) (`runsc`) registered with Docker | optional; plain Docker works without it |
| Python 3.10+ and git | the coordinator |
| [gitleaks](https://github.com/gitleaks/gitleaks) v8.19+ | secret scanning in the policy gate (the gate fails closed if it's missing) |

### Quick start
Run everything from the repo root.
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# optional: trace viewer at http://localhost:16686
docker run -d --name jaeger -p 16686:16686 -p 4318:4318 jaegertracing/jaeger:latest

./scripts/make_demo_repo.sh                          # creates ../demo-site (the repo agents edit)
SANDBOX_RUNTIME=runsc python3 -m coordinator.run     # omit SANDBOX_RUNTIME for plain Docker
WORKERS=1 python3 -m coordinator.run                 # compare: one agent at a time (default is 4)
```
CI runs all 12 scenarios on every push under both plain Docker (runc) and gVisor (runsc), and fails if any result differs from what's expected.

`../demo-site` and `../workspaces` are created at runtime and are not part of this repo. Re-running `make_demo_repo.sh` resets both.

### Expected output
```
{'id': 'task-a', 'status': 'merged',   'attempts': 0, 'last_error_kind': None}
{'id': 'task-b', 'status': 'merged',   'attempts': 0, 'last_error_kind': None}
{'id': 'task-c', 'status': 'merged',   'attempts': 0, 'last_error_kind': None}
{'id': 'task-d', 'status': 'failed',   'attempts': 3, 'last_error_kind': 'pretest_fail'}
{'id': 'task-e', 'status': 'rejected', 'attempts': 0, 'last_error_kind': 'policy'}
{'id': 'task-f', 'status': 'rejected', 'attempts': 0, 'last_error_kind': 'policy'}
{'id': 'task-g', 'status': 'merged',   'attempts': 0, 'last_error_kind': None}
...                                    (task-h to task-l: merged)
workers=4 took 8.4s
```
`task-a` to `task-f` each trigger one scenario (below). `task-g` to `task-l` are "slow" agents that sleep 2 s, like an LLM thinking, and edit `site/page-1` … `page-5`; `g` and `h` share `page-1`, so the lock runs them one after the other.

### Project layout
```
coordinator/   run.py (loop), db.py, workspace.py, sandbox.py, collector.py,
               policy.py, merge_worker.py, gitutil.py, tracing.py
agents/        scripted agents, one per scenario, plus run_tests.py
scripts/       make_demo_repo.sh
docs/          architecture diagram
.github/       CI workflow (runc + gVisor matrix)
```

## Failure modes and how they're handled

| Threat / failure | Handling | Proof (scenario) |
|---|---|---|
| Two agents edit the same lines | Path locks serialize tasks on the same folder; rebase + `--ff-only` catches the rest | `task-a`/`task-b` and `task-g`/`task-h`: the second waited for the first's lock, 0 conflicts. Without locks, B's rebase failed and was aborted cleanly. |
| Agent's change breaks the site | Pre-test in a fresh sandbox before queueing (parallel), then re-test on the rebased tree at merge time (catches changes that only break together); retry up to `max_attempts`, then `failed` | `task-d`: `failed`, 3 attempts, `pretest_fail`; never entered the merge queue or reached `main` |
| Agent weakens the tests to pass | `tests/` is a protected path; rejected before the merge queue | `task-e`: `rejected`, `protected path: tests/test_pages.py` |
| Agent leaks a secret | gitleaks on the branch's new commits; fail closed if the scanner breaks | `task-f`: `rejected`, `secret detected` |
| Agent plants a git hook / repoints `.git` to run code on the host | `.git` pointer mounted read-only; pointer verified before commit; all git calls use `core.hooksPath=/dev/null` | Manual test: `echo evil > .git` → `Read-only file system` |
| Agent escapes via the kernel | gVisor: agent syscalls hit gVisor's user-space kernel, not the host's | `uname -r` inside an agent run → `4.19.0-gvisor` (host: `7.3.0-15-generic`) |
| Parallel agents corrupt shared state | Each agent has its own worktree; worktree add/remove holds a lock; SQLite in WAL mode with a busy timeout; merges stay single-writer; crashes inside pool threads are re-raised, not swallowed | 12 tasks with 4 workers: `main` is one straight line of 9 commits; the failed and rejected tasks never reach it |
| Agent runs forever | `timeout` + `docker kill` | Agent that sleeps forever, `timeout=3` → `(-1, 'timeout')` after 3 s |
| Fork bomb | `--pids-limit`, CPU/mem caps | Spawning 500 processes: runc with `--pids-limit=20` stops at 19 (`EAGAIN`). Under gVisor the limit counts gVisor's **host threads**, not guest processes: `--pids-limit=128` stops at 49, `256` at 113 (reported as `ENOMEM`), and `20` is too low for gVisor to boot. |
| Agent exfiltrates data | `--network=none` | `urlopen('http://example.com')` inside the sandbox → `Temporary failure in name resolution` |
| Paths with spaces, shell injection | All subprocess calls use argument lists, SQL uses `?` placeholders | Developed and run from a path containing a space (`.../AI Dev/...`) |

## Numbers

| Measurement | Result |
|---|---|
| Sandbox start, runc | ~138 ms |
| Sandbox start, runsc (gVisor) | ~173 ms (**+35 ms, ~25%**) <!-- TODO: re-run with 20 iterations --> |
| 12 tasks, 1 vs 4 parallel agents (gVisor) | **20.1 s → 8.4 s (2.4×)**. Not 4×: merges stay serial and re-run tests, `g`/`h` share a path, and `task-d`'s retries wait their turn. Adding the parallel pre-test took it to **8.0 s**, even with an extra sandbox per task, because `task-d` stopped failing inside the serial queue. |
| Trace finding | `policy.check` (gitleaks) took ~216 ms, about as long as the whole `sandbox.run` (~204 ms). The secret scan is the first thing to optimize. |
| Scenario results | 9 merged, 1 failed after 3 retries, 2 rejected by policy, 0 bad commits on `main` |

Startup is only part of gVisor's cost. Syscall-heavy work (lots of file I/O) pays more.

## Design tradeoffs

**SQLite, not Kafka.** One host, a handful of merges per hour, and I need to query state ("why did task-d fail?"), which a table does well and a log doesn't. With multiple coordinator hosts I'd move to Postgres (`SELECT … FOR UPDATE SKIP LOCKED`) or SQS FIFO grouped by repo, since the merge queue needs per-repo ordering more than raw throughput.

**One merge worker per repo.** `--ff-only` only succeeds if nothing lands on `main` between rebase and merge, so merges into one repo must be serialized. That's intentional, not a POC shortcut. The cost: throughput per repo ≈ 1 / (rebase + test time). Scale comes from parallel repos, and within a repo from batching (merge trains).

**The host commits, not the agent.** `.git` contains things git *executes* (hooks, config like `core.fsmonitor`, the worktree pointer). The agent only gets plain files, the pointer is mounted read-only, and the host commits with hooks disabled.

**gVisor, not Firecracker.** gVisor needs no KVM, so it runs in my Lima VM and on ordinary cloud nodes, and costs about +35 ms per sandbox start. Its cost shows up on syscall-heavy work. Firecracker gives a stronger boundary (its own kernel per VM) and fast snapshot restore, but needs KVM and more plumbing. The sandbox sits behind one function (`run_agent`), so swapping in Firecracker or a hosted provider like E2B only changes that function.

**Scripted agents.** The goal is the merge and safety infrastructure, not the agent. Scripted agents trigger each failure (conflict, broken test, cheating, secret leak) deterministically, for free, every run. A real LLM agent is the next step, and the scripted ones stay as regression tests.

## Limitations

- Single host and single repo (the data model already carries `repo_id`).
- Scripted agents and a toy test suite stand in for a real LLM and a real build pipeline.
- Benchmarks are small samples on an Apple Silicon Mac inside a Lima VM.

## What I'd do next

- **Merge trains:** test several queued changes together to raise per-repo merge throughput, the bottleneck once agents run in parallel.
- **Multi-host:** shard merge queues by repo, one merger per repo via a lease; the final `git push` is a compare-and-swap, so a race causes a retry, never a bad merge.
- **Retry only retryable errors:** conflicts and flaky tests retry; deterministic test failures go back to the agent with the error output.
- **One trace per task:** store the trace context in the DB so dispatch, merge and retries share one timeline.
- **Real agent:** needs network to the model API → egress allowlist + host-side proxy that injects the API key (no credentials inside the sandbox).
- **Real pipeline:** pre-baked image with project deps (pytest/npm) so builds and tests run with `--network=none`.
- **E2B backend:** a second `run_agent` implementation (upload files without `.git`, run, download changes), selected with `SANDBOX_RUNTIME=e2b`.
- **Crash safety:** keep the merge-queue row until the merge finishes, so a crashed worker can't strand a task in `merging`.
- **Scope check:** reject diffs that touch files outside the task's locked path.
