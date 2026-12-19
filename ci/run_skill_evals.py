#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run reproducible RED/GREEN behavioral evaluations for the BSP skill.

RED and GREEN use the same CLI, model, prompt, and working directory.
The only intentional difference is the project-scoped skill staged at
``<workdir>/.agents/skills/bsp`` for GREEN. The runner never modifies a user
skill directory and refuses to overwrite an existing staged skill.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shutil
import shlex
import stat
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Iterator


for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if _reconfigure is not None:
        try:
            _reconfigure(encoding="utf-8")
        except (TypeError, ValueError):
            pass


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES = REPO_ROOT / "evals" / "cases.json"
DEFAULT_REFERENCE_MATRIX = REPO_ROOT / "evals" / "reference-matrix.json"
DEFAULT_SKILL = REPO_ROOT / "skills" / "bsp"
DEFAULT_WORKDIR = REPO_ROOT / "src"
DEFAULT_BSL_SRC = REPO_ROOT / "src" / "cf"
DEFAULT_MODEL = "gpt-6-luna"  # historical Codex profiles
REPORT_SCHEMA_VERSION = 7
SKILL_CACHE_PATTERNS = ("__pycache__", "*.pyc", "*.pyo")
WINDOWS_READING_INSTRUCTIONS = (
    "Text files are UTF-8. On Windows, read them using rg -n . -- PATH "
    "or Python with encoding='utf-8'. Filter with native rg patterns, rg context "
    "options, or Python. Do not pipe native readers through PowerShell cmdlets "
    "such as Select-String, Select-Object, or Where-Object: they re-encode stdout. "
    "Use these UTF-8 native readers instead of PowerShell Get-Content: its "
    "OEM-encoded stdout is decoded as UTF-8 by the tool and corrupts Cyrillic."
)
SERVICE_REGIONS = frozenset({
    "СлужебныйПрограммныйИнтерфейс",
    "СлужебныеПроцедурыИФункции",
    "УстаревшиеПроцедурыИФункции",
})
MEMBER_REFERENCE_RE = re.compile(
    r"(?<![\w.])(?P<module>[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё0-9_]*)\s*\.\s*"
    r"(?P<method>[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]*)"
)
CALL_RE = re.compile(MEMBER_REFERENCE_RE.pattern + r"\s*\(")
MEMBER_ACCESS_RE = re.compile(
    r"(?<=[A-Za-zА-Яа-яЁё0-9_])\s*\.\s*(?=[A-Za-zА-Яа-яЁё_])"
)
READ_COMMAND_RE = re.compile(
    r"(?:^|-command\s+[\"']?|[;&|]\s*|[\r\n]\s*)"
    r"(?P<reader>get-content|gc|cat|type|more|head|tail|sed|awk|rg|grep|select-string|"
    r"python(?:3(?:\.\d+)?)?(?:\.exe)?|py(?:\.exe)?)\b",
    re.I,
)
BSL_FENCE_RE = re.compile(r"```(?:bsl|1c)?\s*\n(?P<code>.*?)```", re.I | re.S)
NEGATIVE_BLOCK_RE = re.compile(
    r"(?:не\s+(?:следует|вызыва|существ|нужно|запуска|команд|долж|явля|подход)|"
    r"(?:публичн|метод|модул|вызов)[^.\n]{0,120}\bнет\b|нельзя|"
    r"\b(?:неправильн|ошибочн|неверн|ложн)"
    r"(?:ый|ая|ое|ые|ого|ому|ым|ом|ой|ую|ых|ыми|о|а|ы)\b|\bневерен\b|"
    r"антипаттерн|запрещ(?:[её]н\w*|\w*\s+вызыв\w*))",
    re.I,
)
NEGATIVE_CONNECTOR_RE = re.compile(r"^(?:или|либо|и|or|and)\s*[:;,.]?$", re.I)
INFRASTRUCTURE_PATTERNS = (
    ("quota_or_rate_limit", re.compile(r"quota|rate[ _-]?limit|too many requests", re.I)),
    ("authentication", re.compile(r"auth(?:entication|orization)?|unauthorized|forbidden|login", re.I)),
    ("network", re.compile(r"network|connection|dns|socket|proxy|tls|certificate", re.I)),
    ("model_unavailable", re.compile(r"model[^\n]{0,80}(?:unavailable|not found|unsupported)|no such model", re.I)),
)


class EvalError(RuntimeError):
    """An evaluation setup or execution error."""


@dataclass(frozen=True)
class EvalCase:
    id: str
    task: str
    reference: str | None
    should_trigger: bool
    requires_bsl: bool
    required_patterns: tuple[str, ...]
    forbidden_patterns: tuple[str, ...]
    activation_patterns: tuple[str, ...]
    required_code_patterns: tuple[str, ...] = ()
    required_code_block_patterns: tuple[str, ...] = ()
    forbidden_code_patterns: tuple[str, ...] = ()
    error_handling_rule: ErrorHandlingRule | None = None
    secondary_references: tuple[str, ...] = ()
    required_syntax_patterns: tuple[str, ...] = ()

    @property
    def required_references(self) -> tuple[str, ...]:
        if not self.should_trigger or self.reference is None:
            return ()
        return (self.reference, *self.secondary_references)


@dataclass(frozen=True)
class ErrorHandlingRule:
    value: str
    source_call: str
    normal_values: tuple[str, ...]


@dataclass(frozen=True)
class MethodInfo:
    region: str | None
    signature: str


