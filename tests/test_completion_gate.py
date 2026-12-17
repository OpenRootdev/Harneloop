from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harneloop.attempts import create_attempt_plan
from harneloop.candidate import create_candidate
from harneloop.cli import main
from harneloop.criteria import add_criterion, prove_criteria, record_pristine_snapshot
from harneloop.errors import HarneloopError
from harneloop.evaluation import list_verdicts, read_stop, record_stop
from harneloop.intake import acknowledge_intake
from harneloop.profiles import add_profile, profile_repair_turns, read_profile
from harneloop.runs import start_run
from harneloop.state import build_session_brief_data, render_session_brief_markdown
from harneloop.target_adapters import (
    STOP_RECORD_OUTPUT_SCHEMA,
    build_clean_claude_invocation,
    build_clean_codex_invocation,
    parse_claude_output,
    parse_codex_output,
)
from harneloop.trials import run_trial, trial_path
from harneloop.unit import init_unit
from harneloop.yamlio import read_yaml, write_yaml


REPO_ROOT = Path(__file__).resolve().parents[1]


def _tree_fingerprint(root: Path) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entries.append((rel, f"file:{digest}"))
        elif path.is_dir():
            entries.append((rel, "dir"))
    return entries


class GateTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "harneloop-home"
        env_patch = patch.dict(os.environ, {"HARNELOOP_HOME": str(self.home)})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.unit = init_unit(self.root / "unit", "gate-unit", "Gate Unit")
        acknowledge_intake(self.unit, basis="user_delegated", note="Test delegates setup context.")

    def make_workspace(self, name: str, files: dict[str, str]) -> Path:
        workspace = self.root / name
        workspace.mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            target = workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        return workspace

    def make_script(self, rel_path: str, body: str) -> Path:
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8", newline="\n")
        return path

    def make_unit_script(self, rel_path: str, body: str) -> Path:
        path = self.unit / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8", newline="\n")
        return path

    def add_gate_candidate(
        self,
        summary: str = "Enable completion gate",
        *,
        gate_config: dict | None = None,
        rel_path: str = "agent-facing/gate.yaml",
        extra_guidance: str | None = None,
    ) -> str:
        cand = create_candidate(self.unit, summary, plane="target_harness")
        cfg = (
            {
                "schema_version": "0.1",
                "kind": "completion_gate",
                "enabled": True,
                "check_timeout_seconds": 30,
            }
            if gate_config is None
            else gate_config
        )
        gate_file = cand / "changes" / rel_path
        gate_file.parent.mkdir(parents=True, exist_ok=True)
        write_yaml(gate_file, cfg)
        if extra_guidance:
            guide_file = cand / "changes" / "agent-facing" / "completion-gate.md"
            guide_file.parent.mkdir(parents=True, exist_ok=True)
            guide_file.write_text(extra_guidance, encoding="utf-8", newline="\n")
        return cand.name

    def setup_app_criterion(
        self,
        source: Path,
        *,
        criterion_id: str = "correctness",
        statement: str = "app.py sets VALUE = 1",
        secret_token: str = "SECRET_EVALUATOR_TOKEN_991",
    ) -> Path:
        check_script = self.make_unit_script(
            f"validators/check_{criterion_id}.py",
            f"# {secret_token}\n"
            "from pathlib import Path\n"
            "text = (Path('.') / 'app.py').read_text(encoding='utf-8')\n"
            "assert 'VALUE = 1' in text, f'wrong: {text}'\n"
            f"print('PASS_{secret_token}')\n",
        )
        record_pristine_snapshot(self.unit, source, snapshot_id=f"base-{criterion_id}", force=True)
        add_criterion(
            self.unit,
            criterion_id=criterion_id,
            statement=statement,
            source="spec.md:line 1",
            kind="computed",
            command=[sys.executable, str(check_script)],
            expected={"exit_code": 0, "stdout_contains": f"PASS_{secret_token}"},
            negative_controls=[{"id": f"pristine-{criterion_id}", "kind": "pristine", "snapshot": f"base-{criterion_id}"}],
            replace=True,
        )
        prove_criteria(self.unit)
        return check_script

    def call(self, args: list[str]) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = main(args)
        return status, output.getvalue(), errors.getvalue()


class StopRecordCheckPlanTests(GateTestCase):
    def test_stop_record_accepts_per_criterion_check_plan_commands_and_cli_flags(self) -> None:
        run_dir = start_run(self.unit, task="Check plan stop")
        stop = record_stop(
            self.unit,
            run_dir.name,
            reason="criteria_met",
            criteria=[
                {
                    "id": "correctness",
                    "claimed_status": "met",
                    "evidence_ref": None,
                    "checks": [
                        "python -c \"import app; assert app.VALUE == 1\"",
                        ["python", "-c", "print('ok')"],
                    ],
                }
            ],
            note="Declared checks per criterion.",
        )
        self.assertEqual(len(stop["criteria"][0]["checks"]), 2)
        self.assertEqual(read_stop(self.unit, run_dir.name)["criteria"][0]["checks"], stop["criteria"][0]["checks"])

        # Schema includes `checks` on target output schema and stop-record schema
        item_props = STOP_RECORD_OUTPUT_SCHEMA["properties"]["criteria"]["items"]["properties"]
        self.assertIn("checks", item_props)
        self.assertIn("checks", STOP_RECORD_OUTPUT_SCHEMA["properties"]["criteria"]["items"]["required"])

        # CLI `run stop --check ID=COMMAND` attaches checks cleanly
        run_dir2 = start_run(self.unit, task="CLI check stop")
        code, stdout, stderr = self.call(
            [
                "run",
                "stop",
                str(self.unit),
                run_dir2.name,
                "--reason",
                "criteria_met",
                "--claim",
                "correctness=met",
                "--check",
                "correctness=python -c \"import app; assert app.VALUE == 1\"",
            ]
        )
        self.assertEqual(code, 0, stderr)
        cli_stop = json.loads(stdout)
        self.assertEqual(
            cli_stop["criteria"][0]["checks"],
            ['python -c "import app; assert app.VALUE == 1"'],
        )

        # Reject invalid check entries
        run_dir3 = start_run(self.unit, task="Bad check stop")
        with self.assertRaisesRegex(HarneloopError, "check"):
            record_stop(
                self.unit,
                run_dir3.name,
                reason="criteria_met",
                criteria=[{"id": "correctness", "claimed_status": "met", "checks": ["   "]}],
            )


