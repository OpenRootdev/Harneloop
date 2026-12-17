from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from harneloop.cli import main
from harneloop.errors import HarneloopError
from harneloop.gate import render_gate_feedback
from harneloop.intake import acknowledge_intake
from harneloop.profiles import add_profile
from harneloop.trials import _collect_target_facing_material, run_trial, trial_status
from harneloop.unit import init_unit


class QueueAndBoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"HARNELOOP_HOME": str(self.root / "registry"), "PRIVATE_DATA": "unrelated-fixture"})
        env.start()
        self.addCleanup(env.stop)
        self.unit = init_unit(self.root / "test unit", "queue-test", "Test unit")
        acknowledge_intake(self.unit, basis="user_delegated", note="Scripted test")
        self.source = self.root / "workspace"
        self.source.mkdir()
        (self.source / "result.txt").write_text("empty", encoding="utf-8")
        self.events = self.root / "events.json"
        self.log = self.root / "calls.txt"
        self.target = self.root / "target.py"
        self.target.write_text(
            "import json, os\nfrom pathlib import Path\n"
            f"p=Path({str(self.events)!r})\n"
            f"with Path({str(self.log)!r}).open('a') as f: f.write(os.environ['HARNELOOP_TRIAL_ID']+'\\n')\n"
            "events=json.loads(p.read_text()); event=events.pop(0); p.write_text(json.dumps(events))\n"
            "stop={'reason':'environment_blocked' if event else 'criteria_met','criteria':[],'note':event}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop),encoding='utf-8')\n",
            encoding="utf-8",
        )
        add_profile(self.unit, name="scripted", adapter="command", command=[sys.executable, str(self.target)])

    def cli(self, *args, error=False):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["trial", *args])
        if error:
            self.assertNotEqual(code, 0)
            return stderr.getvalue()
        self.assertEqual(code, 0, stderr.getvalue())
        return json.loads(stdout.getvalue())

    def begin(self, events):
        self.events.write_text(json.dumps(events), encoding="utf-8")
        return self.cli("run", str(self.unit), "--trials", "3", "--profile", "scripted",
                        "--task", "Fixture", "--arm", "baseline", "--provider", "local-copy",
                        "--workspace-source", str(self.source))

    def test_usage_pause_resumes_the_unfinished_slot_without_repeating_completed_work(self):
        report = self.begin([None, "Usage limit reached. Retry in 90 seconds.", None, None])
        qid = report["queue_id"]
        self.assertEqual(report["queue_status"], "paused")
        self.assertEqual((report["completed_count"], report["pending"]), (1, 2))
        resume_at = datetime.fromisoformat(report["resume_at"])
        self.assertIsNotNone(resume_at.tzinfo)
        self.assertEqual(report["resume_hint"], "provider_interval")
        self.assertEqual(self.log.read_text().splitlines(), ["trial-0001", "trial-0002"])
        self.assertEqual(trial_status(self.unit, "trial-0002")["stop_reason"], "environment_blocked")
        queue_file = self.unit / "trials" / "queues" / f"{qid}.yaml"
        self.assertNotIn("unrelated-fixture", queue_file.read_text(encoding="utf-8"))
        self.assertEqual(self.cli("status", str(self.unit), "--queue", qid)["pending"], 2)
        listed = self.cli("status", str(self.unit), "--queues")
        self.assertEqual((listed[0]["queue_id"], listed[0]["pending"]), (qid, 2))
        self.assertNotIn("arguments", listed[0])
        self.assertNotIn("trials", listed[0])

        done = self.cli("resume", str(self.unit), qid)
        self.assertEqual(done["queue_status"], "completed")
        self.assertEqual((done["completed_count"], done["pending"]), (3, 0))
        self.assertEqual([trial["id"] for trial in done["trials"]], ["trial-0001", "trial-0003", "trial-0004"])
        self.assertEqual(done["blocked_trial_ids"], ["trial-0002"])
        self.assertEqual(self.cli("resume", str(self.unit), qid)["completed_count"], 3)
        self.assertEqual(len(self.log.read_text().splitlines()), 4)

    def test_quota_can_pause_twice_and_a_changed_profile_requires_a_new_queue(self):
        report = self.begin(["Quota exceeded", "Rate limit reached", None, None, None])
        qid = report["queue_id"]
        self.assertEqual(report["resume_hint"], "one_hour_estimate")
        again = self.cli("resume", str(self.unit), qid)
        self.assertEqual(again["queue_status"], "paused")
        self.assertEqual(again["pending"], 3)
        self.assertEqual(len(again["blocked_trial_ids"]), 2)
        add_profile(self.unit, name="scripted", adapter="command", command=[sys.executable, str(self.target)],
                    budget={"wall_seconds": 60}, replace=True)
        self.assertIn("changed", self.cli("resume", str(self.unit), qid, error=True).lower())
        self.assertEqual(len(self.log.read_text().splitlines()), 2)

    def test_login_is_not_treated_as_a_timed_quota_reset(self):
        report = self.begin(["Not logged in", None, None])
        self.assertEqual(report["queue_status"], "blocked")
        self.assertIsNone(report["resume_at"])
        self.assertEqual(len(self.log.read_text().splitlines()), 1)
        self.assertIn("queue", self.cli("resume", str(self.unit), "../other", error=True).lower())

    def test_diagnosis_is_not_replayed_as_feedback(self):
        marker = "HIDDEN_GRADER_DIAGNOSTIC"
        criteria = [{"id": "public", "statement": "Public statement", "kind": "computed", "source": marker}]
        report = {
            "failing": [{"criterion": "public", "command_display": marker, "reason": marker,
                         "submission": {"stderr_excerpt": marker, "stdout_excerpt": marker}}],
            "non_discriminating": [{"criterion": "public", "reason": marker, "command_display": marker}],
            "uncovered": [{"id": "public", "kind": "computed", "statement": marker}],
            "diagnosis": marker,
        }
        feedback = render_gate_feedback(task_text="Public task", round_number=1, repair_turn=1,
                                        max_repair_turns=1, report=report, public_criteria=criteria)
        self.assertIn("Public statement", feedback)
        self.assertIn("Non-Discriminating", feedback)
        self.assertNotIn(marker, feedback)

    def test_diagnostic_files_are_not_valid_target_material_or_task_sources(self):
        private = self.unit / "agent-facing" / "evaluation-only" / "report.md"
        private.parent.mkdir(parents=True, exist_ok=True)
        private.write_text("diagnostic", encoding="utf-8")
        with self.assertRaisesRegex(HarneloopError, "evaluation"):
            _collect_target_facing_material(self.unit, arm="baseline", candidate_id=None)
        private.unlink()
        hidden = self.unit / "runtime" / "evaluation-only" / "result.txt"
        hidden.parent.mkdir(parents=True, exist_ok=True)
        hidden.write_text("diagnostic", encoding="utf-8")
        with self.assertRaisesRegex(HarneloopError, "evaluation"):
            run_trial(self.unit, profile_name="scripted", arm="baseline", task=str(hidden),
                      provider_kind="local-copy", workspace_source=self.source)
        self.assertFalse(self.log.exists())

    def test_from_scratch_example_discriminates_three_independent_controls(self):
        import runpy
        from harneloop.criteria import list_criteria, prove_criteria

        recipe = Path(__file__).resolve().parents[1] / "examples" / "from-scratch-controls" / "recipe.py"
        runpy.run_path(str(recipe))["install"](self.unit)
        proof = prove_criteria(self.unit)
        self.assertTrue(proof["all_discriminating"], proof)
        criterion = list_criteria(self.unit)[0]
        self.assertEqual({row["id"] for row in criterion["negative_controls"]},
                         {"degraded", "shuffled", "trivial-fit"})
        self.assertEqual(criterion["positive_controls"][0]["id"], "positive")

    def test_adapter_messages_distinguish_usage_blocks_from_ordinary_errors(self):
        from harneloop.target_adapters import codex_blocked_reason, is_claude_refusal

        for message in ("usage_limit reached", "Too many requests", "rate-limit exceeded"):
            event = json.dumps({"type": "error", "message": message})
            self.assertIsNotNone(codex_blocked_reason(event), message)
            self.assertIsNotNone(is_claude_refusal(1, "", message), message)
        self.assertIsNone(codex_blocked_reason(json.dumps({"type": "error", "message": "invalid command"})))
        self.assertIsNone(is_claude_refusal(0, "usage limit", ""))

    def test_queue_rejects_changed_workspace_and_prevents_overlapping_resume(self):
        from harneloop.yamlio import read_yaml, write_yaml

        qid = self.begin(["Quota reached", None, None])["queue_id"]
        saved = self.unit / "trials" / "queues" / f"{qid}.yaml"
        record = read_yaml(saved)
        write_yaml(saved, {**record, "status": "running", "pid": os.getpid()})
        self.assertIn("already running", self.cli("resume", str(self.unit), qid, error=True))
        write_yaml(saved, record)
        (self.source / "result.txt").write_text("different", encoding="utf-8")
        self.assertIn("changed", self.cli("resume", str(self.unit), qid, error=True))
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_crash_after_terminal_trial_reconciles_slot_without_repeating_it(self):
        from harneloop.yamlio import read_yaml, write_yaml

        report = self.begin([None, "Quota exceeded", None, None])
        qid = report["queue_id"]
        saved = self.unit / "trials" / "queues" / f"{qid}.yaml"
        record = read_yaml(saved)
        # Reconstruct the moment after trial-0001 finished but before the
        # operator process persisted its slot. Trial-0002 remains evidence.
        record.update(status="running", pid=None, active_trial_id="trial-0001", completed=[])
        write_yaml(saved, record)
        self.assertEqual(self.cli("status", str(self.unit), "--queue", qid)["queue_status"], "interrupted")
        done = self.cli("resume", str(self.unit), qid)
        self.assertEqual([t["id"] for t in done["trials"]], ["trial-0001", "trial-0003", "trial-0004"])
        self.assertEqual(done["blocked_trial_ids"], ["trial-0002"])
        self.assertEqual(len(self.log.read_text().splitlines()), 4)

    def test_nested_private_workspace_and_candidate_are_rejected_before_target_runs(self):
        from harneloop.candidate import create_candidate
        from harneloop.trials import _collect_target_facing_material

        nested = self.source / "docs" / "hidden_grader" / "report.md"
        nested.parent.mkdir(parents=True)
        nested.write_text("diagnostic", encoding="utf-8")
        with self.assertRaisesRegex(HarneloopError, "evaluation"):
            run_trial(self.unit, profile_name="scripted", arm="baseline", task="Fixture",
                      provider_kind="local-copy", workspace_source=self.source)
        self.assertFalse(self.log.exists())

        cand = create_candidate(self.unit, "Do not inject operator-only files", plane="target_harness")
        entry = cand / "changes" / "agent-facing" / "grader-results.json"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text("{}", encoding="utf-8")
        temp_dir = tempfile.mkdtemp
        staged = []

        def track(**kwargs):
            path = temp_dir(dir=self.root, **kwargs)
            staged.append(Path(path))
            return path

        with patch("harneloop.trials.tempfile.mkdtemp", side_effect=track):
            with self.assertRaisesRegex(HarneloopError, "evaluation"):
                _collect_target_facing_material(self.unit, arm="candidate", candidate_id=cand.name)
        self.assertFalse(any(path.exists() for path in staged))

    def test_queue_keeps_the_active_slot_when_terminal_evidence_cannot_be_read(self):
        from harneloop.yamlio import read_yaml

        originals = {}

        def interrupt_after_finish(*args, **kwargs):
            result = run_trial(*args, **kwargs)
            path = self.unit / "trials" / result["id"] / "stop.json"
            originals[path] = path.read_text(encoding="utf-8")
            path.write_text("{", encoding="utf-8")
            return result

        self.events.write_text(json.dumps(["Quota reached"]), encoding="utf-8")
        with patch("harneloop.trial_queue.run_trial", side_effect=interrupt_after_finish):
            error = self.cli("run", str(self.unit), "--trials", "3", "--profile", "scripted",
                             "--task", "Fixture", "--arm", "baseline", "--provider", "local-copy",
                             "--workspace-source", str(self.source), error=True)
        self.assertIn("evidence", error)
        saved = self.unit / "trials" / "queues" / "queue-0001.yaml"
        record = read_yaml(saved)
        self.assertEqual(record["active_trial_id"], "trial-0001")
        self.assertEqual(record["blocked"], [])
        self.assertIn("evidence", self.cli("resume", str(self.unit), "queue-0001", error=True))
        for path, data in originals.items():
            path.write_text(data, encoding="utf-8")
        report = self.cli("resume", str(self.unit), "queue-0001")
        self.assertEqual(report["queue_status"], "paused")
        self.assertEqual(report["blocked_trial_ids"], ["trial-0001"])
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_inputs_are_rechecked_before_starting_the_next_slot(self):
        def change_source(*args, **kwargs):
            result = run_trial(*args, **kwargs)
            (self.source / "result.txt").write_text("changed", encoding="utf-8")
            return result

        self.events.write_text(json.dumps([None, None, None]), encoding="utf-8")
        with patch("harneloop.trial_queue.run_trial", side_effect=change_source):
            error = self.cli("run", str(self.unit), "--trials", "3", "--profile", "scripted",
                             "--task", "Fixture", "--arm", "baseline", "--provider", "local-copy",
                             "--workspace-source", str(self.source), error=True)
        self.assertIn("changed", error)
        view = self.cli("status", str(self.unit), "--queue", "queue-0001")
        self.assertEqual(view["completed_count"], 1)
        self.assertEqual(view["queue_status"], "interrupted")
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_operator_records_and_generated_workspace_are_not_public_inputs(self):
        from harneloop.environment import connect_environment
        from harneloop.mcp import _path
        from harneloop.trials import _check_public_input

        for name in ("benchmarks", "attempts", "controls", "versions", "provenance"):
            with self.subTest(name=name):
                private = self.unit / name / "example" / "report.md"
                private.parent.mkdir(parents=True, exist_ok=True)
                private.write_text("diagnostic", encoding="utf-8")
                with self.assertRaisesRegex(HarneloopError, "evaluation"):
                    _check_public_input(self.unit, private)
                with self.assertRaisesRegex(HarneloopError, "evaluation"):
                    _path(self.unit, private.relative_to(self.unit).as_posix(), public_only=True)

        connect_environment(
            self.unit, name="Generated", mode="existing", description="Controlled fixture",
            provider="command", provider_commands={"create": [
                sys.executable, "-c", "from pathlib import Path; Path('hidden-grades.json').write_text('{}')",
            ]},
        )
        with self.assertRaisesRegex(HarneloopError, "evaluation"):
            run_trial(self.unit, profile_name="scripted", arm="baseline", task="Fixture", provider_kind="command")
        self.assertFalse(self.log.exists())
