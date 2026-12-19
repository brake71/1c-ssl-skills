"""Pi transport for the shared BSP scorer; only the bounded read tool is exposed."""

import os
import re
import shutil
import subprocess
import time
from html import unescape
from pathlib import Path

if __package__:
    from .run_skill_evals import EvalError, extract_jsonl
else:
    from run_skill_evals import EvalError, extract_jsonl

EXTENSION = Path(__file__).with_name("pi_eval_read.ts")
SYSTEM_PROMPT = "You are a coding assistant running inside Pi. Answer the user's task."
ADDENDUM = "Use the available read-only tools when needed."


def validate_task(task):
    # Pi interprets @files even after -- and expands /skill: before tool calls.
    if "\0" in task or task.lstrip().startswith(("@", "/")):
        raise EvalError("Pi eval tasks must be plain text, not attachments or slash commands")


def command(pi, task, stage, phase, model):
    validate_task(task)
    args = [pi, "--offline", "-p", "--mode", "json", "--no-session", "--model", model,
            "--system-prompt", SYSTEM_PROMPT, "--append-system-prompt", ADDENDUM,
            "--thinking", "off", "--no-approve", "--no-extensions", "--no-mcp",
            "--no-context-files", "--no-prompt-templates", "--no-skills",
            "--no-builtin-tools", "--extension", str(EXTENSION), "--tools", "read"]
    if phase == "green":
        args.extend(["--skill", str(stage)])
    return [*args, "--", task]