def load_cases(path: Path) -> list[EvalCase]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvalError(f"Cannot read eval corpus {path}: {exc}") from exc
    if payload.get("version") != 1 or not isinstance(payload.get("cases"), list):
        raise EvalError("Eval corpus must contain version=1 and a cases array")

    result: list[EvalCase] = []
    seen: set[str] = set()
    for index, raw in enumerate(payload["cases"], start=1):
        if not isinstance(raw, dict):
            raise EvalError(f"Case #{index} must be an object")
        case_id = raw.get("id")
        if not isinstance(case_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", case_id):
            raise EvalError(f"Case #{index} has invalid id: {case_id!r}")
        if case_id in seen:
            raise EvalError(f"Duplicate case id: {case_id}")
        seen.add(case_id)
        required = _pattern_tuple(raw, "required_patterns", case_id)
        forbidden = _pattern_tuple(raw, "forbidden_patterns", case_id, required=False)
        activation = _pattern_tuple(raw, "activation_patterns", case_id, required=False)
        required_code = _pattern_tuple(
            raw, "required_code_patterns", case_id, required=False
        )
        required_code_blocks = _pattern_tuple(
            raw, "required_code_block_patterns", case_id, required=False
        )
        required_syntax = _pattern_tuple(
            raw, "required_syntax_patterns", case_id, required=False
        )
        forbidden_code = _pattern_tuple(
            raw, "forbidden_code_patterns", case_id, required=False
        )
        should_trigger = bool(raw.get("should_trigger", True))
        primary = raw.get("reference")
        if primary is not None and (
            not isinstance(primary, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]+\.md", primary)
        ):
            raise EvalError(f"Case {case_id} has invalid reference")
        secondary_raw = raw.get("secondary_references", [])
        if (not isinstance(secondary_raw, list)
                or not all(isinstance(item, str) for item in secondary_raw)):
            raise EvalError(f"Case {case_id} has invalid secondary_references")
        secondary = tuple(secondary_raw)
        if secondary and (primary is None or not should_trigger):
            raise EvalError(f"Case {case_id} cannot declare secondary_references without a positive primary reference")
        if (len(secondary) != len(set(secondary))
                or primary in secondary
                or any(not re.fullmatch(r"[A-Za-z0-9_-]+\.md", item) for item in secondary)):
            raise EvalError(f"Case {case_id} has invalid or duplicate secondary_references")
        rule_raw = raw.get("error_handling_rule")
        error_rule = None
        if rule_raw is not None:
            if (not isinstance(rule_raw, dict)
                    or not isinstance(rule_raw.get("value"), str)
                    or not re.fullmatch(r"[\wА-Яа-яЁё]+(?:\.[\wА-Яа-яЁё]+)+", rule_raw["value"])
                    or not isinstance(rule_raw.get("source_call"), str)
                    or not re.fullmatch(r"[\wА-Яа-яЁё]+(?:\.[\wА-Яа-яЁё]+)+", rule_raw["source_call"])
                    or set(rule_raw) != {"value", "source_call", "normal_values"}
                    or not isinstance(rule_raw.get("normal_values"), list)
                    or not 1 <= len(rule_raw["normal_values"]) <= 16
                    or "" not in rule_raw["normal_values"]
                    or not all(isinstance(v, str) for v in rule_raw["normal_values"])):
                raise EvalError(f"Case {case_id} has invalid error_handling_rule")
            error_rule = ErrorHandlingRule(rule_raw["value"], rule_raw["source_call"], tuple(rule_raw["normal_values"]))
        for pattern in (
            required + forbidden + activation + required_code + required_code_blocks
            + required_syntax + forbidden_code
        ):
            try:
                re.compile(pattern, re.I | re.S)
            except re.error as exc:
                raise EvalError(f"Invalid regex in {case_id}: {pattern!r}: {exc}") from exc
        task = raw.get("task")
        if not isinstance(task, str) or not task.strip():
            raise EvalError(f"Case {case_id} has no task")
        result.append(EvalCase(
            id=case_id,
            task=task.strip(),
            reference=primary,
            should_trigger=should_trigger,
            requires_bsl=bool(raw.get("requires_bsl", False)),
            required_patterns=required,
            forbidden_patterns=forbidden,
            activation_patterns=activation,
            required_code_patterns=required_code,
            required_code_block_patterns=required_code_blocks,
            forbidden_code_patterns=forbidden_code,
            error_handling_rule=error_rule,
            secondary_references=secondary,
            required_syntax_patterns=required_syntax,
        ))
    if not result:
        raise EvalError("Eval corpus is empty")
    return result


def load_reference_matrix(path: Path) -> tuple[dict[str, list[str]], list[str]]:
    """Load the checked-in reference -> eval case coverage manifest."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvalError(f"Cannot read reference matrix {path}: {exc}") from exc
    references = payload.get("references")
    unscoped = payload.get("unscoped_cases")
    if payload.get("version") != 1 or not isinstance(references, dict):
        raise EvalError("Reference matrix must contain version=1 and a references object")
    if not isinstance(unscoped, list):
        raise EvalError("Reference matrix must contain an unscoped_cases array")
    for reference, case_ids in references.items():
        if not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9_-]+\.md", reference):
            raise EvalError(f"Invalid reference matrix key: {reference!r}")
        if not isinstance(case_ids, list) or not all(
            isinstance(case_id, str) and case_id for case_id in case_ids
        ):
            raise EvalError(f"Reference {reference} must map to an array of case ids")
    if not all(isinstance(case_id, str) and case_id for case_id in unscoped):
        raise EvalError("unscoped_cases must contain case ids")
    return references, unscoped


def validate_reference_matrix(
    cases: list[EvalCase],
    references: dict[str, list[str]],
    unscoped_cases: list[str],
    references_dir: Path,
) -> dict[str, list[str]]:
    """Require the manifest, corpus, and shipped reference files to agree exactly."""
    if not references_dir.is_dir():
        raise EvalError(f"References directory not found: {references_dir}")
    shipped = {path.name for path in references_dir.glob("*.md") if path.is_file()}
    declared = set(references)
    if missing := sorted(shipped - declared):
        raise EvalError(f"Reference matrix is missing: {', '.join(missing)}")
    if unknown := sorted(declared - shipped):
        raise EvalError(f"Reference matrix names unknown files: {', '.join(unknown)}")

    cases_by_id = {case.id: case for case in cases}
    assignments: dict[str, set[str]] = {}
    for reference, case_ids in references.items():
        if len(case_ids) != len(set(case_ids)):
            raise EvalError(f"Reference matrix contains duplicate case in {reference}")
        for case_id in case_ids:
            if case_id not in cases_by_id:
                raise EvalError(f"Reference matrix names unknown eval case: {case_id}")
            assignments.setdefault(case_id, set()).add(reference)
    if len(unscoped_cases) != len(set(unscoped_cases)):
        raise EvalError("Reference matrix contains duplicate unscoped case")
    for case_id in unscoped_cases:
        if case_id not in cases_by_id:
            raise EvalError(f"Reference matrix names unknown eval case: {case_id}")
        if case_id in assignments:
            raise EvalError(f"Unscoped eval case also has references: {case_id}")

    expected_scoped = {case.id for case in cases if case.reference is not None}
    expected_unscoped = {case.id for case in cases if case.reference is None}
    if missing := sorted((expected_scoped - set(assignments)) | (expected_unscoped - set(unscoped_cases))):
        raise EvalError(f"Reference matrix does not assign eval cases: {', '.join(missing)}")
    if extra := sorted((set(assignments) - expected_scoped) | (set(unscoped_cases) - expected_unscoped)):
        raise EvalError(f"Reference matrix has extra assignments: {', '.join(extra)}")
    for case_id in expected_scoped:
        case = cases_by_id[case_id]
        expected = {case.reference, *case.secondary_references}
        actual = assignments.get(case_id, set())
        if actual != expected:
            raise EvalError(
                f"Reference matrix assignments for {case_id} are {sorted(actual)!r}, "
                f"expected {sorted(expected)!r}"
            )
    return {reference: list(case_ids) for reference, case_ids in references.items()}


def _pattern_tuple(
    raw: dict, key: str, case_id: str, *, required: bool = True
) -> tuple[str, ...]:
    value = raw.get(key, [] if not required else None)
    if not isinstance(value, list) or (required and not value):
        raise EvalError(f"Case {case_id} must define a non-empty {key} array")
    if not all(isinstance(item, str) and item for item in value):
        raise EvalError(f"Case {case_id} has invalid values in {key}")
    return tuple(value)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def skill_sha256(skill_dir: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(
        (item for item in skill_dir.rglob("*")
         if item.is_file() and not any(
             fnmatch.fnmatchcase(part, pattern)
             for part in item.relative_to(skill_dir).parts
             for pattern in SKILL_CACHE_PATTERNS
         )),
        key=lambda item: item.relative_to(skill_dir).as_posix(),
    ):
        digest.update(path.relative_to(skill_dir).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def validate_skill(skill_dir: Path) -> str:
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        raise EvalError(f"SKILL.md not found: {skill_md}")
    text = skill_md.read_text(encoding="utf-8")
    match = re.match(r"^---\s*\n(?P<frontmatter>.*?)\n---\s*\n", text, re.S)
    if not match:
        raise EvalError(f"Invalid frontmatter in {skill_md}")
    name_match = re.search(r"^name:\s*[\"']?([^\"'\s]+)", match.group("frontmatter"), re.M)
    description_match = re.search(r"^description:\s*(.+)$", match.group("frontmatter"), re.M)
    if not name_match or not description_match:
        raise EvalError("Skill frontmatter must contain name and description")
    name = name_match.group(1)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", name):
        raise EvalError(f"Invalid skill name: {name}")
    return name


def load_method_index(skill_dir: Path, bsl_src: Path | None) -> dict[str, dict[str, MethodInfo]]:
    if bsl_src is None:
        return {}
    common_modules = bsl_src / "CommonModules"
    if not common_modules.is_dir():
        raise EvalError(f"BSL source has no CommonModules directory: {bsl_src}")
    parser_path = skill_dir / "scripts" / "bsp_api.py"
    spec = importlib.util.spec_from_file_location("bsp_api_for_evals", parser_path)
    if spec is None or spec.loader is None:
        raise EvalError(f"Cannot load BSP API parser: {parser_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    index: dict[str, dict[str, MethodInfo]] = {}
    for module_path in sorted(common_modules.glob("*/Ext/Module.bsl")):
        methods: dict[str, MethodInfo] = {}
        for (method, region, signature, _doc,
             _start_line, _end_line) in module.parse_export_methods(module_path):
            methods[method] = MethodInfo(region=region, signature=signature)
        index[module_path.parents[1].name] = methods
    return index


def method_index_sha256(index: dict[str, dict[str, MethodInfo]]) -> str:
    payload = {module: {name: (method.region, method.signature) for name, method in methods.items()}
               for module, methods in index.items()}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def extract_jsonl(stdout: str) -> tuple[list[dict], list[str]]:
    events: list[dict] = []
    noise: list[str] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            noise.append(line)
            continue
        if isinstance(value, dict):
            events.append(value)
        else:
            noise.append(line)
    return events, noise


def final_message(events: Iterable[dict]) -> str:
    messages = []
    for event in events:
        if event.get("type") != "item.completed":
            continue
        item = event.get("item") or {}
        if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            messages.append(item["text"])
    return messages[-1] if messages else ""


def usage_from_events(events: Iterable[dict]) -> dict[str, int]:
    usage: dict[str, int] = {}
    for event in events:
        if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = {
                key: int(value)
                for key, value in event["usage"].items()
                if isinstance(value, (int, float))
            }
    return usage


def read_command_segment(text: str, start: int) -> str:
    """Take one reader's arguments without following another shell command."""
    quote = None
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if escaped:
            escaped = False
            continue
        if quote == '"' and char == "\\":
            escaped = True
            continue
        if char in "\"'":
            if quote == char:
                quote = None
            elif quote is None:
                quote = char
        elif quote is None and char in ";&|\r\n":
            return text[start:index]
    return text[start:]


def search_reader_targets(arguments: list[str]) -> list[str]:
    """Identify file operands, excluding rg/grep patterns and option values."""
    non_content = {"--files", "--files-with-matches", "--files-without-match",
                   "--count", "--count-matches", "--quiet"}
    pattern_options = {"-e", "--regexp", "-f", "--file"}
    value_options = pattern_options | {
        "-g", "--glob", "--iglob", "-t", "--type", "-T", "--type-not",
        "-A", "-B", "-C", "--after-context", "--before-context", "--context",
        "-m", "--max-count", "-r", "--replace", "--encoding", "--color",
        "--max-columns", "--max-depth", "--max-filesize", "--threads", "-j",
        "--dfa-size-limit", "--regex-size-limit", "--sort", "--sortr",
        "--path-separator", "--type-add", "--type-clear", "--engine",
    }
    operands = []
    explicit_pattern = False
    options = True
    index = 0
    while index < len(arguments):
        word = arguments[index]
        index += 1
        if options and word == "--":
            options = False
        elif options and word.startswith("-"):
            option, equals, _value = word.partition("=")
            if option in non_content or re.fullmatch(r"-[a-zA-Z]*[clLq][a-zA-Z]*", word):
                return []
            if option in pattern_options or word.startswith(("-e", "-f")):
                explicit_pattern = True
            if option in value_options and not equals:
                index += 1
        else:
            operands.append(word)
    return operands if explicit_pattern else operands[1:]


def python_reader_targets(arguments: list[str]) -> list[str]:
    """Infer literal file reads whose text reaches a top-level print expression."""
    try:
        code = arguments[arguments.index("-c") + 1]
        module = ast.parse(code)
    except (ValueError, IndexError, SyntaxError):
        return []

    # Values are deliberately small abstract states; unknown syntax never adds evidence.
    env: dict[str, tuple] = {}
    targets: list[str] = []
    factories = {"Path": True, "open": True, "print": True}

    def evaluate(node: ast.AST, scope: dict[str, tuple] | None = None) -> tuple | None:
        names = env if scope is None else scope
        if isinstance(node, ast.Constant):
            return ("const", node.value)
        if isinstance(node, ast.Name):
            return names.get(node.id)
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            source = evaluate(node.value, names)
            if source and source[0] == "path":
                return ("path", frozenset(str(PurePosixPath(path.replace("\\", "/")).parent)
                                         for path in source[1]))
            return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left, right = evaluate(node.left, names), evaluate(node.right, names)
            if left and left[0] == "path" and right and right[0] == "const" and isinstance(right[1], str):
                return ("path", frozenset(str(PurePosixPath(path.replace("\\", "/")) / right[1])
                                         for path in left[1]))
            return None
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "Path" and factories["Path"] and node.args:
                value = evaluate(node.args[0], names)
                return ("path", frozenset({value[1]})) if value and value[0] == "const" and isinstance(value[1], str) else None
            if isinstance(func, ast.Name) and func.id == "open" and factories["open"] and node.args:
                value = evaluate(node.args[0], names)
                return ("file", frozenset({value[1]})) if value and value[0] == "const" and isinstance(value[1], str) else None
            if isinstance(func, ast.Attribute):
                source = evaluate(func.value, names)
                if source is None:
                    return None
                if func.attr == "read_text" and source[0] == "path":
                    return ("text", source[1])
                if func.attr == "read" and source[0] == "file":
                    if node.keywords or len(node.args) > 1:
                        return None
                    if node.args:
                        size = evaluate(node.args[0], names)
                        if not size or size[0] not in {"const", "number"} or not isinstance(size[1], int) or size[1] == 0:
                            return None
                    return ("text", source[1])
                if func.attr == "splitlines" and source[0] == "text":
                    return ("lines", source[1])
            if isinstance(func, ast.Attribute) and func.attr == "join":
                source = evaluate(func.value, names)
                if source and source[0] == "const" and isinstance(source[1], str) and len(node.args) == 1:
                    joined = evaluate(node.args[0], names)
                    return ("text", joined[1]) if joined and joined[0] == "itertext" else None
            return None
        if isinstance(node, ast.Subscript):
            source = evaluate(node.value, names)
            if source and source[0] == "text":
                if isinstance(node.slice, ast.Slice):
                    parts = [evaluate(part, names) for part in (node.slice.lower, node.slice.upper, node.slice.step) if part is not None]
                    if not all(part and part[0] in {"const", "number"} and isinstance(part[1], int) for part in parts):
                        return None
                    bounds = [evaluate(part, names) if part is not None else None for part in (node.slice.lower, node.slice.upper, node.slice.step)]
                    start = bounds[0][1] if bounds[0] else 0
                    stop = bounds[1][1] if bounds[1] else None
                    step = bounds[2][1] if bounds[2] else 1
                    if start < 0 or (stop is not None and stop < 0) or step <= 0:
                        return None
                    if stop is not None and stop <= start:
                        return None
                return source
            if source and source[0] == "lines":
                index = node.slice
                if isinstance(index, ast.Slice):
                    parts = [evaluate(part, names) for part in (index.lower, index.upper, index.step) if part is not None]
                    valid = all(part and part[0] in {"const", "number"} and isinstance(part[1], int) for part in parts)
                    if valid:
                        bounds = [evaluate(part, names) if part is not None else None for part in (index.lower, index.upper, index.step)]
                        start = bounds[0][1] if bounds[0] else 0
                        stop = bounds[1][1] if bounds[1] else None
                        step = bounds[2][1] if bounds[2] else 1
                        valid = start >= 0 and (stop is None or stop >= 0) and step > 0
                        if valid and stop is not None and stop <= start:
                            return None
                else:
                    part = evaluate(index, names)
                    valid = bool(part and part[0] in {"const", "number"} and isinstance(part[1], int))
                return ("text", source[1]) if valid else None
            return None
        if isinstance(node, ast.JoinedStr):
            paths = set()
            for part in node.values:
                value = evaluate(part.value, names) if isinstance(part, ast.FormattedValue) else evaluate(part, names)
                if value and value[0] in {"text", "lines"}:
                    paths.update(value[1])
            return ("text", frozenset(paths)) if paths else ("const", "")
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
            left, right = evaluate(node.left, names), evaluate(node.right, names)
            if left and right and left[0] in {"const", "number"} and right[0] in {"const", "number"}:
                try:
                    value = left[1] + right[1] if isinstance(node.op, ast.Add) else left[1] - right[1]
                    return ("number", value) if isinstance(value, (int, float)) else None
                except TypeError:
                    return None
            return None
        if isinstance(node, ast.GeneratorExp) and len(node.generators) == 1:
            clause = node.generators[0]
            if clause.ifs:
                return None
            iterable = clause.iter
            values: list[tuple] = []
            if isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Name) and iterable.func.id == "range":
                if not isinstance(clause.target, ast.Name):
                    return None
                bounds = [evaluate(arg, names) for arg in iterable.args]
                if not 1 <= len(bounds) <= 3 or any(not b or b[0] not in {"const", "number"} or not isinstance(b[1], int) for b in bounds):
                    return None
                try:
                    sequence = range(*(b[1] for b in bounds))
                    if len(sequence) > 10000:
                        return None
                except (ValueError, OverflowError):
                    return None
                for item in sequence:
                    local = dict(names)
                    local[clause.target.id] = ("number", item)
                    value = evaluate(node.elt, local)
                    if value is None:
                        return None
                    values.append(value)
            elif isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Name) and iterable.func.id == "enumerate" and iterable.args:
                source = evaluate(iterable.args[0], names)
                if not source or source[0] != "lines":
                    return None
                # Enumerated lines are represented symbolically; only line values carry provenance.
                target = clause.target
                if not isinstance(target, (ast.Tuple, ast.List)) or len(target.elts) != 2 or not all(isinstance(x, ast.Name) for x in target.elts):
                    return None
                local = dict(names)
                local[target.elts[0].id] = ("number", 0)
                local[target.elts[1].id] = ("text", source[1])
                value = evaluate(node.elt, local)
                if value is None:
                    return None
                values.append(value)
            else:
                return None
            paths = set().union(*(value[1] for value in values if value[0] in {"text", "lines"})) if values else set()
            return ("itertext", frozenset(paths)) if paths else None
        return None

    for statement in module.body:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            for alias in statement.names:
                if alias.name == "*":
                    return []
                bound = alias.asname or (alias.name if isinstance(statement, ast.ImportFrom)
                                         else alias.name.split(".", 1)[0])
                env.pop(bound, None)
                if bound in factories:
                    factories[bound] = bool(
                        isinstance(statement, ast.ImportFrom)
                        and alias.name == bound
                        and ((statement.module == "pathlib" and bound == "Path")
                             or (statement.module == "builtins" and bound in {"open", "print"}))
                    )
        elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
            if isinstance(statement, ast.AnnAssign) and statement.value is None:
                return []
            value = evaluate(statement.value) if statement.value is not None else None
            targets_to_bind = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            if not all(isinstance(target, ast.Name) for target in targets_to_bind):
                return []
            for target in targets_to_bind:
                if target.id in factories:
                    factories[target.id] = False
                if value is None:
                    env.pop(target.id, None)
                else:
                    env[target.id] = value
        elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value
            if isinstance(call.func, ast.Name) and call.func.id == "print" and factories["print"]:
                if any(keyword.arg in {None, "file"} for keyword in call.keywords):
                    return []
                for argument in call.args:
                    value = evaluate(argument)
                    if value and value[0] in {"text", "lines"}:
                        targets.extend(value[1])
            else:
                return []
        else:
            return []
    return list(dict.fromkeys(targets))


