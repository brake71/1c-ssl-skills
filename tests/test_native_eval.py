import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from ci import native_eval as native
from ci import run_skill_evals as runner


class FakeClient:
    def __init__(self, notifications):
        self.notifications = list(notifications)
        self.requests = []
        self.process = type("Process", (), {"pid": 123})()
    def call(self, method, params):
        self.requests.append((method, params))
        if method == "turn/start":
            return {"turn": {"id": "turn-1"}}
        if method == "account/read":
            return {"account": {"type": "chatgpt", "email": "private@example.test"}}
        raise AssertionError(method)
    def next_notification(self, timeout):
        return self.notifications.pop(0)
    def close(self):
        pass


def notification(method, params):
    return {"method": method, "params": {"threadId": "thread-1", **params}}


def completed_turn(items=None):
    return notification("turn/completed", {"turn": {"id": "turn-1", "status": "completed", "items": items or []}})


class NativeTransportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.auth = {"auth_mode": "chatgpt", "tokens": {
            "access_token": "ACCESS_PRIVATE_SECRET", "refresh_token": "REFRESH_PRIVATE_SECRET",
            "id_token": "ID_PRIVATE_SECRET", "account_id": "fixture-account",
        }}
        (self.root / "auth.json").write_text(json.dumps(self.auth), encoding="utf-8")

    def snapshot(self):
        return {
            "user_agent": "native-fixture", "environment_policy": "os-paths-and-credential-free-proxies-v1",
            "environment_names": [], "environment_paths_sha256": "environment",
            "config_sha256": "config", "config_layers": [], "skills": [],
            "plugins_enabled": False, "plugin_inventory_sha256": "plugins",
            "instruction_sources": [], "thread_profile": {},
        }

    def test_plain_text_turn_and_matching_identity_only(self):
        client = FakeClient([
            {"method": "turn/completed", "params": {"threadId": "other-thread", "turn": {"id": "turn-1"}}},
            notification("item/completed", {"turnId": "wrong-turn", "item": {"type": "agentMessage", "text": "wrong"}}),
            completed_turn([{"id": "answer", "type": "agentMessage", "phase": "final_answer", "text": "correct"}]),
        ])
        events, _, turn, identity = native.collect_turn(client, "thread-1", "Task only", 1)
        self.assertEqual(client.requests, [("turn/start", {
            "threadId": "thread-1", "input": [{"type": "text", "text": "Task only"}],
        })])
        self.assertEqual(identity, "turn-1")
        self.assertEqual(runner.final_message(events), "correct")
        self.assertEqual(turn["status"], "completed")

    def test_native_commands_reuse_existing_read_evidence(self):
        event = native.normalized_item({
            "id": "cmd", "type": "commandExecution", "command": "rg -n . .agents/skills/bsp/SKILL.md",
            "exitCode": 0, "aggregatedOutput": "Skill text",
        })
        self.assertTrue(runner.skill_activation_evidence([event], "bsp"))
        event["item"]["exit_code"] = 1
        self.assertFalse(runner.skill_activation_evidence([event], "bsp"))

    def test_commentary_is_not_a_final_answer(self):
        self.assertIsNone(native.normalized_item({"type": "agentMessage", "phase": "commentary", "text": "I will do it"}))

    def test_completed_payload_does_not_duplicate_items(self):
        item = {"id": "answer", "type": "agentMessage", "text": "answer"}
        client = FakeClient([
            notification("item/completed", {"turnId": "turn-1", "item": item}),
            completed_turn([item]),
        ])
        events, *_ = native.collect_turn(client, "thread-1", "Task", 1)
        self.assertEqual(sum(event["type"] == "item.completed" for event in events), 1)

    def test_native_usage_is_preserved(self):
        client = FakeClient([
            notification("thread/tokenUsage/updated", {"turnId": "turn-1", "tokenUsage": {
                "total": {"inputTokens": 123, "cachedInputTokens": 12, "outputTokens": 45, "reasoningOutputTokens": 30},
            }}), completed_turn(),
        ])
        events, *_ = native.collect_turn(client, "thread-1", "Task", 1)
        self.assertEqual(runner.usage_from_events(events)["input_tokens"], 123)

    def test_incomplete_native_turn_identity_fails_closed(self):
        client = FakeClient([])
        client.call = lambda *args: {"turn": {}}
        with self.assertRaisesRegex(native.probe.ProbeError, "turn identity"):
            native.collect_turn(client, "thread-1", "Task", 1)

    def test_auth_identity_does_not_depend_on_secret_rotation(self):
        changed = copy.deepcopy(self.auth)
        changed["tokens"]["access_token"] = "rotated-secret"
        self.assertEqual(native.auth_identity(changed), native.auth_identity(self.auth))
        changed["tokens"]["account_id"] = "other-account"
        self.assertNotEqual(native.auth_identity(changed), native.auth_identity(self.auth))

    def test_auth_source_and_private_home_cleanup(self):
        source = (self.root / "auth.json").read_bytes()
        with native.authenticated_home(self.auth) as home:
            self.assertEqual(native.load_auth(home / "auth.json"), self.auth)
            (home / "auth.json").write_text("private refresh")
        self.assertFalse(home.exists())
        self.assertEqual((self.root / "auth.json").read_bytes(), source)

    def test_protection_failure_prevents_credential_write(self):
        with patch.object(native, "private_permissions", side_effect=native.probe.ProbeError("protected")):
            with self.assertRaisesRegex(native.probe.ProbeError, "protected"):
                with native.authenticated_home(self.auth):
                    self.fail("Must not enter context")

    def test_auth_format_is_validated_without_leaking_payload(self):
        (self.root / "auth.json").write_text('{"private":"PRIVATE_SECRET"}')
        with self.assertRaises(native.probe.ProbeError) as caught:
            native.load_auth(self.root / "auth.json")
        self.assertNotIn("PRIVATE_SECRET", str(caught.exception))

    def test_secret_and_private_path_redaction(self):
        text = "ACCESS_PRIVATE_SECRET " + str(self.root) + "/auth.json eyJabc.def.ghi"
        result = native.redact({"text": text}, native.auth_secrets(self.auth), self.root)
        self.assertNotIn("ACCESS_PRIVATE_SECRET", result["text"])
        self.assertNotIn(str(self.root), result["text"])
        self.assertNotIn("eyJabc", result["text"])

    def test_same_process_inventory_is_attached_to_execution(self):
        snapshot = self.snapshot()
        snapshot["thread_profile"]["model"] = runner.DEFAULT_MODEL
        thread = {"thread": {"id": "thread-1"}}
        client = FakeClient([completed_turn([{
            "id": "answer", "type": "agentMessage", "text": "ACCESS_PRIVATE_SECRET answer",
        }])])
        case = runner.EvalCase("fixture", "Task", None, False, False, (), (), ())
        with patch.object(native.probe, "NativeClient", return_value=client), \
                patch.object(native.probe, "initialize_native", return_value={}), \
                patch.object(native.probe, "capture_snapshot", side_effect=[(copy.deepcopy(snapshot), thread), (copy.deepcopy(snapshot), thread)]) as capture:
            execution = native.run_native("unused", case, self.root, self.root, "red", 1,
                                          runner.DEFAULT_MODEL, "medium", 1, "bsp", self.root, "source", native.auth_identity(self.auth))
        self.assertEqual(capture.call_args_list[0].args[0], client)
        self.assertEqual(capture.call_args_list[1].args[0], client)
        self.assertEqual(capture.call_args_list[1].kwargs["thread"], thread)
        self.assertEqual(execution["native_inventory"]["thread_id"], "thread-1")
        self.assertEqual(execution["native_inventory"]["turn_id"], "turn-1")
        self.assertEqual(execution["native_isolation_reasons"], [])
        self.assertEqual(execution["returncode"], 0)
        self.assertNotIn("ACCESS_PRIVATE_SECRET", json.dumps(execution))
        for artifact in self.root.glob("fixture.*"):
            self.assertNotIn("ACCESS_PRIVATE_SECRET", artifact.read_text(encoding="utf-8"))

    def test_native_quota_stop_accepts_provider_error_not_tool_or_model_text(self):
        snapshot = self.snapshot()
        snapshot["thread_profile"]["model"] = runner.DEFAULT_MODEL
        message = "You’ve hit your usage limit. Try again later."
        terminal_error = {"method": "error", "params": {
            "threadId": "thread-1", "turnId": "turn-1", "willRetry": False,
            "error": {"message": message, "codexErrorInfo": "usageLimitExceeded"},
        }}
        answer = {"id": "answer", "type": "agentMessage", "text": message}
        case = runner.EvalCase("quota", "Task", None, False, False, (), (), ())
        for notification in (terminal_error, None):
            with self.subTest(provider_error=notification is not None):
                done = completed_turn([answer])
                done["params"]["turn"].update(status="failed", error={"message": "Native turn failed"})
                client = FakeClient([notification, done] if notification else [done])
                with patch.object(native.probe, "NativeClient", return_value=client), \
                        patch.object(native.probe, "initialize_native", return_value={}), \
                        patch.object(native.probe, "capture_snapshot", return_value=(
                            snapshot, {"thread": {"id": "thread-1"}},
                        )):
                    run = native.run_native("unused", case, self.root, self.root, "red", 1,
                                            runner.DEFAULT_MODEL, "medium", 1, "bsp", self.root,
                                            "source", native.auth_identity(self.auth))
                self.assertEqual(run["response"], message)
                self.assertEqual(runner.infrastructure_reason(run),
                                 "hard_usage_limit" if notification else "process_error")

    def test_native_rejects_model_mismatch_before_turn(self):
        snapshot = self.snapshot()
        snapshot["thread_profile"]["model"] = "gpt-6-sol"
        client = FakeClient([])
        case = runner.EvalCase("fixture", "Task", None, False, False, (), (), ())
        with patch.object(native.probe, "NativeClient", return_value=client), \
                patch.object(native.probe, "initialize_native", return_value={}), \
                patch.object(native.probe, "capture_snapshot", return_value=(snapshot, {})):
            execution = native.run_native("unused", case, self.root, self.root, "red", 1,
                                          runner.DEFAULT_MODEL, "medium", 1, "bsp", self.root,
                                          "source", native.auth_identity(self.auth))
        self.assertEqual([method for method, _ in client.requests], ["account/read"])
        self.assertIn("Native runtime did not select gpt-6-luna", execution["native_isolation_reasons"])
        self.assertEqual(runner.infrastructure_reason(execution), "native_isolation")

    def test_rpc_error_detail_is_redacted_before_artifacts(self):
        client = FakeClient([])
        client.last_rpc_error = {"message": "routing failed ACCESS_PRIVATE_SECRET"}
        with patch.object(native.probe, "NativeClient", return_value=client), \
                patch.object(native.probe, "initialize_native", side_effect=native.probe.ProbeError("RPC rejected")):
            case = runner.EvalCase("error", "Task", None, False, False, (), (), ())
            execution = native.run_native("unused", case, self.root, self.root, "red", 1,
                                          "model", "medium", 1, "bsp", self.root, "source", native.auth_identity(self.auth))
        self.assertIn("routing failed", execution["stderr_tail"])
        self.assertNotIn("ACCESS_PRIVATE_SECRET", json.dumps(execution))
        self.assertNotIn("ACCESS_PRIVATE_SECRET", (self.root / "error.red.1.stderr.txt").read_text())

    def test_native_drift_is_infrastructure_not_quality(self):
        self.assertEqual(runner.infrastructure_reason({
            "native_isolation_reasons": ["drift"], "response": "correct", "returncode": 0,
        }), "native_isolation")

    def test_resume_rejects_changed_transport_identity_and_helpers(self):
        for key in ("transport", "transport_profile", "auth_identity_sha256", "native_helper_sha256", "native_probe_sha256"):
            with self.subTest(key=key), self.assertRaises(runner.EvalError):
                runner.validate_resume_report({"schema_version": 5, key: "before"}, {key: "after"})

    def test_report_gate_accepts_only_bound_equal_environments_and_cleanup(self):
        target = self.root / ".agents" / "skills" / "bsp"
        red = self.snapshot()
        red.update(auth_identity_sha256="identity", native_account_sha256="account")
        green = copy.deepcopy(red)
        green["skills"] = [{
            "name": "bsp", "scope": "repo", "enabled": True, "plugin_id": None,
            "path": str(target / "SKILL.md"), "content_sha256": "skill", "metadata_sha256": "metadata",
        }]
        def receipt(snapshot):
            return {"native_inventory": {
                "profile": native.PROFILE, "launcher_pid": 123,
                "thread_id": "thread", "turn_id": "turn", "before": snapshot, "after": copy.deepcopy(snapshot),
            }}
        report = {"skill_sha256": "skill", "native_warmup_red": copy.deepcopy(red),
                  "native_restored_red": copy.deepcopy(red), "phases": {
            "red": {"run_matrix": {"case": [receipt(red)]}},
            "green": {"run_matrix": {"case": [receipt(green)]}},
        }}
        self.assertEqual(native.report_inventory_reasons(report, target), [])
        for key in ("auth_identity_sha256", "native_account_sha256"):
            invalid = copy.deepcopy(report)
            invalid["native_restored_red"].pop(key)
            self.assertIn("Post-cleanup authentication identity differs or is missing", native.report_inventory_reasons(invalid, target))
        for key, value in (("native_warmup_red", None), ("native_warmup_red", {**red, "config_sha256": "drift"})):
            invalid = copy.deepcopy(report)
            invalid[key] = value
            self.assertIn("Bootstrap RED inventory differs from actual model runs",
                          native.report_inventory_reasons(invalid, target))
        report["native_restored_red"]["config_sha256"] = "drift"
        self.assertTrue(native.report_inventory_reasons(report, target))

    def test_auth_identity_change_blocks_turn_before_client_start(self):
        case = runner.EvalCase("identity", "Task", None, False, False, (), (), ())
        with patch.object(native.probe, "NativeClient") as client:
            execution = native.run_native("unused", case, self.root, self.root, "red", 1,
                                          "model", "medium", 1, "bsp", self.root, "source", "wrong-identity")
        client.assert_not_called()
        self.assertTrue(execution["native_isolation_reasons"])
        self.assertEqual(execution["returncode"], 1)

    def test_restored_snapshot_checks_current_auth_in_the_native_process(self):
        client = FakeClient([])
        with patch.object(native.probe, "NativeClient", return_value=client), \
                patch.object(native.probe, "initialize_native", return_value={}), \
                patch.object(native.probe, "capture_snapshot", return_value=(self.snapshot(), {})):
            restored = native.restored_snapshot("unused", self.root, self.root, "model", "medium", 1,
                                                native.auth_identity(self.auth))
        self.assertEqual(client.requests, [("account/read", {"refreshToken": False})])
        self.assertEqual(restored["auth_identity_sha256"], native.auth_identity(self.auth))
        self.assertIn("native_account_sha256", restored)
        with patch.object(native.probe, "NativeClient") as constructor:
            with self.assertRaisesRegex(native.probe.ProbeError, "identity changed"):
                native.restored_snapshot("unused", self.root, self.root, "model", "medium", 1, "wrong")
            constructor.assert_not_called()

    def test_failed_resume_clears_stale_pass_gates_without_new_model_calls(self):
        workdir = self.root / "consumer"
        workdir.mkdir()
        subprocess.run(["git", "init", "-q", str(workdir)], check=True)
        output = self.root / "resume.json"
        case_id = "message-bound-to-field"
        record = {
            "status": "completed", "response": "cached", "returncode": 0, "usage": {},
            "skill_activated": True, "expected_reference_read": True,
            "score": {"passed": True, "invalid_methods": [], "unsafe_calls": [], "forbidden_hits": []},
        }
        report = {
            "schema_version": runner.REPORT_SCHEMA_VERSION, "launcher": "unused", "transport": "native",
            "transport_profile": native.PROFILE,
            "native_helper_sha256": runner.file_sha256(Path(native.__file__)),
            "native_probe_sha256": runner.file_sha256(Path(native.probe.__file__)),
            "auth_identity_sha256": native.auth_identity(self.auth),
            "model": runner.DEFAULT_MODEL, "reasoning_effort": "medium", "skill": str(runner.DEFAULT_SKILL),
            "workdir": str(workdir), "bsl_src": None, "selected_cases": [case_id],
            "corpus_sha256": runner.file_sha256(runner.DEFAULT_CASES),
            "reference_matrix_sha256": runner.file_sha256(runner.DEFAULT_REFERENCE_MATRIX),
            "skill_sha256": runner.skill_sha256(runner.DEFAULT_SKILL),
            "runner_sha256": runner.file_sha256(Path(runner.__file__)), "runs": 1,
            "phases_requested": ["red", "green"], "min_pass_rate": 0.8, "min_activation_rate": 0.8,
            "complete": True, "gate": {"passed": True}, "isolation_gate": {"passed": True},
            "ordinary_fixture_baseline": runner.ordinary_fixture_manifest(
                workdir, workdir / ".agents" / "skills" / "bsp"),
            "native_warmup_red": {"stale": True}, "native_restored_red": {"stale": True},
            "report_path": str(output), "phases": {
                phase: {"run_matrix": {case_id: [None]}} for phase in ("red", "green")
            },
        }
        output.write_text(json.dumps(report), encoding="utf-8")
        @contextmanager
        def home(_auth):
            yield self.root
        arguments = ["runner", "--transport", "native", "--dir", str(workdir), "--case", case_id,
                     "--bsl-src", "", "--auth-file", str(self.root / "auth.json"), "--runs", "1",
                     "--reasoning-effort", "medium", "--output", str(output), "--resume"]
        order = []
        warmup = self.snapshot()
        warmup.update(auth_identity_sha256=native.auth_identity(self.auth), native_account_sha256="account")
        def snapshot(*_args):
            order.append("warmup" if order.count("warmup") == 0 else "cleanup")
            if order[-1] == "cleanup":
                raise native.probe.ProbeError("restore failed")
            return copy.deepcopy(warmup)
        def matrix(_cases, _runs, _jobs, _execute, **_kwargs):
            order.append("matrix")
            return [[copy.deepcopy(record)]]
        with patch.object(sys, "argv", arguments), patch.object(runner, "resolve_cdx", return_value="unused"), \
                patch.object(runner, "find_conflicting_skills", return_value=[]), \
                patch.object(runner, "load_method_index", return_value={}), \
                patch.object(native, "authenticated_home", side_effect=home), \
                patch.object(runner, "execute_run_matrix", side_effect=matrix), \
                patch.object(native, "run_native") as model_run, \
                patch.object(native, "restored_snapshot", side_effect=snapshot), \
                patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                runner.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(order, ["warmup", "matrix", "matrix", "cleanup"])
        model_run.assert_not_called()
        updated = json.loads(output.read_text(encoding="utf-8"))
        self.assertFalse(updated["complete"])
        self.assertNotIn("gate", updated)
        self.assertNotIn("isolation_gate", updated)
        self.assertFalse((workdir / ".agents" / "skills" / "bsp").exists())

    def test_hard_quota_stops_red_before_green_and_resume_reuses_quality_results(self):
        workdir = self.root / "quota-consumer"
        workdir.mkdir()
        subprocess.run(["git", "init", "-q", str(workdir)], check=True)
        target = workdir / ".agents/skills/bsp"
        output = self.root / "quota-run.json"
        args = ["runner", "--transport", "native", "--dir", str(workdir),
                "--case", "message-bound-to-field", "--bsl-src", "", "--auth-file",
                str(self.root / "auth.json"), "--runs", "3", "--jobs", "1", "--output", str(output)]
        attempts = []

        @contextmanager
        def home(_auth):
            yield self.root

        def run(_cdx, _case, _workdir, _artifacts, phase, number, *_rest):
            self.assertEqual(target.exists(), phase == "green")
            attempts.append((phase, number))
            result = {"skill_activated": False, "expected_reference_read": False, "usage": {}}
            if (phase, number) in {("red", 2), ("green", 2)} and attempts.count((phase, number)) == 1:
                return {**result, "response": "", "returncode": 1,
                        "stderr_tail": "You’ve hit your usage limit"}
            return {**result, "response": "A quality-failed attempt", "returncode": 0}

        snapshot = self.snapshot()
        snapshot.update(auth_identity_sha256=native.auth_identity(self.auth), native_account_sha256="account")
        with patch.object(runner, "resolve_cdx", return_value="unused"), \
                patch.object(runner, "find_conflicting_skills", return_value=[]), \
                patch.object(native, "authenticated_home", side_effect=home), \
                patch.object(native, "run_native", side_effect=run), \
                patch.object(native, "restored_snapshot", return_value=snapshot) as snapshots, \
                patch("sys.stdout", new=io.StringIO()):
            expected_batches = [
                [("red", 1), ("red", 2)],
                [("red", 2), ("red", 3), ("green", 1), ("green", 2)],
                [("green", 2), ("green", 3)],
            ]
            for index, batch in enumerate(expected_batches):
                start = len(attempts)
                with patch.object(sys, "argv", args + (["--resume"] if index else [])):
                    with self.assertRaises(SystemExit) as caught:
                        runner.main()
                self.assertEqual(caught.exception.code, 1)
                self.assertEqual(attempts[start:], batch)
                self.assertFalse(target.exists())
                result = json.loads(output.read_text(encoding="utf-8"))
                self.assertTrue(result["ordinary_fixture_gate"]["passed"])
                red = result["phases"]["red"]["run_matrix"]["message-bound-to-field"]
                if index == 0:
                    self.assertFalse(result["complete"])
                    self.assertNotIn("green", result["phases"])
                    self.assertEqual(result["hard_usage_limit_stop"]["phase"], "red")
                    self.assertEqual(red[1]["infrastructure_reason"], "hard_usage_limit")
                    self.assertIsNone(red[2])
                    self.assertIn("5 run(s) incomplete or infrastructure-failed; use --resume",
                                  result["gate"]["reasons"])
                    saved_red = red[0]
                else:
                    self.assertEqual(red[0], saved_red)
                    green = result["phases"]["green"]["run_matrix"]["message-bound-to-field"]
                    if index == 1:
                        self.assertFalse(result["complete"])
                        self.assertEqual(result["hard_usage_limit_stop"]["phase"], "green")
                        self.assertEqual(green[1]["infrastructure_reason"], "hard_usage_limit")
                        self.assertIsNone(green[2])
                        saved_green = green[0]
                    else:
                        self.assertEqual(green[0], saved_green)
                        self.assertTrue(result["complete"])
                        self.assertNotIn("hard_usage_limit_stop", result)
            self.assertEqual(snapshots.call_count, 6)

    def test_report_gate_rejects_missing_turn_and_inventory(self):
        report = {"skill_sha256": "skill", "phases": {"red": {"run_matrix": {
            "case": [{"native_inventory": {"before": self.snapshot(), "after": self.snapshot()}}],
        }}}}
        reasons = native.report_inventory_reasons(report, self.root / "bsp")
        self.assertTrue(any("Missing" in reason for reason in reasons))
        self.assertIn("No actual GREEN runtime inventory", reasons)


if __name__ == "__main__":
    unittest.main()