def version(pi):
    try:
        result = subprocess.run([pi, "--version"], capture_output=True, text=True, timeout=15, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise EvalError(f"Cannot start Pi: {pi}") from exc
    return result.stdout.strip()


def resolve_launcher(pi):
    launcher = shutil.which(pi)
    if not launcher:
        raise EvalError(f"Pi launcher not found: {pi}")
    return str(Path(launcher).absolute())


def parse_events(events, stage, references, model):
    started, reads, usage, messages = set(), {}, {}, []
    decode_errors = []
    for event in events:
        kind = event.get("type")
        if kind == "message_end" and event["message"].get("role") == "assistant":
            message = event["message"]
            messages.append(message)
            counts = message.get("usage", {})
            for key, sources in (("input_tokens", ("input", "cacheRead", "cacheWrite")),
                                 ("cached_input_tokens", ("cacheRead",)),
                                 ("output_tokens", ("output",))):
                usage[key] = usage.get(key, 0) + sum(counts.get(source, 0) for source in sources)
        if event.get("toolName") != "read":
            continue
        call = event.get("toolCallId")
        if kind == "tool_execution_start" and isinstance(call, str) and call:
            started.add(call)
        if kind != "tool_execution_end" or call not in started:
            continue
        started.remove(call)
        if event.get("isError") is not False:
            continue
        result = event.get("result") or {}
        path = (result.get("details") or {}).get("path")
        text = "\n".join(block["text"] for block in result.get("content", []) if block.get("type") == "text")
        if isinstance(path, str) and "\ufffd" in text:
            decode_errors.append(path)
        elif isinstance(path, str) and text.strip():
            reads.setdefault(path, [path])
    final = messages[-1] if messages else {}
    trace_error = None
    if not final:
        trace_error = "Pi emitted no assistant message"
    elif any(f"{message.get('provider')}/{message.get('model')}" != model for message in messages):
        trace_error = "Pi returned a different provider/model than requested"
    elif (final.get("stopReason") != "stop"
          or not any(event.get("type") == "agent_settled" and event.get("aborted") is False for event in events)):
        trace_error = final.get("errorMessage") or f"Pi did not finish normally: {final.get('stopReason')}"
    response = "\n".join(block["text"] for block in final.get("content", []) if block.get("type") == "text")
    if not response.strip() and trace_error is None:
        trace_error = "Pi finished without an answer"
    evidence = {name: reads.get(str(stage / "references" / name), []) for name in references}
    activation = [path for path in reads if Path(path).is_relative_to(stage)]
    return {
        "response": "" if trace_error else response, "trace_error": trace_error, "usage": usage,
        "skill_activated": bool(activation), "activation_evidence": activation,
        "expected_reference_read": bool(evidence) and all(evidence.values()),
        "reference_reads": {name: bool(value) for name, value in evidence.items()},
        "reference_evidence": [path for paths in evidence.values() for path in paths],
        "reference_evidence_by_file": evidence, "tool_output_decode_errors": decode_errors,
    }


def scope_error(events, stage, phase):
    """Verify Pi actually saw the intended skill inventory and no other tools."""
    sections, tools = {}, set()
    expected = [stage / "SKILL.md"] if phase == "green" else []

    def verify_scope():
        if (sections.get("preamble") != SYSTEM_PROMPT
                or sections.get("addendum") != f"<addendum>\n{ADDENDUM}\n</addendum>"
                or sections.get("project_context") is not None):
            return "Unexpected Pi system prompt"
        skills = sections.get("skills") or ""
        locations = [Path(unescape(value)) for value in re.findall(r"<location>(.*?)</location>", skills)]
        if tools != {"read"} or locations != expected or bool(skills.strip()) != bool(expected):
            return f"Unexpected Pi skill inventory or read tool scope in {phase.upper()}"
        return None

    for event in events:
        if event.get("type") not in {"message_start", "message_end"}:
            continue
        message = event["message"]
        if event["type"] == "message_end" and message.get("role") == "system":
            sections.update(message.get("sections", {}))
            tools.difference_update(tool["name"] for tool in message.get("toolsRemoved", []))
            tools.update(tool["name"] for tool in message.get("toolsAdded", []))
            if tools - {"read"}:
                return "Unexpected tools in Pi"
        elif message.get("role") == "assistant" and (error := verify_scope()):
            return error
    return verify_scope()


def run(pi, case, workdir, artifact_dir, phase, run_number, timeout, stage, model):
    env = os.environ.copy()
    env.pop("BSP_EVAL_STAGED_SKILL", None)
    if phase == "green":
        env["BSP_EVAL_STAGED_SKILL"] = str(stage)
    start = time.monotonic()
    timed_out = False
    try:
        completed = subprocess.run(command(pi, case.task, stage, phase, model), cwd=workdir, env=env,
                                   capture_output=True, timeout=timeout, check=False)
        stdout, stderr, status = completed.stdout, completed.stderr, completed.returncode
    except subprocess.TimeoutExpired as exc:
        stdout, stderr, status = exc.stdout or b"", exc.stderr or b"", 124
        timed_out = True
    except OSError as exc:
        stdout, stderr, status = b"", str(exc).encode(), 1
    stdout, stderr = stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
    prefix = f"{case.id}.{phase}.{run_number}"
    events, noise = extract_jsonl(stdout)
    try:
        execution = parse_events(events, stage, case.required_references, model)
        scope = scope_error(events, stage, phase)
    except (AttributeError, KeyError, TypeError, ValueError):
        execution = parse_events([], stage, case.required_references, model)
        execution["trace_error"] = "Malformed Pi JSONL event"
        scope = "Cannot verify Pi scope from malformed JSONL"
    if scope:
        execution["trace_error"] = execution["trace_error"] or scope
        execution["response"] = ""
    if execution["trace_error"]:
        stderr += "\n" + execution["trace_error"]
    if "\ufffd" in stdout:
        execution["tool_output_decode_errors"].append("Pi JSONL stdout")
    (artifact_dir / f"{prefix}.jsonl").write_text(stdout, encoding="utf-8")
    (artifact_dir / f"{prefix}.stderr.txt").write_text(stderr, encoding="utf-8")
    (artifact_dir / f"{prefix}.response.md").write_text(execution["response"], encoding="utf-8")
    return {
        **execution, "returncode": status or int(bool(execution["trace_error"])),
        "timed_out": timed_out, "tool_policy_blocked": False, "pi_scope_error": scope,
        "elapsed_seconds": round(time.monotonic() - start, 3),
        "json_events": len(events), "stdout_noise": noise, "stderr_tail": stderr[-4000:],
    }
