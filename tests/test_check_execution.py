from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harneloop import probes
from harneloop.errors import HarneloopError
from harneloop.target_adapters import scrub_gate_check_env


class RecordedFailCheckTests(unittest.TestCase):
    def evidence(self, *, agree=True, internal=False, complete=True):
        return {
            "candidate_fails": [{"probe": "p", "key": "size"}] * 2,
            "proposals_by_id": {"p": {"facts": [{"key": "size", "value": 4}]}},
            "derive_records": {"p": {"ok": True, "facts": {
                "size": {"determined": True, "value": 4 if agree else 3}
            }}},
            "second_execs": [
                {
                    "original": {"p": {"status": "pass", "completion": {"workload_completed": complete}}},
                    "submission": {"p": {"status": "fail", "observed": {"size": size}, "drives_internals": internal}},
                }
                for size in (4, 3)
            ],
        }

    def test_second_execution_can_confirm_only_with_independent_agreement(self):
        record = probes.evaluate_recorded_fail_check(**self.evidence())
        self.assertEqual(list(record["confirmations"]), ["p:size"])
        result = record["confirmations"]["p:size"]
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["second_writer_statuses"], ["not_reproduced", "reproduced"])
        for flag in ({"agree": False}, {"complete": False}, {"internal": True}):
            with self.subTest(flag=flag):
                result = probes.evaluate_recorded_fail_check(**self.evidence(**flag))
                self.assertFalse(result["confirmations"]["p:size"]["confirmed"])

    def test_invalid_writer_status_cannot_confirm_but_a_measured_incomplete_submission_can(self):
        for subject in ("original", "submission"):
            for status in ("skip", "error", "timeout"):
                with self.subTest(subject=subject, status=status):
                    payload = self.evidence()
                    payload["second_execs"][1][subject]["p"]["status"] = status
                    result = probes.evaluate_recorded_fail_check(**payload)
                    self.assertFalse(result["confirmations"]["p:size"]["confirmed"])
        payload = self.evidence()
        payload["second_execs"][1]["submission"]["p"]["completion"] = {"workload_completed": False}
        result = probes.evaluate_recorded_fail_check(**payload)
        self.assertTrue(result["confirmations"]["p:size"]["confirmed"])

    def test_missing_evidence_never_confirms_or_runs_a_model(self):
        with patch.object(probes, "run_clean_structured_adapter", side_effect=AssertionError):
            for missing, value in (("derive_records", {}), ("second_execs", [])):
                payload = self.evidence()
                payload[missing] = value
                result = probes.evaluate_recorded_fail_check(**payload)
                self.assertFalse(result["confirmations"]["p:size"]["confirmed"])


class ExecutionBoundaryTests(unittest.TestCase):
    def test_check_environment_is_allowlisted_not_a_list_of_recognized_secrets(self):
        clean, removed = scrub_gate_check_env({
            "PATH": "bin", "SystemRoot": "root", "PRIVATE_DATA": "fixture",
            "HARNELOOP_UNIT": "fixture", "PYTHONPATH": "fixture", "HOME": "fixture",
        })
        self.assertEqual(clean, {"PATH": "bin", "SystemRoot": "root"})
        self.assertIn("PRIVATE_DATA", removed)

    def test_local_probe_records_host_mode_without_inheriting_unrelated_variables(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            subject = folder / "subject"
            subject.mkdir()
            (folder / "probes.py").write_text(
                "import json, os\n"
                "print(json.dumps(dict(id='p',status='pass',observed=dict(clean='PRIVATE_DATA' not in os.environ))))\n",
                encoding="utf-8",
            )
            result = probes.execute_probe_process(folder, subject, "p", base_env={**os.environ, "PRIVATE_DATA": "x"})
            self.assertEqual(result["execution_mode"], "host")
            self.assertTrue(result["observed"]["clean"])

    def test_nonzero_process_exit_invalidates_a_result_printed_before_the_crash(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            subject = folder / "subject"
            subject.mkdir()
            (folder / "probes.py").write_text(
                "import json\nprint(json.dumps(dict(id='p',status='pass')))\nraise SystemExit(2)\n",
                encoding="utf-8",
            )
            result = probes.execute_probe_process(folder, subject, "p")
            self.assertEqual(result["status"], "error")
            self.assertEqual(result["observed"], {})

    def test_unconfirmed_cleanup_invalidates_an_otherwise_complete_check(self):
        from harneloop.check_execution import run_check_process
        responses = [
            (0, "", "", False, 0, None), (0, "", "", False, 0, None),
            (0, "", "", False, 0, None),
            (0, '{"Status":"exited","ExitCode":0}', "", False, 0, None),
        ]
        with patch("harneloop.check_execution.shutil.which", return_value="docker"), \
                patch("harneloop.check_execution._run_subprocess", side_effect=responses), \
                patch("harneloop.check_execution.subprocess.run") as cleanup:
            cleanup.return_value.returncode = 1
            result = run_check_process(["true"], cwd=Path.cwd(), env={}, timeout=10, docker_image="fixture")
        self.assertIsNone(result[0])
        self.assertIn("cleanup", result[-1])

    def test_provider_selection_never_silently_falls_back_to_host(self):
        from harneloop.check_execution import workspace_image
        self.assertIsNone(workspace_image({}))
        self.assertEqual(workspace_image({"provider": "docker", "image": "tag", "image_id": "sha256:abc"}),
                         "sha256:abc")
        self.assertIsNone(workspace_image({"provider": "command", "image": "unused"}))
        self.assertEqual(workspace_image({"provider": "docker", "image": "local:check"}), "local:check")
        with self.assertRaises(HarneloopError):
            workspace_image({}, provider="docker")

    def test_docker_cli_failure_is_not_an_observation_or_negative_evidence(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            subject = folder / "subject"
            subject.mkdir()
            (folder / "probes.py").write_text("print('not run')", encoding="utf-8")
            with patch("harneloop.check_execution.shutil.which", return_value=None):
                result = probes.execute_probe_process(folder, subject, "p", docker_image="local:check")
            self.assertEqual(result["execution_mode"], "docker")
            self.assertEqual(result["status"], "error")
            self.assertEqual(result["observed"], {})

    def test_probe_runner_translates_both_paths_and_preserves_argv(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            (folder / "probe-runner.json").write_text(json.dumps({
                "command": ["sh", "{probe_dir}/observe sample.sh", "{subject_dir}", "{probe_id}"],
            }), encoding="utf-8")
            cmd, shell = probes._resolve_probe_runner_command(folder, folder, "p", in_container=True)
            self.assertFalse(shell)
            self.assertEqual(cmd, ["sh", "/harneloop-check/probes/observe sample.sh",
                                   "/harneloop-check/workspace", "p"])
            (folder / "probes.py").write_text("# test", encoding="utf-8")
            (folder / "probe-runner.json").unlink()
            default, _ = probes._resolve_probe_runner_command(folder, folder, "p", in_container=True)
            self.assertEqual(default[0], "python3")
            self.assertNotIn(sys.executable, default)
