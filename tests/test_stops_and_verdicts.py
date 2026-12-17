from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from harneloop.attempts import attempt_criteria, conclude_attempt, create_attempt_plan, read_attempt
from harneloop.candidate import create_candidate
from harneloop.cli import main
from harneloop.errors import HarneloopError
from harneloop.evaluation import (
    CLAIMED_STATUSES,
    CRITERION_KINDS,
    STOP_REASONS,
    VERDICT_RESULTS,
    VERDICT_SOURCES,
    add_verdict,
    list_verdicts,
    read_stop,
    record_stop,
)
from harneloop.evidence import add_evidence
from harneloop.intake import acknowledge_intake
from harneloop.preferences import update_preference
from harneloop.runs import add_artifact, finish_run, read_run, start_run
from harneloop.state import build_session_brief_data, render_session_brief_markdown
from harneloop.unit import init_unit
from harneloop.yamlio import read_yaml, write_yaml


class LifecycleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "harneloop-home"
        environment = patch.dict(os.environ, {"HARNELOOP_HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        self.unit = init_unit(self.root / "unit", "judging", "Judging Unit")
        acknowledge_intake(self.unit, basis="user_delegated", note="Test delegates setup context.")

    def plan(self, criteria: tuple[str, ...] = ("renders=computed:The page renders without errors",), **kwargs) -> dict:
        return create_attempt_plan(
            self.unit,
            goal="Render the page",
            method="Build the page and inspect the result.",
            criterion=list(criteria),
            **kwargs,
        )

    def finished_run(self, attempt_id: str | None = "attempt-0001", stop: dict | None = None, status: str = "succeeded") -> tuple[str, str]:
        run = start_run(self.unit, task="Baseline", attempt_id=attempt_id)
        output = self.root / f"{run.name}-output.txt"
        output.write_text(f"check output for {run.name}\n", encoding="utf-8")
        artifact = add_artifact(self.unit, run.name, output, kind="test_output")
        if stop is not None:
            record_stop(self.unit, run.name, **stop)
        finish_run(self.unit, run.name, status=status, summary="Execution completed")
        return run.name, str(artifact["id"])

    def passing_check(self, run_id: str, artifact_id: str, criterion: str = "renders") -> dict:
        return add_verdict(
            self.unit,
            run_id,
            criterion=criterion,
            result="pass",
            source="discriminating_check",
            evidence_ref=artifact_id,
            negative_control="The pristine snapshot fails this check.",
        )

    def conclude(self, decision: str = "accept", run_id: str = "run-0001", **kwargs) -> dict:
        return conclude_attempt(
            self.unit,
            "attempt-0001",
            run_id=run_id,
            decision=decision,
            summary="The decision follows from the recorded verdicts.",
            confidence="high",
            **kwargs,
        )

    def call(self, args: list[str]) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = main(args)
        return status, output.getvalue(), errors.getvalue()


class StopRecordTests(LifecycleCase):
    def test_target_stop_record_is_written_once_with_the_note_fields(self) -> None:
        self.plan()
        run = start_run(self.unit, task="Baseline", attempt_id="attempt-0001")

        stop = record_stop(
            self.unit,
            run.name,
            reason="criteria_met",
            criteria=[{"id": "renders", "claimed_status": "met", "evidence_ref": "artifact-0001"}],
            budget_used={"tool_calls": 12, "wall_seconds": 340.5},
            budget_remaining={"tool_calls": 88},
            unverified=["Mobile layout was not checked."],
            note="All declared checks pass.",
        )

        stored = read_yaml(run / "stop.yaml")
        self.assertEqual(stored, stop)
        self.assertEqual(stop["run_id"], run.name)
        self.assertEqual(stop["attempt_id"], "attempt-0001")
        self.assertEqual(stop["stopped_by"], "target")
        self.assertEqual(stop["reason"], "criteria_met")
        self.assertEqual(stop["criteria"], [{"id": "renders", "claimed_status": "met", "evidence_ref": "artifact-0001"}])
        self.assertEqual(stop["budget_used"], {"tool_calls": 12, "wall_seconds": 340.5})
        self.assertEqual(stop["budget_remaining"], {"tool_calls": 88})
        self.assertEqual(stop["unverified"], ["Mobile layout was not checked."])
        self.assertEqual(stop["note"], "All declared checks pass.")
        self.assertEqual(stop["cross_check"]["flags"], [])
        self.assertEqual(read_stop(self.unit, run.name), stop)
        with self.assertRaisesRegex(HarneloopError, "already has a stop record"):
            record_stop(self.unit, run.name, reason="error", note="Second stop")

    def test_stop_record_rejects_invalid_or_self_contradicting_input(self) -> None:
        run = start_run(self.unit, task="Baseline")
        invalid_inputs = [
            ({"reason": "done"}, "stop reason"),
            ({"reason": "criteria_met", "criteria": [{"id": "renders", "claimed_status": "unmet"}]}, "criteria_met"),
            ({"reason": "error", "criteria": [{"id": "renders", "claimed_status": "maybe"}]}, "claimed status"),
            ({"reason": "error", "criteria": [{"id": "a"}, {"id": "a"}]}, "more than once"),
            ({"reason": "error", "criteria": [{"id": "bad id"}]}, "criterion ID"),
            ({"reason": "budget_exhausted", "budget_used": {"tokens": -1}}, "budget"),
            ({"reason": "budget_exhausted", "budget_used": {"tokens": True}}, "budget"),
            ({"reason": "operator_stop", "stopped_by": "target", "note": "x"}, "operator"),
            ({"reason": "error", "stopped_by": "someone"}, "stopped_by"),
        ]
        for kwargs, message in invalid_inputs:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(HarneloopError, message):
                record_stop(self.unit, run.name, **kwargs)
        self.assertIsNone(read_stop(self.unit, run.name))
        with self.assertRaisesRegex(HarneloopError, "Run does not exist"):
            record_stop(self.unit, "run-9999", reason="error")

    def test_operator_stop_with_budget_left_requires_a_note(self) -> None:
        first = start_run(self.unit, task="Cut short").name
        with self.assertRaisesRegex(HarneloopError, "note"):
            record_stop(self.unit, first, reason="operator_stop", budget_remaining={"tokens": 5000})
        with self.assertRaisesRegex(HarneloopError, "note"):
            record_stop(self.unit, first, reason="operator_stop")

        stop = record_stop(
            self.unit,
            first,
            reason="operator_stop",
            budget_remaining={"tokens": 5000},
            note="Stopped after the bounded fit; the rest of the budget is reserved for the candidate arm.",
        )
        self.assertEqual(stop["stopped_by"], "operator")
        self.assertEqual([flag["kind"] for flag in stop["cross_check"]["flags"]], ["operator_stop_with_budget"])

        exhausted = start_run(self.unit, task="Spent").name
        spent = record_stop(self.unit, exhausted, reason="operator_stop", budget_remaining={"tokens": 0, "wall_seconds": 0})
        self.assertEqual(spent["cross_check"]["flags"], [])

    def test_stopped_run_requires_a_stop_record(self) -> None:
        run = start_run(self.unit, task="Interrupted").name
        with self.assertRaisesRegex(HarneloopError, "harneloop run stop"):
            finish_run(self.unit, run, status="stopped", summary="Interrupted")
        self.assertEqual(read_run(self.unit, run)["status"], "running")

        record_stop(self.unit, run, reason="environment_blocked", note="The service stopped responding.")
        self.assertEqual(finish_run(self.unit, run, status="stopped", summary="Interrupted")["status"], "stopped")

    def test_criteria_met_stop_contradicted_by_a_computed_verdict_is_a_false_completion(self) -> None:
        self.plan()
        claim = {"reason": "criteria_met", "criteria": [{"id": "renders", "claimed_status": "met"}]}
        run_id, artifact_id = self.finished_run(stop=claim)
        add_verdict(self.unit, run_id, criterion="renders", result="fail", source="judge", judge_config="cheap-judge-v1")
        self.assertEqual(read_stop(self.unit, run_id)["cross_check"]["flags"], [])

        failing = add_verdict(
            self.unit,
            run_id,
            criterion="renders",
            result="fail",
            source="executed_probe",
            evidence_ref=artifact_id,
        )

        flags = read_stop(self.unit, run_id)["cross_check"]["flags"]
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0]["kind"], "false_completion")
        self.assertEqual(flags[0]["criteria"], ["renders"])
        self.assertEqual(flags[0]["verdict_ids"], [failing["id"]])

    def test_stop_recorded_after_a_failing_verdict_is_flagged_when_written(self) -> None:
        self.plan()
        run_id, artifact_id = self.finished_run()
        add_verdict(self.unit, run_id, criterion="renders", result="fail", source="check", evidence_ref=artifact_id)

        stop = record_stop(self.unit, run_id, reason="criteria_met")

        self.assertEqual([flag["kind"] for flag in stop["cross_check"]["flags"]], ["false_completion"])


