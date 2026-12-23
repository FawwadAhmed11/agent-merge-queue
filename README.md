# Parallel Agent Git Coordinator

A small system that lets many AI coding agents edit the same repo at once and still merge their work into `main` cleanly and safely.

Each agent works on its own git worktree inside a gVisor sandbox with no network. The host turns the agent's edits into a commit, a policy gate checks it, and a single merge worker rebases, re-tests and fast-forwards it into `main`. Every step is traced with OpenTelemetry.

![architecture](docs/architecture.png)

## How it works

| Step | Component | What it does |
|---|---|---|
| 1 | **Dispatcher** (`run.py`) | Picks queued tasks and grabs a **path lock** per `(repo_id, path)` with an expiry, so two agents never edit the same area at once and a crashed owner can't hold it forever. |
| 2 | **Workspace** (`workspace.py`) | Creates a `git worktree` + branch `agent/<task>` per task. It shares one object store, so there's no full clone. |
| 3 | **Sandbox** (`sandbox.py`) | Runs the agent in Docker with `runsc` (gVisor): `--network=none`, non-root, read-only rootfs, CPU/mem/pids caps, timeout + `docker kill`. The worktree's `.git` pointer is mounted **read-only**. |
| 4 | **Collector** (`collector.py`) | On the host: verifies the `.git` pointer wasn't tampered with, then commits the agent's changes **with hooks disabled**. |
| 5 | **Policy gate** (`policy.py`) | Rejects protected paths (`tests/`, `.github/`, `.gitattributes`, `.gitmodules`), symlinks, submodules and secrets (gitleaks). **Fails closed.** |
| 6 | **Merge worker** (`merge_worker.py`) | One at a time: `rebase main` → re-run tests **in the sandbox** → `merge --ff-only`. |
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
```
`../demo-site` and `../workspaces` are created at runtime and are not part of this repo. Re-running `make_demo_repo.sh` resets both.

### Expected output
```
{'id': 'task-a', 'status': 'merged',   'attempts': 0, 'last_error_kind': None}
{'id': 'task-b', 'status': 'merged',   'attempts': 0, 'last_error_kind': None}
{'id': 'task-c', 'status': 'merged',   'attempts': 0, 'last_error_kind': None}
{'id': 'task-d', 'status': 'failed',   'attempts': 3, 'last_error_kind': 'test_fail'}
{'id': 'task-e', 'status': 'rejected', 'attempts': 0, 'last_error_kind': 'policy'}
{'id': 'task-f', 'status': 'rejected', 'attempts': 0, 'last_error_kind': 'policy'}
```

### Project layout
```
coordinator/   run.py (loop), db.py, workspace.py, sandbox.py, collector.py,
               policy.py, merge_worker.py, gitutil.py, tracing.py
