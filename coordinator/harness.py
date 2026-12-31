"""Step 5a: a minimal agent harness.

The model loop runs HERE, on the host. The API key never enters the sandbox.
read_file / write_file are done by the host inside the worktree (with path checks).
run_tests is the only tool that runs code, and it runs in the gVisor sandbox (no network).
"""
import os
from pathlib import Path

import anthropic

# from coordinator.sandbox import run_agent
from coordinator import sandbox


MODEL = os.environ.get("AGENT_MODEL", "claude-haiku-5-5")  # while testing: export AGENT_MODEL=claude-haiku-5-5
MAX_TURNS = 20

# If the model declines a request, the API retries it on a fallback model in the same call.
# Haiku has no server-side fallback, so only send this for the other models.
FALLBACK = {} if "haiku" in MODEL else {
    "betas": ["server-side-fallback-2026-07-01"],
    "fallbacks": "default",
}

client = anthropic.Anthropic()  # picks up `ant auth login` or ANTHROPIC_API_KEY

SYSTEM = (
    "You are a coding agent working in a git repository. "
    "Make the requested change using the tools. Only edit files the task needs. "
    "Run run_tests before you finish. When done, reply with a one-line summary."
)

TOOLS = [
    {
        "name": "read_file",
        "description": "Read a UTF-8 text file. `path` is relative to the repository root.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "write_file",
        "description": "Create or overwrite a UTF-8 text file with the full new content. "
                       "`path` is relative to the repository root.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "run_tests",
        "description": "Run the repository's tests in a sandbox. Returns pass/fail and the output.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "list_files",
        "description": "List every file in the repository, one path per line, relative to the repository root.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "strict": True,
    }
]


def safe_path(wt: Path, rel: str) -> Path:
    """Turn a model-supplied relative path into a real path inside the worktree, or raise."""

    root = wt.resolve()
    if (root / rel).is_symlink() or ".git" in Path(rel).parts:
        raise ValueError("incorrect path")
    target = (root / rel).resolve()
    if not target.is_relative_to(root):
        raise ValueError("path escapes worktree")
    return target


def execute_tool(task_id, wt: Path, name: str, args: dict, allowedPath) -> tuple[str, bool]:
    """Run one tool. Returns (text_for_the_model, is_error)."""
    try:
        if name == "read_file":
            file = safe_path(wt, args["path"])
            text = file.read_text()
            return (text, False)

        elif name == "write_file":
            file = safe_path(wt, args["path"])
            if not file.is_relative_to(wt.resolve() / allowedPath):
                return (f"Error: this task may only write under {allowedPath}", True)
            file.parent.mkdir(parents=True, exist_ok=True)
            n = file.write_text(args["content"])
            return (f"wrote {n} bytes", False)
        
        elif name == "run_tests":
            code, out = sandbox.run_agent(task_id, wt, "run_tests")
            if code == 0:
                return ("PASS\n" + out, False)
            return ("FAIL\n" + out, False)
        
        elif name == "list_files":
            root = wt.resolve()
            files = [
                str(p.relative_to(root))
                for p in sorted(root.rglob("*"))
                if p.is_file() and ".git" not in p.relative_to(root).parts
            ]
            return ("\n".join(files), False)

        return (f"Error: unknown tool {name}", True)

    except Exception as e:
        return f"Error: {e}", True


def run_agent_llm(task_id, wt: Path, task_prompt: str, allowed):
    """Returns (exit_code, summary, usage). exit_code: 0 done, 1 stopped, -1 turn limit."""
    messages = [{"role": "user", "content": f"{task_prompt}\n\nOnly edit files under {allowed}/."}]
    # messages = [{"role": "user", "content": task_prompt}]
    usage = {"input_tokens": 0, "output_tokens": 0, "turns": 0}

    for _ in range(MAX_TURNS):
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM,
            tools=TOOLS,
            messages=messages,
            output_config={"effort": "medium"},
            **FALLBACK,
        )
        usage["input_tokens"] += response.usage.input_tokens
        usage["output_tokens"] += response.usage.output_tokens
        usage["turns"] += 1

        if response.stop_reason == "end_turn":
            for block in response.content:
                if block.type == "text":
                    return (0, block.text, usage)
            
        #         (max_tokens, refusal, schema_enforcement_failed): return 1, "stopped: <reason>", usage
        #         Do NOT run tool calls from such a response.
        if response.stop_reason != "tool_use":
            return (1, f"stopped: {response.stop_reason}", usage)

        # Keep the whole response (including thinking blocks), unchanged.
        messages.append({"role": "assistant", "content": response.content})

        res = []
        for block in response.content:
            if block.type == "tool_use":
                text, is_error = execute_tool(task_id, wt, block.name, block.input, allowed)
                res.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": text,
                    "is_error": is_error
                })
        messages.append({"role": "user", "content": res})

    return -1, "turn limit", usage