class VerdictTests(LifecycleCase):
    def test_each_verdict_source_requires_its_backing(self) -> None:
        self.plan()
        running = start_run(self.unit, task="Still running", attempt_id="attempt-0001").name
        with self.assertRaisesRegex(HarneloopError, "finished"):
            add_verdict(self.unit, running, criterion="renders", result="pass", source="human", reviewer="Kristofer")
        record_stop(self.unit, running, reason="error", note="Abandoned")
        finish_run(self.unit, running, status="stopped")
        run_id, artifact_id = self.finished_run()

        invalid = [
            ({"source": "discriminating_check", "evidence_ref": artifact_id}, "negative control"),
            ({"source": "discriminating_check", "negative_control": "pristine"}, "evidence"),
            ({"source": "executed_probe"}, "evidence"),
            ({"source": "check", "evidence_ref": "artifact-9999"}, "artifact-9999"),
            ({"source": "executed_probe", "evidence_ref": "missing/probe-result.json"}, "evidence"),
            ({"source": "judge"}, "judge configuration"),
            ({"source": "human"}, "reviewer"),
            ({"source": "oracle"}, "verdict source"),
        ]
        for kwargs, message in invalid:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(HarneloopError, message):
                add_verdict(self.unit, run_id, criterion="renders", result="pass", **kwargs)
        with self.assertRaisesRegex(HarneloopError, "verdict result"):
            add_verdict(self.unit, run_id, criterion="renders", result="good", source="human", reviewer="Kristofer")
        self.assertEqual(list_verdicts(self.unit, run_id), [])

    def test_verdicts_are_appended_with_hashed_evidence(self) -> None:
        self.plan()
        run_id, artifact_id = self.finished_run()
        probe_result = self.root / "probe-result.json"
        probe_result.write_text('{"observed": {"acknowledged": true}}\n', encoding="utf-8")

        first = self.passing_check(run_id, artifact_id)
        second = add_verdict(
            self.unit,
            run_id,
            criterion="renders",
            result="pass",
            source="executed_probe",
            evidence_ref=str(probe_result),
            note="Probe from the judge's proposal.",
        )

        verdicts = list_verdicts(self.unit, run_id)
        self.assertEqual([verdict["id"] for verdict in verdicts], ["verdict-0001", "verdict-0002"])
        self.assertEqual(verdicts[0], first)
        self.assertEqual(first["attempt_id"], "attempt-0001")
        self.assertEqual(first["evidence"]["artifact_id"], artifact_id)
        self.assertEqual(len(first["evidence"]["sha256"]), 64)
        self.assertEqual(second["evidence"]["path"], str(probe_result.resolve()))
        self.assertTrue((self.unit / "runtime" / "runs" / run_id / "verdicts.yaml").is_file())

    def test_parallel_verdicts_do_not_lose_updates(self) -> None:
        self.plan()
        run_id, _ = self.finished_run()
        start = threading.Event()

        def worker(index: int) -> str:
            start.wait(timeout=5)
            return str(add_verdict(self.unit, run_id, criterion=f"c{index}", result="pass", source="human", reviewer="Reviewer")["id"])

        with ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(worker, index) for index in range(10)]
            start.set()
            returned = [future.result(timeout=10) for future in futures]

        stored = [verdict["id"] for verdict in list_verdicts(self.unit, run_id)]
        self.assertEqual(len(set(stored)), 10)
        self.assertEqual(set(stored), set(returned))


