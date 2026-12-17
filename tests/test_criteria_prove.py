from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import sys
import tarfile
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from harneloop.attempts import conclude_attempt, create_attempt_plan, read_attempt
from harneloop.candidate import create_candidate, set_candidate_status
from harneloop.cli import main
from harneloop.criteria import (
    CONTROL_KINDS,
    POSITIVE_CONTROL_KINDS,
    THRESHOLD_OPS,
    add_criterion,
    criteria_path,
    evaluate_criteria_proofs,
    list_criteria,
    proof_path,
    prove_criteria,
    read_criteria,
    read_proofs,
    record_pristine_snapshot,
)
from harneloop.errors import HarneloopError
from harneloop.evaluation import CRITERION_KINDS, add_verdict
from harneloop.intake import acknowledge_intake
from harneloop.packaging import package_unit
from harneloop.runs import add_artifact, finish_run, start_run
from harneloop.state import build_session_brief_data, render_session_brief_markdown
from harneloop.unit import init_unit
from harneloop.versioning import promote_candidate
from harneloop.yamlio import read_yaml, write_yaml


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


class CriteriaCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "harneloop-home"
        environment = patch.dict(os.environ, {"HARNELOOP_HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        self.unit = init_unit(self.root / "unit", "criteria-unit", "Criteria Unit")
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
        path = self.unit / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8", newline="\n")
        return path

    def make_value_check(self, rel_path: str = "validators/check.py", expected_value: int = 1, extra: str = "") -> Path:
        return self.make_script(
            rel_path,
            "import sys\n"
            "sys.path.insert(0, '.')\n"
            "import app\n"
            f"assert app.VALUE == {expected_value}, f'expected {expected_value}, got {{app.VALUE}}'\n"
            f"{extra}",
        )

    def finished_run(self, attempt_id: str = "attempt-0001") -> tuple[str, str]:
        run = start_run(self.unit, task="Trial", attempt_id=attempt_id)
        output = self.root / f"{run.name}-check.txt"
        output.write_text("check passed\n", encoding="utf-8")
        artifact = add_artifact(self.unit, run.name, output, kind="check_output")
        finish_run(self.unit, run.name, status="succeeded", summary="Finished")
        return run.name, str(artifact["id"])

    def call(self, args: list[str]) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = main(args)
        return status, output.getvalue(), errors.getvalue()


class CriteriaDeclarationTests(CriteriaCase):
    def test_add_and_list_computed_judged_and_visual_criteria(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        check = self.make_script("validators/check_app.py", "import app\nassert app.VALUE == 1\n")

        computed = add_criterion(
            self.unit,
            criterion_id="correctness",
            statement="app.VALUE equals 1",
            source="spec.md:line 12",
            kind="computed",
            command=[sys.executable, str(check)],
            expected={"exit_code": 0},
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )
        judged = add_criterion(
            self.unit,
            criterion_id="clarity",
            statement="Documentation explains edge cases",
            source="User prompt: make the docs clear",
            kind="judged",
            rubric="All edge cases are documented with concrete examples.",
        )
        visual = add_criterion(
            self.unit,
            criterion_id="layout",
            statement="Page layout matches the reference",
            source="User prompt: match the Figma frame",
            kind="visual",
            rubric="Header alignment and spacing match reference.",
            reference_images=["references/desktop.png"],
        )

        self.assertTrue(criteria_path(self.unit).is_file())
        stored = read_criteria(self.unit)
        self.assertEqual([item["id"] for item in stored], ["correctness", "clarity", "layout"])
        self.assertEqual(computed["source"], "spec.md:line 12")
        self.assertEqual(judged["rubric"], "All edge cases are documented with concrete examples.")
        self.assertEqual(visual["reference_images"], ["references/desktop.png"])

        listed = list_criteria(self.unit)
        statuses = {item["id"]: item["proof_status"] for item in listed}
        self.assertEqual(
            statuses,
            {"correctness": "unproven", "clarity": "not_computed", "layout": "not_computed"},
        )

    def test_add_criterion_validates_inputs_and_duplicate_ids(self) -> None:
        add_criterion(
            self.unit,
            criterion_id="renders",
            statement="Renders cleanly",
            source="user",
            kind="computed",
            command=[sys.executable, "-c", "pass"],
        )
        with self.assertRaisesRegex(HarneloopError, "already exists"):
            add_criterion(
                self.unit,
                criterion_id="renders",
                statement="Duplicate",
                source="user",
                kind="computed",
                command=[sys.executable, "-c", "pass"],
            )

        invalid_calls = [
            (
                {"criterion_id": "bad id", "statement": "x", "source": "s", "kind": "computed", "command": "true"},
                "criterion ID",
            ),
            (
                {"criterion_id": "a", "statement": "  ", "source": "s", "kind": "computed", "command": "true"},
                "statement",
            ),
            (
                {"criterion_id": "a", "statement": "x", "source": " ", "kind": "computed", "command": "true"},
                "source",
            ),
            (
                {"criterion_id": "a", "statement": "x", "source": "s", "kind": "unknown"},
                "criterion kind",
            ),
            (
                {"criterion_id": "a", "statement": "x", "source": "s", "kind": "computed"},
                "command",
            ),
            (
                {"criterion_id": "a", "statement": "x", "source": "s", "kind": "visual", "command": "true"},
                "computed",
            ),
            (
                {
                    "criterion_id": "a",
                    "statement": "x",
                    "source": "s",
                    "kind": "computed",
                    "command": "true",
                    "expected": {"threshold": {"op": "~=", "value": 1}},
                },
                "threshold",
            ),
            (
                {
                    "criterion_id": "a",
                    "statement": "x",
                    "source": "s",
                    "kind": "computed",
                    "command": "true",
                    "negative_controls": [{"id": "bad", "kind": "artifact", "source": "bad.txt", "target": "../escape.txt"}],
                },
                "target",
            ),
            (
                {
                    "criterion_id": "a",
                    "statement": "x",
                    "source": "s",
                    "kind": "computed",
                    "command": "true",
                    "negative_controls": [
                        {"id": "dup", "kind": "pristine", "path": "x"},
                        {"id": "dup", "kind": "pristine", "path": "y"},
                    ],
                },
                "more than once",
            ),
        ]
        for kwargs, pattern in invalid_calls:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(HarneloopError, pattern):
                add_criterion(self.unit, **kwargs)

    def test_parallel_criteria_add_uses_locks_without_losing_updates(self) -> None:
        start = threading.Event()

        def worker(index: int) -> str:
            start.wait(timeout=5)
            item = add_criterion(
                self.unit,
                criterion_id=f"c-{index}",
                statement=f"Criterion {index}",
                source=f"spec:{index}",
                kind="computed",
                command=[sys.executable, "-c", "pass"],
            )
            return str(item["id"])

        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = [executor.submit(worker, index) for index in range(8)]
            start.set()
            created = [future.result(timeout=10) for future in futures]

        stored = [item["id"] for item in read_criteria(self.unit)]
        self.assertEqual(len(stored), 8)
        self.assertEqual(set(stored), set(created))


class PristineSnapshotTests(CriteriaCase):
    def test_snapshot_is_read_only_refuses_overwrite_and_detects_tampering(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n", "nested/data.txt": "orig\n"})
        snap = record_pristine_snapshot(self.unit, pristine, snapshot_id="baseline")

        self.assertEqual(snap["snapshot_id"], "baseline")
        self.assertEqual(snap["file_count"], 2)
        self.assertEqual(len(snap["tree_sha256"]), 64)

        stored_file = self.unit / snap["stored_path"] / "files" / "app.py"
        self.assertTrue(stored_file.is_file())
        self.assertEqual(stored_file.stat().st_mode & stat.S_IWRITE, 0)

        with self.assertRaisesRegex(HarneloopError, "already exists"):
            record_pristine_snapshot(self.unit, pristine, snapshot_id="baseline")

        check = self.make_value_check("validators/check.py")
        good = self.make_workspace("good", {"app.py": "VALUE = 1\n"})
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE is 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "snapshot": "baseline"}],
            positive_controls=[{"id": "good", "kind": "workspace", "path": str(good)}],
        )
        proved = prove_criteria(self.unit)
        self.assertTrue(proved["results"][0]["discriminating"])
        self.assertTrue(proved["results"][0]["negative_controls"][0]["rejected"])
        self.assertTrue(proved["results"][0]["positive_controls"][0]["check_passed"])

        os.chmod(stored_file, stat.S_IWRITE | stat.S_IREAD)
        stored_file.write_text("VALUE = 1\n", encoding="utf-8")
        with self.assertRaisesRegex(HarneloopError, "snapshot"):
            prove_criteria(self.unit)

    def test_snapshot_rejects_recursive_self_copy_and_windows_reserved_names(self) -> None:
        with self.assertRaisesRegex(HarneloopError, "snapshot storage"):
            record_pristine_snapshot(self.unit, self.unit, snapshot_id="self-unit")
        with self.assertRaisesRegex(HarneloopError, "snapshot storage"):
            record_pristine_snapshot(self.unit, self.unit / "runtime", snapshot_id="self-runtime")
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        for bad_name in ("CON", "nul.txt", "aux", "trail."):
            with self.subTest(bad_name=bad_name), self.assertRaisesRegex(HarneloopError, "portable|Invalid"):
                record_pristine_snapshot(self.unit, pristine, snapshot_id=bad_name)

        # manifest.yaml is also marked read-only.
        snap = record_pristine_snapshot(self.unit, pristine, snapshot_id="ro-check")
        manifest_file = self.unit / snap["stored_path"] / "manifest.yaml"
        self.assertEqual(manifest_file.stat().st_mode & stat.S_IWRITE, 0)


class CriteriaProveTests(CriteriaCase):
    def test_computed_criterion_with_no_controls_is_not_discriminating(self) -> None:
        add_criterion(
            self.unit,
            criterion_id="no-controls",
            statement="Passes somehow",
            source="spec:1",
            kind="computed",
            command=[sys.executable, "-c", "print('ok')"],
        )
        report = prove_criteria(self.unit)
        self.assertFalse(report["all_discriminating"])
        result = report["results"][0]
        self.assertFalse(result["discriminating"])
        self.assertIn("negative control", result["reason"].lower())
        self.assertTrue(proof_path(self.unit).is_file())

    def test_check_that_passes_on_pristine_control_is_non_discriminating(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        weak_check = self.make_script("validators/weak.py", "print('always ok')\n")
        add_criterion(
            self.unit,
            criterion_id="weak",
            statement="VALUE equals 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(weak_check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )

        report = prove_criteria(self.unit)
        self.assertFalse(report["all_discriminating"])
        result = report["results"][0]
        self.assertFalse(result["discriminating"])
        control = result["negative_controls"][0]
        self.assertEqual(control["exit_code"], 0)
        self.assertTrue(control["check_passed"])
        self.assertFalse(control["rejected"])
        self.assertIn("always ok", control["stdout_excerpt"])
        self.assertEqual(len(result["criteria_yaml_sha256"]), 64)
        self.assertEqual(len(result["check_sha256"]), 64)
        self.assertEqual(len(result["controls_sha256"]), 64)

    def test_mutation_control_makes_check_discriminating_and_leaves_real_workspace_untouched(self) -> None:
        workspace = self.make_workspace(
            "real-workspace",
            {"calc.py": "def add(a, b):\n    return a + b\n"},
        )
        before_ws = _tree_fingerprint(workspace)

        check = self.make_script(
            "validators/check_calc.py",
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, '.')\n"
            "import calc\n"
            "Path('side_effect.tmp').write_text('check wrote here', encoding='utf-8')\n"
            "assert calc.add(2, 3) == 5, f'got {calc.add(2, 3)}'\n"
            "print('PASS')\n",
        )
        mutation = self.make_script(
            "validators/mutations/break_add.py",
            "from pathlib import Path\n"
            "Path('calc.py').write_text('def add(a, b):\\n    return a - b\\n', encoding='utf-8')\n"
            "Path('mutation_marker.txt').write_text('mutated', encoding='utf-8')\n",
        )
        add_criterion(
            self.unit,
            criterion_id="add-works",
            statement="calc.add returns a + b",
            source="spec:add",
            kind="computed",
            command=[sys.executable, str(check)],
            expected={"exit_code": 0, "stdout_contains": "PASS"},
            negative_controls=[{"id": "break-add", "kind": "mutation", "script": str(mutation)}],
            positive_controls=[{"id": "good", "kind": "workspace", "path": str(workspace)}],
        )

        report = prove_criteria(self.unit, workspace=workspace)
        self.assertTrue(report["all_discriminating"])
        result = report["results"][0]
        self.assertTrue(result["discriminating"])
        self.assertTrue(result["negative_controls"][0]["applied"])
        self.assertTrue(result["negative_controls"][0]["rejected"])
        self.assertNotEqual(result["negative_controls"][0]["exit_code"], 0)
        self.assertTrue(result["positive_controls"][0]["check_passed"])
        self.assertEqual(result["positive_controls"][0]["exit_code"], 0)

        self.assertEqual(_tree_fingerprint(workspace), before_ws)
        self.assertFalse((workspace / "side_effect.tmp").exists())
        self.assertFalse((workspace / "mutation_marker.txt").exists())

    def test_broken_mutation_script_does_not_count_as_discriminating(self) -> None:
        workspace = self.make_workspace("ws", {"app.py": "VALUE = 1\n"})
        check = self.make_value_check("validators/check.py")
        broken_mutation = self.make_script("validators/bad_mut.py", "raise SystemExit(2)\n")
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE is 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[{"id": "broken", "kind": "mutation", "script": str(broken_mutation)}],
        )

        report = prove_criteria(self.unit, workspace=workspace)
        self.assertFalse(report["all_discriminating"])
        result = report["results"][0]
        self.assertFalse(result["discriminating"])
        self.assertFalse(result["negative_controls"][0]["applied"])
        self.assertFalse(result["negative_controls"][0]["rejected"])

    def test_artifact_control_substitutes_file_inside_workspace_copy_without_touching_real_workspace(self) -> None:
        workspace = self.make_workspace("ws-art", {"output.json": json.dumps({"ok": True})})
        before = _tree_fingerprint(workspace)
        degraded = self.unit / "controls" / "bad.json"
        degraded.parent.mkdir(parents=True, exist_ok=True)
        degraded.write_text(json.dumps({"ok": False}), encoding="utf-8")
        check = self.make_script(
            "validators/check_out.py",
            "import json\nfrom pathlib import Path\nassert json.loads(Path('output.json').read_text())['ok'] is True\n",
        )
        add_criterion(
            self.unit,
            criterion_id="output-ok",
            statement="output.json has ok=true",
            source="spec:out",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[{"id": "bad-out", "kind": "artifact", "source": "controls/bad.json", "target": "output.json"}],
            positive_controls=[{"id": "good-ws", "kind": "workspace", "path": str(workspace)}],
        )

        report = prove_criteria(self.unit, workspace=workspace)
        self.assertTrue(report["all_discriminating"])
        self.assertEqual(_tree_fingerprint(workspace), before)

    def test_multiple_negative_controls_must_all_be_rejected(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        workspace = self.make_workspace("ws", {"app.py": "VALUE = 1\n"})
        noop_mutation = self.make_script("validators/noop.py", "pass\n")
        check = self.make_value_check("validators/check.py")
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE is 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[
                {"id": "pristine", "kind": "pristine", "path": str(pristine)},
                {"id": "noop", "kind": "mutation", "script": str(noop_mutation)},
            ],
        )

        report = prove_criteria(self.unit, workspace=workspace)
        self.assertFalse(report["all_discriminating"])
        result = report["results"][0]
        self.assertFalse(result["discriminating"])
        self.assertTrue(result["negative_controls"][0]["rejected"])
        self.assertFalse(result["negative_controls"][1]["rejected"])

    def test_artifact_control_and_numeric_threshold_work_with_and_without_workspace(self) -> None:
        degraded = self.unit / "controls" / "degraded.json"
        degraded.parent.mkdir(parents=True, exist_ok=True)
        degraded.write_text(json.dumps({"metrics": {"nrmse": 0.42}}), encoding="utf-8")

        good = self.unit / "controls" / "good.json"
        good.write_text(json.dumps({"metrics": {"nrmse": 0.03}}), encoding="utf-8")

        check = self.make_script(
            "validators/score_fit.py",
            "from pathlib import Path\n"
            "print(Path('fit.json').read_text(encoding='utf-8'))\n",
        )
        add_criterion(
            self.unit,
            criterion_id="fit-error",
            statement="nRMSE is at most 0.1",
            source="spec:nrmse<=0.1",
            kind="computed",
            command=[sys.executable, str(check)],
            expected={"exit_code": 0, "threshold": {"op": "<=", "value": 0.1, "json_path": "metrics.nrmse"}},
            negative_controls=[{"id": "shuffled", "kind": "artifact", "source": "controls/degraded.json", "target": "fit.json"}],
            positive_controls=[{"id": "reference", "kind": "artifact", "source": "controls/good.json", "target": "fit.json"}],
        )

        report = prove_criteria(self.unit)
        self.assertTrue(report["all_discriminating"])
        result = report["results"][0]
        self.assertTrue(result["discriminating"])
        self.assertTrue(result["negative_controls"][0]["rejected"])
        self.assertIn("0.42", result["negative_controls"][0]["evaluation_detail"])
        self.assertTrue(result["positive_controls"][0]["check_passed"])

    def test_check_that_fails_positive_control_is_not_discriminating(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        reference = self.make_workspace("reference", {"app.py": "VALUE = 1\n"})
        always_fails = self.make_script("validators/always_fail.py", "raise SystemExit(1)\n")
        add_criterion(
            self.unit,
            criterion_id="impossible",
            statement="Always fails",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(always_fails)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
            positive_controls=[{"id": "reference", "kind": "workspace", "path": str(reference)}],
        )

        report = prove_criteria(self.unit)
        self.assertFalse(report["all_discriminating"])
        result = report["results"][0]
        self.assertFalse(result["discriminating"])
        self.assertTrue(result["negative_controls"][0]["rejected"])
        self.assertFalse(result["positive_controls"][0]["check_passed"])

    def test_timed_out_check_is_not_discriminating(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        hang = self.make_script("validators/hang.py", "import time\ntime.sleep(5)\n")
        add_criterion(
            self.unit,
            criterion_id="slow",
            statement="Must finish fast",
            source="spec:timeout",
            kind="computed",
            command=[sys.executable, str(hang)],
            timeout_seconds=0.2,
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )

        report = prove_criteria(self.unit)
        result = report["results"][0]
        self.assertFalse(result["discriminating"])
        self.assertTrue(result["negative_controls"][0]["timed_out"])
        self.assertFalse(result["negative_controls"][0]["rejected"])

    def test_optional_regex_capture_group_and_malformed_proof_yaml_are_handled_cleanly(self) -> None:
        pristine = self.make_workspace("pristine", {"val.txt": "=3\n"})
        good = self.make_workspace("good", {"val.txt": "=9\n"})
        check = self.make_script("validators/print_val.py", "from pathlib import Path\nprint(Path('val.txt').read_text().strip())\n")
        add_criterion(
            self.unit,
            criterion_id="opt-group",
            statement="Value is at least 5",
            source="spec:opt",
            kind="computed",
            command=[sys.executable, str(check)],
            expected={"exit_code": 0, "threshold": {"op": ">=", "value": 5, "regex": r"(prefix)?=(\d+)"}},
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
            positive_controls=[{"id": "good", "kind": "workspace", "path": str(good)}],
        )
        report = prove_criteria(self.unit)
        self.assertTrue(report["all_discriminating"])

        # Corrupt proof.yaml -> CLI criteria list fails cleanly with exit 2 and no traceback.
        proof_path(self.unit).write_text("criteria: [::bad-yaml\n", encoding="utf-8")
        status, _, stderr = self.call(["criteria", "list", str(self.unit)])
        self.assertEqual(status, 2)
        self.assertIn("error:", stderr)
        self.assertNotIn("Traceback", stderr)


class ProofStalenessTests(CriteriaCase):
    def setup_proved_unit(self) -> tuple[Path, Path, Path, Path]:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        workspace = self.make_workspace("workspace", {"app.py": "VALUE = 1\n"})
        check = self.make_value_check("validators/check.py")
        mutation = self.make_script(
            "validators/mut.py",
            "from pathlib import Path\nPath('app.py').write_text('VALUE = 2\\n', encoding='utf-8')\n",
        )
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE equals 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[
                {"id": "pristine", "kind": "pristine", "path": str(pristine)},
                {"id": "mut", "kind": "mutation", "script": str(mutation)},
            ],
        )
        report = prove_criteria(self.unit, workspace=workspace)
        self.assertTrue(report["all_discriminating"])
        return pristine, workspace, check, mutation

    def test_editing_check_script_criteria_yaml_or_controls_makes_proof_stale(self) -> None:
        pristine, workspace, check, mutation = self.setup_proved_unit()

        # Editing the live workspace (target working on the task) must NOT stale the proof.
        (workspace / "app.py").write_text("VALUE = 1  # edited during trial\n", encoding="utf-8")
        statuses = evaluate_criteria_proofs(self.unit)
        self.assertEqual(statuses["value"]["status"], "discriminating")

        # 1. Editing the external check script makes the proof stale.
        check.write_text(check.read_text(encoding="utf-8") + "# tweaked\n", encoding="utf-8")
        statuses = evaluate_criteria_proofs(self.unit)
        self.assertEqual(statuses["value"]["status"], "stale")
        self.assertTrue(any("check" in reason.lower() for reason in statuses["value"]["stale_reasons"]))

        prove_criteria(self.unit, workspace=workspace)
        self.assertEqual(evaluate_criteria_proofs(self.unit)["value"]["status"], "discriminating")

        # 2. Editing the mutation script makes the proof stale.
        mutation.write_text(
            "from pathlib import Path\nPath('app.py').write_text('VALUE = 99\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        statuses = evaluate_criteria_proofs(self.unit)
        self.assertEqual(statuses["value"]["status"], "stale")
        self.assertTrue(any("control" in reason.lower() for reason in statuses["value"]["stale_reasons"]))

        prove_criteria(self.unit, workspace=workspace)
        self.assertEqual(evaluate_criteria_proofs(self.unit)["value"]["status"], "discriminating")

        # 3. Editing the pristine directory makes the proof stale.
        (pristine / "app.py").write_text("VALUE = -1\n", encoding="utf-8")
        self.assertEqual(evaluate_criteria_proofs(self.unit)["value"]["status"], "stale")

        prove_criteria(self.unit, workspace=workspace)
        self.assertEqual(evaluate_criteria_proofs(self.unit)["value"]["status"], "discriminating")

        # 4. Editing criteria.yaml makes the proof stale.
        data = read_yaml(criteria_path(self.unit))
        data["criteria"][0]["statement"] = "app.VALUE must equal 1 (clarified)"
        write_yaml(criteria_path(self.unit), data)
        statuses = evaluate_criteria_proofs(self.unit)
        self.assertEqual(statuses["value"]["status"], "stale")
        self.assertTrue(any("criteria.yaml" in reason for reason in statuses["value"]["stale_reasons"]))


class ItemOneWiringTests(CriteriaCase):
    def test_attempt_plan_freezes_criteria_from_criteria_yaml_when_present(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        check = self.make_script("validators/check.py", "import app\nassert app.VALUE == 1\n")
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE equals 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )
        add_criterion(
            self.unit,
            criterion_id="layout",
            statement="Matches visual mockup",
            source="user",
            kind="visual",
        )

        attempt = create_attempt_plan(
            self.unit,
            goal="Implement value and layout",
            method="Run tools and inspect outputs.",
            success_check=["Ignored when criteria.yaml exists"],
        )
        self.assertEqual(attempt["criteria_source"], "criteria.yaml")
        self.assertEqual(len(attempt["criteria_yaml_sha256"]), 64)
        self.assertEqual(
            attempt["criteria"],
            [
                {"id": "value", "kind": "computed", "statement": "app.VALUE equals 1", "source": "spec:1"},
                {"id": "layout", "kind": "visual", "statement": "Matches visual mockup", "source": "user"},
            ],
        )

    def test_accept_requires_current_discriminating_proof_and_keeps_human_for_visual(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        weak_check = self.make_script("validators/check.py", "print('always passes')\n")
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE equals 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(weak_check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )
        add_criterion(
            self.unit,
            criterion_id="layout",
            statement="Matches visual mockup",
            source="user",
            kind="visual",
        )
        create_attempt_plan(self.unit, goal="Solve", method="Run checks and inspect.")
        run_id, artifact_id = self.finished_run()

        add_verdict(self.unit, run_id, criterion="layout", result="pass", source="human", reviewer="Kristofer")
        add_verdict(
            self.unit,
            run_id,
            criterion="value",
            result="pass",
            source="discriminating_check",
            evidence_ref=artifact_id,
            negative_control="Agent claimed pristine failed",
        )

        # 1. Unproven -> accept refused.
        with self.assertRaisesRegex(HarneloopError, "unproven"):
            conclude_attempt(
                self.unit,
                "attempt-0001",
                run_id=run_id,
                decision="accept",
                summary="Try accepting before prove.",
                confidence="high",
            )

        # 2. Proved non-discriminating -> accept refused.
        prove_criteria(self.unit)
        with self.assertRaisesRegex(HarneloopError, "not discriminating"):
            conclude_attempt(
                self.unit,
                "attempt-0001",
                run_id=run_id,
                decision="accept",
                summary="Try accepting with weak check.",
                confidence="high",
            )

        # 3. Fix check and prove -> discriminating -> accept succeeds (including human visual verdict).
        weak_check.write_text("import sys\nsys.path.insert(0, '.')\nimport app\nassert app.VALUE == 1\n", encoding="utf-8")
        prove_criteria(self.unit)

        # Also test that editing the check again makes the proof stale and refuses accept!
        weak_check.write_text(weak_check.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")
        with self.assertRaisesRegex(HarneloopError, "stale"):
            conclude_attempt(
                self.unit,
                "attempt-0001",
                run_id=run_id,
                decision="accept",
                summary="Try accepting with stale proof.",
                confidence="high",
            )

        # Re-prove so proof is current and discriminating -> accept now succeeds.
        prove_criteria(self.unit)
        conclusion = conclude_attempt(
            self.unit,
            "attempt-0001",
            run_id=run_id,
            decision="accept",
            summary="Proved discriminating check and human visual review pass.",
            confidence="high",
        )
        self.assertEqual(conclusion["outcome"], "pass")

    def test_check_verdict_supports_accept_once_criterion_has_current_discriminating_proof(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        check = self.make_value_check("validators/check.py")
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE equals 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )
        prove_criteria(self.unit)
        create_attempt_plan(self.unit, goal="Solve", method="Run check.")
        run_id, artifact_id = self.finished_run()
        add_verdict(self.unit, run_id, criterion="value", result="pass", source="check", evidence_ref=artifact_id)

        conclusion = conclude_attempt(
            self.unit,
            "attempt-0001",
            run_id=run_id,
            decision="accept",
            summary="Check verdict backed by current discriminating proof.",
            confidence="high",
        )
        self.assertEqual(conclusion["outcome"], "pass")

    def test_removing_criteria_yaml_after_freezing_attempt_refuses_accept_and_corrupted_file_does_not_crash_brief(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        check = self.make_value_check("validators/check.py")
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE equals 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )
        prove_criteria(self.unit)
        create_attempt_plan(self.unit, goal="Solve", method="Run check.")
        run_id, artifact_id = self.finished_run()
        add_verdict(self.unit, run_id, criterion="value", result="pass", source="discriminating_check", evidence_ref=artifact_id)

        criteria_path(self.unit).unlink()
        with self.assertRaisesRegex(HarneloopError, "criteria.yaml"):
            conclude_attempt(
                self.unit,
                "attempt-0001",
                run_id=run_id,
                decision="accept",
                summary="Try accepting after deleting criteria.yaml.",
                confidence="high",
            )

        criteria_path(self.unit).write_text("criteria: [not-a-mapping]\n", encoding="utf-8")
        drift = build_session_brief_data(self.unit)["drift"]
        self.assertIn("criteria.yaml", drift["unreadable_records"])

    def test_executed_probe_still_decides_computed_criteria_with_criteria_yaml(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        check = self.make_value_check("validators/check.py")
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE equals 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )
        create_attempt_plan(self.unit, goal="Solve", method="Run probe.")
        run_id, artifact_id = self.finished_run()
        add_verdict(self.unit, run_id, criterion="value", result="pass", source="executed_probe", evidence_ref=artifact_id)

        conclusion = conclude_attempt(
            self.unit,
            "attempt-0001",
            run_id=run_id,
            decision="accept",
            summary="Executed probe verified the criterion.",
            confidence="high",
        )
        self.assertEqual(conclusion["outcome"], "pass")

    def test_editing_criteria_yaml_after_attempt_plan_blocks_accept_even_after_reprove(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        check = self.make_value_check("validators/check.py")
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE equals 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )
        prove_criteria(self.unit)
        create_attempt_plan(self.unit, goal="Solve", method="Run check.")
        run_id, artifact_id = self.finished_run()
        add_verdict(self.unit, run_id, criterion="value", result="pass", source="discriminating_check", evidence_ref=artifact_id)

        # Edit criteria.yaml and re-prove -> old attempt's frozen criteria_yaml_sha256 no longer matches!
        data = read_yaml(criteria_path(self.unit))
        data["criteria"][0]["statement"] = "Weakened after attempt plan"
        write_yaml(criteria_path(self.unit), data)
        prove_criteria(self.unit)

        with self.assertRaisesRegex(HarneloopError, "changed after this attempt plan froze"):
            conclude_attempt(
                self.unit,
                "attempt-0001",
                run_id=run_id,
                decision="accept",
                summary="Try accepting old attempt after criteria.yaml edit.",
                confidence="high",
            )

    def test_empty_criteria_yaml_and_adhoc_cli_criterion_keep_fallback_working(self) -> None:
        write_yaml(criteria_path(self.unit), {"schema_version": "0.1", "criteria": []})
        attempt = create_attempt_plan(
            self.unit,
            goal="Fallback check",
            method="Run check.",
            success_check=["Page loads"],
        )
        self.assertEqual(attempt["criteria_source"], "success_checks")
        run_id, artifact_id = self.finished_run()
        add_verdict(
            self.unit,
            run_id,
            criterion="check-1",
            result="pass",
            source="discriminating_check",
            evidence_ref=artifact_id,
            negative_control="Pristine page failed",
        )
        conclusion = conclude_attempt(
            self.unit,
            "attempt-0001",
            run_id=run_id,
            decision="accept",
            summary="Fallback success-check criterion works.",
            confidence="high",
        )
        self.assertEqual(conclusion["outcome"], "pass")

    def test_brief_lists_unproven_non_discriminating_and_stale_criteria(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        good_check = self.make_value_check("validators/good.py")
        weak_check = self.make_script("validators/weak.py", "print('ok')\n")
        add_criterion(
            self.unit,
            criterion_id="unproven-c",
            statement="Not proved yet",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(good_check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )
        add_criterion(
            self.unit,
            criterion_id="weak-c",
            statement="Weak check",
            source="spec:2",
            kind="computed",
            command=[sys.executable, str(weak_check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )
        add_criterion(
            self.unit,
            criterion_id="stale-c",
            statement="Will go stale",
            source="spec:3",
            kind="computed",
            command=[sys.executable, str(good_check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )
        add_criterion(
            self.unit,
            criterion_id="visual-c",
            statement="Judged visually",
            source="user",
            kind="visual",
        )

        # Prove only weak-c and stale-c, leaving unproven-c unproven.
        prove_criteria(self.unit, criterion_ids=["weak-c", "stale-c"])
        # Now edit good_check so stale-c becomes stale (weak-c uses weak_check so stays non_discriminating).
        good_check.write_text(good_check.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")

        data = build_session_brief_data(self.unit)
        criteria_drift = data["drift"]["criteria"]
        self.assertEqual([item["id"] for item in criteria_drift["unproven"]], ["unproven-c"])
        self.assertEqual([item["id"] for item in criteria_drift["non_discriminating"]], ["weak-c"])
        self.assertEqual([item["id"] for item in criteria_drift["stale"]], ["stale-c"])
        self.assertGreaterEqual(data["drift"]["count"], 3)

        markdown = render_session_brief_markdown(data)
        self.assertIn("unproven-c", markdown)
        self.assertIn("weak-c", markdown)
        self.assertIn("stale-c", markdown)
        self.assertNotIn("visual-c", markdown)

        # Fix weak-c and re-prove all -> 0 criteria drift flags.
        weak_check.write_text("import sys\nsys.path.insert(0, '.')\nimport app\nassert app.VALUE == 1\n", encoding="utf-8")
        prove_criteria(self.unit)
        clean = build_session_brief_data(self.unit)
        self.assertEqual(clean["drift"]["criteria"]["unproven"], [])
        self.assertEqual(clean["drift"]["criteria"]["non_discriminating"], [])
        self.assertEqual(clean["drift"]["criteria"]["stale"], [])
        self.assertEqual(clean["drift"]["count"], 0)


class CriteriaCliSchemaAndPackagingTests(CriteriaCase):
    def test_cli_snapshot_add_list_prove_and_conclude_flow(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        good = self.make_workspace("good", {"app.py": "VALUE = 1\n"})
        check = self.make_value_check("validators/check.py", extra="print('score=0.95')\n")

        status, stdout, stderr = self.call(["criteria", "snapshot", str(self.unit), str(pristine), "--name", "orig"])
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["snapshot_id"], "orig")

        status, stdout, stderr = self.call([
            "criteria", "add", str(self.unit),
            "--id", "accuracy",
            "--statement", "Accuracy score is at least 0.9",
            "--source", "spec:accuracy",
            "--kind", "computed",
            "--command-arg", sys.executable,
            "--command-arg", str(check),
            "--threshold", ">=0.9",
            "--threshold-regex", r"score=([0-9.]+)",
            "--pristine-snapshot", "orig",
            "--positive-path", str(good),
        ])
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["id"], "accuracy")

        status, stdout, stderr = self.call(["criteria", "list", str(self.unit)])
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)[0]["proof_status"], "unproven")

        status, stdout, stderr = self.call(["criteria", "prove", str(self.unit), "--strict"])
        self.assertEqual(status, 0, stderr)
        proved = json.loads(stdout)
        self.assertTrue(proved["all_discriminating"])

        status, stdout, stderr = self.call(["criteria", "list", str(self.unit), "--format", "table"])
        self.assertEqual(status, 0, stderr)
        self.assertIn("accuracy", stdout)
        self.assertIn("discriminating", stdout)

        status, stdout, stderr = self.call(["attempt", "plan", str(self.unit), "--goal", "Hit 0.9", "--method", "Run check"])
        self.assertEqual(status, 0, stderr)
        attempt = json.loads(stdout)
        self.assertEqual([item["id"] for item in attempt["criteria"]], ["accuracy"])

        run_id, artifact_id = self.finished_run()
        status, stdout, stderr = self.call([
            "verdict", "add", str(self.unit), run_id,
            "--criterion", "accuracy", "--result", "pass", "--source", "discriminating_check",
            "--evidence-ref", artifact_id,
        ])
        self.assertEqual(status, 0, stderr)

        status, stdout, stderr = self.call([
            "attempt", "conclude", str(self.unit), "attempt-0001",
            "--run-id", run_id, "--decision", "accept",
            "--summary", "Proved check passed.", "--confidence", "high",
        ])
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["outcome"], "pass")

    def test_cli_strict_failure_and_malformed_inputs_without_traceback(self) -> None:
        status, _, stderr = self.call(["criteria", "prove", str(self.unit)])
        self.assertEqual(status, 2)
        self.assertIn("criteria.yaml", stderr)
        self.assertNotIn("Traceback", stderr)

        status, _, stderr = self.call([
            "criteria", "add", str(self.unit),
            "--id", "weak", "--statement", "Weak", "--source", "s", "--kind", "computed",
            "--command", f'"{sys.executable}" -c "print(1)"',
        ])
        self.assertEqual(status, 0, stderr)
        status, stdout, _ = self.call(["criteria", "prove", str(self.unit), "--strict"])
        self.assertEqual(status, 1)
        self.assertFalse(json.loads(stdout)["all_discriminating"])

        for extra in (
            ["--command", "echo hi", "--command-arg", "echo"],
            ["--command", "echo hi", "--threshold", "approx1"],
            ["--command", "echo hi", "--negative-control", "{bad-json"],
        ):
            with self.subTest(extra=extra):
                status, _, stderr = self.call([
                    "criteria", "add", str(self.unit),
                    "--id", "bad", "--statement", "Bad", "--source", "s", "--kind", "computed",
                    *extra,
                ])
                self.assertEqual(status, 2)
                self.assertIn("error:", stderr)
                self.assertNotIn("Traceback", stderr)

    def test_schemas_match_stored_criteria_and_proof_records(self) -> None:
        schemas = Path(__file__).resolve().parents[1] / "schemas"
        criteria_schema = json.loads((schemas / "criteria.schema.json").read_text(encoding="utf-8"))
        proof_schema = json.loads((schemas / "criteria-proof.schema.json").read_text(encoding="utf-8"))

        item_schema = criteria_schema["properties"]["criteria"]["items"]
        self.assertEqual(tuple(item_schema["properties"]["kind"]["enum"]), CRITERION_KINDS)
        self.assertEqual(
            tuple(item_schema["properties"]["negative_controls"]["items"]["properties"]["kind"]["enum"]),
            CONTROL_KINDS,
        )
        self.assertEqual(
            tuple(item_schema["properties"]["positive_controls"]["items"]["properties"]["kind"]["enum"]),
            POSITIVE_CONTROL_KINDS,
        )
        self.assertEqual(
            tuple(item_schema["properties"]["expected"]["properties"]["threshold"]["properties"]["op"]["enum"]),
            THRESHOLD_OPS,
        )

        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        check = self.make_script("validators/check.py", "import app\nassert app.VALUE == 1\n")
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE is 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "path": str(pristine)}],
        )
        prove_criteria(self.unit)

        stored_criteria = read_yaml(criteria_path(self.unit))
        stored_proofs = read_proofs(self.unit)
        self.assertLessEqual(set(criteria_schema["required"]), set(stored_criteria))
        self.assertLessEqual(set(item_schema["required"]), set(stored_criteria["criteria"][0]))
        self.assertLessEqual(set(proof_schema["required"]), set(stored_proofs))
        entry_schema = proof_schema["properties"]["criteria"]["additionalProperties"]
        self.assertLessEqual(set(entry_schema["required"]), set(stored_proofs["criteria"]["value"]))

    def test_package_includes_criteria_yaml_and_excludes_proofs_and_snapshots(self) -> None:
        pristine = self.make_workspace("pristine", {"app.py": "VALUE = 0\n"})
        record_pristine_snapshot(self.unit, pristine, snapshot_id="orig")
        check = self.make_script("validators/check.py", "import app\nassert app.VALUE == 1\n")
        add_criterion(
            self.unit,
            criterion_id="value",
            statement="app.VALUE is 1",
            source="spec:1",
            kind="computed",
            command=[sys.executable, str(check)],
            negative_controls=[{"id": "pristine", "kind": "pristine", "snapshot": "orig"}],
        )
        prove_criteria(self.unit)

        cand = create_candidate(self.unit, "Promote initial unit")
        set_candidate_status(self.unit, cand.name, "ready")
        promote_candidate(self.unit, cand.name, "0.1.0", require_evidence=False)
        archive_path = package_unit(self.unit, self.root / "pkg.tar.gz")
        with tarfile.open(archive_path, "r:gz") as archive:
            names = archive.getnames()
        self.assertTrue(any(name.endswith("/criteria.yaml") for name in names))
        self.assertFalse(any("proof.yaml" in name for name in names))
        self.assertFalse(any("snapshots" in name for name in names))


if __name__ == "__main__":
    unittest.main()
