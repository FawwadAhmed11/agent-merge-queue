## Agent harness (real model)

Tasks with `scenario="llm"` are done by a real model (Claude Haiku 5.5 while testing) through my own harness, `coordinator/harness.py`, instead of a scripted agent. Everything after the agent step (collector, policy gate, pre-test, merge queue) is unchanged.

**How it works:** the harness sends the task and a menu of tools to the model, runs the tool the model asks for, sends the result back, and repeats until the model says it's done (or 20 turns).

| Tool | Runs where | Guard |
|---|---|---|
| `list_files`, `read_file` | Host | Path must stay inside the task's worktree; no symlinks, no `.git` |
| `write_file` | Host | Same, plus only under the task's declared path |
| `run_tests` | gVisor sandbox, no network | Same sandbox as the scripted agents |

The model loop and the API credentials stay on the host. The only step that executes model-written code is `run_tests`, inside the sandbox, so the sandbox still needs no network and never sees a key.

**What I learned:**
- **Tools are the agent's whole world.** The model only knows the tools listed in each request. Without `list_files` it guessed ~20 paths (12.7k input tokens); with it, the same kind of task took 4 turns and 4.4k tokens. Bad paths and unknown tools come back as error results, so the model corrects itself instead of crashing the loop.
- **Two layers keep the model in its lane.** The prompt tells the model which path it may edit, and the harness rejects any write outside it, the same path the task's lock covers. Tested separately: with the rule in the prompt, the model didn't attempt the out-of-scope file; with the rule removed, it tried, got an error back, and the merged commit still touched only its own path.
- **Models aren't deterministic.** The same "add a footer to the home page" prompt (there is no home page) got a refusal in one run and a newly invented page in another. One run proves little; evals need repeated runs.
- **"Merged" isn't "done".** A task asked to edit two pages merged after doing only the one it was allowed to. The pipeline checks that a change is safe and passes tests, not that it did everything asked.
- **LLM retries cost money.** A task with nothing left to change was retried 3 times at ~4.6k tokens each. Scripted retries are free; model retries aren't.

```bash
ant auth login        # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
export AGENT_MODEL=claude-haiku-5-5
python -m coordinator.run llm     # real-model tasks; not part of CI
```