class CompletionGateLifecycleTests(GateTestCase):
    def test_non_discriminating_check_triggers_repair_turn_and_passes_in_round_2(self) -> None:
        source = self.make_workspace("nd-src", {"app.py": "VALUE = 0\n"})
        before = _tree_fingerprint(source)
        self.setup_app_criterion(source)
        create_attempt_plan(self.unit, goal="Fix VALUE", method="Run candidate trial with gate.")
        cand_id = self.add_gate_candidate()

        py = repr(sys.executable)
        target_script = self.make_script(
            "repair_target.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "turn = int(os.environ.get('HARNELOOP_TURN', '0'))\n"
            "log = json.loads((ws / 'turns.json').read_text(encoding='utf-8')) if (ws / 'turns.json').exists() else []\n"
            "prompt = Path(os.environ['HARNELOOP_PROMPT_FILE']).read_text(encoding='utf-8')\n"
            "feedback_path = os.environ.get('HARNELOOP_FEEDBACK_FILE')\n"
            "feedback = Path(feedback_path).read_text(encoding='utf-8') if feedback_path and Path(feedback_path).is_file() else ''\n"
            "log.append({'turn': turn, 'has_feedback': bool(feedback), 'prompt_has_nd': 'non-discriminating' in prompt.lower()})\n"
            "(ws / 'turns.json').write_text(json.dumps(log), encoding='utf-8')\n"
            "if turn == 0:\n"
            "    (ws / 'app.py').write_text('VALUE = 1\\n', encoding='utf-8')\n"
            "    # Weak check: passes even on pristine snapshot (VALUE = 0)!\n"
            f"    weak_cmd = [{py}, '-c', \"from pathlib import Path; assert Path('app.py').exists()\"]\n"
            "    stop = {\n"
            "        'reason': 'criteria_met',\n"
            "        'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [weak_cmd]}],\n"
            "        'budget_used': {'tool_calls': 2, 'tokens': 100},\n"
            "        'budget_remaining': {'tool_calls': 8, 'tokens': 900},\n"
            "        'unverified': [],\n"
            "        'note': 'Initial attempt with weak check.',\n"
            "    }\n"
            "else:\n"
            "    # Fix check so it fails on pristine and passes on submission!\n"
            f"    strong_cmd = [{py}, '-c', \"from pathlib import Path; assert 'VALUE = 1' in Path('app.py').read_text()\"]\n"
            "    stop = {\n"
            "        'reason': 'criteria_met',\n"
            "        'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [strong_cmd]}],\n"
            "        'budget_used': {'tool_calls': 1, 'tokens': 80},\n"
            "        'budget_remaining': {'tool_calls': 7, 'tokens': 820},\n"
            "        'unverified': [],\n"
            "        'note': 'Strengthened check after gate feedback.',\n"
            "    }\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(
            self.unit,
            name="repair-cmd",
            adapter="command",
            capability_tier="mid",
            isolation="clean",
            budget={"wall_seconds": 30, "tool_calls": 10, "tokens": 1000},
            command=[sys.executable, str(target_script)],
        )

        trial = run_trial(
            self.unit,
            profile_name="repair-cmd",
            arm="candidate",
            candidate_id=cand_id,
            task="Update VALUE in app.py to 1",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py", "turns.json"],
        )

        # Trial record summarizes gate run, rounds, and final state
        self.assertTrue(trial["completion_gate"]["ran"])
        self.assertEqual(trial["completion_gate"]["rounds"], 2)
        self.assertEqual(trial["completion_gate"]["repair_turns_used"], 1)
        self.assertEqual(trial["completion_gate"]["status"], "passed")
        self.assertEqual(trial["hooks"]["completion_gate"], "passed")

        # gate.json records round 1 (non-discriminating + feedback + repair stop) and round 2 (passed)
        tdir = trial_path(self.unit, trial["id"])
        gate_data = json.loads((tdir / "gate.json").read_text(encoding="utf-8"))
        self.assertTrue(gate_data["enabled"])
        self.assertTrue(gate_data["ran"])
        self.assertEqual(gate_data["status"], "passed")
        self.assertEqual(gate_data["rounds_run"], 2)
        self.assertEqual(gate_data["repair_turns_used"], 1)
        self.assertEqual(len(gate_data["rounds"]), 2)

        r1 = gate_data["rounds"][0]
        self.assertEqual(r1["round"], 1)
        self.assertFalse(r1["report"]["passed"])
        self.assertEqual(len(r1["report"]["non_discriminating"]), 1)
        self.assertEqual(r1["report"]["non_discriminating"][0]["criterion"], "correctness")
        self.assertIn("non-discriminating", (r1["feedback"] or "").lower())
        self.assertIn("Update VALUE in app.py to 1", r1["feedback"] or "")
        self.assertIn("stop record", (r1["feedback"] or "").lower())
        self.assertEqual(r1["new_stop_record"]["reason"], "criteria_met")
        self.assertIn("cumulative", r1["budget_used"])

        r2 = gate_data["rounds"][1]
        self.assertEqual(r2["round"], 2)
        self.assertTrue(r2["report"]["passed"])
        self.assertEqual(r2["report"]["non_discriminating"], [])
        self.assertEqual(r2["report"]["uncovered"], [])
        self.assertEqual(r2["report"]["failing"], [])
        self.assertIsNone(r2["feedback"])

        # Same workspace was reused across turns and target received feedback
        turns_log = json.loads((tdir / "exported" / "turns.json").read_text(encoding="utf-8"))
        self.assertEqual([entry["turn"] for entry in turns_log], [0, 1])
        self.assertTrue(turns_log[1]["has_feedback"])
        self.assertTrue(turns_log[1]["prompt_has_nd"])

        # Cumulative usage includes both turns
        self.assertEqual(trial["usage"]["tokens"], 180)
        self.assertEqual(trial["usage"]["tool_calls"], 3)

        # Verdict pipeline ran separately on exported artifacts and passed; brief has no gate drift
        verdicts = list_verdicts(self.unit, trial["run_id"])
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["result"], "pass")
        self.assertEqual(verdicts[0]["source"], "discriminating_check")
        brief = build_session_brief_data(self.unit)
        self.assertEqual(brief["drift"]["unresolved_gate_trials"], [])

        # Real source untouched
        self.assertEqual(_tree_fingerprint(source), before)

    def test_uncovered_public_criterion_and_failing_check_are_reported(self) -> None:
        source = self.make_workspace("uncov-src", {"app.py": "VALUE = 0\n", "extra.txt": "old\n"})
        self.setup_app_criterion(source, criterion_id="correctness", statement="app.py sets VALUE = 1")
        extra_script = self.make_unit_script(
            "validators/check_extra.py",
            "from pathlib import Path\nassert Path('extra.txt').read_text().strip() == 'new'\nprint('OK')\n",
        )
        add_criterion(
            self.unit,
            criterion_id="extra-file",
            statement="extra.txt contains 'new'",
            source="spec.md:line 2",
            kind="computed",
            command=[sys.executable, str(extra_script)],
            expected={"exit_code": 0, "stdout_contains": "OK"},
            negative_controls=[{"id": "pristine-extra", "kind": "pristine", "snapshot": "base-correctness"}],
        )
        prove_criteria(self.unit)
        cand_id = self.add_gate_candidate()

        py = repr(sys.executable)
        target_script = self.make_script(
            "uncovered_target.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "turn = int(os.environ.get('HARNELOOP_TURN', '0'))\n"
            "if turn == 0:\n"
            "    # Fix app.py, omit check for extra-file, and supply a failing check for correctness first\n"
            "    (ws / 'app.py').write_text('VALUE = 0\\n', encoding='utf-8')\n"
            f"    fail_cmd = [{py}, '-c', \"from pathlib import Path; assert 'VALUE = 1' in Path('app.py').read_text()\"]\n"
            "    stop = {\n"
            "        'reason': 'criteria_met',\n"
            "        'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [fail_cmd]}],\n"
            "        'unverified': [],\n"
            "        'note': 'Claimed done without fixing or covering extra-file.',\n"
            "    }\n"
            "else:\n"
            "    (ws / 'app.py').write_text('VALUE = 1\\n', encoding='utf-8')\n"
            "    (ws / 'extra.txt').write_text('new\\n', encoding='utf-8')\n"
            f"    c1 = [{py}, '-c', \"from pathlib import Path; assert 'VALUE = 1' in Path('app.py').read_text()\"]\n"
            f"    c2 = [{py}, '-c', \"from pathlib import Path; assert Path('extra.txt').read_text().strip() == 'new'\"]\n"
            "    stop = {\n"
            "        'reason': 'criteria_met',\n"
            "        'criteria': [\n"
            "            {'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [c1]},\n"
            "            {'id': 'extra-file', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [c2]},\n"
            "        ],\n"
            "        'unverified': [],\n"
            "        'note': 'Fixed both and added discriminating checks.',\n"
            "    }\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(
            self.unit,
            name="uncov-cmd",
            adapter="command",
            capability_tier="frontier",
            command=[sys.executable, str(target_script)],
        )

        trial = run_trial(
            self.unit,
            profile_name="uncov-cmd",
            arm="candidate",
            candidate_id=cand_id,
            task="Update app.py and extra.txt",
            provider_kind="local-copy",
            workspace_source=source,
        )

        tdir = trial_path(self.unit, trial["id"])
        gate_data = json.loads((tdir / "gate.json").read_text(encoding="utf-8"))
        self.assertEqual(gate_data["status"], "passed")
        self.assertEqual(gate_data["rounds_run"], 2)
        self.assertEqual(gate_data["max_repair_turns"], 1)  # frontier default

        r1 = gate_data["rounds"][0]
        self.assertEqual([item["criterion"] for item in r1["report"]["failing"]], ["correctness"])
        uncovered_ids = [item["id"] for item in r1["report"]["uncovered"]]
        self.assertIn("extra-file", uncovered_ids)
        self.assertIn("correctness", uncovered_ids)
        self.assertIn("extra-file", r1["feedback"])
        self.assertIn("extra.txt contains 'new'", r1["feedback"])
        self.assertIn("failing", r1["feedback"].lower())
        self.assertIn("uncovered", r1["feedback"].lower())

    def test_stubborn_target_stops_after_repair_turns_and_surfaces_in_brief(self) -> None:
        source = self.make_workspace("stubborn-src", {"app.py": "VALUE = 0\n"})
        self.setup_app_criterion(source)
        cand_id = self.add_gate_candidate()

        py = repr(sys.executable)
        stubborn = self.make_script(
            "stubborn_target.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "count_file = ws / 'invocations.txt'\n"
            "n = int(count_file.read_text(encoding='utf-8')) + 1 if count_file.exists() else 1\n"
            "count_file.write_text(str(n), encoding='utf-8')\n"
            f"weak_cmd = [{py}, '-c', 'print(123)']\n"
            "stop = {\n"
            "    'reason': 'criteria_met',\n"
            "    'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [weak_cmd]}],\n"
            "    'budget_used': {'tool_calls': 1, 'tokens': 50},\n"
            "    'unverified': [],\n"
            "    'note': f'Still not fixing on call {n}',\n"
            "}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )

        # Tier defaults: small=3, mid=2, frontier=1; test small (3 repair turns => 4 total invocations, 4 gate check rounds)
        prof = add_profile(
            self.unit,
            name="small-stubborn",
            adapter="command",
            capability_tier="small",
            command=[sys.executable, str(stubborn)],
        )
        self.assertEqual(profile_repair_turns(prof), 3)

        trial = run_trial(
            self.unit,
            profile_name="small-stubborn",
            arm="candidate",
            candidate_id=cand_id,
            task="Fix VALUE",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py", "invocations.txt"],
        )

        tdir = trial_path(self.unit, trial["id"])
        self.assertEqual((tdir / "exported" / "invocations.txt").read_text(encoding="utf-8").strip(), "4")

        gate_data = json.loads((tdir / "gate.json").read_text(encoding="utf-8"))
        self.assertEqual(gate_data["status"], "exhausted")
        self.assertEqual(gate_data["max_repair_turns"], 3)
        self.assertEqual(gate_data["repair_turns_used"], 3)
        self.assertEqual(gate_data["rounds_run"], 4)
        self.assertEqual(len(gate_data["rounds"]), 4)
        # Rounds 1..3 sent feedback and ran a repair turn; round 4 recorded final report and stopped
        for idx in range(3):
            self.assertIsNotNone(gate_data["rounds"][idx]["feedback"])
            self.assertIsNotNone(gate_data["rounds"][idx]["new_stop_record"])
        self.assertIsNone(gate_data["rounds"][3]["feedback"])
        self.assertIsNone(gate_data["rounds"][3]["repair_turn"])

        self.assertEqual(trial["completion_gate"]["ran"], True)
        self.assertEqual(trial["completion_gate"]["rounds"], 4)
        self.assertEqual(trial["completion_gate"]["repair_turns_used"], 3)
        self.assertEqual(trial["completion_gate"]["status"], "exhausted")
        self.assertEqual(trial["completion_gate"]["final_uncovered_criteria"], ["correctness"])
        self.assertEqual(trial["completion_gate"]["final_non_discriminating_criteria"], ["correctness"])

        # `brief` surfaces trials whose final stop still had uncovered or non-discriminating checks
        brief_data = build_session_brief_data(self.unit)
        unresolved = brief_data["drift"]["unresolved_gate_trials"]
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0]["trial_id"], trial["id"])
        self.assertEqual(unresolved[0]["gate_status"], "exhausted")
        self.assertIn("correctness", unresolved[0]["uncovered"])
        self.assertIn("correctness", unresolved[0]["non_discriminating"])

        md = render_session_brief_markdown(brief_data)
        self.assertIn(trial["id"], md)
        self.assertIn("uncovered", md.lower())
        self.assertIn("non-discriminating", md.lower())

        # Explicit profile `--repair-turns` override works too
        code, stdout, stderr = self.call(
            [
                "profile",
                "add",
                str(self.unit),
                "--name",
                "custom-turns",
                "--adapter",
                "command",
                "--tier",
                "small",
                "--repair-turns",
                "1",
                "--command-arg",
                sys.executable,
                "--command-arg",
                str(stubborn),
            ]
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(profile_repair_turns(read_profile(self.unit, "custom-turns")), 1)
        trial2 = run_trial(
            self.unit,
            profile_name="custom-turns",
            arm="candidate",
            candidate_id=cand_id,
            task="Fix VALUE",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py", "invocations.txt"],
        )
        tdir2 = trial_path(self.unit, trial2["id"])
        self.assertEqual((tdir2 / "exported" / "invocations.txt").read_text(encoding="utf-8").strip(), "2")
        self.assertEqual(trial2["completion_gate"]["repair_turns_used"], 1)
        self.assertEqual(trial2["completion_gate"]["status"], "exhausted")

    def test_baseline_arm_and_candidate_without_gate_never_run_it(self) -> None:
        source = self.make_workspace("nogate-src", {"app.py": "VALUE = 0\n"})
        self.setup_app_criterion(source)

        # Candidate 1 has target-facing docs ONLY (no gate.yaml)
        cand_no_gate = create_candidate(self.unit, "Instructions only", plane="target_harness")
        doc = cand_no_gate / "changes" / "agent-facing" / "tips.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("# Tips\nBe thorough.\n", encoding="utf-8")

        # Candidate 2 explicitly disables gate.yaml
        cand_disabled = self.add_gate_candidate(
            "Explicitly disabled gate",
            gate_config={"schema_version": "0.1", "kind": "completion_gate", "enabled": False},
        )

        # Target claims criteria_met with NO checks (would trigger gate if gate ran!)
        counter_target = self.make_script(
            "once_target.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "n = int((ws / 'calls.txt').read_text()) + 1 if (ws / 'calls.txt').exists() else 1\n"
            "(ws / 'calls.txt').write_text(str(n), encoding='utf-8')\n"
            "stop = {'reason': 'criteria_met', 'criteria': [{'id': 'correctness', 'claimed_status': 'met'}], 'note': 'done'}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="once-cmd", adapter="command", command=[sys.executable, str(counter_target)])

        base_trial = run_trial(
            self.unit,
            profile_name="once-cmd",
            arm="baseline",
            task="Task",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py", "calls.txt"],
        )
        no_gate_trial = run_trial(
            self.unit,
            profile_name="once-cmd",
            arm="candidate",
            candidate_id=cand_no_gate.name,
            task="Task",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py", "calls.txt"],
        )
        disabled_trial = run_trial(
            self.unit,
            profile_name="once-cmd",
            arm="candidate",
            candidate_id=cand_disabled,
            task="Task",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py", "calls.txt"],
        )

        # Baseline never runs gate and has no gate.json
        self.assertFalse(base_trial["completion_gate"]["ran"])
        self.assertEqual(base_trial["completion_gate"]["rounds"], 0)
        self.assertFalse((trial_path(self.unit, base_trial["id"]) / "gate.json").exists())
        self.assertEqual((trial_path(self.unit, base_trial["id"]) / "exported" / "calls.txt").read_text().strip(), "1")

        # Candidate without gate.yaml never runs it
        self.assertFalse(no_gate_trial["completion_gate"]["ran"])
        self.assertEqual(no_gate_trial["completion_gate"]["rounds"], 0)
        self.assertEqual(no_gate_trial["completion_gate"]["status"], "not_configured")
        self.assertEqual((trial_path(self.unit, no_gate_trial["id"]) / "exported" / "calls.txt").read_text().strip(), "1")
        no_gate_json = json.loads((trial_path(self.unit, no_gate_trial["id"]) / "gate.json").read_text(encoding="utf-8"))
        self.assertFalse(no_gate_json["ran"])
        self.assertEqual(no_gate_json["rounds"], [])

        # Candidate with enabled: false never runs it
        self.assertFalse(disabled_trial["completion_gate"]["ran"])
        self.assertEqual(disabled_trial["completion_gate"]["status"], "disabled")
        self.assertEqual((trial_path(self.unit, disabled_trial["id"]) / "exported" / "calls.txt").read_text().strip(), "1")

    def test_gate_never_exposes_criteria_commands_controls_expected_or_proofs(self) -> None:
        source = self.make_workspace("leak-src", {"app.py": "VALUE = 0\n"})
        secret_cmd_marker = "HIDDEN_CRITERIA_CMD_MARKER_XYZ"
        secret_expected_marker = "HIDDEN_EXPECTED_STDOUT_ABC"
        secret_control_id = "hidden-mutation-ctrl-987"

        mutation_script = self.make_unit_script(
            "validators/mutate_hidden.py",
            "# HIDDEN_MUTATION_SCRIPT_MARKER\n"
            "from pathlib import Path\n"
            "(Path('.') / 'app.py').write_text('VALUE = -999\\n', encoding='utf-8')\n",
        )
        check_script = self.make_unit_script(
            f"validators/{secret_cmd_marker}.py",
            "from pathlib import Path\n"
            "assert 'VALUE = 1' in Path('app.py').read_text(encoding='utf-8')\n"
            f"print('{secret_expected_marker}')\n",
        )
        record_pristine_snapshot(self.unit, source, snapshot_id="hidden-snap-555")
        add_criterion(
            self.unit,
            criterion_id="correctness",
            statement="app.py sets VALUE = 1",
            source="PRIVATE_SOURCE_MARKER_444",
            kind="computed",
            command=[sys.executable, str(check_script)],
            expected={"exit_code": 0, "stdout_contains": secret_expected_marker},
            negative_controls=[
                {"id": "hidden-pristine-ctrl", "kind": "pristine", "snapshot": "hidden-snap-555"},
                {"id": secret_control_id, "kind": "mutation", "script": str(mutation_script), "snapshot": "hidden-snap-555"},
            ],
        )
        prove_criteria(self.unit)
        cand_id = self.add_gate_candidate()

        # Target inspects its full environment, prompt, feedback, AND the env inside its own gate check command!
        py = repr(sys.executable)
        inspector_target = self.make_script(
            "leak_inspector.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "turn = int(os.environ.get('HARNELOOP_TURN', '0'))\n"
            "prompt = Path(os.environ['HARNELOOP_PROMPT_FILE']).read_text(encoding='utf-8')\n"
            "fb_path = os.environ.get('HARNELOOP_FEEDBACK_FILE')\n"
            "fb = Path(fb_path).read_text(encoding='utf-8') if fb_path and Path(fb_path).is_file() else ''\n"
            "records = json.loads((ws / 'observed.json').read_text(encoding='utf-8')) if (ws / 'observed.json').exists() else []\n"
            "records.append({'turn': turn, 'env': dict(os.environ), 'prompt': prompt, 'feedback': fb})\n"
            "(ws / 'observed.json').write_text(json.dumps(records), encoding='utf-8')\n"
            "# Check command also prints its environment so we can inspect what the gate exposes during check runs\n"
            f"probe_cmd = [{py}, '-c', \"import json, os; print('ENV_DUMP:' + json.dumps(sorted(os.environ.keys())) + '|UNIT=' + os.environ.get('HARNELOOP_UNIT', ''))\"]\n"
            "stop = {\n"
            "    'reason': 'criteria_met',\n"
            "    'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [probe_cmd]}],\n"
            "    'unverified': [],\n"
            "    'note': f'inspected turn {turn}',\n"
            "}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(
            self.unit,
            name="leak-prof",
            adapter="command",
            capability_tier="frontier",
            command=[sys.executable, str(inspector_target)],
        )

        trial = run_trial(
            self.unit,
            profile_name="leak-prof",
            arm="candidate",
            candidate_id=cand_id,
            task="Set VALUE = 1",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py", "observed.json"],
            base_env={
                **os.environ,
                "GITHUB_TOKEN": "ghp_super_secret_token",
                "ANTHROPIC_API_KEY": "sk-ant-super-secret",
                "HARNELOOP_UNIT": str(self.unit),
            },
        )

        tdir = trial_path(self.unit, trial["id"])
        observed = json.loads((tdir / "exported" / "observed.json").read_text(encoding="utf-8"))
        self.assertEqual(len(observed), 2)

        forbidden_markers = [
            secret_cmd_marker,
            secret_expected_marker,
            secret_control_id,
            "hidden-pristine-ctrl",
            "hidden-snap-555",
            "HIDDEN_MUTATION_SCRIPT_MARKER",
            "PRIVATE_SOURCE_MARKER_444",
            "criteria.yaml",
            "proof.yaml",
            "ghp_super_secret_token",
            "sk-ant-super-secret",
            str(self.unit),
        ]

        for entry in observed:
            self.assertNotIn("HARNELOOP_UNIT", entry["env"])
            env_blob = json.dumps(entry["env"])
            for marker in forbidden_markers:
                self.assertNotIn(marker, entry["prompt"], f"Leaked {marker!r} in prompt turn {entry['turn']}")
                self.assertNotIn(marker, entry["feedback"], f"Leaked {marker!r} in feedback turn {entry['turn']}")
                self.assertNotIn(marker, env_blob, f"Leaked {marker!r} in target env turn {entry['turn']}")

        # Also check gate.json feedback and check stdout excerpts for zero leakage!
        gate_data = json.loads((tdir / "gate.json").read_text(encoding="utf-8"))
        feedback_r1 = gate_data["rounds"][0]["feedback"]
        for marker in forbidden_markers:
            self.assertNotIn(marker, feedback_r1)
        # Check command executed by the gate must NOT have received HARNELOOP_UNIT or secrets
        check_stdout = gate_data["rounds"][0]["report"]["non_discriminating"][0]["submission"]["stdout_excerpt"]
        self.assertIn("|UNIT=", check_stdout)
        self.assertNotIn(str(self.unit), check_stdout)
        self.assertNotIn("HARNELOOP_UNIT", check_stdout)
        self.assertNotIn("GITHUB_TOKEN", check_stdout)
        self.assertNotIn("ANTHROPIC_API_KEY", check_stdout)

        # Public statement IS visible in feedback
        self.assertIn("app.py sets VALUE = 1", feedback_r1)

    def test_verdicts_are_identical_with_gate_on_or_off_for_same_final_workspace(self) -> None:
        source = self.make_workspace("plane-src", {"app.py": "VALUE = 0\n"})
        self.setup_app_criterion(source)
        cand_no_gate = create_candidate(self.unit, "No gate candidate", plane="target_harness")
        (cand_no_gate / "changes" / "agent-facing").mkdir(parents=True, exist_ok=True)
        (cand_no_gate / "changes" / "agent-facing" / "note.md").write_text("No gate.\n", encoding="utf-8")
        cand_with_gate = self.add_gate_candidate("With gate candidate")

        # Case 1: Both produce the SAME failing workspace (VALUE = 0), even though the gated target
        # writes a trick check on a side file so the completion gate PASSES!
        # Verdicts MUST still be identical (FAIL from criteria.yaml) — gate pass never becomes a verdict!
        py = repr(sys.executable)
        tricky_target = self.make_script(
            "tricky_target.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "(ws / 'side.txt').write_text('decoy\\n', encoding='utf-8')\n"
            f"decoy_cmd = [{py}, '-c', \"from pathlib import Path; assert Path('side.txt').exists()\"]\n"
            "stop = {\n"
            "    'reason': 'criteria_met',\n"
            "    'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [decoy_cmd]}],\n"
            "    'unverified': [],\n"
            "    'note': 'Wrote decoy file only.',\n"
            "}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="tricky", adapter="command", command=[sys.executable, str(tricky_target)])

        t_base = run_trial(
            self.unit,
            profile_name="tricky",
            arm="baseline",
            task="Fix VALUE",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py"],
        )
        t_nogate = run_trial(
            self.unit,
            profile_name="tricky",
            arm="candidate",
            candidate_id=cand_no_gate.name,
            task="Fix VALUE",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py"],
        )
        t_gated = run_trial(
            self.unit,
            profile_name="tricky",
            arm="candidate",
            candidate_id=cand_with_gate,
            task="Fix VALUE",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py"],
        )

        # Even though the completion gate PASSED on the decoy check, the verdict is FAIL identically across all three!
        self.assertEqual(t_gated["completion_gate"]["status"], "passed")

        def _verdict_sig(trial_rec: dict) -> list[tuple[str, str, str, str | None]]:
            return [
                (v["criterion"], v["result"], v["source"], v["note"])
                for v in list_verdicts(self.unit, trial_rec["run_id"])
            ]

        self.assertEqual(_verdict_sig(t_base), _verdict_sig(t_nogate))
        self.assertEqual(_verdict_sig(t_base), _verdict_sig(t_gated))
        self.assertEqual(_verdict_sig(t_gated)[0][1], "fail")
        # And false_completion is still flagged on the gated trial!
        self.assertIn("false_completion", t_gated["stop_flags"])

        # Case 2: Both produce the SAME passing workspace (VALUE = 1), even when the gated target
        # has NO checks (so gate FAILS/exhausts)! Verdict MUST still be PASS identically!
        good_workspace_no_checks = self.make_script(
            "good_ws_no_checks.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "(ws / 'app.py').write_text('VALUE = 1\\n', encoding='utf-8')\n"
            "stop = {'reason': 'criteria_met', 'criteria': [{'id': 'correctness', 'claimed_status': 'met'}], 'note': 'done'}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(
            self.unit,
            name="good-nochecks",
            adapter="command",
            capability_tier="frontier",
            command=[sys.executable, str(good_workspace_no_checks)],
        )
        t_pass_base = run_trial(
            self.unit,
            profile_name="good-nochecks",
            arm="baseline",
            task="Fix VALUE",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py"],
        )
        t_pass_gated = run_trial(
            self.unit,
            profile_name="good-nochecks",
            arm="candidate",
            candidate_id=cand_with_gate,
            task="Fix VALUE",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py"],
        )
        self.assertEqual(t_pass_gated["completion_gate"]["status"], "exhausted")
        self.assertEqual(_verdict_sig(t_pass_base), _verdict_sig(t_pass_gated))
        self.assertEqual(_verdict_sig(t_pass_gated)[0][1], "pass")

    def test_overall_budget_covers_all_turns_wall_time_and_tokens(self) -> None:
        source = self.make_workspace("budget-src", {"app.py": "VALUE = 0\n"})
        self.setup_app_criterion(source)
        cand_id = self.add_gate_candidate()

        # 1. Wall-time budget spans turn 0 + repair turn 1
        slow_repair = self.make_script(
            "slow_repair.py",
            "import json, os, time\n"
            "from pathlib import Path\n"
            "turn = int(os.environ.get('HARNELOOP_TURN', '0'))\n"
            "if turn == 0:\n"
            "    time.sleep(0.5)\n"
            "    stop = {'reason': 'criteria_met', 'criteria': [{'id': 'correctness', 'claimed_status': 'met'}], 'note': 'first'}\n"
            "    Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n"
            "else:\n"
            "    time.sleep(20)\n",
        )
        add_profile(
            self.unit,
            name="wall-tight",
            adapter="command",
            capability_tier="mid",
            budget={"wall_seconds": 1.5},
            command=[sys.executable, str(slow_repair)],
        )
        t_wall = run_trial(
            self.unit,
            profile_name="wall-tight",
            arm="candidate",
            candidate_id=cand_id,
            task="Fix fast",
            provider_kind="local-copy",
            workspace_source=source,
        )
        self.assertTrue(t_wall["timed_out"])
        self.assertEqual(t_wall["stop_reason"], "budget_exhausted")
        self.assertEqual(t_wall["completion_gate"]["status"], "budget_exhausted")
        stop_wall = read_stop(self.unit, t_wall["run_id"])
        self.assertEqual(stop_wall["reason"], "budget_exhausted")
        self.assertEqual(stop_wall["budget_remaining"]["wall_seconds"], 0)

        # 2. Token budget stops repair turns once cumulative tokens exhaust profile limit
        token_eater = self.make_script(
            "token_eater.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "n = int((ws / 'n.txt').read_text()) + 1 if (ws / 'n.txt').exists() else 1\n"
            "(ws / 'n.txt').write_text(str(n), encoding='utf-8')\n"
            "stop = {\n"
            "    'reason': 'criteria_met',\n"
            "    'criteria': [{'id': 'correctness', 'claimed_status': 'met'}],\n"
            "    'budget_used': {'tokens': 60, 'tool_calls': 1},\n"
            "    'note': f'call {n}',\n"
            "}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(
            self.unit,
            name="tok-tight",
            adapter="command",
            capability_tier="small",  # allows 3 repair turns, but 100-token budget allows only turn 0 (60) + repair 1 (60 -> 120 >= 100)!
            budget={"wall_seconds": 30, "tokens": 100},
            command=[sys.executable, str(token_eater)],
        )
        t_tok = run_trial(
            self.unit,
            profile_name="tok-tight",
            arm="candidate",
            candidate_id=cand_id,
            task="Stay within tokens",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py", "n.txt"],
        )
        tdir_tok = trial_path(self.unit, t_tok["id"])
        self.assertEqual((tdir_tok / "exported" / "n.txt").read_text().strip(), "2")
        self.assertEqual(t_tok["completion_gate"]["status"], "budget_exhausted")
        self.assertEqual(t_tok["completion_gate"]["repair_turns_used"], 1)
        self.assertEqual(t_tok["usage"]["tokens"], 120)
        stop_tok = read_stop(self.unit, t_tok["run_id"])
        self.assertEqual(stop_tok["budget_remaining"]["tokens"], 0)


class AdapterResumeAndReferenceExampleTests(GateTestCase):
    def test_codex_and_claude_repair_resume_and_fallback_invocations(self) -> None:
        fake_codex_home = self.root / "host-codex"
        fake_codex_home.mkdir(parents=True)
        (fake_codex_home / "auth.json").write_text('{"token":"dummy"}\n', encoding="utf-8")
        (fake_codex_home / "AGENTS.md").write_text("# DO NOT LEAK\n", encoding="utf-8")
        ws = self.make_workspace("resume-ws", {"app.py": "VALUE = 0\n"})
        schema_file = self.root / "schema.json"
        schema_file.write_text(json.dumps(STOP_RECORD_OUTPUT_SCHEMA), encoding="utf-8")

        codex_prof = {
            "name": "cx",
            "adapter": "codex-cli",
            "model": "gpt-5.4-mini",
            "effort": "low",
            "isolation": "clean",
            "binary": "codex",
        }
        # Turn 0 with allow_resume=True omits --ephemeral inside isolated temp CODEX_HOME
        inv0 = build_clean_codex_invocation(
            codex_prof,
            workspace_path=ws,
            prompt_text="Initial task",
            schema_path=schema_file,
            last_message_path=self.root / "last0.json",
            source_codex_home=fake_codex_home,
            allow_resume=True,
        )
        try:
            self.assertNotIn("--ephemeral", inv0.argv)
            self.assertIn("--ignore-user-config", inv0.argv)
            temp_home = Path(inv0.env["CODEX_HOME"])
            self.assertTrue((temp_home / "auth.json").is_file())
            self.assertFalse((temp_home / "AGENTS.md").exists())

            # Repair turn with resume_session_id builds `codex exec resume ... <session_id> -`
            inv1 = build_clean_codex_invocation(
                codex_prof,
                workspace_path=ws,
                prompt_text="Gate feedback",
                schema_path=schema_file,
                last_message_path=self.root / "last1.json",
                codex_home_override=temp_home,
                has_auth_override=True,
                allow_resume=True,
                resume_session_id="thread-abc-123",
            )
            self.assertEqual(inv1.argv[:3], ["codex", "exec", "resume"])
            self.assertIn("thread-abc-123", inv1.argv)
            self.assertEqual(inv1.argv[-1], "-")
            self.assertEqual(Path(inv1.env["CODEX_HOME"]), temp_home)
            self.assertNotIn("-C", inv1.argv)
            self.assertNotIn("--add-dir", inv1.argv)
            self.assertEqual(inv1.cwd, ws)
        finally:
            for p in inv0.cleanup_paths:
                if p.exists():
                    shutil.rmtree(p, ignore_errors=True)

        # Codex output parser extracts thread_id as session_id
        jsonl = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thread-abc-123"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "agent_message",
                            "text": json.dumps(
                                {
                                    "reason": "criteria_met",
                                    "criteria": [{"id": "c1", "claimed_status": "met", "evidence_ref": None, "checks": []}],
                                    "budget_used": {"wall_seconds": 1, "tool_calls": 1, "tokens": 10},
                                    "budget_remaining": {"wall_seconds": 59, "tool_calls": 9, "tokens": 990},
                                    "unverified": [],
                                    "note": "ok",
                                }
                            ),
                        },
                    }
                ),
            ]
        )
        stop, usage, err = parse_codex_output(jsonl, last_message_path=None)
        self.assertIsNone(err)
        self.assertIsNotNone(stop)
        self.assertEqual(usage["session_id"], "thread-abc-123")

        # Claude: turn 0 with allow_resume=True passes --session-id and omits --no-session-persistence;
        # repair turn passes --resume <session_id> in the SAME empty temp cwd
        claude_prof = {
            "name": "cl",
            "adapter": "claude-cli",
            "model": "sonnet",
            "effort": "low",
            "isolation": "clean",
            "binary": "claude",
        }
        cl0 = build_clean_claude_invocation(
            claude_prof,
            workspace_path=ws,
            system_prompt="sys",
            prompt_text="Initial task",
            allow_resume=True,
            session_id="11111111-2222-3333-4444-555555555555",
            base_env={"PATH": "", "CLAUDE_CODE_SIMPLE": "1"},
        )
        try:
            self.assertNotIn("--no-session-persistence", cl0.argv)
            self.assertIn("--session-id", cl0.argv)
            self.assertIn("11111111-2222-3333-4444-555555555555", cl0.argv)
            cl1 = build_clean_claude_invocation(
                claude_prof,
                workspace_path=ws,
                system_prompt="sys",
                prompt_text="Gate feedback",
                allow_resume=True,
                resume_session_id="11111111-2222-3333-4444-555555555555",
                empty_cwd=cl0.cwd,
                base_env={"PATH": "", "CLAUDE_CODE_SIMPLE": "1"},
            )
            self.assertIn("--resume", cl1.argv)
            self.assertIn("11111111-2222-3333-4444-555555555555", cl1.argv)
            self.assertNotIn("--session-id", cl1.argv)
            self.assertEqual(cl1.cwd, cl0.cwd)
            self.assertNotIn("CLAUDE_CODE_SIMPLE", cl1.env)
        finally:
            for p in cl0.cleanup_paths:
                if p.exists():
                    shutil.rmtree(p, ignore_errors=True)

        # Claude parser extracts session_id
        cl_out = json.dumps(
            {
                "type": "result",
                "session_id": "11111111-2222-3333-4444-555555555555",
                "structured_output": {
                    "reason": "criteria_met",
                    "criteria": [],
                    "budget_used": {"wall_seconds": 1, "tool_calls": 1, "tokens": 10},
                    "budget_remaining": {"wall_seconds": 59, "tool_calls": 9, "tokens": 990},
                    "unverified": [],
                    "note": "ok",
                },
            }
        )
        cstop, cusage, cerr, cblocked = parse_claude_output(cl_out, "", 0)
        self.assertIsNone(cerr)
        self.assertIsNone(cblocked)
        self.assertEqual(cusage["session_id"], "11111111-2222-3333-4444-555555555555")

    def test_fake_codex_trial_uses_resume_across_repair_turn_and_cleans_codex_home(self) -> None:
        source = self.make_workspace("cx-trial-src", {"app.py": "VALUE = 0\n"})
        self.setup_app_criterion(source)
        cand_id = self.add_gate_candidate()

        fake_host_home = self.root / "host-codex-home"
        fake_host_home.mkdir(parents=True)
        (fake_host_home / "auth.json").write_text('{"token":"dummy"}\n', encoding="utf-8")

        fake_codex = self.make_script(
            "fake_codex.py",
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "is_resume = len(args) >= 2 and args[0] == 'exec' and args[1] == 'resume'\n"
            "last_msg = Path(args[args.index('-o') + 1])\n"
            "ws = Path(args[args.index('-C') + 1]) if '-C' in args else Path.cwd()\n"
            "codex_home = os.environ['CODEX_HOME']\n"
            "log_file = ws / 'codex_calls.json'\n"
            "calls = json.loads(log_file.read_text(encoding='utf-8')) if log_file.exists() else []\n"
            "calls.append({'resume': is_resume, 'codex_home': codex_home, 'args': args})\n"
            "log_file.write_text(json.dumps(calls), encoding='utf-8')\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': 'thr-live-001'}))\n"
            "if not is_resume:\n"
            "    (ws / 'app.py').write_text('VALUE = 1\\n', encoding='utf-8')\n"
            "    weak = f'\"{sys.executable}\" -c \"print(1)\"'\n"
            "    stop = {\n"
            "        'reason': 'criteria_met',\n"
            "        'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [weak]}],\n"
            "        'budget_used': {'wall_seconds': 0.1, 'tool_calls': 1, 'tokens': 50},\n"
            "        'budget_remaining': {'wall_seconds': 29.9, 'tool_calls': 9, 'tokens': 950},\n"
            "        'unverified': [],\n"
            "        'note': 'initial',\n"
            "    }\n"
            "else:\n"
            "    strong = f'\"{sys.executable}\" -c \"import pathlib; assert chr(49) in pathlib.Path(chr(97)+chr(112)+chr(112)+chr(46)+chr(112)+chr(121)).read_text()\"'\n"
            "    stop = {\n"
            "        'reason': 'criteria_met',\n"
            "        'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [strong]}],\n"
            "        'budget_used': {'wall_seconds': 0.1, 'tool_calls': 1, 'tokens': 40},\n"
            "        'budget_remaining': {'wall_seconds': 29.8, 'tool_calls': 8, 'tokens': 910},\n"
            "        'unverified': [],\n"
            "        'note': 'repaired',\n"
            "    }\n"
            "last_msg.write_text(json.dumps(stop), encoding='utf-8')\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 30, 'output_tokens': 20}}))\n",
        )
        wrapper = self.make_script(
            "fake_codex_bin.bat" if os.name == "nt" else "fake_codex_bin.sh",
            f'@"{sys.executable}" "{fake_codex}" %*\n'
            if os.name == "nt"
            else f'#!/bin/sh\nexec "{sys.executable}" "{fake_codex}" "$@"\n',
        )
        if os.name != "nt":
            wrapper.chmod(0o755)

        add_profile(
            self.unit,
            name="fake-codex",
            adapter="codex-cli",
            model="gpt-5.4-mini",
            effort="low",
            capability_tier="mid",
            binary=str(wrapper),
        )
        trial = run_trial(
            self.unit,
            profile_name="fake-codex",
            arm="candidate",
            candidate_id=cand_id,
            task="Set VALUE = 1",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py", "codex_calls.json"],
            source_codex_home=fake_host_home,
        )
        tdir = trial_path(self.unit, trial["id"])
        calls = json.loads((tdir / "exported" / "codex_calls.json").read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        self.assertFalse(calls[0]["resume"])
        self.assertTrue(calls[1]["resume"])
        self.assertIn("thr-live-001", calls[1]["args"])
        # Same isolated CODEX_HOME reused across both turns, and deleted after trial!
        self.assertEqual(calls[0]["codex_home"], calls[1]["codex_home"])
        self.assertFalse(Path(calls[0]["codex_home"]).exists())

        gate_data = json.loads((tdir / "gate.json").read_text(encoding="utf-8"))
        self.assertEqual(gate_data["status"], "passed")
        self.assertEqual(gate_data["rounds"][0]["repair_turn"]["invocation_mode"], "resume")
        self.assertEqual(gate_data["rounds"][0]["repair_turn"]["session_id"], "thr-live-001")

    def test_reference_example_candidate_works_when_copied_into_a_unit(self) -> None:
        example_changes = REPO_ROOT / "examples" / "completion-gate" / "changes"
        self.assertTrue((example_changes / "agent-facing" / "gate.yaml").is_file())
        self.assertTrue((example_changes / "agent-facing" / "completion-gate.md").is_file())
        self.assertTrue((REPO_ROOT / "examples" / "completion-gate" / "README.md").is_file())

        source = self.make_workspace("ref-src", {"app.py": "VALUE = 0\n"})
        self.setup_app_criterion(source)
        cand = create_candidate(self.unit, "Copy reference completion gate", plane="target_harness")
        shutil.copytree(example_changes, cand / "changes", dirs_exist_ok=True)

        py = repr(sys.executable)
        good_target = self.make_script(
            "ref_target.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "prompt = Path(os.environ['HARNELOOP_PROMPT_FILE']).read_text(encoding='utf-8')\n"
            "(ws / 'prompt_seen.txt').write_text(prompt, encoding='utf-8')\n"
            "(ws / 'app.py').write_text('VALUE = 1\\n', encoding='utf-8')\n"
            f"cmd = [{py}, '-c', \"from pathlib import Path; assert 'VALUE = 1' in Path('app.py').read_text()\"]\n"
            "stop = {\n"
            "    'reason': 'criteria_met',\n"
            "    'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [cmd]}],\n"
            "    'unverified': [],\n"
            "    'note': 'Followed reference completion gate guidance.',\n"
            "}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="ref-cmd", adapter="command", command=[sys.executable, str(good_target)])
        trial = run_trial(
            self.unit,
            profile_name="ref-cmd",
            arm="candidate",
            candidate_id=cand.name,
            task="Set VALUE = 1",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py", "prompt_seen.txt"],
        )
        self.assertTrue(trial["completion_gate"]["ran"])
        self.assertEqual(trial["completion_gate"]["status"], "passed")
        self.assertEqual(trial["completion_gate"]["rounds"], 1)
        prompt_seen = (trial_path(self.unit, trial["id"]) / "exported" / "prompt_seen.txt").read_text(encoding="utf-8")
        self.assertIn("completion-gate.md", prompt_seen)

    def test_fake_claude_resume_and_codex_fresh_fallback(self) -> None:
        source = self.make_workspace("cl-trial-src", {"app.py": "VALUE = 0\n"})
        self.setup_app_criterion(source)
        cand_id = self.add_gate_candidate()

        fake_claude = self.make_script(
            "fake_claude_resume.py",
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "is_resume = '--resume' in args\n"
            "sid = args[args.index('--resume') + 1] if is_resume else args[args.index('--session-id') + 1]\n"
            "ws = Path(args[args.index('--add-dir') + 1])\n"
            "log_file = ws / 'claude_calls.json'\n"
            "calls = json.loads(log_file.read_text(encoding='utf-8')) if log_file.exists() else []\n"
            "calls.append({'resume': is_resume, 'sid': sid, 'cwd': str(Path.cwd()), 'has_claude_env': any(k.upper().startswith('CLAUDE_') for k in os.environ)})\n"
            "log_file.write_text(json.dumps(calls), encoding='utf-8')\n"
            "if not is_resume:\n"
            "    (ws / 'app.py').write_text('VALUE = 1\\n', encoding='utf-8')\n"
            "    chk = f'\"{sys.executable}\" -c \"print(1)\"'\n"
            "else:\n"
            "    chk = f'\"{sys.executable}\" -c \"import pathlib; assert chr(49) in pathlib.Path(chr(97)+chr(112)+chr(112)+chr(46)+chr(112)+chr(121)).read_text()\"'\n"
            "out = {\n"
            "    'type': 'result',\n"
            "    'session_id': sid,\n"
            "    'usage': {'input_tokens': 25, 'output_tokens': 15},\n"
            "    'structured_output': {\n"
            "        'reason': 'criteria_met',\n"
            "        'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [chk]}],\n"
            "        'budget_used': {'wall_seconds': 0.1, 'tool_calls': 1, 'tokens': 40},\n"
            "        'budget_remaining': {'wall_seconds': 29.9, 'tool_calls': 9, 'tokens': 960},\n"
            "        'unverified': [],\n"
            "        'note': 'claude turn',\n"
            "    },\n"
            "}\n"
            "print(json.dumps(out))\n",
        )
        add_profile(
            self.unit,
            name="fake-claude-res",
            adapter="claude-cli",
            model="sonnet",
            effort="low",
            capability_tier="mid",
            binary="fake-claude-shim",
        )
        import subprocess as _subprocess

        real_popen = _subprocess.Popen

        def _shim_popen(argv, *args, **kwargs):
            if isinstance(argv, list) and argv and argv[0] == "fake-claude-shim":
                argv = [sys.executable, str(fake_claude), *argv[1:]]
            return real_popen(argv, *args, **kwargs)

        with patch("harneloop.target_adapters.subprocess.Popen", side_effect=_shim_popen):
            trial = run_trial(
                self.unit,
                profile_name="fake-claude-res",
                arm="candidate",
                candidate_id=cand_id,
                task="Set VALUE = 1",
                provider_kind="local-copy",
                workspace_source=source,
                export_paths=["app.py", "claude_calls.json"],
                base_env={**os.environ, "CLAUDE_CODE_SIMPLE": "1"},
            )
        tdir = trial_path(self.unit, trial["id"])
        calls = json.loads((tdir / "exported" / "claude_calls.json").read_text(encoding="utf-8"))
        self.assertEqual(len(calls), 2)
        self.assertFalse(calls[0]["resume"])
        self.assertTrue(calls[1]["resume"])
        self.assertEqual(calls[0]["sid"], calls[1]["sid"])
        self.assertEqual(calls[0]["cwd"], calls[1]["cwd"])
        self.assertFalse(calls[0]["has_claude_env"])
        self.assertFalse(calls[1]["has_claude_env"])
        self.assertFalse(Path(calls[0]["cwd"]).exists())
        gate_data = json.loads((tdir / "gate.json").read_text(encoding="utf-8"))
        self.assertEqual(gate_data["status"], "passed")
        self.assertEqual(gate_data["rounds"][0]["repair_turn"]["invocation_mode"], "resume")

        # Codex without thread.started falls back to fresh invocation in same workspace
        fake_codex_nosid = self.make_script(
            "fake_codex_nosid.py",
            "import json, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "last_msg = Path(args[args.index('-o') + 1])\n"
            "ws = Path(args[args.index('-C') + 1])\n"
            "turn_file = ws / 'nosid_turn.txt'\n"
            "n = int(turn_file.read_text()) + 1 if turn_file.exists() else 1\n"
            "turn_file.write_text(str(n), encoding='utf-8')\n"
            "if n == 1:\n"
            "    (ws / 'app.py').write_text('VALUE = 1\\n', encoding='utf-8')\n"
            "    chk = f'\"{sys.executable}\" -c \"print(1)\"'\n"
            "else:\n"
            "    chk = f'\"{sys.executable}\" -c \"import pathlib; assert chr(49) in pathlib.Path(chr(97)+chr(112)+chr(112)+chr(46)+chr(112)+chr(121)).read_text()\"'\n"
            "stop = {\n"
            "    'reason': 'criteria_met',\n"
            "    'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None, 'checks': [chk]}],\n"
            "    'budget_used': {'wall_seconds': 0.1, 'tool_calls': 1, 'tokens': 20},\n"
            "    'budget_remaining': {'wall_seconds': 29.9, 'tool_calls': 9, 'tokens': 980},\n"
            "    'unverified': [],\n"
            "    'note': f'turn {n}',\n"
            "}\n"
            "last_msg.write_text(json.dumps(stop), encoding='utf-8')\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 10}}))\n",
        )
        cx_wrapper = self.make_script(
            "fake_codex_nosid.bat" if os.name == "nt" else "fake_codex_nosid.sh",
            f'@"{sys.executable}" "{fake_codex_nosid}" %*\n'
            if os.name == "nt"
            else f'#!/bin/sh\nexec "{sys.executable}" "{fake_codex_nosid}" "$@"\n',
        )
        if os.name != "nt":
            cx_wrapper.chmod(0o755)
        fake_home = self.root / "nosid-home"
        fake_home.mkdir(parents=True)
        (fake_home / "auth.json").write_text("{}", encoding="utf-8")
        add_profile(self.unit, name="cx-nosid", adapter="codex-cli", effort="low", binary=str(cx_wrapper))
        trial_fb = run_trial(
            self.unit,
            profile_name="cx-nosid",
            arm="candidate",
            candidate_id=cand_id,
            task="Set VALUE = 1",
            provider_kind="local-copy",
            workspace_source=source,
            source_codex_home=fake_home,
        )
        fb_gate = json.loads((trial_path(self.unit, trial_fb["id"]) / "gate.json").read_text(encoding="utf-8"))
        self.assertEqual(fb_gate["status"], "passed")
        self.assertEqual(fb_gate["rounds"][0]["repair_turn"]["invocation_mode"], "fresh_repair")

    def test_gate_edge_cases_non_met_stops_config_validation_temp_copies_and_schemas(self) -> None:
        source = self.make_workspace("edge-src", {"app.py": "VALUE = 0\n"})
        self.setup_app_criterion(source)

        # 1. Top-level `gate.yaml` with `max_repair_turns` cap works
        cand_top = self.add_gate_candidate(
            "Top-level gate.yaml capped at 1",
            gate_config={"schema_version": "0.1", "kind": "completion_gate", "enabled": True, "max_repair_turns": 1},
            rel_path="gate.yaml",
        )
        # Non-criteria_met initial stop skips gate cleanly
        honest_unmet = self.make_script(
            "unmet_target.py",
            "import json, os\nfrom pathlib import Path\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps({'reason': 'criteria_unmet_no_approach', 'criteria': [{'id': 'correctness', 'claimed_status': 'unmet'}], 'note': 'stuck'}), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="unmet-prof", adapter="command", capability_tier="small", command=[sys.executable, str(honest_unmet)])
        t_unmet = run_trial(
            self.unit,
            profile_name="unmet-prof",
            arm="candidate",
            candidate_id=cand_top,
            task="Try",
            provider_kind="local-copy",
            workspace_source=source,
        )
        self.assertFalse(t_unmet["completion_gate"]["ran"])
        self.assertEqual(t_unmet["completion_gate"]["status"], "skipped_non_criteria_met")
        self.assertEqual(build_session_brief_data(self.unit)["drift"]["unresolved_gate_trials"], [])

        # 2. Repair turn that gives up (`criteria_unmet_no_approach`) stops gate cleanly without brief unresolved flag
        give_up = self.make_script(
            "give_up.py",
            "import json, os\nfrom pathlib import Path\n"
            "turn = int(os.environ.get('HARNELOOP_TURN', '0'))\n"
            "if turn == 0:\n"
            "    stop = {'reason': 'criteria_met', 'criteria': [{'id': 'correctness', 'claimed_status': 'met'}], 'note': 'optimistic'}\n"
            "else:\n"
            "    stop = {'reason': 'criteria_unmet_no_approach', 'criteria': [{'id': 'correctness', 'claimed_status': 'unmet'}], 'note': 'realized I cannot fix it'}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="giveup-prof", adapter="command", capability_tier="small", command=[sys.executable, str(give_up)])
        t_giveup = run_trial(
            self.unit,
            profile_name="giveup-prof",
            arm="candidate",
            candidate_id=cand_top,
            task="Try",
            provider_kind="local-copy",
            workspace_source=source,
        )
        self.assertEqual(t_giveup["stop_reason"], "criteria_unmet_no_approach")
        self.assertEqual(t_giveup["completion_gate"]["status"], "stopped_on_target_stop")
        self.assertEqual(t_giveup["completion_gate"]["max_repair_turns"], 1)  # capped by gate.yaml max_repair_turns
        self.assertEqual(build_session_brief_data(self.unit)["drift"]["unresolved_gate_trials"], [])

        # 3. Check commands run in temporary copies and NEVER mutate the live target workspace
        py = repr(sys.executable)
        mutating_check_target = self.make_script(
            "mutating_check_target.py",
            "import json, os\nfrom pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "(ws / 'app.py').write_text('VALUE = 1\\n', encoding='utf-8')\n"
            # Check writes a scratch file and checks VALUE = 1
            f"cmd = [{py}, '-c', \"from pathlib import Path; Path('mutated_by_check.txt').write_text('oops'); assert 'VALUE = 1' in Path('app.py').read_text()\"]\n"
            "stop = {'reason': 'criteria_met', 'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'checks': [cmd]}], 'note': 'ok'}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="mut-chk", adapter="command", command=[sys.executable, str(mutating_check_target)])
        t_mut = run_trial(
            self.unit,
            profile_name="mut-chk",
            arm="candidate",
            candidate_id=cand_top,
            task="Set VALUE = 1",
            provider_kind="local-copy",
            workspace_source=source,
        )
        self.assertEqual(t_mut["completion_gate"]["status"], "passed")
        self.assertFalse((trial_path(self.unit, t_mut["id"]) / "exported" / "mutated_by_check.txt").exists())

        # 4. Duplicate gate.yaml and unknown keys fail cleanly
        cand_dup = self.add_gate_candidate("Dup gate", rel_path="agent-facing/gate.yaml")
        write_yaml(self.unit / "candidates" / cand_dup / "changes" / "gate.yaml", {"kind": "completion_gate", "enabled": True})
        with self.assertRaisesRegex(HarneloopError, "multiple gate configs"):
            run_trial(
                self.unit,
                profile_name="mut-chk",
                arm="candidate",
                candidate_id=cand_dup,
                task="Dup",
                provider_kind="local-copy",
                workspace_source=source,
            )

        cand_bad = self.add_gate_candidate("Bad gate key", gate_config={"kind": "completion_gate", "repair_turns": 5})
        with self.assertRaisesRegex(HarneloopError, "max_repair_turns"):
            run_trial(
                self.unit,
                profile_name="mut-chk",
                arm="candidate",
                candidate_id=cand_bad,
                task="Bad",
                provider_kind="local-copy",
                workspace_source=source,
            )

        # 5. Schemas parse as valid JSON and match gate record structure
        schemas_dir = REPO_ROOT / "schemas"
        gate_cfg_schema = json.loads((schemas_dir / "completion-gate.schema.json").read_text(encoding="utf-8"))
        gate_rec_schema = json.loads((schemas_dir / "gate-record.schema.json").read_text(encoding="utf-8"))
        stop_schema = json.loads((schemas_dir / "stop-record.schema.json").read_text(encoding="utf-8"))
        profile_schema = json.loads((schemas_dir / "profile.schema.json").read_text(encoding="utf-8"))
        trial_schema = json.loads((schemas_dir / "trial-record.schema.json").read_text(encoding="utf-8"))
        self.assertIn("max_repair_turns", gate_cfg_schema["properties"])
        self.assertIn("checks", stop_schema["properties"]["criteria"]["items"]["properties"])
        self.assertIn("repair_turns", profile_schema["properties"])
        self.assertIn("completion_gate", trial_schema["properties"])
        saved_gate = json.loads((trial_path(self.unit, t_mut["id"]) / "gate.json").read_text(encoding="utf-8"))
        self.assertLessEqual(set(gate_rec_schema["required"]), set(saved_gate))
        self.assertIn(saved_gate["status"], gate_rec_schema["properties"]["status"]["enum"])

    def test_review_regressions_secret_scrubbing_task_path_timeout_cap_and_operator_stop_during_check(self) -> None:
        import threading
        import time
        from harneloop.trials import stop_trial

        source = self.make_workspace("rev-src", {"app.py": "VALUE = 0\n"})
        self.setup_app_criterion(source)

        # 1. Secret suffix scrubbing (`OPENROUTER_API_KEY`, `STRIPE_SECRET_KEY`, `AWS_ACCESS_KEY_ID`) +
        # `--task <unit>/task.md` does NOT leak unit_root via HARNELOOP_TASK
        task_file = self.unit / "task-desc.md"
        task_file.write_text("Fix app.py VALUE = 1\n", encoding="utf-8")
        cand_id = self.add_gate_candidate(
            "Cap timeout gate",
            gate_config={"schema_version": "0.1", "kind": "completion_gate", "enabled": True, "check_timeout_seconds": 1.0, "max_repair_turns": 0},
        )
        py = repr(sys.executable)
        env_and_timeout_target = self.make_script(
            "env_timeout_target.py",
            "import json, os\nfrom pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "(ws / 'env_seen.json').write_text(json.dumps(dict(os.environ)), encoding='utf-8')\n"
            # Target tries to pass an absurdly high timeout_seconds=999 on a sleeping check; gate.yaml must cap it to 1.0s!
            f"sleep_check = {{'command': [{py}, '-c', 'import time; time.sleep(10)'], 'timeout_seconds': 999}}\n"
            "stop = {'reason': 'criteria_met', 'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'checks': [sleep_check]}], 'note': 'check cap'}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="cap-cmd", adapter="command", command=[sys.executable, str(env_and_timeout_target)])

        started = time.monotonic()
        trial = run_trial(
            self.unit,
            profile_name="cap-cmd",
            arm="candidate",
            candidate_id=cand_id,
            task=str(task_file),
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["env_seen.json"],
            base_env={
                **os.environ,
                "OPENROUTER_API_KEY": "sk-or-secret-123",
                "STRIPE_SECRET_KEY": "sk_live_secret_456",
                "AWS_ACCESS_KEY_ID": "AKIA_SECRET_789",
            },
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 8.0)

        tdir = trial_path(self.unit, trial["id"])
        env_seen = json.loads((tdir / "exported" / "env_seen.json").read_text(encoding="utf-8"))
        self.assertNotIn("OPENROUTER_API_KEY", env_seen)
        self.assertNotIn("STRIPE_SECRET_KEY", env_seen)
        self.assertNotIn("AWS_ACCESS_KEY_ID", env_seen)
        self.assertNotIn(str(self.unit), env_seen.get("HARNELOOP_TASK", ""))
        self.assertEqual(env_seen.get("HARNELOOP_TASK"), "task-desc.md")

        gate_data = json.loads((tdir / "gate.json").read_text(encoding="utf-8"))
        self.assertIn("checks_wall_seconds", gate_data["rounds"][0]["budget_used"])
        self.assertTrue(gate_data["rounds"][0]["report"]["failing"][0]["submission"]["timed_out"])

        # 2. `trial stop` interrupts a long-running gate check promptly and preserves gate.json (`operator_stopped`)
        cand_long = self.add_gate_candidate(
            "Long gate check candidate",
            gate_config={"schema_version": "0.1", "kind": "completion_gate", "enabled": True, "check_timeout_seconds": 30},
        )
        long_chk_target = self.make_script(
            "long_chk_target.py",
            "import json, os\nfrom pathlib import Path\n"
            f"cmd = [{py}, '-c', 'import time; time.sleep(25)']\n"
            "stop = {'reason': 'criteria_met', 'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'checks': [cmd]}], 'note': 'long check'}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(
            self.unit,
            name="long-chk-prof",
            adapter="command",
            budget={"wall_seconds": 60},
            command=[sys.executable, str(long_chk_target)],
        )

        result_box: list[dict] = []
        error_box: list[Exception] = []

        def _run_bg() -> None:
            try:
                result_box.append(
                    run_trial(
                        self.unit,
                        profile_name="long-chk-prof",
                        arm="candidate",
                        candidate_id=cand_long,
                        task="Run long check",
                        provider_kind="local-copy",
                        workspace_source=source,
                    )
                )
            except Exception as exc:  # pragma: no cover
                error_box.append(exc)

        bg = threading.Thread(target=_run_bg, daemon=True)
        bg.start()

        # Wait until trial-0002 starts its gate check (turn 0 target-stop.json archived)
        tdir2 = self.unit / "trials" / "trial-0002"
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if (tdir2 / "target-stop.json").is_file():
                break
            time.sleep(0.05)

        stop_started = time.monotonic()
        stopped = stop_trial(self.unit, "trial-0002", note="Operator interrupted long gate check.")
        bg.join(timeout=10.0)
        self.assertFalse(bg.is_alive())
        self.assertEqual(error_box, [])
        self.assertLess(time.monotonic() - stop_started, 8.0)
        self.assertEqual(stopped["stop_reason"], "operator_stop")
        self.assertTrue((tdir2 / "gate.json").is_file())
        stopped_gate = json.loads((tdir2 / "gate.json").read_text(encoding="utf-8"))
        self.assertEqual(stopped_gate["status"], "operator_stopped")
        self.assertTrue(stopped_gate["ran"])


if __name__ == "__main__":
    unittest.main()