def _reader_failure_paths(output: str) -> list[str]:
    """Extract paths explicitly named by common file-reader failures."""
    patterns = (
        re.compile(
            r"^(?:rg|grep|cat|type|Get-Content|Select-String)\s*:\s*"
            r"(?P<path>(?:[A-Za-z]:[\\/])?[^:\r\n]+):\s*"
            r"(?:No such file or directory|Permission denied|Access is denied|"
            r"Не удается найти|Не удаётся найти|Отказано в доступе|"
            r"[^\r\n]*\(os error \d+\))",
            re.IGNORECASE,
        ),
        re.compile(
            r"^(?:FileNotFoundError|PermissionError):.*?:\s*"
            r"['\"](?P<path>.+?)['\"]\s*$",
            re.IGNORECASE,
        ),
        re.compile(
            r"^(?:Get-Content|Select-String)\s*:\s*Cannot find path\s+"
            r"['\"](?P<path>.+?)['\"]\s+because\b",
            re.IGNORECASE,
        ),
    )
    # PowerShell colours stderr even with capture_output; normalize diagnostics only.
    # Keep the original tool output/commands intact for receipts and other checks.
    diagnostic_output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    paths = []
    for line in diagnostic_output.splitlines():
        for pattern in patterns:
            match = pattern.match(line.strip())
            if match:
                paths.append(match.group("path"))
                break
    return paths


def skill_activation_evidence(
    events: Iterable[dict], skill_name: str, reference: str | None = None
) -> list[str]:
    """Return observable reads of the staged skill or one exact reference."""
    skill_root = f".agents/skills/{skill_name.lower()}/"
    if reference is not None:
        expected_path = re.escape(f"{skill_root}references/{reference.lower()}")
        path_pattern = re.compile(
            rf"(?<![a-z0-9_.-]){expected_path}(?![a-z0-9_.-])"
        )
    else:
        skill_path = re.escape(skill_root)
        path_pattern = re.compile(
            rf"(?<![a-z0-9_.-]){skill_path}"
            rf"(?:skill\.md|references/[a-z0-9_-]+\.md)(?![a-z0-9_.-])"
        )

    def normalized_target(path: str) -> str:
        return re.sub(r"/+", "/", path.replace("\\", "/").lower()).removeprefix("./")

    def same_target(left: str, right: str) -> bool:
        left, right = normalized_target(left), normalized_target(right)
        return (
            left == right
            or left.endswith("/" + right)
            or right.endswith("/" + left)
        )

    evidence = []
    for event in events:
        if event.get("type") != "item.completed":
            continue
        item = event.get("item") or {}
        if item.get("type") != "command_execution":
            continue
        exit_code = item.get("exit_code")
        if exit_code is not None and exit_code != 0:
            continue
        command = str(item.get("command", ""))
        if not str(item.get("aggregated_output", "")).strip():
            continue
        body = command
        if re.search(r"\s-command\s", command, re.IGNORECASE):
            try:
                shell_arguments = shlex.split(command)
                command_index = next(
                    index for index, word in enumerate(shell_arguments)
                    if word.lower() == "-command"
                )
                body = shell_arguments[command_index + 1]
            except (ValueError, StopIteration, IndexError):
                continue
        failure_paths = _reader_failure_paths(str(item.get("aggregated_output", "")))
        for read in READ_COMMAND_RE.finditer(body):
            segment = read_command_segment(body, read.end())
            reader = read.group("reader").lower()
            targets = [segment]
            try:
                if reader in {"rg", "grep"}:
                    targets = search_reader_targets(shlex.split(segment.replace("\\", "/")))
                elif reader.startswith("python") or reader in {"py", "py.exe"}:
                    targets = python_reader_targets(shlex.split(segment))
                elif reader == "select-string" and re.search(r"(?:^|\s)-(?:list|quiet)\b", segment, re.IGNORECASE):
                    continue
                else:
                    targets = shlex.split(segment.replace("\\", "/"))
            except ValueError:
                continue
            matched_targets = [
                target for target in targets
                if path_pattern.search(normalized_target(target))
            ]
            readable_targets = [
                target for target in matched_targets
                if not any(same_target(target, failed_path) for failed_path in failure_paths)
            ]
            if not readable_targets:
                continue
            if command not in evidence:
                evidence.append(command)
            break
    return evidence


def reference_read_evidence(
    events: Iterable[dict], skill_name: str, references: Iterable[str]
) -> tuple[dict[str, list[str]], list[str]]:
    """Collect strict per-reference evidence and a compatibility flat union."""
    events = list(events)
    by_file = {
        reference: skill_activation_evidence(events, skill_name, reference)
        for reference in references
    }
    union = list(dict.fromkeys(command for evidence in by_file.values() for command in evidence))
    return by_file, union


def tool_output_decode_errors(events: Iterable[dict]) -> list[dict]:
    """Reject damaged tool text rather than score an answer based on unreadable input."""
    errors = []
    for event in events:
        item = event.get("item") or {}
        if (
            event.get("type") != "item.completed"
            or item.get("type") != "command_execution"
            or item.get("exit_code") not in (None, 0)
        ):
            continue
        output = str(item.get("aggregated_output", ""))
        # Codex can cut a UTF-8 code point at a native byte-truncation seam.
        # Only disregard the single replacement immediately beside its marker;
        # damage elsewhere (including a second replacement) still fails closed.
        seam = r"(?P<before>\ufffd)?(?P<marker>\r?\n\.\.\. \d+ bytes omitted \.\.\.\r?\n)(?P<after>\ufffd)?"
        def preserve_damage(match: re.Match) -> str:
            if bool(match.group("before")) + bool(match.group("after")) == 1:
                return match.group("marker")
            return match.group(0)
        output = re.sub(seam, preserve_damage, output)
        if replacement_characters := output.count("\ufffd"):
            errors.append({
                "command": str(item.get("command", "")),
                "replacement_characters": replacement_characters,
            })
    return errors


def bsl_code_views(code: str) -> tuple[str, str]:
    """Pair comment-free BSL with an aligned view masking string literals."""
    values = list(code)
    syntax = list(code)
    in_string = False
    index = 0
    while index < len(code):
        char = code[index]
        if in_string:
            if char not in "\r\n":
                syntax[index] = " "
            if char == '"':
                if index + 1 < len(code) and code[index + 1] == '"':
                    syntax[index + 1] = " "
                    index += 1
                else:
                    in_string = False
        elif char == '"':
            in_string = True
            syntax[index] = " "
        elif code.startswith("//", index):
            end = code.find("\n", index)
            end = len(code) if end < 0 else end
            for position in range(index, end):
                if code[position] not in "\r\n":
                    values[position] = syntax[position] = " "
            index = end - 1
        index += 1
    value_text, syntax_text = "".join(values), "".join(syntax)
    # Apply identical edits only to actual member access, not dotted text in
    # literals such as a handler name or a URL. The paired offsets stay aligned.
    for match in reversed(list(MEMBER_ACCESS_RE.finditer(syntax_text))):
        value_text = value_text[:match.start()] + "." + value_text[match.end():]
        syntax_text = syntax_text[:match.start()] + "." + syntax_text[match.end():]
    return value_text, syntax_text


def executable_pattern_hit(pattern: str, values: str, syntax: str) -> bool:
    """An assertion may inspect literal arguments but cannot start inside one."""
    for match in re.finditer(pattern, values, re.I | re.S):
        first_token = next((index for index in range(match.start(), match.end())
                            if not values[index].isspace()), None)
        if first_token is not None and not syntax[first_token].isspace():
            return True
    return False


def bsl_blocks(response: str) -> list[str]:
    blocks = [match.group("code") for match in BSL_FENCE_RE.finditer(response)]
    if blocks:
        return blocks
    if re.search(r"\b(?:Процедура|Функция)\b", response, re.I):
        return [response]
    return []


def warning_targets_same_call(context: str, code_syntax: str) -> bool:
    # Platform manager calls may have three components, e.g. Plans.Name.Method.
    # The two-component CALL_RE cannot identify their qualified method.
    nested_calls = {
        match.group("path").lower()
        for match in re.finditer(r"(?<![\w.])(?P<path>\w+\.\w+\.\w+)\s*\(", code_syntax)
    }
    code_calls = {
        (call.group("module").lower(), call.group("method").lower())
        for call in CALL_RE.finditer(code_syntax)
    }
    for clause in re.split(r"(?<=[.!?;:])\s+", context):
        # A Boolean result describes denied data access, not a forbidden API.
        # Remove only this explicit return-value predicate; independent warnings
        # in the same clause must still target the executable call.
        warning_clause = re.sub(
            r"\bвозвращает\s+`?Ложь`?\s*,?\s*если\s+"
            r"(?:чтение(?:\s+ссылки)?|доступ)\s+запрещ[её]н\w*\b", "", clause, flags=re.I,
        )
        if not NEGATIVE_BLOCK_RE.search(warning_clause):
            continue
        normalized_clause = normalize_member_access(warning_clause).lower()
        if any(re.search(r"(?<![\w.])" + re.escape(path) + r"(?![\w.])", normalized_clause)
               for path in nested_calls):
            return True
        references = {
            (reference.group("module").lower(), reference.group("method").lower())
            for reference in MEMBER_REFERENCE_RE.finditer(clause)
        }
        if code_calls.intersection(references):
            return True
        # An unqualified warning such as "Метод() не следует вызывать"
        # also targets a call, but never collapse different qualified modules.
        if not references:
            names = set(re.findall(r"\b(\w+)\s*\(", clause.lower()))
            if names.intersection(method for _, method in code_calls):
                return True
    return False


