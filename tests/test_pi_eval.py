import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ci import pi_eval
from ci import run_skill_evals as runner


MODEL = "test-provider/test-model"


def assistant(text, stop="stop", model="test-model"):
    return {"type": "message_end", "message": {
        "role": "assistant", "provider": "test-provider", "model": model,
        "stopReason": stop, "content": [{"type": "text", "text": text}],
        "usage": {"input": 5, "output": 2, "cacheRead": 3},
    }}


def read_event(event, call, **fields):
    return {"type": f"tool_execution_{event}", "toolCallId": call,
            "toolName": "read", **fields}


def end(call, path, text="body", error=False):
    return read_event("end", call, isError=error, result={
        "details": {"path": str(path)}, "content": [{"type": "text", "text": text}],
    })


class PiEvalTests(unittest.TestCase):
    def test_completed_nonempty_reads_are_bound_to_exact_file_and_call(self):
        stage = Path("consumer/.agents/skills/bsp").resolve()
        router = stage / "SKILL.md"
        base = stage / "references/base-common.md"
        extra = stage / "references/other.md"
        events = [
            read_event("start", "1"), read_event("start", "2"),
            end("2", base, error=True), end("1", router),
            end("unknown", extra), read_event("start", "3"), end("3", extra, " "),
            read_event("start", "4"), end("4", base),
            read_event("start", "5"), end("5", stage.parent / "other/SKILL.md"),
            assistant("intermediate", "toolUse"), assistant("ответ"),
            {"type": "agent_settled", "aborted": False},
        ]
        got = pi_eval.parse_events(events, stage, (base.name, extra.name), MODEL)
        self.assertEqual(got["response"], "ответ")
        self.assertTrue(got["skill_activated"])
        self.assertEqual(got["reference_reads"], {base.name: True, extra.name: False})
        self.assertFalse(got["expected_reference_read"])
        self.assertEqual(got["usage"], {"input_tokens": 16, "cached_input_tokens": 6, "output_tokens": 4})

    def test_wrong_model_or_unfinished_trace_cannot_pass(self):
        stage = Path("unused")
        for events in ([assistant("partial", "toolUse")],
                       [assistant("answer")],
                       [assistant("answer", model="other"), {"type": "agent_settled", "aborted": False}],
                       [assistant("prior"), assistant("", "error"), {"type": "agent_settled", "aborted": False}]):
            got = pi_eval.parse_events(events, stage, (), MODEL)
            self.assertTrue(got["trace_error"])
            self.assertEqual(got["response"], "")

    def test_scope_reports_missing_or_extra_skills_and_tools(self):
        stage = Path("/consumer/.agents/skills/bsp")
        system = {"type": "message_end", "message": {
            "role": "system", "toolsAdded": [{"name": "read"}], "sections": {
                "preamble": pi_eval.SYSTEM_PROMPT, "addendum": f"<addendum>\n{pi_eval.ADDENDUM}\n</addendum>",
            },
        }}
        self.assertIsNone(pi_eval.scope_error([system], stage, "red"))
        self.assertTrue(pi_eval.scope_error([system], stage, "green"))
        system["message"]["sections"]["skills"] = f"<location>{stage / 'SKILL.md'}</location>"
        self.assertIsNone(pi_eval.scope_error([system], stage, "green"))
        self.assertTrue(pi_eval.scope_error([system], stage, "red"))
        removed = {"type": "message_end", "message": {
            "role": "system", "toolsRemoved": [{"name": "read"}],
        }}
        self.assertTrue(pi_eval.scope_error([system, removed], stage, "green"))
        system["message"]["toolsAdded"].append({"name": "bash"})
        self.assertTrue(pi_eval.scope_error([system], stage, "green"))

    def test_green_only_skill_and_only_guarded_tool(self):
        stage = Path("/consumer/.agents/skills/bsp")
        red = pi_eval.command("pi", "--literal-task", stage, "red", MODEL)
        green = pi_eval.command("pi", "--literal-task", stage, "green", MODEL)
        self.assertEqual(red[red.index("--model") + 1], MODEL)
        self.assertNotIn("--skill", red)
        self.assertEqual(green, red[:-2] + ["--skill", str(stage)] + red[-2:])
        self.assertEqual(red[-2:], ["--", "--literal-task"])
        self.assertIn("--no-skills", red)
        self.assertIn("--no-builtin-tools", red)
        self.assertEqual(red[red.index("--tools") + 1], "read")

    def test_cli_resource_syntax_is_rejected(self):
        for task in ("@fixture.md", "  @fixture.md", "/skill:bsp test"):
            with self.subTest(task=task), self.assertRaisesRegex(runner.EvalError, "plain text"):
                pi_eval.command("pi", task, Path("consumer"), "green", MODEL)

    def test_existing_empty_staging_parents_are_preserved(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / ".agents/skills/bsp"
            target.parent.mkdir(parents=True)
            with runner.staged_skill(runner.DEFAULT_SKILL, target):
                self.assertTrue(target.is_dir())
            self.assertFalse(target.exists())
            self.assertTrue(target.parent.is_dir())

    def test_resume_repeats_unverified_phase_after_fixture_is_restored(self):
        with tempfile.TemporaryDirectory() as root:
            workdir = Path(root) / "consumer"
            workdir.mkdir()
            fixture = workdir / "README.md"
            fixture.write_text("original", encoding="utf-8")
            output = Path(root) / "report.json"
            case_id = "message-bound-to-field"
            argv = ["runner", "--dir", str(workdir), "--case", case_id, "--runs", "1",
                    "--jobs", "1", "--bsl-src", "", "--model", MODEL, "--output", str(output), "--no-fail"]
            attempts = []

            def run(_pi, _case, _workdir, _artifacts, phase, _number, _timeout, _stage, model):
                self.assertEqual(model, MODEL)
                attempts.append(phase)
                if attempts == ["red", "green"]:
                    fixture.write_text("changed during GREEN", encoding="utf-8")
                return {"response": "recorded", "returncode": 0, "usage": {},
                        "skill_activated": phase == "green", "expected_reference_read": phase == "green"}

            with patch.object(pi_eval, "resolve_launcher", return_value="pi"), \
                    patch.object(pi_eval, "version", return_value="test"), \
                    patch.object(pi_eval, "run", side_effect=run):
                with patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as caught:
                    runner.main()
                self.assertEqual(caught.exception.code, 2)
                self.assertEqual(attempts, ["red", "green"])
                partial = json.loads(output.read_text(encoding="utf-8"))
                self.assertTrue(partial["phases"]["green"]["run_matrix"][case_id][0]["response"])
                fixture.write_text("original", encoding="utf-8")
                with patch.object(sys, "argv", argv + ["--resume"]):
                    runner.main()
            self.assertEqual(attempts, ["red", "green", "green"])
