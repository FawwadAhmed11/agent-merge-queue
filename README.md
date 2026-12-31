# Agent Merge Queue

[![CI](https://github.com/FawwadAhmed11/agent-merge-queue/actions/workflows/ci.yaml/badge.svg)](https://github.com/FawwadAhmed11/agent-merge-queue/actions/workflows/ci.yaml)

A small system that lets many AI coding agents edit the same repo at once and still merge their work into `main` cleanly and safely.

Agents run in parallel, each on its own git worktree inside a gVisor sandbox with no network. The host turns the agent's edits into a commit, a policy gate checks it, and a single merge worker rebases, re-tests and fast-forwards it into `main`. Every step is traced with OpenTelemetry, and a serve mode exports Prometheus metrics with an SLO and alerts. With `SANDBOX_RUNTIME=k8s`, every sandbox runs as a Kubernetes Job under gVisor with no network instead (`k8s/`). Terraform (`infra/`) builds the same sandbox setup on AWS EKS: private network, gVisor nodes, and a secret only one pod can read. Tasks can also be done by a real model through my own agent harness (`coordinator/harness.py`), which goes through the same pipeline.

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
| 9 | **Metrics** (`run.py`) | Prometheus metrics on `:8000/metrics`: tasks finished by outcome, time from submit to final state, merge-queue depth and tasks waiting for a lock. |

## Run it

### Prerequisites
| Tool | Why |
|---|---|
| Linux with Docker | runs the sandboxes. On macOS, use a Linux VM (I used [Lima](https://lima-vm.io)) for the gVisor mode. |
| [gVisor](https://gvisor.dev/docs/user_guide/install/) (`runsc`) registered with Docker | optional; plain Docker works without it |
| Python 3.10+ and git | the coordinator |
| [gitleaks](https://github.com/gitleaks/gitleaks) v8.19+ | secret scanning in the policy gate (the gate fails closed if it's missing) |
| Terraform 1.6+ and the AWS CLI | optional, for the EKS setup (`infra/`). Tested with Terraform 1.15 and an IAM user with admin rights. |
| [kind](https://kind.sigs.k8s.io) and kubectl | optional, for the Kubernetes sandbox (`k8s/`). Tested with kind v0.33.0 (K8s v1.37) and kubectl v1.38. |
| Claude API access | optional, for real-model tasks (`llm` mode). `ant auth login`, or set `ANTHROPIC_API_KEY`. |

### Quick start
Run everything from the repo root.
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# optional: trace viewer at http://localhost:16686
docker run -d --name jaeger -p 16686:16686 -p 4318:4318 jaegertracing/jaeger:latest

./scripts/make_demo_repo.sh                          # creates ../demo-site (the repo agents edit)
SANDBOX_RUNTIME=runsc python3 -m coordinator.run     # omit SANDBOX_RUNTIME for plain Docker
SANDBOX_RUNTIME=k8s python3 -m coordinator.run       # sandboxes as K8s Jobs (run ./k8s/setup-kind-gvisor.sh first)
WORKERS=1 python3 -m coordinator.run                 # compare: one agent at a time (default is 4)
```

**Serve mode** (metrics, SLO and alerts):
```bash
cd monitoring && docker compose up -d && cd ..       # Prometheus :9090, Grafana :3000
./scripts/make_demo_repo.sh && python3 -m coordinator.run serve                    # normal load: 1 task / 2 s
./scripts/make_demo_repo.sh && LOAD_INTERVAL=0.5 python3 -m coordinator.run serve  # overload: 1 task / 0.5 s
```

**Real-model tasks** (see [Agent harness](#agent-harness-real-model)):
```bash
ant auth login        # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
export AGENT_MODEL=claude-haiku-5-5
./scripts/make_demo_repo.sh && python3 -m coordinator.run llm   # not part of CI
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
               policy.py, merge_worker.py, gitutil.py, tracing.py,
               harness.py (real-model agent loop), prompts.py (LLM task prompts)
agents/        scripted agents, one per scenario, plus run_tests.py
scripts/       make_demo_repo.sh
infra/         Terraform: budget alert (infra/), and VPC + EKS + gVisor nodes + secret (infra/eks/)
k8s/           kind + gVisor setup script, RuntimeClasses, NetworkPolicy, sandbox Job, network tests
monitoring/    Prometheus + Grafana compose, scrape config, SLO + alert rules
docs/          architecture diagram, monitoring screenshots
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
| Agent exfiltrates data | Docker: `--network=none`. Kubernetes: RuntimeClass `gvisor-nonet` (gVisor started with no network stack), plus a default-deny NetworkPolicy as a second layer | Docker: `urlopen('http://example.com')` → `Temporary failure in name resolution`. Kubernetes: a default-deny NetworkPolicy **alone leaked at pod startup** (first connection by IP got out, blocked 5 s later); with `gvisor-nonet`, blocked from the first instant, 3 of 3 runs, with the policy removed. See [Kubernetes sandbox](#kubernetes-sandbox-kind--gvisor). |
| Agent uses the cluster's credentials | `automountServiceAccountToken: false` on the sandbox Job, so no K8s API token is mounted in the pod | By design; not separately tested |
| A pod reads secrets it shouldn't | EKS Pod Identity: one IAM role that can read one secret, linked to one service account; pods get short-lived credentials, no keys in images | On EKS: the `secret-reader` pod read the secret; the same command under the `default` service account got `NoCredentials` (it couldn't fall back to the node's role either) |
| A real model edits files outside its task | The harness only lets `write_file` write under the task's declared path (the same path its lock covers), and the prompt states the rule | Task on `site/pricing` asked to also edit page-1: with the rule in the prompt it didn't try; with the rule removed it tried, got `this task may only write under site/pricing`, and the merged commit touched only `site/pricing/index.html` |
| A real model steals the API key | The model loop runs on the host; the sandbox only runs the tests, with no network and no credentials | By design: the key lives in `~/.config/anthropic/`, which no sandbox mounts |
| Paths with spaces, shell injection | All subprocess calls use argument lists, SQL uses `?` placeholders | Developed and run from a path containing a space (`.../AI Dev/...`) |

## Numbers

| Measurement | Result |
|---|---|
| Sandbox start, runc | ~138 ms |
| Sandbox start, runsc (gVisor) | ~173 ms (**+35 ms, ~25%**) <!-- TODO: re-run with 20 iterations --> |
| 12 tasks, 1 vs 4 parallel agents (gVisor) | **20.1 s → 8.4 s (2.4×)**. Not 4×: merges stay serial and re-run tests, `g`/`h` share a path, and `task-d`'s retries wait their turn. Adding the parallel pre-test took it to **8.0 s**, even with an extra sandbox per task, because `task-d` stopped failing inside the serial queue. |
| Trace finding | `policy.check` (gitleaks) took ~216 ms, about as long as the whole `sandbox.run` (~204 ms). The secret scan is the first thing to optimize. |
| Scenario results | 9 merged, 1 failed after 3 retries, 2 rejected by policy, 0 bad commits on `main` |
| One real-model task (Haiku 5.5) | 4 turns, ~4.3k input + ~0.3k output tokens, well under a cent |

Startup is only part of gVisor's cost. Syscall-heavy work (lots of file I/O) pays more.

## Metrics, SLO and an overload test

Serve mode keeps the system busy: a load generator submits a task every `LOAD_INTERVAL` seconds (default 2), drawn from a mix of scenarios that stay valid when repeated (slow edits, a broken change, a secret leak, a test-weakening change). The coordinator exports:

| Metric | Type | What it answers |
|---|---|---|
| `tasks_finished_total{outcome}` | Counter | How many tasks merged, failed or were rejected |
| `task_seconds_to_final` | Histogram | How long from submit to a final state (the user-facing latency) |
| `merge_queue_depth` | Gauge | How many tasks are waiting to merge |
| `tasks_waiting_for_lock` | Gauge | How many tasks are queued, waiting for a path lock |

**SLO:** 95% of tasks reach a final state within 60 s, measured over 5 minutes (`monitoring/alerts.yml`). `TaskLatencySLOBreached` pages when it's broken for 1 minute; `TasksBackingUp` warns when more than 20 tasks wait for a lock.

**At normal load** (1 task every 2 s), the SLI holds at 1.0: every task finishes within 60 s.

![SLI healthy at 1.0](docs/slo-healthy.png)

**Overload** (1 task every 0.5 s, so 2 tasks/s in). The SLI fell from 1.0 to 0.70 and the SLO alert fired:

![SLO alert firing at 0.70](docs/slo-alert-firing.png)

**What the overload showed:**

1. **My first backlog alert watched the wrong place.** I expected the serial merge worker to be the bottleneck and alerted on `merge_queue_depth > 5`. During the overload it stayed between 0 and 2, so that alert never fired while the SLO was breached. The merge worker was mostly idle.

   ![merge queue depth stays at 0 to 2](docs/merge-queue-depth.png)

2. **The real bottleneck is path-lock contention.** The demo repo has 7 lockable paths, and a task holds its lock from dispatch until merge. So at most 7 tasks run at once, and the rest wait in `queued`. After adding `tasks_waiting_for_lock`, the backlog climbed steadily, by about 0.5 tasks/s (0 to ~88 in 3 minutes):

   ![tasks waiting for a lock climbs steadily](docs/tasks-waiting-for-lock.png)

3. **Measured capacity: about 1.5 tasks/s** on this workload (2 in, backlog grows by 0.5/s). Any sustained load above that breaks the SLO eventually.

4. **Leading vs. lagging.** The backlog gauge rises as soon as arrivals outpace completions; the latency SLI only drops once tasks have already waited 60 s. So `TasksBackingUp` is the early warning and the SLO page is the backstop. The SLO caught the overload even when my internal metric was wrong, which is why it's the one that pages.

## Kubernetes sandbox (kind + gVisor)

The same sandbox, run as a Kubernetes Job instead of `docker run`, on a local [kind](https://kind.sigs.k8s.io) cluster inside the Lima VM. With `SANDBOX_RUNTIME=k8s`, the coordinator uses it for every sandbox run.

```bash
./k8s/setup-kind-gvisor.sh      # cluster + gVisor in the node + RuntimeClasses + deny-all policy
```

kind's node is itself a container with its own containerd, so the script copies gVisor into it (`runsc`, its containerd shim, and the `gvisor-bin/` folder holding the Sentry) and registers two runtimes. It also mounts the project's parent folder into the node at the same path, so the worktrees the coordinator creates are visible to pods.

**How the Docker flags map to the Job** (`k8s/sandbox-job.yaml`):

| `docker run` | Kubernetes |
|---|---|
| `--runtime=runsc` + `--network=none` | `runtimeClassName: gvisor-nonet` |
| `--memory`, `--cpus` | `resources.limits` |
| `--read-only`, `--user` | `securityContext` (`readOnlyRootFilesystem`, `runAsUser`) |
| `--tmpfs /tmp` | `emptyDir` with `medium: Memory` |
| `-v` mounts, `.git` pointer `:ro` | `hostPath` volumes, `.git` mounted `readOnly` |
| `timeout` + `docker kill` | `activeDeadlineSeconds` |
| `--pids-limit` | No per-pod setting; it's a node-level kubelet setting |
| (no equivalent) | `automountServiceAccountToken: false`: no K8s API token inside the sandbox |

**Results:**
- A pod with `runtimeClassName: gvisor` reports kernel `4.19.0-gvisor`, so its syscalls go to gVisor, not the node's kernel.
- If gVisor's Sentry binary is missing, the pod never starts (`ContainerCreating`, `sidecar "gvisor_sentry" not usable`). gVisor fails closed rather than falling back to the host kernel.
- The `slow_edit` agent ran as a Job under `gvisor-nonet` and made the same edit in the worktree as the Docker version.

**Finding: a NetworkPolicy alone leaks at startup.** `k8s/net-test.yaml` tries a raw TCP connect by IP and a DNS lookup, right at start and again 5 s later:

| Setup | At start | After 5 s |
|---|---|---|
| No policy | IP reachable, DNS reachable | IP reachable, DNS reachable |
| Default-deny NetworkPolicy | **IP reachable, DNS reachable** (2 runs: the first connection got out) | IP blocked, DNS blocked |
| `gvisor-nonet`, no policy | IP blocked, DNS blocked | IP blocked, DNS blocked (3 of 3 runs) |

The policy is enforced by the network plugin (kindnet) after it notices the new pod, and the pod starts running before that finishes. For short-lived sandboxes running untrusted code, the first second is exactly when it matters. So isolation comes from the runtime (`gvisor-nonet` has no network stack at all) and the NetworkPolicy stays as a second layer. If an agent ever needs to reach the network from inside the sandbox, the plan is an init container that holds the agent back until the policy is verifiably active.

### The coordinator on Kubernetes

`run_agent` is the only function that knows how a sandbox runs. With `SANDBOX_RUNTIME=k8s` it calls `run_agent_k8s`, which:

1. fills in the Job template (`k8s/sandbox-job.yaml`) with the task's worktree, scenario, path, user id and timeout,
2. creates the Job (`kubectl apply -f -`, from memory, no file written),
3. polls the Job's status once a second until it has a `Complete` or `Failed` condition,
4. reads the agent's output (`kubectl logs`), then deletes the Job,
5. returns `(exit code, output)` in the same shape as the Docker version: `0` for complete, `-1, "timeout"` for `DeadlineExceeded`, `1` for any other failure.

The rest of the coordinator didn't change. The pre-test and merge-time test are sandbox runs too, so they also run as Jobs.

**Results:** the same 12 results as Docker (9 merged, `task-d` failed after 3 attempts with `pretest_fail`, `task-e`/`task-f` rejected by policy).

| Backend (4 workers, gVisor) | 12 tasks | Per sandbox start |
|---|---|---|
| Docker | 8.4 s | ~0.2 s |
| Kubernetes Jobs (kind) | 44.3 s | ~3 s |

Each Job pays about 3 s before the agent runs: the Job controller creates a pod, the scheduler places it, the kubelet sets up its network and volumes, and gVisor boots. The run starts about 35 sandboxes, and the 9 merge-time tests run one at a time, so roughly 27 s is cold starts paid in series. On Kubernetes, sandbox start time becomes the bottleneck; the fix is a warm pool of ready sandboxes or snapshot restore.

## Terraform on AWS (EKS)

`infra/` holds two separate Terraform projects, each with its own state:

- `infra/`: a $10/month AWS budget alert. It stays up, so a forgotten cluster can't run up a bill unnoticed.
- `infra/eks/`: everything that costs money, applied for a test session and then destroyed.

| File | What it builds |
|---|---|
| `vpc.tf` | VPC across 2 AZs: private subnets for nodes (no public IPs), public subnets only for a single NAT gateway (cheaper than one per AZ, at the cost of outbound access if that AZ fails) |
| `eks.tf` | EKS 1.36 in the private subnets; API reachable only from my IP; one `t3.medium` Amazon Linux 2023 node group whose boot script installs gVisor (same download and checksum as CI) and registers the `runsc` and `runsc-nonet` runtimes with containerd |
| `secrets.tf` | A Secrets Manager secret, an IAM role that can read only that secret, and a Pod Identity association linking it to one service account |

```bash
cd infra && terraform apply                        # budget, once
cd eks && terraform apply                          # ~15 min, 61 resources
aws eks update-kubeconfig --region us-east-2 --name amq
kubectl apply -f ../../k8s/runtimeclass.yaml -f ../../k8s/runtimeclass-nonet.yaml
terraform destroy                                  # same session
```

**Results on EKS:**

| Check | Result |
|---|---|
| Node placement | Private subnet (`10.0.1.x`), no external IP |
| gVisor installed by Terraform at boot | Node kernel `6.18.65-…amzn2023`; a `gvisor` pod reports `4.19.0-gvisor` |
| No-network runtime | `net-test-nonet`: IP and DNS blocked, at start and after 5 s |
| Scoped secret access | `secret-reader` service account: got the secret. `default` service account: `NoCredentials` |
| Cost | About $0.20/hour while up (EKS control plane $0.10/hour, plus NAT gateway and one node); destroyed the same session |

**Notes:**
- The deny-all NetworkPolicy isn't applied on EKS: the default VPC CNI doesn't enforce NetworkPolicies unless that's turned on, so it would block nothing, silently. The `gvisor-nonet` runtime doesn't depend on the network plugin, which is why it's the primary layer.
- The Kubernetes version must be pinned: with it unset, the EKS module's node group can't compute its plan.
- After `terraform destroy`, the tag search (`resourcegroupstaggingapi`) still listed deleted subnets and a NAT gateway for a while; each service's own API (`describe-vpcs`, `describe-nat-gateways`, …) confirmed they were gone. The KMS key goes to `PendingDeletion` rather than being deleted at once.
- The coordinator doesn't run against EKS yet. Its worktrees live on the machine running it, and an EKS node can't `hostPath`-mount them (see Limitations).

## Agent harness (real model)

Tasks with `scenario="llm"` are done by a real model (Claude Haiku 5.5 while testing) through my own harness, `coordinator/harness.py`, instead of a scripted agent. Everything after the agent step (collector, policy gate, pre-test, merge queue) is unchanged.

**How it works:** the harness sends the task and a menu of tools to the model, runs the tool the model asks for, sends the result back, and repeats until the model says it's done (or 20 turns).

| Tool | Runs where | Guard |
|---|---|---|
| `list_files`, `read_file` | Host | Path must stay inside the task's worktree; no symlinks, no `.git` |
| `write_file` | Host | Same, plus only under the task's declared path |
| `run_tests` | gVisor sandbox, no network | Same sandbox as the scripted agents |

The model loop and the API credentials stay on the host. The only step that executes model-written code is `run_tests`, inside the sandbox, so the sandbox still needs no network and never sees a key.


## Design tradeoffs

**SQLite, not Kafka.** One host, a handful of merges per hour, and I need to query state ("why did task-d fail?"), which a table does well and a log doesn't. With multiple coordinator hosts I'd move to Postgres (`SELECT … FOR UPDATE SKIP LOCKED`) or SQS FIFO grouped by repo, since the merge queue needs per-repo ordering more than raw throughput.

**One merge worker per repo.** `--ff-only` only succeeds if nothing lands on `main` between rebase and merge, so merges into one repo must be serialized. That's intentional, not a POC shortcut. The cost: throughput per repo ≈ 1 / (rebase + test time). Scale comes from parallel repos, and within a repo from batching (merge trains).

**The host commits, not the agent.** `.git` contains things git *executes* (hooks, config like `core.fsmonitor`, the worktree pointer). The agent only gets plain files, the pointer is mounted read-only, and the host commits with hooks disabled.

**kubectl, not the Kubernetes Python client.** The K8s backend shells out to `kubectl`, the same way the Docker backend shells out to `docker`. Every step is a command I can rerun by hand to debug. The client library would avoid a process per call and could watch Job status instead of polling every second; that's the production version.

**gVisor, not Firecracker.** gVisor needs no KVM, so it runs in my Lima VM and on ordinary cloud nodes, and costs about +35 ms per sandbox start. Its cost shows up on syscall-heavy work. Firecracker gives a stronger boundary (its own kernel per VM) and fast snapshot restore, but needs KVM and more plumbing. The sandbox sits behind one function (`run_agent`), so swapping in Firecracker or a hosted provider like E2B only changes that function.

**Pessimistic path locks, not optimistic merging.** A task locks its path before the agent runs and holds it until merge. The alternative is to let every agent run and only catch conflicts at rebase. Optimistic would be faster here, since a scripted agent's retry costs 2 s. With a real LLM agent a retry costs minutes and tokens, so waiting for a lock is usually cheaper than throwing work away. The overload test shows the price: lock contention, not merging, caps throughput.

**The model loop on the host, not in the sandbox.** The harness runs the loop and the file tools on the host and sends only `run_tests` to the sandbox. The sandbox keeps no network and no credentials, so there's no egress proxy to build. The other common design runs the whole agent (with a shell) inside the sandbox, which needs network to reach the model API and a proxy that injects the key. That's the right design once the agent needs a shell; this one is simpler and keeps the sandbox fully offline.

**Scripted agents.** The goal is the merge and safety infrastructure, not the agent. Scripted agents trigger each failure (conflict, broken test, cheating, secret leak) deterministically, for free, every run. A real model now runs through the same pipeline (see [Agent harness](#agent-harness-real-model)), and the scripted agents stay as regression tests in CI.

## Limitations

- Single host and single repo (the data model already carries `repo_id`).
- On EKS, only the infrastructure and sandbox isolation are proven (gVisor, no network, scoped secrets); the coordinator's tasks don't run there yet.
- The Kubernetes backend runs on a single-node local kind cluster; worktrees reach pods through `hostPath` mounts, which only works when the coordinator and the node share a disk. A multi-node cluster would need the agent to receive and return files another way (for example, upload and download, like the planned E2B backend).
- Job status is polled once a second, which adds up to a second per sandbox run.
- CI uses scripted agents; the real-model path is tested by hand, on a few tasks, with Haiku. The test suite is a toy, not a real build pipeline.
- Benchmarks are small samples on an Apple Silicon Mac inside a Lima VM.
- The overload numbers come from one run of a synthetic task mix, with heavy contention on 7 paths.

## Roadmap

Checked items are built and tested; the rest are next, roughly in order.

- [x] **Parallel agents:** a thread pool runs agents at once while merges stay serial (12 tasks: 20.1 s → 8.4 s with 4 workers). See [Numbers](#numbers).
- [x] **Pre-test before the merge queue:** broken changes are caught in parallel, in a fresh sandbox, and never enter the serial queue.
- [x] **CI on both runtimes:** every push runs all 12 scenarios under runc and gVisor and fails on any wrong result.
- [x] **Metrics, SLO and alerts:** Prometheus metrics, a 95%-within-60 s SLO, and an overload test that found the real bottleneck (path-lock contention). See [Metrics, SLO and an overload test](#metrics-slo-and-an-overload-test).
- [x] **Kubernetes sandbox:** gVisor RuntimeClass on kind, with a no-network runtime after finding that a NetworkPolicy alone leaks at pod startup. See [Kubernetes sandbox](#kubernetes-sandbox-kind--gvisor).
- [x] **Kubernetes backend:** `SANDBOX_RUNTIME=k8s` runs every sandbox as a Job, with the same 12 results. See [The coordinator on Kubernetes](#the-coordinator-on-kubernetes).
- [x] **Terraform on EKS:** VPC with private subnets, EKS with gVisor nodes, and a secret only one pod can read, applied and destroyed. See [Terraform on AWS](#terraform-on-aws-eks).
- [x] **Real agent:** a real model through my own harness; file tools run on the host with path checks, tests run in the sandbox, and the API key never enters the sandbox. Writes are limited to the task's locked path. See [Agent harness](#agent-harness-real-model).
- [ ] **Evals:** the scenarios become an eval set, run several times each, scored on whether the task was actually done (not just merged); report pass rate, cost and time per task.
- [ ] **Coordinator on EKS:** send each worktree to the sandbox pod and copy the changes back, instead of `hostPath` mounts, so tasks can run on a real multi-node cluster.
- [ ] **Faster K8s sandbox starts:** a warm pool of ready pods, and watching Job status instead of polling.
- [ ] **Backpressure:** reject or delay new tasks when `tasks_waiting_for_lock` is high, instead of letting the backlog grow without limit.
- [ ] **Shorter lock holds:** lock finer-grained paths, or release a lock once the change is in the merge queue, since that's where contention actually showed up.
- [ ] **Merge trains:** test several queued changes together to raise per-repo merge throughput. The overload test showed merging isn't the bottleneck yet, so this comes after lock contention is fixed.
- [ ] **Multi-host:** shard merge queues by repo, one merger per repo via a lease; the final `git push` is a compare-and-swap, so a race causes a retry, never a bad merge.
- [ ] **Retry only retryable errors:** conflicts and flaky tests retry; deterministic test failures go back to the agent with the error output. This now costs real money: an LLM task with nothing left to change was retried 3 times.
- [ ] **One trace per task:** store the trace context in the DB so dispatch, merge and retries share one timeline.
- [ ] **Agent with a shell:** a sandboxed `run_command` tool, or the whole agent inside the sandbox with an egress allowlist and a host-side proxy that injects the API key.
- [ ] **Planner agent:** a model splits one big request into tasks with their own paths; the coordinator validates them before writing them to the DB.
- [ ] **Real pipeline:** pre-baked image with project deps (pytest/npm) so builds and tests run with `--network=none`.
- [ ] **E2B backend:** a second `run_agent` implementation (upload files without `.git`, run, download changes), selected with `SANDBOX_RUNTIME=e2b`.
- [ ] **Crash safety:** keep the merge-queue row until the merge finishes, so a crashed worker can't strand a task in `merging`.
- [ ] **Scope check for scripted agents:** reject diffs that touch files outside the task's locked path (real-model tasks are already limited by the harness).