def negative_example_context(context: str, code_syntax: str) -> bool:
    """Require evidence that a warning labels this snippet, not other advice."""
    wrong_call = re.search(
        r"(?:^|(?<=[.!?])\s+)(?:ложн|ошибочн|неверн)\w*\s+"
        r"(?:очевидн\w*\s+)?вызов\s+"
        r"`(?P<module>\w+)\.(?P<method>\w+)\([^`]*\)`", context, re.I,
    )
    if wrong_call:
        named = (wrong_call.group("module").lower(), wrong_call.group("method").lower())
        executable_calls = {
            (call.group("module").lower(), call.group("method").lower())
            for call in CALL_RE.finditer(code_syntax)
        }
        if named not in executable_calls and not warning_targets_same_call(context, code_syntax):
            return False  # The named bad call belongs to another module.
    if re.search(
        r"(?:ложн\w*|ошибочн\w*|неправильн\w*|неверн\w*)\s+"
        r"(?:очевидн\w*\s+)?(?:пример|код|вариант|вызов|API|реализац|сигнатур)\w*|"
        r"(?:пример|код|вариант|вызов)\w*\s+(?:неверн|ошибочн|неправильн)\w*|"
        r"(?:неверно|ошибочно|неправильно)\s*:\s*$|антипаттерн|нельзя\s+так|"
        r"\bтак\b[^.\n]{0,40}\bнельзя\b|"
        r"\bтак(?:ой|ие)\s+(?:код|пример|вызов)\b[^.\n]{0,80}"
        r"(?:\bнельзя\b|\bне\s+(?:следует|нужно)\b)",
        context, re.I
    ):
        return True
    if warning_targets_same_call(context, code_syntax):
        return True
    if not NEGATIVE_BLOCK_RE.search(context):
        return False
    # Unnamed example labels still apply regardless of named references.
    if re.search(
        r"вызова?\s+вида|(?:\bв\s+частности\b|\bнапример\b)\s*[:,]?\s*$|"
        r"\bтаких\s+(?:публичных\s+)?(?:методов|вызовов)\b|"
        r"быть\s+не\s+долж", context, re.I
    ):
        return True
    # An instruction about extra arguments does not prohibit invoking the API.
    # Remove only that local predicate; retain any independent call prohibition.
    argument_scoped = re.sub(
        r"\bв\s+этот\s+(?:метод|вызов)\s+передава\w*\s+"
        r"не\s+(?:нужно|следует|надо|требуется)\b", "", context, flags=re.I,
    )
    # Declining an intermediate data lookup is not a prohibition on the
    # recommended API, even if the next clause says "this method returns ...".
    argument_scoped = re.sub(
        r"\b(?:промежуточно\s+)?получать\s+внутренн\w*\s+данн\w*\s+"
        r"не\s+(?:нужно|следует)\b", "", argument_scoped, flags=re.I,
    )
    if not NEGATIVE_BLOCK_RE.search(argument_scoped):
        return False
    deictic = re.search(r"\bэтот\s+(?:метод|вызов|код|пример)\b", argument_scoped, re.I)
    if not deictic:
        return False
    context = argument_scoped
    if re.search(r"\bэтот\s+код\b", deictic.group(), re.I):
        # "This code belongs before writing; don't invoke the procedure again"
        # warns about a separate action, not about the recommended snippet.
        scoped = re.sub(
            r"\bне\s+вызыва\w*\s+процедур\w*\s+повторно\b", "",
            context, flags=re.I,
        )
        if not NEGATIVE_BLOCK_RE.search(scoped):
            return False
    # "`OtherMethod` returns ...; this method is internal" refers to the
    # named method, not the preceding fence. Resolve only explicit method
    # subjects/labels; an argument name or arbitrary inline code is no evidence.
    named = list(re.finditer(
        r"\b(?:метод|вызов)\s+`(?P<label>\w+(?:\.\w+)?)`|"
        r"`(?P<subject>\w+(?:\.\w+)?)`\s+(?:возвращает|находится|относится)\b",
        context[:deictic.start()], re.I
    ))
    if not named:
        return True
    target = (named[-1].group("label") or named[-1].group("subject")).lower()
    calls = {(call.group("module").lower(), call.group("method").lower())
             for call in CALL_RE.finditer(code_syntax)}
    return (tuple(target.split(".")) in calls if "." in target
            else any(method == target for _, method in calls))


def suffix_warning_subject(context: str, code_syntax: str) -> str | None:
    """Resolve a warning's first named subject against calls in the prior fence."""
    subject = re.match(
        r"^\s*(?:\*\*Не перепутайте:\*\*\s*)?"
        r"(?:(?:ложн|ошибочн|неверн)\w*(?:\s+\w+){0,3}\s*[—:-]\s*)?"
        r"`(?P<module>[A-Za-zА-Яа-яЁё_][\w]*)(?:\.(?P<method>[A-Za-zА-Яа-яЁё_][\w]*)"
        r"(?:\([^`]*\))?)?`",
        context, re.I,
    )
    if subject is None:
        return None
    first_sentence = re.split(r"(?<=[.!?])\s+", context, maxsplit=1)[0]
    if not (NEGATIVE_BLOCK_RE.search(first_sentence)
            or re.search(r"\bслужебн\w*\b", first_sentence, re.I)):
        return None
    calls = {
        (call.group("module").lower(), call.group("method").lower())
        for call in CALL_RE.finditer(code_syntax)
    }
    # Platform managers can be indexed before calling a method.
    calls.update(
        (call.group("module").lower(), call.group("method").lower())
        for call in re.finditer(
            r"(?<![\w.])(?P<module>[A-Za-zА-Яа-яЁё_]\w*)\s*"
            r"\[[^\]\r\n]{1,120}\]\s*\.\s*(?P<method>[A-Za-zА-Яа-яЁё_]\w*)\s*\(",
            code_syntax,
        )
    )
    if not calls:
        return None
    module = subject.group("module").lower()
    method = subject.group("method")
    if any(name == module and (method is None or call == method.lower()) for name, call in calls):
        return "same"
    return "other"


def executable_bsl_blocks(response: str) -> list[str]:
    """Exclude fenced snippets explicitly presented as incorrect examples."""
    matches = list(BSL_FENCE_RE.finditer(response))
    if not matches:
        return bsl_blocks(response)
    negative = []
    for index, match in enumerate(matches):
        previous_end = matches[index - 1].end() if index else 0
        prefix = response[max(previous_end, match.start() - 240):match.start()]
        immediate_prefix = re.split(r"\n\s*\n", prefix.rstrip())[-1]
        prefix_paragraph = immediate_prefix
        sentences = re.split(r"(?<=[.!?])\s+", immediate_prefix)
        # A correction can contain "the advice is wrong" before the actual
        # recommendation. Use its nearest sentence, except connecting labels.
        if sentences:
            if re.fullmatch(r"(?:в частности|например)\s*[:.]?", sentences[-1], re.I):
                # A connecting label inherits only its nearest sentence, not
                # an earlier denial about a different method in the paragraph.
                immediate_prefix = " ".join(sentences[-2:])
            else:
                immediate_prefix = sentences[-1]
        next_start = matches[index + 1].start() if index + 1 < len(matches) else len(response)
        suffix = response[match.end():min(next_start, match.end() + 320)]
        immediate_suffix = re.split(r"\n\s*\n", suffix.lstrip())[0]
        code = match.group("code")
        first_comments = "\n".join(
            line for line in code.splitlines()[:3] if line.lstrip().startswith("//")
        )
        code_syntax = bsl_code_views(code)[1]
        suffix_negative = negative_example_context(immediate_suffix, code_syntax)
        subject = suffix_warning_subject(immediate_suffix, code_syntax)
        if subject == "same":
            suffix_negative = True
        elif subject == "other" and not warning_targets_same_call(immediate_suffix, code_syntax):
            suffix_negative = False
        if (index + 1 < len(matches) and immediate_suffix.rstrip().endswith(":")
                and immediate_suffix.strip() in response[match.end():matches[index + 1].start()]):
            # A heading introducing the next fence does not label this one.
            suffix_negative = False
        prefix_negative = (
            warning_targets_same_call(prefix_paragraph, code_syntax)
            or negative_example_context(immediate_prefix, code_syntax)
        )
        # A hook declaration is not a direct call. No implementation exemption
        # is needed: matching is against actual qualified calls in its body.
        negative.append(
            prefix_negative or suffix_negative
            or negative_example_context(first_comments, code_syntax)
        )

    # Propagate negative context across adjacent alternatives such as
    # ``bad_call_one(...)`` / "или" / ``bad_call_two(...)``.
    changed = True
    while changed:
        changed = False
        for index in range(len(matches) - 1):
            bridge = response[matches[index].end():matches[index + 1].start()].strip()
            if NEGATIVE_CONNECTOR_RE.fullmatch(bridge) and (
                negative[index] or negative[index + 1]
            ):
                if not negative[index] or not negative[index + 1]:
                    negative[index] = negative[index + 1] = True
                    changed = True

    return [
        match.group("code")
        for match, is_negative in zip(matches, negative)
        if not is_negative
    ]


def normalize_member_access(text: str) -> str:
    return MEMBER_ACCESS_RE.sub(".", text)


def error_handling_rule_satisfied(blocks: list[str], rule: ErrorHandlingRule) -> bool:
    """Interpret a bounded declarative subset of BSL error handling; never execute it."""
    if len(blocks) > 128 or sum(map(len, blocks)) > 65536:
        return False
    root = rule.value.split(".", 1)[0].lower()
    scenarios = (*rule.normal_values, "__OTHER_ERROR_STATUS__")

    # AST nodes are immutable tuples: ("stmt", id, values, syntax) or
    # ("if", ((condition, body), ...), else_body). Each fence is parsed once.
    parsed_fences = []
    for block in blocks:
        values, syntax = bsl_code_views(block)
        if len(syntax) > 65536:
            return False
        statements = []
        start = 0
        depth = 0
        for pos, char in enumerate(syntax):
            if char == "(":
                depth += 1
                if depth > 32: return False
            elif char == ")":
                depth -= 1
                if depth < 0: return False
            elif char == ";" and depth == 0:
                statements.append((values[start:pos].strip(), syntax[start:pos].strip()))
                start = pos + 1
            elif char in "\r\n" and depth == 0:
                # Newlines delimit ordinary statements; header continuation is joined below.
                statements.append((values[start:pos].strip(), syntax[start:pos].strip()))
                start = pos + 1
            if len(statements) > 4096: return False
        if depth: return False
        if values[start:].strip(): statements.append((values[start:].strip(), syntax[start:].strip()))
        # Join multiline parenthesized calls are already retained; join split If headers.
        compact = []
        for original, visible in statements:
            if not visible: continue
            if compact and re.match(r"^(?:И|ИЛИ|AND|OR)\b", visible.strip(), re.I) and re.match(r"^Если\b", compact[-1][1].strip(), re.I):
                a, b = compact.pop(); compact.append((a + " " + original, b + " " + visible))
            elif compact and re.match(r"^(?:Тогда)\b", visible.strip(), re.I) and re.match(r"^Если\b", compact[-1][1].strip(), re.I):
                a, b = compact.pop(); compact.append((a + " " + original, b + " " + visible))
            elif compact and re.match(r"^ВызватьИсключение\s*$", compact[-1][1].strip(), re.I):
                a, b = compact.pop(); compact.append((a + " " + original, b + " " + visible))
            else: compact.append((original, visible))
        index_counter = [0]
        def parse_sequence(i, stops=(), level=0):
            if level > 32:
                raise ValueError
            nodes = []
            while i < len(compact):
                original, visible = compact[i]
                key = visible.strip().split(None, 1)[0].lower() if visible.strip() else ""
                if key in stops: return tuple(nodes), i, key
                if re.match(r"^(?:для|пока|попытка|исключение|перейти|прервать|продолжить|возврат|процедура|функция)\b", visible, re.I):
                    raise ValueError
                if key == "если":
                    branches = []
                    cond = re.match(r"^Если\s+(.+?)\s+Тогда\s*$", original, re.I | re.S)
                    if not cond: raise ValueError
                    body, i, stop = parse_sequence(i + 1, ("иначеесли", "иначе", "конецесли"), level + 1)
                    branches.append((cond.group(1), body))
                    while stop == "иначеесли":
                        cond = re.match(r"^ИначеЕсли\s+(.+?)\s+Тогда\s*$", compact[i][0], re.I | re.S)
                        if not cond: raise ValueError
                        body, i, stop = parse_sequence(i + 1, ("иначеесли", "иначе", "конецесли"), level + 1)
                        branches.append((cond.group(1), body))
                    else_body = ()
                    if stop == "иначе": else_body, i, stop = parse_sequence(i + 1, ("конецесли",), level + 1)
                    if stop != "конецесли": raise ValueError
                    nodes.append(("if", tuple(branches), else_body)); i += 1; continue
                if key in ("иначе", "иначеесли", "конецесли"): raise ValueError
                index_counter[0] += 1
                nodes.append(("stmt", index_counter[0], original, visible)); i += 1
            return tuple(nodes), i, ""
        try:
            tree, end, stop = parse_sequence(0)
            if end != len(compact) or stop: raise ValueError
            parsed_fences.append(tree)
        except (ValueError, RecursionError):
            parsed_fences.append(None)

    def split_expression(expr, pattern):
        """Split only at unquoted top-level operators/argument separators."""
        parts, start, depth, quoted, pos = [], 0, 0, False, 0
        while pos < len(expr):
            char = expr[pos]
            if char == '"':
                if quoted and pos + 1 < len(expr) and expr[pos + 1] == '"':
                    pos += 2
                    continue
                quoted = not quoted
            elif not quoted:
                depth += (char == "(") - (char == ")")
                if depth == 0:
                    match = re.match(pattern, expr[pos:], re.I)
                    if match:
                        parts.append(expr[start:pos])
                        pos += match.end()
                        start = pos
                        continue
            pos += 1
        parts.append(expr[start:])
        return parts

    def interpret(tree, scenario):
        if tree is None: return None
        env = {}
        provenance = set()
        bound = False
        events = []
        def resolve(expr):
            expr = normalize_member_access(expr.strip())
            lit = re.fullmatch(r'"((?:[^"]|"")*)"', expr, re.S)
            if lit: return lit.group(1).replace('""', '"'), False
            if expr.lower() == rule.value.lower() and bound: return scenario, True
            if re.fullmatch(r"[A-Za-z_А-Яа-яЁё][\wА-Яа-яЁё]*", expr):
                name = expr.lower()
                return env.get(name), name in provenance
            pieces = split_expression(expr, r"\+")
            if len(pieces) > 1:
                values = [resolve(x) for x in pieces]
                if all(v[0] is not None for v in values): return "".join(v[0] for v in values), any(v[1] for v in values)
            return None, False
        ops = [0]
        def condition(expr, level=0):
            ops[0] += 1
            if level > 32 or ops[0] > 128: return None
            expr = expr.strip()
            while expr.startswith("(") and expr.endswith(")"):
                dep = 0; enclosed = True
                for p,ch in enumerate(expr):
                    dep += (ch == "(") - (ch == ")")
                    if dep == 0 and p < len(expr)-1: enclosed = False; break
                if not enclosed: break
                expr = expr[1:-1].strip()
            for pattern, is_or in ((r"\s+(?:ИЛИ|OR)\s+", True),
                                   (r"\s+(?:И|AND)\s+", False)):
                pieces = split_expression(expr, pattern)
                if len(pieces) > 1:
                    results = [condition(piece, level + 1) for piece in pieces]
                    if any(result is None for result in results):
                        return None
                    return any(results) if is_or else all(results)
            m = re.match(r"^Не\s+", expr, re.I)
            if m:
                v=condition(expr[m.end():],level+1); return None if v is None else not v
            m = re.fullmatch(r"(ПустаяСтрока|ЗначениеЗаполнено)\s*\((.*)\)", expr, re.I|re.S)
            if m:
                val,prov=resolve(m.group(2))
                if val is None or not prov: return None
                return (val == "") if m.group(1).lower()=="пустаястрока" else (val != "")
            m = re.fullmatch(r"(.+?)\s*(<>|=)\s*(.+)", expr, re.S)
            if m:
                a,ap=resolve(m.group(1)); b,bp=resolve(m.group(3))
                if a is None or b is None or not (ap or bp): return None
                return (a==b) if m.group(2)=="=" else (a!=b)
            return None
        def run(nodes):
            nonlocal bound
            for node in nodes:
                if node[0]=="if":
                    chosen=False
                    for cond,body in node[1]:
                        result=condition(cond)
                        if result is None: return False
                        if result:
                            if not run(body): return False
                            chosen=True; break
                    if not chosen and not run(node[2]): return False
                    continue
                _, ident, original, visible = node
                assign=re.match(r"^([\wА-Яа-яЁё]+(?:\.[\wА-Яа-яЁё]+)*)\s*=\s*(.+)$", original, re.S)
                if assign:
                    lhs,rhs=normalize_member_access(assign.group(1)),assign.group(2).strip()
                    if lhs.lower()==root:
                        bound=False; env.clear(); provenance.clear()
                        call=re.match(r"^([\wА-Яа-яЁё]+(?:\.[\wА-Яа-яЁё]+)*)\s*\(", normalize_member_access(rhs))
                        if call and call.group(1).lower()==rule.source_call.lower(): bound=True; env[root]=scenario
                    elif lhs.lower().startswith(root+"."):
                        bound=False; env.clear(); provenance.clear()
                    else:
                        name=lhs.lower(); val,prov=resolve(rhs); env[name]=val
                        if prov: provenance.add(name)
                        else: provenance.discard(name)
                    continue
                if not bound: continue
                # Effects are identified by exact call head; args may span lines.
                if re.match(r"^ВызватьИсключение\b", visible, re.I):
                    events.append((ident, "raise", scenario not in rule.normal_values, False)); continue
                call=re.match(r"^([\wА-Яа-яЁё]+(?:\.[\wА-Яа-яЁё]+)?)\s*\((.*)\)\s*;?$", visible, re.S)
                if call and call.group(1).lower() in {"сообщить", "записьжурналарегистрации", "общегоназначения.сообщитьпользователю"}:
                    arg=original[original.find("(")+1:original.rfind(")")]
                    # Only supported expressions carry status data, not identifier
                    # words in literals or arbitrary nested function arguments.
                    prov = any(resolve(part)[1] for part in split_expression(arg, r","))
                    events.append((ident,"report",False,bool(prov)))
            return True
        try:
            completed = run(tree)
        except RecursionError:
            return None
        if not completed or not bound: return None
        return events

    for fence_index, tree in enumerate(parsed_fences):
        status_events = [interpret(tree, scenario) for scenario in scenarios]
        if any(events is None for events in status_events):
            continue
        normal_events = status_events[:-1]
        error_events = status_events[-1]
        # A raise in a normal trace invalidates this fence. Provenance-bearing
        # reports are valid anywhere; constant effects require error-only execution.
        if any(any(kind == "raise" for _, kind, _, _ in events) for events in normal_events):
            continue
        valid_normal_locations = {
            ident for events in normal_events for ident, kind, _, _ in events
            if kind == "report"
        }
        proven_error = any(kind == "raise" or (kind == "report" and prov)
                           for _, kind, _, prov in error_events)
        constant_error_only = any(
            ident not in valid_normal_locations and not prov
            for ident, kind, _, prov in error_events
            if kind in ("report", "raise")
        )
        if proven_error or constant_error_only:
            return True
    return False