class DerivedOutcomeTests(LifecycleCase):
    def test_attempt_plan_freezes_declared_criteria(self) -> None:
        attempt = self.plan(("renders=computed:The page renders", "layout=visual:Layout: matches the reference"))
        self.assertEqual(
            attempt["criteria"],
            [
                {"id": "renders", "kind": "computed", "statement": "The page renders"},
                {"id": "layout", "kind": "visual", "statement": "Layout: matches the reference"},
            ],
        )
        for spec, message in [
            ("renders", "ID=KIND:STATEMENT"),
            ("renders=fuzzy:Something", "criterion kind"),
            ("renders=computed:", "statement"),
            ("bad id=computed:Something", "criterion ID"),
        ]:
            with self.subTest(spec=spec), self.assertRaisesRegex(HarneloopError, message):
                self.plan((spec,))
        with self.assertRaisesRegex(HarneloopError, "more than once"):
            self.plan(("a=computed:One", "a=judged:Two"))

    def test_legacy_success_checks_become_computed_criteria(self) -> None:
        attempt = create_attempt_plan(
            self.unit,
            goal="Build a scene",
            method="Use the scene tools.",
            success_check=["Cube rests on table", "All objects are visible"],
        )
        expected = [
            {"id": "check-1", "kind": "computed", "statement": "Cube rests on table"},
            {"id": "check-2", "kind": "computed", "statement": "All objects are visible"},
        ]
        self.assertEqual(attempt["criteria"], expected)
        stored = read_attempt(self.unit, "attempt-0001")
        stored.pop("criteria")
        self.assertEqual(attempt_criteria(stored), expected)

    def test_outcome_is_derived_from_verdicts_and_the_agent_supplies_the_decision(self) -> None:
        self.plan(("renders=computed:The page renders", "api=computed:The API answers"))
        run_id, artifact_id = self.finished_run()
        self.passing_check(run_id, artifact_id, "renders")
        add_verdict(self.unit, run_id, criterion="api", result="pass", source="executed_probe", evidence_ref=artifact_id)

        conclusion = self.conclude()

        self.assertEqual(conclusion["outcome"], "pass")
        self.assertEqual(conclusion["outcome_source"], "verdicts")
        self.assertIsNone(conclusion["claimed_outcome"])
        self.assertEqual(conclusion["decision"], "accept")
        self.assertEqual([item["status"] for item in conclusion["criteria"]], ["pass", "pass"])
        self.assertEqual(conclusion["verdict_ids"], ["verdict-0001", "verdict-0002"])
        run = read_run(self.unit, run_id)
        self.assertEqual(run["evaluation_status"], "completed")
        self.assertEqual(run["evaluation_outcome"], "pass")

    def test_accept_needs_a_discriminating_check_or_executed_probe_for_computed_criteria(self) -> None:
        self.plan()
        run_id, artifact_id = self.finished_run()
        add_verdict(self.unit, run_id, criterion="renders", result="pass", source="check", evidence_ref=artifact_id)
        add_verdict(self.unit, run_id, criterion="renders", result="pass", source="judge", judge_config="sonnet-v1")
        add_verdict(self.unit, run_id, criterion="renders", result="pass", source="human", reviewer="Kristofer")

        with self.assertRaisesRegex(HarneloopError, "renders"):
            self.conclude()
        rerun = self.conclude(decision="rerun")
        self.assertEqual(rerun["outcome"], "inconclusive")

        self.passing_check(run_id, artifact_id)
        self.assertEqual(self.conclude()["outcome"], "pass")

    def test_judges_and_people_decide_only_rubric_and_visual_criteria(self) -> None:
        self.plan(("layout=visual:Layout matches the reference", "tone=judged:Copy follows the rubric"))
        run_id, _ = self.finished_run()
        add_verdict(self.unit, run_id, criterion="layout", result="pass", source="judge", judge_config="vision-judge-v1")
        add_verdict(self.unit, run_id, criterion="tone", result="pass", source="human", reviewer="Kristofer")

        with self.assertRaisesRegex(HarneloopError, "uncalibrated"):
            self.conclude()

        add_verdict(self.unit, run_id, criterion="layout", result="pass", source="human", reviewer="Kristofer")
        conclusion = self.conclude()
        self.assertEqual(conclusion["outcome"], "pass")

    def test_partial_fail_and_inconclusive_outcomes(self) -> None:
        self.plan(("a=computed:First", "b=computed:Second"))
        run_id, artifact_id = self.finished_run()
        self.assertEqual(self.conclude(decision="rerun")["outcome"], "inconclusive")

        self.passing_check(run_id, artifact_id, "a")
        add_verdict(self.unit, run_id, criterion="b", result="fail", source="check", evidence_ref=artifact_id)
        partial = self.conclude(decision="create_candidate")
        self.assertEqual(partial["outcome"], "partial")
        self.assertEqual([item["status"] for item in partial["criteria"]], ["pass", "fail"])

        add_verdict(self.unit, run_id, criterion="a", result="fail", source="human", reviewer="Kristofer")
        self.assertEqual(self.conclude(decision="create_candidate")["outcome"], "fail")

    def test_stop_claims_and_verdicts_add_criteria_that_must_pass(self) -> None:
        self.plan()
        claim = {"reason": "criteria_met", "criteria": [{"id": "renders", "claimed_status": "met"}, {"id": "perf", "claimed_status": "met"}]}
        run_id, artifact_id = self.finished_run(stop=claim)
        self.passing_check(run_id, artifact_id)

        with self.assertRaisesRegex(HarneloopError, "perf"):
            self.conclude()
        conclusion = self.conclude(decision="rerun")
        self.assertEqual([item["id"] for item in conclusion["criteria"]], ["renders", "perf"])
        self.assertEqual(conclusion["stop_reason"], "criteria_met")

    def test_accept_needs_at_least_one_criterion(self) -> None:
        create_attempt_plan(self.unit, goal="Explore", method="Look around.")
        self.finished_run()
        with self.assertRaisesRegex(HarneloopError, "at least one criterion"):
            self.conclude()

    def test_changed_evidence_no_longer_supports_acceptance(self) -> None:
        self.plan()
        run_id, artifact_id = self.finished_run()
        self.passing_check(run_id, artifact_id)
        stored = self.unit / read_run(self.unit, run_id)["artifacts"][0]["stored_path"]
        stored.write_text("edited after the verdict\n", encoding="utf-8")

        with self.assertRaisesRegex(HarneloopError, "evidence changed"):
            self.conclude()

    def test_deprecated_outcome_is_recorded_as_a_claim_and_never_used(self) -> None:
        self.plan()
        self.finished_run()

        with self.assertWarns(DeprecationWarning):
            with self.assertRaisesRegex(HarneloopError, "renders"):
                self.conclude(outcome="pass")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            conclusion = self.conclude(decision="rerun", outcome="pass")

        self.assertEqual(conclusion["outcome"], "inconclusive")
        self.assertEqual(conclusion["claimed_outcome"], "pass")