agents/        scripted agents, one per scenario, plus run_tests.py
scripts/       make_demo_repo.sh
docs/          architecture diagram
```

## Failure modes and how they're handled

| Threat / failure | Handling | Proof (scenario) |
|---|---|---|
| Two agents edit the same lines | Path locks serialize tasks on the same folder; rebase + `--ff-only` catches the rest | `task-a`/`task-b`: B waited for A's lock, 0 conflicts. Without locks, B's rebase failed and was aborted cleanly. |
| Agent's change breaks the site | Re-test on the rebased tree, inside the sandbox; retry up to `max_attempts`, then `failed` | `task-d`: `failed`, 3 attempts, `test_fail`; never reached `main` |
| Agent weakens the tests to pass | `tests/` is a protected path; rejected before the merge queue | `task-e`: `rejected`, `protected path: tests/test_pages.py` |
| Agent leaks a secret | gitleaks on the branch's new commits; fail closed if the scanner breaks | `task-f`: `rejected`, `secret detected` |
| Agent plants a git hook / repoints `.git` to run code on the host | `.git` pointer mounted read-only; pointer verified before commit; all git calls use `core.hooksPath=/dev/null` | Manual test: `echo evil > .git` → `Read-only file system` |
| Agent escapes via the kernel | gVisor: agent syscalls hit gVisor's user-space kernel, not the host's | `uname -r` inside an agent run → `4.19.0-gvisor` (host: `7.3.0-15-generic`) |
| Agent runs forever / fork bomb | `timeout` + `docker kill`, `--pids-limit`, CPU/mem caps | — |
| Agent exfiltrates data | `--network=none` | — |
| Paths with spaces, shell injection | All subprocess calls use argument lists, SQL uses `?` placeholders | — |

## Numbers

| Measurement | Result |
|---|---|
| Sandbox start, runc | ~138 ms |
| Sandbox start, runsc (gVisor) | ~173 ms (**+35 ms, ~25%**) <!-- TODO: re-run with 20 iterations --> |
| Trace finding | `policy.check` (gitleaks) took ~216 ms, about as long as the whole `sandbox.run` (~204 ms). The secret scan is the first thing to optimize. |
| Scenario results | 3 merged, 1 failed after 3 retries, 2 rejected by policy, 0 bad commits on `main` |

Startup is only part of gVisor's cost. Syscall-heavy work (lots of file I/O) pays more.

## Design tradeoffs

**SQLite, not Kafka.** One host, a handful of merges per hour, and I need to query state ("why did task-d fail?"), which a table does well and a log doesn't. With multiple coordinator hosts I'd move to Postgres (`SELECT … FOR UPDATE SKIP LOCKED`) or SQS FIFO grouped by repo, since the merge queue needs per-repo ordering more than raw throughput.

**One merge worker per repo.** `--ff-only` only succeeds if nothing lands on `main` between rebase and merge, so merges into one repo must be serialized. That's intentional, not a POC shortcut. The cost: throughput per repo ≈ 1 / (rebase + test time). Scale comes from parallel repos, and within a repo from batching (merge trains).

**The host commits, not the agent.** `.git` contains things git *executes* (hooks, config like `core.fsmonitor`, the worktree pointer). The agent only gets plain files, the pointer is mounted read-only, and the host commits with hooks disabled.

**gVisor, not Firecracker.** gVisor needs no KVM, so it runs in my Lima VM and on ordinary cloud nodes, and costs about +35 ms per sandbox start. Its cost shows up on syscall-heavy work. Firecracker gives a stronger boundary (its own kernel per VM) and fast snapshot restore, but needs KVM and more plumbing. The sandbox sits behind one function (`run_agent`), so swapping in Firecracker or a hosted provider like E2B only changes that function.

**Scripted agents.** The goal is the merge and safety infrastructure, not the agent. Scripted agents trigger each failure (conflict, broken test, cheating, secret leak) deterministically, for free, every run. A real LLM agent is the next step, and the scripted ones stay as regression tests.

## Limitations

- Agents run one at a time; concurrency is the next step.
- Single host and single repo (the data model already carries `repo_id`).
- Scripted agents and a toy test suite stand in for a real LLM and a real build pipeline.
- Benchmarks are small samples on an Apple Silicon Mac inside a Lima VM.

## What I'd do next

- **Parallel agents:** run sandboxes concurrently (thread pool); keep merges single-writer per repo.
- **Multi-host:** shard merge queues by repo, one merger per repo via a lease; the final `git push` is a compare-and-swap, so a race causes a retry, never a bad merge.
- **Retry only retryable errors:** conflicts and flaky tests retry; deterministic test failures go back to the agent with the error output.
- **One trace per task:** store the trace context in the DB so dispatch, merge and retries share one timeline.
- **Real agent:** needs network to the model API → egress allowlist + host-side proxy that injects the API key (no credentials inside the sandbox).
- **Real pipeline:** pre-baked image with project deps (pytest/npm) so builds and tests run with `--network=none`.
- **E2B backend:** a second `run_agent` implementation (upload files without `.git`, run, download changes), selected with `SANDBOX_RUNTIME=e2b`.
- **Crash safety:** keep the merge-queue row until the merge finishes, so a crashed worker can't strand a task in `merging`.
- **Scope check:** reject diffs that touch files outside the task's locked path.