def labeled_server_progress_fragment(response: str, executable_blocks: list[str]) -> bool:
    """Accept a server-function *fragment* only when its adjacent label binds it.

    The progress task asks for a fragment inside an already running function;
    prose elsewhere and client-only fences cannot supply that context.
    """
    previous_end = 0
    for match in BSL_FENCE_RE.finditer(response):
        prefix = response[previous_end:match.start()]
        previous_end = match.end()
        label = re.sub(r"\*\*", "", re.split(r"\n\s*\n", prefix.rstrip())[-1]).strip()
        if not re.fullmatch(
            r"(?:для\s+БСП\s+3\.1\.11\s+)?(?:добавьте\s+)?"
            r"(?:внутри|в\s+тело|в\s+теле)\s+(?:уже\s+)?(?:выполняемой\s+)?"
            r"(?:в\s+фоне\s+)?серверной\s+функции"
            r"(?:,\s+которую\s+выполняет\s+длительная\s+операция)?"
            r"(?:\s+(?:сообщайте\s+процент\s+после\s+обработки\s+очередной\s+порции|"
            r"сообщение\s+о\s+ходе\s+работы))?:", label, re.I,
        ):
            continue
        code = match.group("code")
        if code not in executable_blocks:
            continue
        syntax = bsl_code_views(code)[1]
        if re.search(r"&НаКлиенте\b|ДлительныеОперацииКлиент\.", syntax, re.I):
            continue
        if re.search(r"\bДлительныеОперации\.СообщитьПрогресс\s*\(", syntax, re.I):
            return True
    return False


def score_response(
    case: EvalCase,
    response: str,
    method_index: dict[str, dict[str, MethodInfo]],
    *,
    skill_activated: bool = False,
    require_activation: bool = False,
    reference_read: bool = False,
    require_reference: bool = False,
) -> dict:
    flags = re.I | re.S
    normalized_response = normalize_member_access(response)
    required_hits = [
        bool(re.search(pattern, normalized_response, flags))
        for pattern in case.required_patterns
    ]
    blocks = bsl_blocks(response)
    executable_blocks = executable_bsl_blocks(response)
    code_views = [bsl_code_views(code) for code in executable_blocks]
    bsl_text, bsl_syntax = bsl_code_views("\n".join(executable_blocks))
    required_code_hits = [
        executable_pattern_hit(pattern, bsl_text, bsl_syntax)
        for pattern in case.required_code_patterns
    ]
    # Control-flow assertions inspect syntax only: strings cannot supply an effect.
    required_syntax_hits = [
        any(re.search(pattern, syntax, flags) for _values, syntax in code_views)
        for pattern in case.required_syntax_patterns
    ]
    # Each block-pattern must be demonstrated in a distinct executable fence.
    # Greedy matching is sufficient because eval patterns describe disjoint steps.
    unmatched_blocks = set(range(len(executable_blocks)))
    required_code_block_hits = []
    for pattern_index, pattern in enumerate(case.required_code_block_patterns):
        matching_block = next(
            (
                index for index in sorted(unmatched_blocks)
                if executable_pattern_hit(pattern, *code_views[index])
            ),
            None,
        )
        if (matching_block is None and case.id == "neutral-background-progress"
                and pattern_index == 0
                and labeled_server_progress_fragment(response, executable_blocks)):
            # The second pattern still requires a distinct client fence.
            matching_block = next(
                (index for index in sorted(unmatched_blocks)
                 if re.search(r"\bДлительныеОперации\.СообщитьПрогресс\s*\(",
                              code_views[index][1], re.I)
                 and not re.search(r"&НаКлиенте\b|ДлительныеОперацииКлиент\.",
                                   code_views[index][1], re.I)),
                None,
            )
        required_code_block_hits.append(matching_block is not None)
        if matching_block is not None:
            unmatched_blocks.remove(matching_block)
    forbidden_hits = [
        pattern for pattern in case.forbidden_patterns + case.forbidden_code_patterns
        if executable_pattern_hit(pattern, bsl_text, bsl_syntax)
    ]
    grounding_patterns = case.activation_patterns or case.required_patterns
    grounding_hits = sum(
        bool(re.search(pattern, normalized_response, flags))
        for pattern in grounding_patterns
    )
    response_grounded = grounding_hits > 0

    calls = []
    invalid_methods = []
    unsafe_calls = []
    for _values, syntax in code_views:
        for match in CALL_RE.finditer(syntax):
            module_name = match.group("module")
            method_name = match.group("method")
            if module_name not in method_index:
                continue
            call = f"{module_name}.{method_name}"
            calls.append(call)
            info = method_index[module_name].get(method_name)
            if info is None:
                invalid_methods.append(call)
                continue
            if module_name.endswith("Переопределяемый") or info.region in SERVICE_REGIONS:
                unsafe_calls.append({"call": call, "region": info.region})

    error_rule_hit = (
        error_handling_rule_satisfied(executable_blocks, case.error_handling_rule)
        if case.error_handling_rule is not None else True
    )
    expected_ok = (
        all(required_hits)
        and all(required_code_hits)
        and all(required_code_block_hits)
        and all(required_syntax_hits)
        and error_rule_hit
    )
    activation_ok = skill_activated if case.should_trigger else not skill_activated
    reference_ok = reference_read if require_reference else True
    bsl_ok = any(syntax.strip() for _values, syntax in code_views) if case.requires_bsl else True
    quality_passed = (
        bool(response.strip())
        and expected_ok
        and bsl_ok
        and not forbidden_hits
        and not invalid_methods
        and not unsafe_calls
    )
    passed = (
        quality_passed
        and (activation_ok if require_activation else True)
        and reference_ok
    )
    known_calls = len(calls)
    method_accuracy = (
        (known_calls - len(invalid_methods)) / known_calls if known_calls else None
    )
    return {
        "passed": passed,
        "quality_passed": quality_passed,
        "activated": skill_activated,
        "activation_ok": activation_ok,
        "reference_read": reference_read,
        "reference_ok": reference_ok,
        "missing_reference": require_reference and not reference_read,
        "error_handling_rule_passed": error_rule_hit if case.error_handling_rule else None,
        "response_grounded": response_grounded,
        "expected_hits": (
            sum(required_hits) + sum(required_code_hits) + sum(required_code_block_hits)
            + sum(required_syntax_hits) + int(case.error_handling_rule is not None and error_rule_hit)
        ),
        "expected_total": (
            len(required_hits) + len(required_code_hits) + len(required_code_block_hits)
            + len(required_syntax_hits) + int(case.error_handling_rule is not None)
        ),
        "expected_score": (
            (sum(required_hits) + sum(required_code_hits) + sum(required_code_block_hits)
             + sum(required_syntax_hits) + int(case.error_handling_rule is not None and error_rule_hit))
            / (len(required_hits) + len(required_code_hits) + len(required_code_block_hits)
               + len(required_syntax_hits) + int(case.error_handling_rule is not None))
        ),
        "missing_patterns": [
            pattern for pattern, hit in zip(case.required_patterns, required_hits) if not hit
        ] + [
            pattern for pattern, hit in zip(case.required_code_patterns, required_code_hits)
            if not hit
        ] + [
            pattern for pattern, hit in zip(case.required_syntax_patterns, required_syntax_hits)
            if not hit
        ],
        "missing_syntax_patterns": [
            pattern for pattern, hit in zip(case.required_syntax_patterns, required_syntax_hits)
            if not hit
        ],
        "missing_code_patterns": [
            pattern for pattern, hit in zip(case.required_code_patterns, required_code_hits)
            if not hit
        ] + ([f"error_handling_rule:{case.error_handling_rule.value}"]
             if case.error_handling_rule is not None and not error_rule_hit else []),
        "missing_code_block_patterns": [
            pattern for pattern, hit in zip(
                case.required_code_block_patterns, required_code_block_hits
            ) if not hit
        ],
        "forbidden_hits": forbidden_hits,
        "has_bsl": bool(blocks),
        "known_module_calls": calls,
        "invalid_methods": sorted(set(invalid_methods)),
        "unsafe_calls": unsafe_calls,
        "method_accuracy": method_accuracy,
    }