class SchemaTests(LifecycleCase):
    def test_schemas_match_stored_records(self) -> None:
        schemas = Path(__file__).resolve().parents[1] / "schemas"
        stop_schema = json.loads((schemas / "stop-record.schema.json").read_text(encoding="utf-8"))
        verdict_schema = json.loads((schemas / "verdict-record.schema.json").read_text(encoding="utf-8"))
        attempt_schema = json.loads((schemas / "attempt-plan.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(tuple(stop_schema["properties"]["reason"]["enum"]), STOP_REASONS)
        self.assertEqual(tuple(stop_schema["properties"]["criteria"]["items"]["properties"]["claimed_status"]["enum"]), CLAIMED_STATUSES)
        verdict_items = verdict_schema["properties"]["verdicts"]["items"]
        self.assertEqual(tuple(verdict_items["properties"]["source"]["enum"]), VERDICT_SOURCES)
        self.assertEqual(tuple(verdict_items["properties"]["result"]["enum"]), VERDICT_RESULTS)
        self.assertEqual(tuple(attempt_schema["properties"]["criteria"]["items"]["properties"]["kind"]["enum"]), CRITERION_KINDS)

        self.plan()
        run_id, artifact_id = self.finished_run(stop={"reason": "criteria_met"})
        self.passing_check(run_id, artifact_id)
        stop = read_stop(self.unit, run_id)
        self.assertLessEqual(set(stop_schema["required"]), set(stop))
        stored = read_yaml(self.unit / "runtime" / "runs" / run_id / "verdicts.yaml")
        self.assertLessEqual(set(verdict_schema["required"]), set(stored))
        self.assertLessEqual(set(verdict_items["required"]), set(stored["verdicts"][0]))


class DriftTests(LifecycleCase):
    def backdate(self, path: Path, days: int) -> None:
        record = read_yaml(path)
        record["created_at"] = (datetime.now(UTC) - timedelta(days=days)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        write_yaml(path, record)

    def test_brief_flags_runs_without_a_conclusion(self) -> None:
        self.plan()
        concluded, artifact_id = self.finished_run()
        self.passing_check(concluded, artifact_id)
        self.conclude(decision="rerun", run_id=concluded)
        unconcluded, _ = self.finished_run()
        orphan, _ = self.finished_run(attempt_id=None)
        candidate = create_candidate(self.unit, "Candidate with run evidence")
        evidence_run = start_run(self.unit, task="Candidate run", candidate_id=candidate.name).name
        finish_run(self.unit, evidence_run, status="succeeded")
        add_evidence(self.unit, candidate.name, kind="smoke_test", summary="Ran.", run_id=evidence_run)
        start_run(self.unit, task="Still running", attempt_id="attempt-0001")

        drift = build_session_brief_data(self.unit)["drift"]

        flagged = {item["run_id"]: item for item in drift["runs_without_conclusion"]}
        self.assertEqual(set(flagged), {unconcluded, orphan})
        self.assertEqual(flagged[unconcluded]["attempt_id"], "attempt-0001")
        self.assertIsNone(flagged[orphan]["attempt_id"])
        markdown = render_session_brief_markdown(build_session_brief_data(self.unit))
        self.assertIn("## Drift", markdown)
        self.assertIn(unconcluded, markdown)

    def test_brief_flags_old_candidates_without_evidence(self) -> None:
        stale = create_candidate(self.unit, "Forgotten batch")
        evidenced = create_candidate(self.unit, "Evidenced batch")
        create_candidate(self.unit, "Fresh batch")
        report = self.root / "report.txt"
        report.write_text("valid\n", encoding="utf-8")
        add_evidence(self.unit, evidenced.name, kind="structural_check", summary="Valid.", path=report, validation_tier="structural")
        for candidate in (stale, evidenced):
            self.backdate(candidate / "candidate.yaml", days=10)

        drift = build_session_brief_data(self.unit)["drift"]
        self.assertEqual(drift["stale_after_days"], 7)
        self.assertEqual([item["id"] for item in drift["stale_candidates"]], [stale.name])
        self.assertGreaterEqual(drift["stale_candidates"][0]["age_days"], 10)

        self.assertEqual(build_session_brief_data(self.unit, stale_after_days=30)["drift"]["stale_candidates"], [])
        update_preference(self.home, "brief.stale_candidate_days", "30")
        self.assertEqual(build_session_brief_data(self.unit)["drift"]["stale_after_days"], 30)
        self.assertEqual(build_session_brief_data(self.unit)["drift"]["stale_candidates"], [])

    def test_brief_flags_false_completions_and_operator_stops_with_budget_left(self) -> None:
        self.plan()
        claim = {"reason": "criteria_met", "criteria": [{"id": "renders", "claimed_status": "met"}]}
        false_run, artifact_id = self.finished_run(stop=claim)
        add_verdict(self.unit, false_run, criterion="renders", result="fail", source="discriminating_check",
                    evidence_ref=artifact_id, negative_control="The pristine snapshot fails this check.")
        cut_run, _ = self.finished_run(stop={
            "reason": "operator_stop",
            "budget_remaining": {"tokens": 120000},
            "note": "Closed after the bounded fit at operator request.",
        }, status="stopped")

        data = build_session_brief_data(self.unit)
        drift = data["drift"]

        self.assertEqual([item["run_id"] for item in drift["false_completion_stops"]], [false_run])
        self.assertEqual(drift["false_completion_stops"][0]["criteria"], ["renders"])
        self.assertEqual([item["run_id"] for item in drift["operator_stops_with_budget"]], [cut_run])
        markdown = render_session_brief_markdown(data)
        self.assertIn("false_completion", markdown)
        self.assertIn("Closed after the bounded fit at operator request.", markdown)
        self.assertIn("tokens=120000", markdown)

    def test_brief_reports_judges_as_uncalibrated_until_calibration_exists(self) -> None:
        self.plan()
        run_id, _ = self.finished_run()
        add_verdict(self.unit, run_id, criterion="renders", result="pass", source="judge", judge_config="haiku-policy-v6")
        add_verdict(self.unit, run_id, criterion="renders", result="fail", source="judge", judge_config="haiku-policy-v6")

        data = build_session_brief_data(self.unit)
        judges = data["drift"]["judges"]

        self.assertTrue(judges["calibration_tracked"])
        self.assertEqual(judges["uncalibrated"], [{"judge_config": "haiku-policy-v6", "verdicts": 2}])
        self.assertIn("calibration", judges["note"])
        self.assertIn("haiku-policy-v6", render_session_brief_markdown(data))

    def test_clean_unit_reports_no_drift(self) -> None:
        data = build_session_brief_data(self.unit)
        self.assertEqual(data["drift"]["count"], 0)
        markdown = render_session_brief_markdown(data)
        self.assertIn("Drift: none detected", markdown)
        self.assertNotIn("## Drift", markdown)
        self.assertIn("Drift: none detected", (self.unit / ".evolve" / "SESSION_BRIEF.md").read_text(encoding="utf-8"))


class StopVerdictCliTests(LifecycleCase):
    def test_cli_records_stops_verdicts_and_derived_conclusions(self) -> None:
        status, _, _ = self.call([
            "attempt", "plan", str(self.unit), "--goal", "Render", "--method", "Build and inspect",
            "--criterion", "renders=computed:The page renders",
        ])
        self.assertEqual(status, 0)
        run = start_run(self.unit, task="Baseline", attempt_id="attempt-0001").name
        output = self.root / "check.txt"
        output.write_text("1 passed\n", encoding="utf-8")
        add_artifact(self.unit, run, output, kind="test_output")

        status, stdout, _ = self.call([
            "run", "stop", str(self.unit), run, "--reason", "criteria_met",
            "--claim", "renders=met:artifact-0001", "--budget-used", "tool_calls=14",
            "--budget-remaining", "tool_calls=86", "--unverified", "Dark mode", "--note", "Checks pass.",
        ])
        self.assertEqual(status, 0)
        stop = json.loads(stdout)
        self.assertEqual(stop["criteria"], [{"id": "renders", "claimed_status": "met", "evidence_ref": "artifact-0001"}])
        self.assertEqual(stop["budget_remaining"], {"tool_calls": 86})
        finish_run(self.unit, run, status="succeeded")

        status, stdout, _ = self.call([
            "verdict", "add", str(self.unit), run, "--criterion", "renders", "--result", "pass",
            "--source", "discriminating_check", "--evidence-ref", "artifact-0001",
            "--negative-control", "The pristine snapshot fails the check.",
        ])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(stdout)["id"], "verdict-0001")
        status, stdout, _ = self.call(["verdict", "list", str(self.unit), run])
        self.assertEqual([item["id"] for item in json.loads(stdout)], ["verdict-0001"])

        status, stdout, stderr = self.call([
            "attempt", "conclude", str(self.unit), "attempt-0001", "--run-id", run,
            "--decision", "accept", "--summary", "Discriminating check passes.", "--confidence", "high",
        ])
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["outcome"], "pass")
        self.assertEqual(stderr, "")

    def test_cli_warns_that_outcome_is_deprecated(self) -> None:
        self.plan()
        self.finished_run()

        status, stdout, stderr = self.call([
            "attempt", "conclude", str(self.unit), "attempt-0001", "--run-id", "run-0001", "--outcome", "pass",
            "--decision", "rerun", "--summary", "Need a discriminating check.", "--confidence", "medium",
        ])

        self.assertEqual(status, 0)
        self.assertIn("deprecated", stderr)
        self.assertIn("inconclusive", stderr)
        conclusion = json.loads(stdout)
        self.assertEqual(conclusion["outcome"], "inconclusive")
        self.assertEqual(conclusion["claimed_outcome"], "pass")

    def test_cli_accepts_a_structured_stop_record(self) -> None:
        run = start_run(self.unit, task="Adapter stop").name
        record = self.root / "stop.json"
        record.write_text(json.dumps({
            "reason": "budget_exhausted",
            "criteria": [{"id": "renders", "claimed_status": "unknown", "evidence_ref": None}],
            "budget_used": {"tokens": 200000},
            "budget_remaining": {"tokens": 0},
            "unverified": ["Everything after the first build"],
            "note": "Ran out of tokens.",
        }), encoding="utf-8")

        status, stdout, stderr = self.call(["run", "stop", str(self.unit), run, "--record", str(record)])
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["reason"], "budget_exhausted")

        other = start_run(self.unit, task="Mixed input").name
        status, _, stderr = self.call(["run", "stop", str(self.unit), other, "--record", str(record), "--reason", "error"])
        self.assertEqual(status, 2)
        self.assertIn("--record", stderr)
        record.write_text(json.dumps({"reason": "error", "surprise": 1}), encoding="utf-8")
        status, _, stderr = self.call(["run", "stop", str(self.unit), other, "--record", str(record)])
        self.assertEqual(status, 2)
        self.assertIn("surprise", stderr)

    def test_cli_rejects_malformed_pairs_without_traceback(self) -> None:
        run = start_run(self.unit, task="Malformed").name
        for extra in (["--claim", "renders"], ["--budget-used", "tokens=lots"], ["--budget-remaining", "=5"]):
            with self.subTest(extra=extra):
                status, _, stderr = self.call(["run", "stop", str(self.unit), run, "--reason", "error", *extra])
                self.assertEqual(status, 2)
                self.assertIn("error:", stderr)
                self.assertNotIn("Traceback", stderr)
        status, _, stderr = self.call(["run", "stop", str(self.unit), run])
        self.assertEqual(status, 2)
        self.assertIn("--reason", stderr)

    def test_cli_brief_threshold_override(self) -> None:
        candidate = create_candidate(self.unit, "Old batch")
        record = read_yaml(candidate / "candidate.yaml")
        record["created_at"] = "2020-01-01T00:00:00Z"
        write_yaml(candidate / "candidate.yaml", record)

        status, stdout, _ = self.call(["brief", str(self.unit), "--format", "json"])
        self.assertEqual(status, 0)
        self.assertEqual([item["id"] for item in json.loads(stdout)["drift"]["stale_candidates"]], [candidate.name])
        status, stdout, _ = self.call(["brief", str(self.unit), "--format", "json", "--stale-after-days", "100000"])
        self.assertEqual(json.loads(stdout)["drift"]["stale_candidates"], [])


if __name__ == "__main__":
    unittest.main()