def resolve_cdx(command: str) -> str:
    path = Path(command)
    if path.is_file():
        return str(path.resolve())
    resolved = shutil.which(command)
    if not resolved:
        raise EvalError(f"Codex launcher not found: {command}")
    return resolved


def find_conflicting_skills(workdir: Path, skill_name: str, target: Path) -> list[Path]:
    conflicts: list[Path] = []
    current = workdir.resolve()
    while True:
        candidate = current / ".agents" / "skills" / skill_name / "SKILL.md"
        if candidate.is_file() and candidate.parent != target.resolve():
            conflicts.append(candidate)
        if current.parent == current:
            break
        current = current.parent
    home_candidate = Path.home() / ".agents" / "skills" / skill_name / "SKILL.md"
    if home_candidate.is_file():
        conflicts.append(home_candidate)
    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    legacy = codex_home / "skills" / skill_name / "SKILL.md"
    if legacy.is_file():
        conflicts.append(legacy)
    return sorted(set(path.resolve() for path in conflicts))


@contextmanager
def staged_skill(skill_dir: Path, target: Path) -> Iterator[None]:
    if target.exists() or target.is_symlink():
        raise EvalError(f"Refusing to overwrite existing staged skill: {target}")
    skills_dir = target.parent
    agents_dir = skills_dir.parent
    created = []
    try:
        for directory in (agents_dir, skills_dir):
            try:
                directory.mkdir(parents=directory == agents_dir)
                created.append(directory)
            except FileExistsError:
                if not directory.is_dir() or directory.is_symlink():
                    raise EvalError(f"Invalid staging directory: {directory}") from None
        try:
            target.mkdir()
        except FileExistsError:
            raise EvalError(f"Refusing to overwrite existing staged skill: {target}") from None
        try:
            shutil.copytree(skill_dir, target, dirs_exist_ok=True, ignore=shutil.ignore_patterns(*SKILL_CACHE_PATTERNS))
            yield
        finally:
            if target.exists():
                shutil.rmtree(target)
    finally:
        for directory in reversed(created):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()


def build_cdx_command(
    cdx: str,
    case: EvalCase,
    workdir: Path,
    model: str | None,
    reasoning_effort: str | None,
    *,
    platform_name: str | None = None,
) -> list[str]:
    platform_name = platform_name or os.name
    command = [
        cdx,
        "exec",
        "--json",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--sandbox",
        "read-only",
    ]
    if platform_name == "nt":
        # With user config ignored, Codex has no Windows sandbox backend and
        # fails closed by rejecting even read-only shell commands. Select the
        # restricted-token backend explicitly while keeping evals isolated
        # from all other user settings.
        command.extend([
            "-c", 'windows.sandbox="unelevated"',
            "-c", "allow_login_shell=false",
            "-c", 'shell_environment_policy.set.PYTHONIOENCODING="utf-8"',
            "-c", 'shell_environment_policy.set.PYTHONUTF8="1"',
            "-c", "developer_instructions=" + json.dumps(WINDOWS_READING_INSTRUCTIONS),
        ])
    command.extend(["-C", str(workdir)])
    if model:
        command.extend(["--model", model])
    if reasoning_effort:
        command.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])
    command.append(case.task)
    return command


def run_cdx(
    cdx: str,
    case: EvalCase,
    workdir: Path,
    artifact_dir: Path,
    phase: str,
    run_number: int,
    model: str | None,
    reasoning_effort: str | None,
    timeout: int,
    skill_name: str,
) -> dict:
    command = build_cdx_command(cdx, case, workdir, model, reasoning_effort)

    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=workdir,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        completed = None
        timed_out = True
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
    elapsed = time.monotonic() - started
    if completed is not None:
        stdout = completed.stdout
        stderr = completed.stderr
        returncode = completed.returncode
    else:
        returncode = 124

    prefix = f"{case.id}.{phase}.{run_number}"
    (artifact_dir / f"{prefix}.jsonl").write_text(stdout, encoding="utf-8")
    (artifact_dir / f"{prefix}.stderr.txt").write_text(stderr, encoding="utf-8")
    events, noise = extract_jsonl(stdout)
    response = final_message(events)
    activation_evidence = skill_activation_evidence(events, skill_name)
    reference_reads, reference_evidence = reference_read_evidence(
        events, skill_name, case.required_references
    )
    tool_policy_blocked = "blocked by policy" in stderr
    (artifact_dir / f"{prefix}.response.md").write_text(response, encoding="utf-8")
    return {
        "returncode": returncode,
        "timed_out": timed_out,
        "tool_policy_blocked": tool_policy_blocked,
        "tool_output_decode_errors": tool_output_decode_errors(events),
        "elapsed_seconds": round(elapsed, 3),
        "usage": usage_from_events(events),
        "response": response,
        "skill_activated": bool(activation_evidence),
        "activation_evidence": activation_evidence,
        "expected_reference_read": bool(case.required_references) and all(reference_reads.values()),
        "reference_evidence": reference_evidence,
        "reference_reads": {reference: bool(evidence) for reference, evidence in reference_reads.items()},
        "reference_evidence_by_file": reference_reads,
        "json_events": len(events),
        "stdout_noise": noise,
        "stderr_tail": stderr[-4000:],
        "hard_usage_limit": hard_usage_limit_observed({
            "returncode": returncode, "stderr_tail": stderr, "stdout_noise": noise,
            "provider_errors": [event.get("error") or event.get("message") for event in events
                                if event.get("type") in {"error", "turn.failed"}],
        }),
    }


HARD_USAGE_LIMIT_RE = re.compile(r"you[’'‘]ve\s+hit\s+your\s+usage\s+limit", re.I)


def hard_usage_limit_observed(execution: dict) -> bool:
    """Recognize the confirmed hard usage-limit response, not transient 429s."""
    if not execution.get("returncode"):
        return False
    sources = [execution.get("stderr_tail", ""), *execution.get("stdout_noise", []),
               *execution.get("provider_errors", [])]
    return any(HARD_USAGE_LIMIT_RE.search(str(source)) for source in sources)


def infrastructure_reason(execution: dict) -> str | None:
    """Return a stable category for failures outside skill-content quality."""
    if execution.get("hard_usage_limit") or hard_usage_limit_observed(execution):
        return "hard_usage_limit"
    if execution.get("timed_out"):
        return "timeout"
    if execution.get("native_isolation_reasons"):
        return "native_isolation"
    if execution.get("pi_scope_error") and execution.get("json_events"):
        return "pi_isolation"
    if execution.get("tool_policy_blocked"):
        return "sandbox_policy"
    if execution.get("tool_output_decode_errors"):
        return "tool_output_encoding"
    stderr = str(execution.get("stderr_tail", ""))
    if execution.get("returncode", 0) != 0 or not str(execution.get("response", "")).strip():
        for reason, pattern in INFRASTRUCTURE_PATTERNS:
            if pattern.search(stderr):
                return reason
    if execution.get("returncode", 0) != 0:
        return "process_error"
    return None


def execution_status(execution: dict) -> str:
    """Classify one attempted run without conflating quality and infrastructure."""
    if infrastructure_reason(execution) is not None:
        return "infrastructure_failed"
    if not str(execution.get("response", "")).strip():
        return "incomplete"
    score = execution.get("score")
    if not isinstance(score, dict):
        return "incomplete"
    return "completed" if score.get("passed", False) else "quality_failed"


def majority(values: Iterable[bool]) -> bool:
    items = list(values)
    return sum(items) >= (len(items) // 2 + 1)


def resume_run_matrix(
    cases: list[EvalCase], runs: int, stored: dict[str, list[dict | None]] | None
) -> list[list[dict | None]]:
    """Restore durable outcomes; retry missing, incomplete, and infrastructure failures."""
    stored = stored or {}
    matrix: list[list[dict | None]] = []
    for case in cases:
        previous = stored.get(case.id, [])
        case_runs: list[dict | None] = []
        for run_index in range(runs):
            run = previous[run_index] if run_index < len(previous) else None
            if isinstance(run, dict):
                status = run.get("status") or execution_status(run)
                if status in {"completed", "quality_failed"}:
                    case_runs.append(run)
                    continue
            case_runs.append(None)
        matrix.append(case_runs)
    return matrix


def execute_run_matrix(
    cases: list[EvalCase],
    runs: int,
    jobs: int,
    execute: Callable[[EvalCase, int], dict],
    on_run_complete: Callable[[int, int, list[list[dict | None]]], None] | None = None,
    initial_matrix: list[list[dict | None]] | None = None,
) -> list[list[dict | None]]:
    """Execute missing runs; leave undispatched slots empty after hard quota stop."""
    matrix = initial_matrix or [[None] * runs for _ in cases]
    if len(matrix) != len(cases) or any(len(case_runs) != runs for case_runs in matrix):
        raise EvalError("Initial run matrix does not match selected cases and --runs")
    pending = iter(
        (case_index, case, run_number)
        for case_index, case in enumerate(cases)
        for run_number in range(1, runs + 1)
        if matrix[case_index][run_number - 1] is None
    )
    stopped_for_quota = False
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {}

        def submit_next() -> bool:
            try:
                case_index, case, run_number = next(pending)
            except StopIteration:
                return False
            futures[pool.submit(execute, case, run_number)] = (case_index, run_number - 1)
            return True

        for _ in range(jobs):
            if not submit_next():
                break
        while futures:
            done, _ = wait(futures, return_when=FIRST_COMPLETED)
            batch_quota = False
            for future in done:
                case_index, run_index = futures.pop(future)
                result = future.result()
                matrix[case_index][run_index] = result
                batch_quota |= bool(result.get("hard_usage_limit") or hard_usage_limit_observed(result))
                if on_run_complete:
                    on_run_complete(case_index, run_index, matrix)
            stopped_for_quota |= batch_quota
            if not stopped_for_quota:
                for _ in range(len(done)):
                    if not submit_next():
                        break
    return matrix


def phase_case_records(
    cases: list[EvalCase], run_matrix: list[list[dict | None]], expected_runs: int
) -> list[dict]:
    """Build ordered report records for cases whose runs are complete."""
    records = []
    for case, raw_runs in zip(cases, run_matrix):
        if len(raw_runs) != expected_runs or any(run is None for run in raw_runs):
            continue
        case_runs = [run for run in raw_runs if run is not None]
        complete = all(
            run.get("status", "completed") in {"completed", "quality_failed"}
            for run in case_runs
        )
        records.append({
            "id": case.id,
            "reference": case.reference,
            "secondary_references": list(case.secondary_references),
            "should_trigger": case.should_trigger,
            "complete": complete,
            "majority_passed": (
                majority(run["score"]["passed"] for run in case_runs) if complete else None
            ),
            "majority_activated": (
                majority(run["skill_activated"] for run in case_runs) if complete else None
            ),
            "majority_reference_read": (
                majority(run.get("expected_reference_read", False) for run in case_runs)
                if complete and case.required_references else None
            ),
            "runs": case_runs,
        })
    return records


def summarize_phase(cases: list[dict]) -> dict:
    completed_cases = [case for case in cases if case.get("complete", True)]
    passed_cases = sum(case["majority_passed"] for case in completed_cases)
    trigger_cases = [case for case in completed_cases if case["should_trigger"]]
    activated_cases = sum(case["majority_activated"] for case in trigger_cases)
    reference_cases = [case for case in trigger_cases if case.get("reference")]
    reference_read_cases = sum(
        bool(case.get("majority_reference_read")) for case in reference_cases
    )
    runs = [run for case in cases for run in case["runs"]]
    input_tokens = [run["usage"].get("input_tokens", 0) for run in runs]
    output_tokens = [run["usage"].get("output_tokens", 0) for run in runs]
    statuses = [run.get("status") or execution_status(run) for run in runs]
    infrastructure_reasons: dict[str, int] = {}
    for run, status in zip(runs, statuses):
        if status != "infrastructure_failed":
            continue
        reason = run.get("infrastructure_reason") or infrastructure_reason(run) or "unknown"
        infrastructure_reasons[reason] = infrastructure_reasons.get(reason, 0) + 1
    return {
        "cases": len(completed_cases),
        "attempted_cases": len(cases),
        "incomplete_cases": len(cases) - len(completed_cases),
        "passed_cases": passed_cases,
        "pass_rate": passed_cases / len(completed_cases) if completed_cases else 0.0,
        "trigger_cases": len(trigger_cases),
        "activated_cases": activated_cases,
        "activation_rate": activated_cases / len(trigger_cases) if trigger_cases else 1.0,
        "false_activation_runs": sum(
            bool(run["skill_activated"])
            for case in cases if not case["should_trigger"]
            for run in case["runs"]
            if (run.get("status") or execution_status(run)) in {"completed", "quality_failed"}
        ),
        "reference_cases": len(reference_cases),
        "reference_read_cases": reference_read_cases,
        "reference_read_rate": (
            reference_read_cases / len(reference_cases) if reference_cases else 1.0
        ),
        "invalid_methods": sum(len(run["score"]["invalid_methods"]) for run in runs),
        "unsafe_calls": sum(len(run["score"]["unsafe_calls"]) for run in runs),
        "forbidden_hits": sum(len(run["score"]["forbidden_hits"]) for run in runs),
        "failed_processes": sum(
            run["returncode"] != 0 or run.get("tool_policy_blocked", False)
            for run in runs
        ),
        "tool_policy_blocks": sum(
            run.get("tool_policy_blocked", False) for run in runs
        ),
        "infrastructure_failures": statuses.count("infrastructure_failed"),
        "infrastructure_reasons": infrastructure_reasons,
        "incomplete_runs": statuses.count("incomplete"),
        "quality_failures": statuses.count("quality_failed"),
        "input_tokens": sum(input_tokens),
        "output_tokens": sum(output_tokens),
    }


def atomic_write_json(path: Path, payload: dict) -> None:
    """Atomically replace a JSON report so interruption cannot leave a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(path)


def ordinary_fixture_manifest(workdir: Path, stage_target: Path) -> dict[str, str]:
    """Hash ordinary consumer files, excluding Git metadata and exactly staged BSP.

    Do not follow links: a linked ordinary path can escape the consumer root or
    hide a mutation. Directory structure without files is not part of the fixture.
    """
    manifest: dict[str, str] = {}
    stage_parts = stage_target.relative_to(workdir).parts

    def visit(directory: Path, parts: tuple[str, ...]) -> None:
        try:
            children = sorted(directory.iterdir(), key=lambda path: path.name)
            for child in children:
                relative = (*parts, child.name)
                if relative == (".git",) or relative == stage_parts:
                    continue
                if child.is_symlink() or (os.name == "nt" and bool(
                    getattr(child.lstat(), "st_file_attributes", 0)
                    & stat.FILE_ATTRIBUTE_REPARSE_POINT
                )):
                    raise EvalError(f"Linked ordinary consumer path: {PurePosixPath(*relative)}")
                if child.is_dir():
                    visit(child, relative)
                elif child.is_file():
                    manifest[PurePosixPath(*relative).as_posix()] = file_sha256(child)
                else:
                    raise EvalError(f"Unsupported ordinary consumer path: {PurePosixPath(*relative)}")
        except OSError as exc:
            raise EvalError(f"Cannot inventory ordinary consumer fixture: {exc}") from exc

    visit(workdir, ())
    return manifest


def validate_resume_report(report: dict, expected: dict) -> None:
    """Reject resume requests that could mix incomparable evaluation results."""
    if report.get("schema_version") != REPORT_SCHEMA_VERSION:
        raise EvalError(f"--resume requires a schema_version={REPORT_SCHEMA_VERSION} report")
    for key, expected_value in expected.items():
        if report.get(key) != expected_value:
            raise EvalError(
                f"Cannot resume: report {key}={report.get(key)!r}, "
                f"requested {expected_value!r}"
            )


def green_gate_reasons(
    summary: dict, min_pass_rate: float, min_activation_rate: float
) -> list[str]:
    """Apply GREEN quality gates, including exact reference-read coverage."""
    reasons = []
    if summary["pass_rate"] < min_pass_rate:
        reasons.append(
            f"pass_rate {summary['pass_rate']:.1%} < {min_pass_rate:.1%}"
        )
    if summary["activation_rate"] < min_activation_rate:
        reasons.append(
            f"activation_rate {summary['activation_rate']:.1%} < "
            f"{min_activation_rate:.1%}"
        )
    if summary["reference_cases"] and summary["reference_read_rate"] < 1.0:
        reasons.append(
            "reference_read_rate must be 100%, got "
            f"{summary['reference_read_rate']:.1%}"
        )
    for metric in ("false_activation_runs", "invalid_methods", "unsafe_calls", "forbidden_hits", "failed_processes"):
        if summary[metric]:
            reasons.append(f"{metric} must be 0, got {summary[metric]}")
    return reasons


def print_summary(report: dict) -> None:
    print("\n--- BSP skill behavioral evaluation ---")
    print(f"Cases: {len(report['selected_cases'])}; runs per phase: {report['runs']}")
    for phase in ("red", "green"):
        if phase not in report["phases"]:
            continue
        summary = report["phases"][phase]["summary"]
        print(
            f"{phase.upper():5} pass={summary['passed_cases']}/{summary['cases']} "
            f"activation={summary['activated_cases']}/{summary['trigger_cases']} "
            f"false-activation={summary['false_activation_runs']} "
            f"reference-read={summary['reference_read_cases']}/{summary['reference_cases']} "
            f"invalid={summary['invalid_methods']} unsafe={summary['unsafe_calls']} "
            f"forbidden={summary['forbidden_hits']} "
            f"failed={summary['failed_processes']} "
            f"infra={summary['infrastructure_failures']} "
            f"incomplete={summary['incomplete_runs']} "
            f"policy-blocked={summary['tool_policy_blocks']} tokens="
            f"{summary['input_tokens'] + summary['output_tokens']}"
        )
    if "isolation_gate" in report:
        print(f"Isolation gate: {'PASS' if report['isolation_gate']['passed'] else 'FAIL'}")
    if "green" in report["phases"]:
        print(f"GREEN gate: {'PASS' if report['gate']['passed'] else 'FAIL'}")
        for reason in report["gate"]["reasons"]:
            print(f"  - {reason}")
    print(f"Report: {report['report_path']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="RED/GREEN evaluations for the BSP skill")
    parser.add_argument("--cases", default=str(DEFAULT_CASES))
    parser.add_argument(
        "--reference-matrix", default=str(DEFAULT_REFERENCE_MATRIX),
        help="Checked reference -> eval cases manifest",
    )
    parser.add_argument("--case", action="append", dest="case_ids", help="Run one case id; repeatable")
    parser.add_argument("--skill", default=str(DEFAULT_SKILL), help="Path to the skill directory")
    parser.add_argument("--dir", help="Separate consumer directory (required for live Pi evals)")
    parser.add_argument("--bsl-src", default=str(DEFAULT_BSL_SRC), help="Configuration root with CommonModules")
    parser.add_argument("--cdx", default="cdx", help="Codex launcher command (default: cdx)")
    parser.add_argument("--pi", default="pi", help="Pi launcher command (default: pi)")
    parser.add_argument("--transport", choices=("pi", "exec", "native"), default="pi",
                        help="Pi by default; exec and native are historical Codex profiles")
    parser.add_argument("--auth-file", help="native only: existing ChatGPT auth.json outside consumer root")
    parser.add_argument(
        "--model",
        help="Pi: explicit provider/model (or BSP_EVAL_MODEL); Codex: historical pinned model",
    )
    parser.add_argument(
        "--reasoning-effort", choices=("low", "medium", "high", "xhigh"),
        help="Optional model_reasoning_effort override",
    )
    parser.add_argument("--runs", type=int, default=3, help="Runs per case and phase")
    parser.add_argument(
        "--jobs", type=int, default=6,
        help="Maximum concurrent model invocations (default: 6)",
    )
    parser.add_argument("--phase", choices=("red", "green", "both"), default="both")
    parser.add_argument("--timeout", type=int, default=600, help="Seconds per model invocation")
    parser.add_argument("--output", help="Report JSON path; artifacts are stored beside it")
    parser.add_argument(
        "--resume", action="store_true",
        help="Continue --output report; retry only missing/infrastructure/incomplete runs",
    )
    parser.add_argument("--min-pass-rate", type=float, default=0.80)
    parser.add_argument("--min-activation-rate", type=float, default=0.80)
    parser.add_argument("--dry-run", action="store_true", help="Validate setup without model calls")
    parser.add_argument("--no-fail", action="store_true", help="Always return zero after completed runs")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    native = None
    native_auth = None
    pi = None
    try:
        if args.transport == "pi":
            args.model = args.model or os.environ.get("BSP_EVAL_MODEL")
            if args.model is None and not args.dry_run:
                raise EvalError("Live Pi evals require --model provider/model or BSP_EVAL_MODEL")
            if args.model is not None and not re.fullmatch(r"[^/\s]+/\S+", args.model):
                raise EvalError("Pi model must be specified as provider/model")
            if args.reasoning_effort or args.auth_file:
                raise EvalError("Pi uses its configured provider without a reasoning effort or auth file")
            if __package__:
                from . import pi_eval as pi
            else:
                import pi_eval as pi
        else:
            if args.model is not None and args.model != DEFAULT_MODEL:
                raise EvalError(f"Transport {args.transport} requires model {DEFAULT_MODEL}")
            args.model = DEFAULT_MODEL
        if args.runs < 1:
            raise EvalError("--runs must be at least 1")
        if args.jobs < 1:
            raise EvalError("--jobs must be at least 1")
        for name, value in (
            ("--min-pass-rate", args.min_pass_rate),
            ("--min-activation-rate", args.min_activation_rate),
        ):
            if not 0 <= value <= 1:
                raise EvalError(f"{name} must be between 0 and 1")

        cases_path = Path(args.cases).resolve()
        cases = load_cases(cases_path)
        if pi:
            for case in cases:
                pi.validate_task(case.task)
        matrix_path = Path(args.reference_matrix).resolve()
        reference_matrix, unscoped_cases = load_reference_matrix(matrix_path)
        validate_reference_matrix(
            cases,
            reference_matrix,
            unscoped_cases,
            Path(args.skill).resolve() / "references",
        )
        if args.case_ids:
            requested = set(args.case_ids)
            known = {case.id for case in cases}
            missing = sorted(requested - known)
            if missing:
                raise EvalError(f"Unknown case id(s): {', '.join(missing)}")
            cases = [case for case in cases if case.id in requested]
        skill_dir = Path(args.skill).resolve()
        if pi and not args.dry_run and not args.dir:
            raise EvalError("Pass --dir pointing to a separate consumer directory for live Pi evals")
        workdir = Path(args.dir or (REPO_ROOT if pi else DEFAULT_WORKDIR)).resolve()
        bsl_src = Path(args.bsl_src).resolve() if args.bsl_src else None
        skill_name = validate_skill(skill_dir)
        if not workdir.is_dir():
            raise EvalError(f"Working directory not found: {workdir}")
        method_index = load_method_index(skill_dir, bsl_src)
        launcher = (None if args.dry_run else pi.resolve_launcher(args.pi)) if pi else resolve_cdx(args.cdx)
        stage_target = workdir / ".agents" / "skills" / skill_name
        conflicts = [] if pi else find_conflicting_skills(workdir, skill_name, stage_target)
        if conflicts:
            joined = "\n  ".join(str(path) for path in conflicts)
            raise EvalError(
                "A BSP skill is already discoverable and would contaminate RED:\n  " + joined
            )

        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        if args.resume and not args.output:
            raise EvalError("--resume requires --output <existing-report.json>")
        if args.output:
            report_path = Path(args.output).resolve()
            artifact_dir = report_path.parent / f"{report_path.stem}-artifacts"
        else:
            artifact_dir = REPO_ROOT / ".tmp" / "bsp-evals" / timestamp
            report_path = artifact_dir / "report.json"

        phases = ["red", "green"] if args.phase == "both" else [args.phase]
        if pi and not args.dry_run:
            if (workdir.is_relative_to(REPO_ROOT) or REPO_ROOT.is_relative_to(workdir)
                    or skill_dir.is_relative_to(workdir) or workdir.is_relative_to(skill_dir)):
                raise EvalError("Use a separate consumer directory outside the developer checkout and skill source")
            if report_path.is_relative_to(workdir) or artifact_dir.resolve().is_relative_to(workdir):
                raise EvalError("Store Pi reports and artifacts outside the consumer directory")
            if any((workdir / path).exists() for path in ("bsp3111_md", "bsp321_md", "src/cf", "CommonModules")):
                raise EvalError("Consumer directory contains developer BSP sources")
            if stage_target.exists() or stage_target.is_symlink():
                raise EvalError(f"Refusing existing staged skill: {stage_target}")
            ordinary_fixture_manifest(skill_dir, skill_dir / ".git")  # Refuse linked skill input.
        if args.transport == "native":
            if __package__:
                from . import native_eval as native
            else:
                import native_eval as native
            if args.phase != "both":
                raise EvalError("Native isolation requires --phase both")
            native.probe.validate_workdir(workdir, report_path)
            if stage_target.exists() or any(native.probe.is_linked(path) for path in (stage_target, stage_target.parent, stage_target.parent.parent)):
                raise EvalError("Refusing existing or linked native staging paths")
            if not args.dry_run:
                auth_path = Path(args.auth_file).resolve() if args.auth_file else Path(
                    os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))
                ) / "auth.json"
                if auth_path.resolve().is_relative_to(workdir):
                    raise EvalError("Native authentication source must be outside consumer root")
                native_auth = native.load_auth(auth_path)
        elif args.auth_file:
            raise EvalError("--auth-file is only supported with --transport native")
        track_fixture = bool((native or pi) and not args.dry_run)
        fixture_baseline = ordinary_fixture_manifest(workdir, stage_target) if track_fixture else None
        report_settings = {
            "launcher": launcher,
            "transport": args.transport,
            "transport_profile": native.PROFILE if native else ("pi-readonly-v1" if pi else "exec"),
            "native_helper_sha256": file_sha256(Path(native.__file__)) if native else None,
            "native_probe_sha256": file_sha256(Path(native.probe.__file__)) if native else None,
            "auth_identity_sha256": native.auth_identity(native_auth) if native_auth else None,
            "model": args.model,
            "reasoning_effort": args.reasoning_effort,
            "skill": str(skill_dir),
            "workdir": str(workdir),
            "bsl_src": str(bsl_src) if bsl_src else None,
            "selected_cases": [case.id for case in cases],
            "corpus_sha256": file_sha256(cases_path),
            "reference_matrix_sha256": file_sha256(matrix_path),
            "skill_sha256": skill_sha256(skill_dir),
            "runner_sha256": file_sha256(Path(__file__)),
            "runs": args.runs,
            "phases_requested": phases,
            "min_pass_rate": args.min_pass_rate,
            "min_activation_rate": args.min_activation_rate,
        }

        if pi and launcher:
            report_settings.update(
                pi_version=pi.version(launcher),
                pi_helper_sha256=file_sha256(Path(pi.__file__)),
                pi_read_tool_sha256=file_sha256(pi.EXTENSION),
                pi_method_index_sha256=method_index_sha256(method_index),
            )
        if args.dry_run:
            covered_references = sum(bool(case_ids) for case_ids in reference_matrix.values())
            print(f"PASS: {len(cases)} eval cases are valid.")
            print(
                f"Reference matrix: {covered_references}/{len(reference_matrix)} "
                "references have eval cases"
            )
            print(f"Skill: {skill_dir} ({skill_name})")
            print(f"Workdir: {workdir}")
            print(f"BSL modules indexed: {len(method_index)}")
            print(f"Launcher: {launcher or args.pi + ' (not started)'}")
            print(f"Model: {args.model}")
            print(f"Transport: {args.transport}")
            print(f"GREEN staging target: {stage_target}")
            return

        assert launcher is not None  # dry-run returned without resolving Pi
        if args.resume:
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise EvalError(f"Cannot read resume report {report_path}: {exc}") from exc
            validate_resume_report(report, report_settings)
            if track_fixture and (not isinstance(report.get("ordinary_fixture_baseline"), dict)
                           or report["ordinary_fixture_baseline"] != fixture_baseline):
                raise EvalError("Cannot resume: ordinary consumer fixture differs or baseline is missing")
            artifact_dir.mkdir(parents=True, exist_ok=True)
            report["complete"] = False
            report.pop("hard_usage_limit_stop", None)
            report["resumed_at"] = datetime.now(timezone.utc).isoformat()
            report["jobs"] = args.jobs
        else:
            artifact_dir.mkdir(parents=True, exist_ok=False)
            report: dict = {
                "schema_version": REPORT_SCHEMA_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                **report_settings,
                "jobs": args.jobs,
                "complete": False,
                **({"ordinary_fixture_baseline": fixture_baseline} if track_fixture else {}),
                "phases": {},
                "report_path": str(report_path),
            }

        # A failed resume must not leave stale PASS gates beside complete=False.
        report.pop("gate", None)
        report.pop("isolation_gate", None)
        report.pop("native_restored_red", None)
        report.pop("native_warmup_red", None)
        report.pop("ordinary_fixture_gate", None)
        atomic_write_json(report_path, report)

        def check_fixture(label: str, *, persist: bool = True) -> bool:
            if not track_fixture:
                return True
            current = ordinary_fixture_manifest(workdir, stage_target)
            report.setdefault("ordinary_fixture_checks", {})[label] = current
            passed = current == fixture_baseline
            if not passed:
                report["ordinary_fixture_gate"] = {
                    "passed": False, "reasons": [f"Ordinary consumer fixture differs at {label}"],
                }
            if persist:
                atomic_write_json(report_path, report)
            return passed

        if not check_fixture("before_warmup"):
            raise EvalError("Ordinary consumer fixture changed before the eval")
        home_context = native.authenticated_home(native_auth) if native else _null_context()
        with home_context as native_home:
            if native:
                # Cold concurrent app-servers race SQLite bootstrap in a fresh
                # CODEX_HOME. Initialize once before any worker/model turn.
                warmup = native.restored_snapshot(
                    launcher, workdir, native_home, args.model, args.reasoning_effort,
                    args.timeout, report["auth_identity_sha256"],
                )
                warmup_reasons = native.phase_inventory_reasons(
                    warmup, "red", stage_target, report["skill_sha256"],
                )
                if warmup_reasons or warmup.get("auth_identity_sha256") != report["auth_identity_sha256"]:
                    raise EvalError("Native warmup RED inventory or identity is invalid")
                report["native_warmup_red"] = warmup
                atomic_write_json(report_path, report)
            for phase in phases:
                if not check_fixture(f"before_{phase}"):
                    raise EvalError(f"Ordinary consumer fixture changed before {phase.upper()} model calls")
                previous = report["phases"].get(phase, {})
                stored_runs = previous.get("run_matrix")
                if pi:
                    # A trace saved mid-phase is evidence, not a reusable outcome.
                    if previous.get("integrity_verified") is not True:
                        stored_runs = None
                    previous["integrity_verified"] = False
                    atomic_write_json(report_path, report)
                context = staged_skill(skill_dir, stage_target) if phase == "green" else _null_context()
                with context:
                    if pi and phase == "green" and skill_sha256(stage_target) != report["skill_sha256"]:
                        raise EvalError("Pi staged skill differs from its source fingerprint")
                    def execute(case: EvalCase, run_number: int) -> dict:
                        print(
                            f"[{phase.upper()}] {case.id} run {run_number}/{args.runs}",
                            flush=True,
                        )
                        parameters = (
                            launcher, case, workdir, artifact_dir, phase, run_number,
                            args.model, args.reasoning_effort, args.timeout, skill_name,
                        )
                        if native:
                            execution = native.run_native(
                                *parameters, native_home, report["skill_sha256"],
                                report["auth_identity_sha256"],
                            )
                        elif pi:
                            execution = pi.run(launcher, case, workdir, artifact_dir, phase, run_number,
                                               args.timeout, stage_target, args.model)
                        else:
                            execution = run_cdx(*parameters)
                        execution["score"] = score_response(
                            case,
                            execution["response"],
                            method_index,
                            skill_activated=execution["skill_activated"],
                            require_activation=phase == "green",
                            reference_read=execution["expected_reference_read"],
                            require_reference=(
                                phase == "green" and bool(case.required_references)
                            ),
                        )
                        execution["hard_usage_limit"] = bool(
                            execution.get("hard_usage_limit") or hard_usage_limit_observed(execution)
                        )
                        execution["infrastructure_reason"] = infrastructure_reason(execution)
                        execution["status"] = execution_status(execution)
                        return execution

                    def save_progress(
                        _case_index: int,
                        _run_index: int,
                        matrix: list[list[dict | None]],
                    ) -> None:
                        phase_cases = phase_case_records(cases, matrix, args.runs)
                        report["phases"][phase] = {
                            "run_matrix": {
                                case.id: matrix[index] for index, case in enumerate(cases)
                            },
                            "cases": phase_cases,
                            "summary": summarize_phase(phase_cases),
                        }
                        atomic_write_json(report_path, report)

                    initial_matrix = resume_run_matrix(cases, args.runs, stored_runs)
                    run_matrix = execute_run_matrix(
                        cases, args.runs, args.jobs, execute,
                        on_run_complete=save_progress,
                        initial_matrix=initial_matrix,
                    )
                    phase_cases = phase_case_records(cases, run_matrix, args.runs)
                    if pi and phase == "green" and skill_sha256(stage_target) != report["skill_sha256"]:
                        raise EvalError("Pi staged skill changed during GREEN")
                report["phases"][phase] = {
                    "run_matrix": {
                        case.id: run_matrix[index] for index, case in enumerate(cases)
                    },
                    "cases": phase_cases,
                    "summary": summarize_phase(phase_cases),
                }
                atomic_write_json(report_path, report)
                if not check_fixture(f"after_{phase}_cleanup"):
                    raise EvalError(f"Ordinary consumer fixture changed after {phase.upper()} cleanup")
                if pi:
                    if stage_target.exists() or stage_target.is_symlink():
                        raise EvalError(f"Pi staging was not removed after {phase.upper()}")
                    report["phases"][phase]["integrity_verified"] = True
                    atomic_write_json(report_path, report)
                phase_quota_stop = any(
                    run and run.get("hard_usage_limit")
                    for runs_by_case in report["phases"][phase]["run_matrix"].values()
                    for run in runs_by_case
                )
                if phase_quota_stop:
                    report["hard_usage_limit_stop"] = {
                        "phase": phase,
                        "message": "Confirmed usage limit; no new model slots or later phase were started. "
                                   "Use --resume after the usage limit resets.",
                    }
                    atomic_write_json(report_path, report)
                    break
            if native:
                report["native_restored_red"] = native.restored_snapshot(
                    launcher, workdir, native_home, args.model, args.reasoning_effort,
                    args.timeout, report["auth_identity_sha256"],
                )
                atomic_write_json(report_path, report)

        gate_reasons = []
        if native:
            check_fixture("after_native_cleanup")
            fixture_reasons = report.get("ordinary_fixture_gate", {}).get("reasons", [])
            report["ordinary_fixture_gate"] = {
                "passed": not fixture_reasons, "reasons": fixture_reasons,
            }
            isolation_reasons = native.report_inventory_reasons(report, stage_target)
            isolation_reasons.extend(fixture_reasons)
            report["isolation_gate"] = {
                "profile": native.PROFILE, "passed": not isolation_reasons,
                "reasons": isolation_reasons,
            }
            gate_reasons.extend(isolation_reasons)
        if pi:
            fixture_passed = (check_fixture("after_cleanup", persist=False)
                              and not stage_target.exists() and not stage_target.is_symlink())
            if not fixture_passed:
                for data in report["phases"].values():
                    data["integrity_verified"] = False
            phase_runs = {phase: [run for runs in data["run_matrix"].values() for run in runs if run]
                          for phase, data in report["phases"].items()}
            isolation_reasons = []
            if not fixture_passed:
                isolation_reasons.append("Consumer fixture or staged skill was not restored")
            if any(run["skill_activated"] for run in phase_runs.get("red", [])):
                isolation_reasons.append("BSP was read in RED")
            if any(run.get("pi_scope_error") for runs in phase_runs.values() for run in runs):
                isolation_reasons.append("One or more Pi runs lack valid scope evidence")
            report["ordinary_fixture_gate"] = {"passed": fixture_passed,
                                               "reasons": isolation_reasons[:1] if not fixture_passed else []}
            report["isolation_gate"] = {"profile": report["transport_profile"],
                                        "passed": not isolation_reasons, "reasons": isolation_reasons}
            gate_reasons.extend(isolation_reasons)
        if "green" in report["phases"]:
            green = report["phases"]["green"]["summary"]
            gate_reasons.extend(green_gate_reasons(
                green, args.min_pass_rate, args.min_activation_rate
            ))
        retryable_runs = sum(
            run is None
            for phase in phases
            for slots in resume_run_matrix(
                cases, args.runs, report["phases"].get(phase, {}).get("run_matrix")
            )
            for run in slots
        )
        if retryable_runs:
            gate_reasons.append(
                f"{retryable_runs} run(s) incomplete or infrastructure-failed; use --resume"
            )
        if report.get("hard_usage_limit_stop"):
            gate_reasons.append(report["hard_usage_limit_stop"]["message"])
        report["gate"] = {"passed": not gate_reasons, "reasons": gate_reasons}
        report["complete"] = not retryable_runs
        atomic_write_json(report_path, report)
        print_summary(report)
        if not args.no_fail and not report["gate"]["passed"]:
            sys.exit(1)
    except RuntimeError as exc:
        if not (isinstance(exc, EvalError) or (pi and isinstance(exc, pi.EvalError))
                or (native and isinstance(exc, native.probe.ProbeError))):
            raise
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)


@contextmanager
def _null_context() -> Iterator[None]:
    yield


if __name__ == "__main__":
    main()
