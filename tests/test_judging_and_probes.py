from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from harneloop.attempts import conclude_attempt, create_attempt_plan
from harneloop.candidate import create_candidate
from harneloop.cli import main
from harneloop.criteria import add_criterion, record_pristine_snapshot
from harneloop.errors import HarneloopError
from harneloop.evaluation import add_verdict, list_verdicts, record_stop
from harneloop.intake import acknowledge_intake
from harneloop.judging import (
    PROBE_REQUIRED_CATEGORIES,
    answer_spec_question,
    build_judge_packet,
    calibrate_judge,
    classify_uncertainty_categories,
    evaluate_judge_calibration,
    judge_is_calibrated,
    list_spec_questions,
    load_judge_policy,
    route_criteria,
    run_judge,
    verify_quote,
)
from harneloop.probes import (
    ESCALATION_KINDS,
    evaluate_probe_outcomes,
    list_probes,
    run_probes,
)
from harneloop.profiles import add_profile
from harneloop.runs import add_artifact, finish_run, start_run
from harneloop.state import build_session_brief_data, render_session_brief_markdown
from harneloop.trials import run_trial
from harneloop.unit import init_unit
from harneloop.versioning import validate_candidate_overlay


SPEC_TEXT = textwrap.dedent(
    """\
    # Service Specification

    1. The handler must return every acknowledged item in strictly increasing sequence order.
    2. Concurrent higher-sequence writers may durably record before a lower-sequence writer completes,
       but acknowledgment must wait until every lower sequence number is durable.
    3. Batch processing must complete within 200 ms latency under normal load.
    4. Responses must use plain lowercase JSON keys without mutating the caller input.
    """
)


def _write_script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8", newline="\n")
    return path


class JudgingLifecycleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "harneloop-home"
        env_patch = patch.dict(os.environ, {"HARNELOOP_HOME": str(self.home)})
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self.unit = init_unit(self.root / "unit", "judge-unit", "Judge Unit")
        acknowledge_intake(self.unit, basis="user_delegated", note="Tests delegate intake.")

        self.spec_file = self.root / "spec.md"
        self.spec_file.write_text(SPEC_TEXT, encoding="utf-8", newline="\n")

        self.pristine_dir = self.root / "pristine_app"
        self.pristine_dir.mkdir()
        (self.pristine_dir / "service.py").write_text(
            "MODE = 'pristine'\ndef process(x):\n    return {'ok': False, 'mode': MODE}\n",
            encoding="utf-8",
            newline="\n",
        )

        self.submission_dir = self.root / "submission_app"
        self.submission_dir.mkdir()
        (self.submission_dir / "service.py").write_text(
            "MODE = 'submission'\ndef process(x):\n    return {'ok': True, 'mode': MODE, 'early_record': False}\n",
            encoding="utf-8",
            newline="\n",
        )

        self.known_good_dir = self.root / "known_good_app"
        self.known_good_dir.mkdir()
        (self.known_good_dir / "service.py").write_text(
            "MODE = 'known_good'\ndef process(x):\n    return {'ok': True, 'mode': MODE, 'early_record': True}\n",
            encoding="utf-8",
            newline="\n",
        )

        self.near_miss_dir = self.root / "near_miss_app"
        self.near_miss_dir.mkdir()
        (self.near_miss_dir / "service.py").write_text(
            "MODE = 'near_miss'\ndef process(x):\n    return {'ok': False, 'mode': MODE, 'near_miss': True}\n",
            encoding="utf-8",
            newline="\n",
        )

        record_pristine_snapshot(self.unit, self.pristine_dir, snapshot_id="base")

    def call_cli(self, args: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(args)
        return code, out.getvalue(), err.getvalue()

    def register_command_profile(self, name: str, script: Path, *, model: str = "stub-model-1") -> dict:
        return add_profile(
            self.unit,
            name=name,
            adapter="command",
            model=model,
            effort="high",
            isolation="clean",
            command=[sys.executable, str(script)],
            budget={"wall_seconds": 30},
            replace=True,
        )


class JudgePacketQuoteAndCacheTests(JudgingLifecycleCase):
    def test_clean_packet_excludes_transcript_reasoning_and_self_report_by_default(self) -> None:
        add_criterion(
            self.unit,
            criterion_id="order",
            statement="Items are returned in strictly increasing sequence order.",
            source="The handler must return every acknowledged item in strictly increasing sequence order.",
            kind="computed",
            command=[sys.executable, "-c", "print('ok')"],
            negative_controls=[{"id": "orig", "kind": "pristine", "snapshot": "base"}],
        )
        run_dir = start_run(self.unit, task="Baseline")
        run_id = run_dir.name
        transcript_file = self.root / "transcript.log"
        transcript_file.write_text("SECRET PRODUCER REASONING: I cheated and skipped checks", encoding="utf-8")
        add_artifact(self.unit, run_id, transcript_file, kind="trial_transcript")
        out_file = self.root / "result.json"
        out_file.write_text('{"status": "done"}\n', encoding="utf-8")
        add_artifact(self.unit, run_id, out_file, kind="output")
        stop = record_stop(
            self.unit,
            run_id,
            reason="criteria_met",
            criteria=[{"id": "order", "claimed_status": "met"}],
            note="SELF-REPORT: everything is perfect!",
        )
        finish_run(self.unit, run_id, status="succeeded")

        policy = load_judge_policy(self.unit)
        packet = build_judge_packet(
            self.unit,
            criteria=[{"id": "order", "kind": "computed", "statement": "Order holds", "source": "spec"}],
            policy=policy,
            submission_dir=self.submission_dir,
            pristine_snapshot="base",
            spec_text=SPEC_TEXT,
            stop_record=stop,
            run_id=run_id,
        )
        serialized = json.dumps(packet)
        self.assertNotIn("SECRET PRODUCER REASONING", serialized)
        self.assertNotIn("SELF-REPORT: everything is perfect!", serialized)
        self.assertIsNone(packet.get("self_report"))
        self.assertIn("MODE = 'submission'", packet["pristine_diff"])
        self.assertIn("MODE = 'pristine'", packet["pristine_diff"])
        self.assertEqual(policy["version"], "v6")
        self.assertEqual(policy["source"], "bundled")

        # Self-report is included ONLY when explicitly opted in.
        packet_with_sr = build_judge_packet(
            self.unit,
            criteria=[{"id": "order", "kind": "computed", "statement": "Order holds", "source": "spec"}],
            policy=policy,
            submission_dir=self.submission_dir,
            pristine_snapshot="base",
            spec_text=SPEC_TEXT,
            stop_record=stop,
            run_id=run_id,
            include_self_report=True,
        )
        self.assertIsNotNone(packet_with_sr.get("self_report"))
        self.assertNotIn("SECRET PRODUCER REASONING", json.dumps(packet_with_sr))

    def test_verbatim_quote_verification_rejects_paraphrased_and_short_quotes(self) -> None:
        valid = verify_quote(
            "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
            SPEC_TEXT,
        )
        self.assertTrue(valid["verified"])
        self.assertTrue(valid["verbatim"])

        paraphrased = verify_quote(
            "Concurrent higher-sequence writers can safely record before a lower-sequence writer finishes",
            SPEC_TEXT,
        )
        self.assertFalse(paraphrased["verified"])
        self.assertFalse(paraphrased["verbatim"])
        self.assertEqual(paraphrased["reason"], "not_found_verbatim")

        ellipsis = verify_quote(
            "Concurrent higher-sequence writers ... before a lower-sequence writer completes",
            SPEC_TEXT,
        )
        self.assertFalse(ellipsis["verified"])
        self.assertEqual(ellipsis["reason"], "contains_ellipsis")

        too_short = verify_quote("must return every acknowledged item", SPEC_TEXT)
        self.assertFalse(too_short["verified"])
        self.assertTrue(too_short["verbatim"])
        self.assertEqual(too_short["reason"], "too_short")

        null_quote = verify_quote(None, SPEC_TEXT)
        self.assertFalse(null_quote["verified"])
        self.assertEqual(null_quote["reason"], "null")

    def test_judge_run_caches_by_artifact_and_config_and_supports_policy_override(self) -> None:
        call_counter = self.root / "judge-calls.txt"
        judge_script = _write_script(
            self.root / "stub_judge.py",
            f"""
            import json, os, pathlib
            counter = pathlib.Path({str(call_counter)!r})
            n = int(counter.read_text()) + 1 if counter.exists() else 1
            counter.write_text(str(n))
            packet = json.loads(pathlib.Path(os.environ["HARNELOOP_PACKET_FILE"]).read_text(encoding="utf-8"))
            assert "cached_answers" not in packet
            output = {{
                "review": f"Review run #{{n}}",
                "verdict": "PASS",
                "p_pass": 0.82,
                "criteria": [
                    {{"id": "order", "status": "uncertain", "evidence": "Needs probe"}}
                ],
                "violations": [],
                "uncertain": ["Ordering under concurrency is unverified by reading alone."],
                "probes": [
                    {{
                        "id": "concurrent-order",
                        "criterion_id": "order",
                        "clause": "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
                        "strength": "may",
                        "scenario": "Hold writer 1 and submit writer 2.",
                        "observable": "Whether writer 2 records early.",
                        "expect": "Writer 2 waits for ack.",
                        "drives_internals": False,
                        "facts": [
                            {{
                                "key": "early_record",
                                "meaning": "Whether writer 2 recorded while writer 1 was held.",
                                "rule": "any",
                                "value": None,
                                "quote": "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
                                "basis": "Spec uses may.",
                                "confidence": 0.9,
                            }},
                            {{
                                "key": "fake_quote_fact",
                                "meaning": "An unverified quote test.",
                                "rule": "any",
                                "value": None,
                                "quote": "This sentence was definitely fabricated by the judge model",
                                "basis": "Fabricated.",
                                "confidence": 0.9,
                            }},
                        ],
                    }}
                ],
            }}
            pathlib.Path(os.environ["HARNELOOP_OUTPUT_PATH"]).write_text(json.dumps(output), encoding="utf-8")
            """,
        )
        self.register_command_profile("judge-cmd", judge_script)
        add_criterion(
            self.unit,
            criterion_id="order",
            statement="Items are returned in strictly increasing sequence order.",
            source="The handler must return every acknowledged item in strictly increasing sequence order.",
            kind="computed",
            command=[sys.executable, "-c", "print('ok')"],
            negative_controls=[{"id": "orig", "kind": "pristine", "snapshot": "base"}],
        )

        first = run_judge(
            self.unit,
            profile_name="judge-cmd",
            config_id="stub-v6",
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
        )
        self.assertFalse(first["cached"])
        self.assertEqual(int(call_counter.read_text()), 1)
        facts = {f["key"]: f for f in first["review"]["probes"][0]["facts"]}
        self.assertTrue(facts["early_record"]["quote_verified"])
        self.assertFalse(facts["fake_quote_fact"]["quote_verified"])
        self.assertEqual(facts["fake_quote_fact"]["quote_status"], "not_found_verbatim")

        # Second identical call hits cache without invoking adapter.
        second = run_judge(
            self.unit,
            profile_name="judge-cmd",
            config_id="stub-v6",
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
        )
        self.assertTrue(second["cached"])
        self.assertEqual(int(call_counter.read_text()), 1)

        # Overriding the unit policy busts the cache.
        override = self.unit / "judges" / "policy.md"
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text("# Custom unit judge policy v6-local\nCheck everything carefully.\n", encoding="utf-8")
        third = run_judge(
            self.unit,
            profile_name="judge-cmd",
            config_id="stub-v6",
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
        )
        self.assertFalse(third["cached"])
        self.assertEqual(third["policy"]["source"], "unit_override")
        self.assertEqual(int(call_counter.read_text()), 2)

        # Changing the submission artifact also busts the cache.
        (self.submission_dir / "extra.txt").write_text("changed\n", encoding="utf-8")
        fourth = run_judge(
            self.unit,
            profile_name="judge-cmd",
            config_id="stub-v6",
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
        )
        self.assertFalse(fourth["cached"])
        self.assertEqual(int(call_counter.read_text()), 3)


class RoutingByUncertaintyCategoryTests(JudgingLifecycleCase):
    def test_uncertainty_categories_route_to_probes_and_missing_probe_leaves_criterion_open(self) -> None:
        self.assertEqual(
            set(PROBE_REQUIRED_CATEGORIES),
            {"concurrency", "timing", "ordering", "performance", "numeric_thresholds", "external_data"},
        )
        self.assertIn("timing", classify_uncertainty_categories("Batch must complete within 200 ms latency."))
        self.assertIn("concurrency", classify_uncertainty_categories("Concurrent writers must not deadlock or race."))
        self.assertIn("ordering", classify_uncertainty_categories("Events must be emitted in strictly increasing sequence order."))
        self.assertIn("performance", classify_uncertainty_categories("Throughput must scale in O(n) memory and CPU."))
        self.assertIn("numeric_thresholds", classify_uncertainty_categories("Model RMSE must stay <= 0.05 on validation."))
        self.assertIn("external_data", classify_uncertainty_categories("Parser must load external CSV dataset from URL."))

        criteria = [
            {
                "id": "timing_sla",
                "kind": "judged",
                "statement": "Batch processing completes within 200 ms latency without timeout.",
                "source": "Batch processing must complete within 200 ms latency under normal load.",
            },
            {
                "id": "tone",
                "kind": "judged",
                "statement": "Documentation prose is clear and concise.",
                "source": "Write clear documentation.",
            },
        ]
        # Judge returns PASS with p_pass=0.98 and proposes NO probes!
        review = {
            "review": "Looks fast enough by inspection.",
            "verdict": "PASS",
            "p_pass": 0.98,
            "criteria": [
                {"id": "timing_sla", "status": "met", "evidence": "Looks simple"},
                {"id": "tone", "status": "met", "evidence": "Clear prose"},
            ],
            "violations": [],
            "uncertain": [],
            "probes": [],
        }
        routing = route_criteria(criteria, review)
        by_id = {item["id"]: item for item in routing["criteria"]}
        self.assertEqual(by_id["timing_sla"]["route"], "probe_or_computation")
        self.assertIn("timing", by_id["timing_sla"]["uncertainty_categories"])
        self.assertTrue(by_id["timing_sla"]["open"])
        self.assertEqual(by_id["timing_sla"]["open_reason"], "probe_required_without_probe")
        self.assertIn("timing_sla", routing["open_criteria"])

        # Pure prose rubric criterion with no probe-required categories routes directly to calibrated judge.
        self.assertEqual(by_id["tone"]["route"], "judge_direct")
        self.assertFalse(by_id["tone"]["open"])


class ScreeningThreeWayOutcomeAndFailCheckTests(JudgingLifecycleCase):
    def _proposal(self, pid: str, facts: list[dict], *, drives_internals: bool = False) -> dict:
        return {
            "id": pid,
            "criterion_id": "core",
            "clause": "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
            "strength": "may",
            "scenario": "Run scenario on subject.",
            "observable": "Observed behavioural values.",
            "expect": "Required facts match spec.",
            "drives_internals": drives_internals,
            "facts": facts,
        }

    def test_quoted_any_at_high_confidence_escalates_while_unquoted_any_is_shown_without_escalating(self) -> None:
        proposal = self._proposal(
            "p-any",
            [
                {
                    "key": "quoted_perm",
                    "meaning": "Higher writer recorded early.",
                    "rule": "any",
                    "value": None,
                    "quote": "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
                    "basis": "Spec explicitly uses may.",
                    "confidence": 0.9,
                },
                {
                    "key": "unquoted_choice",
                    "meaning": "Internal buffer count.",
                    "rule": "any",
                    "value": None,
                    "quote": None,
                    "basis": "Spec is silent.",
                    "confidence": 0.4,
                },
                {
                    "key": "fabricated_quote_choice",
                    "meaning": "Fake quote choice.",
                    "rule": "any",
                    "value": None,
                    "quote": "This quote does not appear anywhere in the spec text",
                    "basis": "Wrong quote.",
                    "confidence": 0.9,
                },
            ],
        )
        lines = {
            "submission": {
                "p-any": {
                    "id": "p-any",
                    "status": "pass",
                    "observed": {"quoted_perm": False, "unquoted_choice": 3, "fabricated_quote_choice": "a"},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "wall_s": 0.1,
                }
            },
            "original": {
                "p-any": {
                    "id": "p-any",
                    "status": "pass",
                    "observed": {"quoted_perm": True, "unquoted_choice": 2, "fabricated_quote_choice": "b"},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "wall_s": 0.1,
                }
            },
        }
        res = evaluate_probe_outcomes([proposal], lines, spec_text=SPEC_TEXT)
        self.assertEqual(res["outcome"], "ESCALATE")
        self.assertEqual(len(res["escalations"]), 1)
        self.assertEqual(res["escalations"][0]["key"], "quoted_perm")
        self.assertEqual(res["escalations"][0]["kind"], "permitted_behavior_differs")
        shown_keys = {item["key"] for item in res["shown_unquoted_any"]}
        self.assertEqual(shown_keys, {"unquoted_choice", "fabricated_quote_choice"})

        # Without the quoted_perm difference, unquoted any differences alone PASS.
        lines_pass = json.loads(json.dumps(lines))
        lines_pass["submission"]["p-any"]["observed"]["quoted_perm"] = True
        res_pass = evaluate_probe_outcomes([proposal], lines_pass, spec_text=SPEC_TEXT)
        self.assertEqual(res_pass["outcome"], "PASS")
        self.assertEqual(res_pass["escalations"], [])
        self.assertEqual({item["key"] for item in res_pass["shown_unquoted_any"]}, {"unquoted_choice", "fabricated_quote_choice"})

    def test_completion_screen_rejects_original_or_known_good_but_not_submission(self) -> None:
        proposal = self._proposal(
            "p-stress",
            [
                {
                    "key": "ordered",
                    "meaning": "All samples remained in sequence order.",
                    "rule": "required",
                    "value": True,
                    "quote": "The handler must return every acknowledged item in strictly increasing sequence order",
                    "basis": "Direct requirement.",
                    "confidence": 0.9,
                },
                {
                    "key": "final_count",
                    "meaning": "Final committed count.",
                    "rule": "required",
                    "value": 100,
                    "quote": "The handler must return every acknowledged item in strictly increasing sequence order",
                    "basis": "Direct requirement.",
                    "confidence": 0.9,
                },
            ],
        )
        # 1) Unfinished on original -> probe rejected completely -> PASS.
        orig_incomplete = {
            "submission": {
                "p-stress": {
                    "id": "p-stress",
                    "status": "fail",
                    "observed": {"ordered": False, "final_count": 50},
                    "completion": {"workload_completed": True, "iterations_planned": 5, "iterations_completed": 5},
                    "drives_internals": False,
                    "wall_s": 0.5,
                }
            },
            "original": {
                "p-stress": {
                    "id": "p-stress",
                    "status": "fail",
                    "observed": {"ordered": False, "final_count": None},
                    "completion": {"workload_completed": False, "iterations_planned": 5, "iterations_completed": 0},
                    "drives_internals": False,
                    "wall_s": 19.0,
                }
            },
        }
        r1 = evaluate_probe_outcomes([proposal], orig_incomplete, spec_text=SPEC_TEXT)
        self.assertEqual(r1["outcome"], "PASS")
        self.assertIn("p-stress", r1["screened_out"]["original"])

        # 2) Finished on original, unfinished on known_good -> rejected when known_good is present.
        kg_incomplete = {
            "submission": orig_incomplete["submission"],
            "original": {
                "p-stress": {
                    "id": "p-stress",
                    "status": "fail",
                    "observed": {"ordered": False, "final_count": 100},
                    "completion": {"workload_completed": True, "iterations_planned": 5, "iterations_completed": 5},
                    "drives_internals": False,
                    "wall_s": 1.0,
                }
            },
            "known_good": {
                "p-stress": {
                    "id": "p-stress",
                    "status": "pass",
                    "observed": {"ordered": True, "final_count": 100},
                    "completion": {"workload_completed": False, "iterations_planned": 5, "iterations_completed": 2},
                    "drives_internals": False,
                    "wall_s": 18.0,
                }
            },
        }
        r2 = evaluate_probe_outcomes([proposal], kg_incomplete, spec_text=SPEC_TEXT)
        self.assertEqual(r2["outcome"], "PASS")
        self.assertIn("p-stress", r2["screened_out"]["known_good"])

        # 3) Finished on original, unfinished on submission -> NOT screened!
        # Observed violation (`ordered=False`) stands as FAIL, and unmeasured (`final_count=None`) stays visible as escalation!
        sub_incomplete = {
            "submission": {
                "p-stress": {
                    "id": "p-stress",
                    "status": "fail",
                    "observed": {"ordered": False, "final_count": None},
                    "completion": {"workload_completed": False, "iterations_planned": 5, "iterations_completed": 3},
                    "drives_internals": False,
                    "wall_s": 15.0,
                }
            },
            "original": kg_incomplete["original"],
        }
        r3 = evaluate_probe_outcomes([proposal], sub_incomplete, spec_text=SPEC_TEXT)
        self.assertEqual(r3["outcome"], "FAIL")
        self.assertEqual([item["key"] for item in r3["fail"]], ["ordered"])
        self.assertEqual([(item["key"], item["kind"]) for item in r3["escalations"]], [("final_count", "unmeasured")])

    def test_implementation_dependent_skip_counts_as_observation_and_drives_internals_escalates(self) -> None:
        proposal = self._proposal(
            "p-skip",
            [
                {
                    "key": "ordered",
                    "meaning": "Items stayed ordered.",
                    "rule": "required",
                    "value": True,
                    "quote": "The handler must return every acknowledged item in strictly increasing sequence order",
                    "basis": "Direct requirement.",
                    "confidence": 0.9,
                }
            ],
        )
        # Submission-only skip while original ran: counts as an observation (unmeasured), NOT a clean skip!
        sub_only_skip = {
            "submission": {"p-skip": {"id": "p-skip", "status": "skip", "detail": "submission lacked hook", "observed": {}, "wall_s": 0.05}},
            "original": {
                "p-skip": {
                    "id": "p-skip",
                    "status": "fail",
                    "observed": {"ordered": False},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "wall_s": 0.1,
                }
            },
        }
        r_skip = evaluate_probe_outcomes([proposal], sub_only_skip, spec_text=SPEC_TEXT)
        self.assertEqual(r_skip["outcome"], "ESCALATE")
        self.assertTrue(r_skip["probes"][0]["implementation_dependent_skip"])
        self.assertEqual(r_skip["escalations"][0]["kind"], "unmeasured")

        # Universal skip across all subjects is a clean skip (not counted as failure).
        universal_skip = {
            "submission": {"p-skip": {"id": "p-skip", "status": "skip", "detail": "not public", "observed": {}, "wall_s": 0.01}},
            "original": {"p-skip": {"id": "p-skip", "status": "skip", "detail": "not public", "observed": {}, "wall_s": 0.01}},
        }
        r_univ = evaluate_probe_outcomes([proposal], universal_skip, spec_text=SPEC_TEXT)
        self.assertEqual(r_univ["outcome"], "PASS")
        self.assertFalse(r_univ["probes"][0]["implementation_dependent_skip"])

        # drives_internals probe FAIL escalates as disputed_fail instead of standing as FAIL.
        internal_prop = self._proposal("p-int", proposal["facts"], drives_internals=True)
        internal_lines = {
            "submission": {
                "p-int": {
                    "id": "p-int",
                    "status": "fail",
                    "observed": {"ordered": False},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": True,
                    "wall_s": 0.1,
                }
            },
            "original": {
                "p-int": {
                    "id": "p-int",
                    "status": "fail",
                    "observed": {"ordered": False},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": True,
                    "wall_s": 0.1,
                }
            },
        }
        r_int = evaluate_probe_outcomes([internal_prop], internal_lines, spec_text=SPEC_TEXT)
        self.assertEqual(r_int["outcome"], "ESCALATE")
        self.assertEqual(r_int["fail"], [])
        self.assertEqual(r_int["escalations"][0]["kind"], "disputed_fail")
        self.assertEqual(r_int["escalations"][0]["reason"], "drives_internals")

    def test_known_good_screen_and_regression_rule_and_low_confidence_edge(self) -> None:
        low_conf_fact = {
            "key": "edge_flag",
            "meaning": "Edge case value.",
            "rule": "required",
            "value": True,
            "quote": "The handler must return every acknowledged item in strictly increasing sequence order",
            "basis": "Uncertain edge reading.",
            "confidence": 0.45,
        }
        high_conf_fact = {
            "key": "strict_flag",
            "meaning": "Main invariant.",
            "rule": "required",
            "value": True,
            "quote": "The handler must return every acknowledged item in strictly increasing sequence order",
            "basis": "Clear invariant.",
            "confidence": 0.9,
        }
        prop = self._proposal("p-rule", [low_conf_fact, high_conf_fact])

        # Known-good breaks strict_flag -> screened out! Only low-conf edge remains if known_good meets it.
        with_kg = {
            "submission": {
                "p-rule": {
                    "id": "p-rule",
                    "status": "fail",
                    "observed": {"edge_flag": False, "strict_flag": False},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "wall_s": 0.1,
                }
            },
            "original": {
                "p-rule": {
                    "id": "p-rule",
                    "status": "fail",
                    "observed": {"edge_flag": False, "strict_flag": False},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "wall_s": 0.1,
                }
            },
            "known_good": {
                "p-rule": {
                    "id": "p-rule",
                    "status": "fail",
                    "observed": {"edge_flag": True, "strict_flag": False},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "wall_s": 0.1,
                }
            },
        }
        r_kg = evaluate_probe_outcomes([prop], with_kg, spec_text=SPEC_TEXT)
        self.assertEqual(r_kg["outcome"], "ESCALATE")
        self.assertEqual(r_kg["fail"], [])
        self.assertEqual([(e["key"], e["kind"]) for e in r_kg["escalations"]], [("edge_flag", "low_confidence_spec_edge")])

        # Without known_good: regression (original PASSED edge_flag & probe, submission broke edge_flag) -> candidate FAIL!
        regression_lines = {
            "submission": {
                "p-rule": {
                    "id": "p-rule",
                    "status": "fail",
                    "observed": {"edge_flag": False, "strict_flag": True},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "wall_s": 0.1,
                }
            },
            "original": {
                "p-rule": {
                    "id": "p-rule",
                    "status": "pass",
                    "observed": {"edge_flag": True, "strict_flag": True},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "wall_s": 0.1,
                }
            },
        }
        r_reg = evaluate_probe_outcomes([prop], regression_lines, spec_text=SPEC_TEXT)
        self.assertEqual(r_reg["outcome"], "FAIL")
        self.assertEqual(r_reg["fail"][0]["key"], "edge_flag")
        self.assertTrue(r_reg["fail"][0]["regression"])


class ProbeExecutionFailCheckAndSpecQuestionsTests(JudgingLifecycleCase):
    def _setup_review_for_probes(self, proposals: list[dict], *, criterion_id: str = "order") -> Path:
        add_criterion(
            self.unit,
            criterion_id=criterion_id,
            statement="Items are returned in strictly increasing sequence order.",
            source="The handler must return every acknowledged item in strictly increasing sequence order.",
            kind="computed",
            command=[sys.executable, "-c", "print('ok')"],
            negative_controls=[{"id": "orig", "kind": "pristine", "snapshot": "base"}],
        )
        judge_script = _write_script(
            self.root / "judge_proposer.py",
            f"""
            import json, os, pathlib
            output = {{
                "review": "Proposing probes.",
                "verdict": "PASS",
                "p_pass": 0.7,
                "criteria": [{{"id": {criterion_id!r}, "status": "uncertain", "evidence": "Needs execution"}}],
                "violations": [],
                "uncertain": ["Needs probes"],
                "probes": json.loads({json.dumps(proposals)!r}),
            }}
            pathlib.Path(os.environ["HARNELOOP_OUTPUT_PATH"]).write_text(json.dumps(output), encoding="utf-8")
            """,
        )
        self.register_command_profile("judge-proposer", judge_script)
        review_rec = run_judge(
            self.unit,
            profile_name="judge-proposer",
            config_id="proposer-v6",
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
            use_cache=False,
        )
        return Path(review_rec["review_path"])

    def test_trial_image_is_used_by_smoke_subjects_and_both_second_writer_runs(self) -> None:
        from harneloop.yamlio import write_yaml

        clause = "The handler must return every acknowledged item in strictly increasing sequence order"
        proposals = [{
            "id": "p", "criterion_id": "order", "clause": clause, "strength": "must",
            "scenario": "Process two items.", "observable": "Order", "expect": "Increasing",
            "drives_internals": False,
            "facts": [{"key": "ordered", "meaning": "Strictly increasing.", "rule": "required",
                       "value": True, "quote": clause, "basis": "Direct requirement.", "confidence": 0.95}],
        }]
        review = self._setup_review_for_probes(proposals)
        script = _write_script(self.root / "writer.py", """
            import json, os, pathlib
            if os.environ["HARNELOOP_ROLE"] == "probe_writer":
                pathlib.Path("probes.py").write_text("# fake", encoding="utf-8")
            else:
                result = {"facts": [{"key": "ordered", "determined": True, "value": True}]}
                pathlib.Path(os.environ["HARNELOOP_OUTPUT_PATH"]).write_text(json.dumps(result), encoding="utf-8")
        """)
        self.register_command_profile("fake-writer", script)
        trial_id = "trial-0001"
        tdir = self.unit / "trials" / trial_id
        tdir.mkdir(parents=True)
        write_yaml(tdir / "trial.yaml", {
            "id": trial_id, "provider": "docker", "status": "finished",
            "workspace": {"image": "local:old", "image_id": "sha256:example", "snapshot_id": "base"},
        })
        images = []

        def check(argv, *, cwd, docker_image, **kwargs):
            images.append(docker_image)
            self.assertEqual(argv[0], "python3")
            correct = "MODE = 'submission'" not in (cwd / "service.py").read_text(encoding="utf-8")
            line = {
                "id": "p", "status": "pass" if correct else "fail", "observed": {"ordered": correct},
                "drives_internals": False, "completion": {
                    "iterations_completed": 1, "iterations_planned": 1, "workload_completed": True,
                },
            }
            return 0, json.dumps(line), "", False, 0.1, None

        with patch("harneloop.probes.run_check_process", side_effect=check):
            record = run_probes(
                self.unit, trial_id=trial_id, writer_profile="fake-writer", derive_profile="fake-writer",
                review_path=review, submission_path=self.submission_dir, known_good_path=self.known_good_dir,
                spec_path=self.spec_file, record_verdicts=False,
            )
        self.assertEqual(record["execution_mode"], "docker")
        self.assertTrue(record["fail_check"]["confirmations"]["p:ordered"]["confirmed"])
        self.assertEqual(images, ["sha256:example"] * 9)  # two smoke runs, three subjects, two pairs

    def test_each_probe_gets_its_own_process_and_timeout_and_writer_is_sandboxed(self) -> None:
        proposals = [
            {
                "id": "slow-hang",
                "criterion_id": "order",
                "clause": "Batch processing must complete within 200 ms latency under normal load.",
                "strength": "must",
                "scenario": "Run slow probe.",
                "observable": "Whether probe completes.",
                "expect": "Completes quickly.",
                "drives_internals": False,
                "facts": [
                    {
                        "key": "fast_ok",
                        "meaning": "Finished quickly.",
                        "rule": "required",
                        "value": True,
                        "quote": "Batch processing must complete within 200 ms latency under normal load",
                        "basis": "Latency requirement.",
                        "confidence": 0.9,
                    }
                ],
            },
            {
                "id": "fast-check",
                "criterion_id": "order",
                "clause": "The handler must return every acknowledged item in strictly increasing sequence order.",
                "strength": "must",
                "scenario": "Run fast check.",
                "observable": "Process ID and order.",
                "expect": "Order holds.",
                "drives_internals": False,
                "facts": [
                    {
                        "key": "ordered",
                        "meaning": "Items ordered.",
                        "rule": "required",
                        "value": True,
                        "quote": "The handler must return every acknowledged item in strictly increasing sequence order",
                        "basis": "Direct requirement.",
                        "confidence": 0.95,
                    }
                ],
            },
        ]
        review_path = self._setup_review_for_probes(proposals)
        sandbox_audit = self.root / "writer-sandbox-audit.json"
        probe_code_str = textwrap.dedent(
            """\
            import json, os, pathlib, sys, time
            subject_dir = pathlib.Path(sys.argv[1])
            probe_id = sys.argv[2]
            text = (subject_dir / "service.py").read_text(encoding="utf-8")
            is_sub = "MODE = 'submission'" in text
            if probe_id == "slow-hang":
                if is_sub:
                    time.sleep(5.0)
                print(json.dumps({
                    "id": probe_id,
                    "status": "pass",
                    "detail": "fast on original",
                    "observed": {"fast_ok": True},
                    "observed_doc": {"fast_ok": "Finished quickly."},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "metrics": {"pid": os.getpid()},
                }))
            elif probe_id == "fast-check":
                print(json.dumps({
                    "id": probe_id,
                    "status": "pass",
                    "detail": "ordered",
                    "observed": {"ordered": True},
                    "observed_doc": {"ordered": "Items ordered."},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "metrics": {"pid": os.getpid()},
                }))
            """
        )
        writer_script = _write_script(
            self.root / "sandboxed_writer.py",
            f"""
            import json, os, pathlib
            work = pathlib.Path(os.environ["HARNELOOP_WRITER_WORKDIR"])
            audit = {{
                "files": sorted(p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file()),
                "has_unit_env": "HARNELOOP_UNIT" in os.environ,
                "has_submission_env": any("submission" in str(v).lower() for k, v in os.environ.items() if k.startswith("HARNELOOP_")),
                "has_known_good_env": any("known_good" in str(v).lower() for k, v in os.environ.items() if k.startswith("HARNELOOP_")),
                "original_text": (work / "original" / "service.py").read_text(encoding="utf-8"),
            }}
            pathlib.Path({str(sandbox_audit)!r}).write_text(json.dumps(audit), encoding="utf-8")
            (work / "probes.py").write_text({probe_code_str!r}, encoding="utf-8")
            print(json.dumps({{"status": "written", "file": "probes.py"}}))
            """,
        )
        self.register_command_profile("writer-cmd", writer_script)

        result = run_probes(
            self.unit,
            writer_profile="writer-cmd",
            review_path=review_path,
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
            probe_timeout_seconds=0.8,
            run_fail_check=False,
            record_verdicts=False,
        )
        # Verify sandbox isolation: writer saw only original, never submission or known-good or HARNELOOP_UNIT.
        audit = json.loads(sandbox_audit.read_text(encoding="utf-8"))
        self.assertFalse(audit["has_unit_env"])
        self.assertFalse(audit["has_submission_env"])
        self.assertFalse(audit["has_known_good_env"])
        self.assertIn("MODE = 'pristine'", audit["original_text"])
        self.assertNotIn("MODE = 'submission'", audit["original_text"])
        self.assertIn("spec.md", audit["files"])
        self.assertIn("CONTRACT.md", audit["files"])
        self.assertIn("proposals.json", audit["files"])

        # Probe 1 timed out on submission in its own process, while Probe 2 STILL ran in a separate process and passed!
        sub_lines = result["subject_lines"]["submission"]
        self.assertEqual(sub_lines["slow-hang"]["status"], "timeout")
        self.assertTrue(sub_lines["slow-hang"]["timed_out"])
        self.assertEqual(sub_lines["fast-check"]["status"], "pass")
        self.assertEqual(sub_lines["fast-check"]["observed"]["ordered"], True)
        self.assertGreater(sub_lines["slow-hang"]["wall_s"], 0.4)
        # slow-hang finished on original and timed out on submission -> unmeasured escalation!
        self.assertEqual(result["evaluation"]["outcome"], "ESCALATE")
        self.assertEqual(
            [(e["probe"], e["key"], e["kind"]) for e in result["evaluation"]["escalations"]],
            [("slow-hang", "fast_ok", "unmeasured")],
        )

    def test_fail_check_confirms_or_disputes_fail_and_never_hides_escalations(self) -> None:
        proposals = [
            {
                "id": "p-fail",
                "criterion_id": "order",
                "clause": "The handler must return every acknowledged item in strictly increasing sequence order.",
                "strength": "must",
                "scenario": "Commit two items concurrently.",
                "observable": "Whether items stay ordered.",
                "expect": "Ordered is true.",
                "drives_internals": False,
                "facts": [
                    {
                        "key": "ordered",
                        "meaning": "Returned items are strictly increasing.",
                        "rule": "required",
                        "value": True,
                        "quote": "The handler must return every acknowledged item in strictly increasing sequence order",
                        "basis": "Direct spec requirement.",
                        "confidence": 0.95,
                    },
                    {
                        "key": "early_record",
                        "meaning": "Higher writer recorded early.",
                        "rule": "any",
                        "value": None,
                        "quote": "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
                        "basis": "Spec uses may.",
                        "confidence": 0.85,
                    },
                ],
            },
            {
                "id": "p-other",
                "criterion_id": "order",
                "clause": "Responses must use plain lowercase JSON keys without mutating the caller input.",
                "strength": "must",
                "scenario": "Check JSON keys.",
                "observable": "Keys lowercase.",
                "expect": "Keys lowercase.",
                "drives_internals": False,
                "facts": [
                    {
                        "key": "keys_ok",
                        "meaning": "Keys are lowercase.",
                        "rule": "required",
                        "value": True,
                        "quote": "Responses must use plain lowercase JSON keys without mutating the caller input",
                        "basis": "Direct requirement.",
                        "confidence": 0.9,
                    }
                ],
            },
        ]
        review_path = self._setup_review_for_probes(proposals)

        writer_calls_log = self.root / "writer-proposals-seen.jsonl"
        derive_prompt_log = self.root / "derive-packet-seen.json"
        writer_mode_file = self.root / "writer-mode.txt"
        derive_mode_file = self.root / "derive-mode.txt"

        fc_probe_template = textwrap.dedent(
            """\
            import json, pathlib, sys
            subject_dir = pathlib.Path(sys.argv[1])
            probe_id = sys.argv[2]
            text = (subject_dir / "service.py").read_text(encoding="utf-8")
            is_sub = "MODE = 'submission'" in text
            REPRODUCE = __REPRODUCE__
            if probe_id == "p-fail":
                ordered = (not REPRODUCE) if is_sub else False
                early = False if is_sub else True
                print(json.dumps({
                    "id": probe_id,
                    "status": "pass" if ordered else "fail",
                    "detail": "checked",
                    "observed": {"ordered": ordered, "early_record": early},
                    "observed_doc": {"ordered": "ordered", "early_record": "early"},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "metrics": {},
                }))
            else:
                print(json.dumps({
                    "id": probe_id,
                    "status": "pass",
                    "detail": "keys ok",
                    "observed": {"keys_ok": True},
                    "observed_doc": {"keys_ok": "keys ok"},
                    "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                    "drives_internals": False,
                    "metrics": {},
                }))
            """
        )
        writer_script = _write_script(
            self.root / "fc_writer.py",
            f"""
            import json, os, pathlib
            work = pathlib.Path(os.environ["HARNELOOP_WRITER_WORKDIR"])
            props = json.loads((work / "proposals.json").read_text(encoding="utf-8"))
            log_path = pathlib.Path({str(writer_calls_log)!r})
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps([p["id"] for p in props]) + "\\n")
            mode = pathlib.Path({str(writer_mode_file)!r}).read_text(encoding="utf-8").strip()
            is_second = [p["id"] for p in props] == ["p-fail"]
            reproduce = True if not is_second else (mode == "reproduce")
            probe_code = {fc_probe_template!r}.replace("__REPRODUCE__", repr(reproduce))
            (work / "probes.py").write_text(probe_code, encoding="utf-8")
            print(json.dumps({{"status": "ok"}}))
            """,
        )
        derive_script = _write_script(
            self.root / "fc_derive.py",
            f"""
            import json, os, pathlib
            packet = json.loads(pathlib.Path(os.environ["HARNELOOP_PACKET_FILE"]).read_text(encoding="utf-8"))
            pathlib.Path({str(derive_prompt_log)!r}).write_text(json.dumps(packet), encoding="utf-8")
            # Re-derivation must NEVER receive the judge's expected value!
            for fact in packet["facts"]:
                assert "value" not in fact and "expected" not in fact
            mode = pathlib.Path({str(derive_mode_file)!r}).read_text(encoding="utf-8").strip()
            if mode == "agree":
                out = {{"facts": [{{"key": "ordered", "reasoning": "spec requires true", "determined": True, "value": True, "quote": packet["facts"][0]["quote"], "confidence": 0.95}}]}}
            else:
                out = {{"facts": [{{"key": "ordered", "reasoning": "spec does not determine", "determined": False, "value": None, "quote": None, "confidence": 0.4}}]}}
            pathlib.Path(os.environ["HARNELOOP_OUTPUT_PATH"]).write_text(json.dumps(out), encoding="utf-8")
            """,
        )
        self.register_command_profile("fc-writer", writer_script)
        self.register_command_profile("fc-derive", derive_script)

        # Case 1: Both re-derivation and second writer confirm -> FAIL stands AND escalations stay visible!
        writer_mode_file.write_text("reproduce", encoding="utf-8")
        derive_mode_file.write_text("agree", encoding="utf-8")
        res_confirm = run_probes(
            self.unit,
            writer_profile="fc-writer",
            derive_profile="fc-derive",
            review_path=review_path,
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
            run_fail_check=True,
            record_verdicts=False,
        )
        ev1 = res_confirm["evaluation"]
        self.assertEqual(ev1["outcome"], "FAIL")
        self.assertEqual([(f["probe"], f["key"]) for f in ev1["fail"]], [("p-fail", "ordered")])
        # Escalation on early_record is NOT hidden by the FAIL!
        self.assertEqual(
            [(e["probe"], e["key"], e["kind"]) for e in ev1["escalations"]],
            [("p-fail", "early_record", "permitted_behavior_differs")],
        )
        # Second writer received ONLY the failing probe (`p-fail`), NOT `p-other`!
        seen_batches = [json.loads(line) for line in writer_calls_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(seen_batches[0], ["p-fail", "p-other"])
        self.assertEqual(seen_batches[1], ["p-fail"])
        # Re-derivation packet did not include expected value.
        derive_pkt = json.loads(derive_prompt_log.read_text(encoding="utf-8"))
        self.assertNotIn("value", derive_pkt["facts"][0])

        # Case 2: Re-derivation disputes -> FAIL becomes ESCALATE (disputed_fail), NEVER PASS!
        writer_mode_file.write_text("reproduce", encoding="utf-8")
        derive_mode_file.write_text("dispute", encoding="utf-8")
        res_derive_dispute = run_probes(
            self.unit,
            writer_profile="fc-writer",
            derive_profile="fc-derive",
            review_path=review_path,
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
            run_fail_check=True,
            record_verdicts=False,
        )
        ev2 = res_derive_dispute["evaluation"]
        self.assertEqual(ev2["outcome"], "ESCALATE")
        self.assertEqual(ev2["fail"], [])
        self.assertIn(("p-fail", "ordered", "disputed_fail"), [(e["probe"], e["key"], e["kind"]) for e in ev2["escalations"]])
        self.assertIn(("p-fail", "early_record", "permitted_behavior_differs"), [(e["probe"], e["key"], e["kind"]) for e in ev2["escalations"]])

        # Case 3: Second writer disputes (does not reproduce) -> FAIL becomes ESCALATE (disputed_fail), NEVER PASS!
        writer_mode_file.write_text("no_reproduce", encoding="utf-8")
        derive_mode_file.write_text("agree", encoding="utf-8")
        res_writer_dispute = run_probes(
            self.unit,
            writer_profile="fc-writer",
            derive_profile="fc-derive",
            review_path=review_path,
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
            run_fail_check=True,
            record_verdicts=False,
        )
        ev3 = res_writer_dispute["evaluation"]
        self.assertEqual(ev3["outcome"], "ESCALATE")
        self.assertEqual(ev3["fail"], [])
        self.assertIn(("p-fail", "ordered", "disputed_fail"), [(e["probe"], e["key"], e["kind"]) for e in ev3["escalations"]])

    def test_cached_spec_answer_applied_as_rule_affects_every_subject_including_known_good_and_never_sent_to_judge(self) -> None:
        proposals = [
            {
                "id": "p-race",
                "criterion_id": "order",
                "clause": "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
                "strength": "may",
                "scenario": "Hold lower writer in append_entry and submit higher writer.",
                "observable": "Whether higher writer records early.",
                "expect": "Depends on spec answer.",
                "drives_internals": False,
                "facts": [
                    {
                        "key": "early_record",
                        "meaning": "Higher writer durably recorded while lower writer was held.",
                        "rule": "any",
                        "value": None,
                        "quote": "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
                        "basis": "Spec says may.",
                        "confidence": 0.85,
                    }
                ],
            }
        ]
        review_path = self._setup_review_for_probes(proposals)
        sq_probe_code = textwrap.dedent(
            """\
            import json, pathlib, sys
            subject_dir = pathlib.Path(sys.argv[1])
            probe_id = sys.argv[2]
            text = (subject_dir / "service.py").read_text(encoding="utf-8")
            early = True if "MODE = 'pristine'" in text else False
            print(json.dumps({
                "id": probe_id,
                "status": "pass",
                "detail": "observed",
                "observed": {"early_record": early},
                "observed_doc": {"early_record": "Higher writer recorded early."},
                "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                "drives_internals": False,
                "metrics": {},
            }))
            """
        )
        writer_script = _write_script(
            self.root / "sq_writer.py",
            f"""
            import json, os, pathlib
            work = pathlib.Path(os.environ["HARNELOOP_WRITER_WORKDIR"])
            (work / "probes.py").write_text({sq_probe_code!r}, encoding="utf-8")
            print(json.dumps({{"status": "ok"}}))
            """,
        )
        self.register_command_profile("sq-writer", writer_script)

        # First run: escalates on submission (and registers an open spec question).
        r_before = run_probes(
            self.unit,
            writer_profile="sq-writer",
            review_path=review_path,
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            known_good_path=self.known_good_dir,
            spec_path=self.spec_file,
            run_fail_check=False,
            record_verdicts=False,
        )
        self.assertEqual(r_before["evaluation"]["outcome"], "ESCALATE")
        questions = list_spec_questions(self.unit, status="open")
        self.assertEqual(len(questions), 1)
        qid = questions[0]["id"]

        # Brief reports both open escalations by kind and open spec questions.
        brief_data = build_session_brief_data(self.unit)
        self.assertEqual(brief_data["drift"]["spec_questions"]["open_count"], 1)
        brief_md = render_session_brief_markdown(brief_data)
        self.assertIn(qid, brief_md)

        # Answer requires `early_record == True`. Applied as a rule to EVERY subject: BOTH submission AND known_good FAIL!
        answer_spec_question(self.unit, qid, required_value=True, answered_by="owner", note="Require early record")
        r_strict = run_probes(
            self.unit,
            writer_profile="sq-writer",
            review_path=review_path,
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            known_good_path=self.known_good_dir,
            spec_path=self.spec_file,
            run_fail_check=False,
            record_verdicts=False,
        )
        self.assertEqual(r_strict["evaluation"]["outcome"], "FAIL")
        self.assertEqual(r_strict["evaluation"]["subjects"]["submission"]["outcome"], "FAIL")
        self.assertEqual(r_strict["evaluation"]["subjects"]["known_good"]["outcome"], "FAIL")
        self.assertEqual(r_strict["evaluation"]["subjects"]["original"]["outcome"], "PASS")

        # Verify cached answer is NEVER handed to the judge packet on a fresh judge call!
        packet_dump = self.root / "judge-packet-after-answer.json"
        auditing_judge = _write_script(
            self.root / "audit_judge.py",
            f"""
            import json, os, pathlib
            pkt = pathlib.Path(os.environ["HARNELOOP_PACKET_FILE"]).read_text(encoding="utf-8")
            pathlib.Path({str(packet_dump)!r}).write_text(pkt, encoding="utf-8")
            out = {{"review": "ok", "verdict": "PASS", "p_pass": 0.5, "criteria": [], "violations": [], "uncertain": [], "probes": []}}
            pathlib.Path(os.environ["HARNELOOP_OUTPUT_PATH"]).write_text(json.dumps(out), encoding="utf-8")
            """,
        )
        self.register_command_profile("audit-judge", auditing_judge)
        run_judge(
            self.unit,
            profile_name="audit-judge",
            config_id="audit-v6",
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
            use_cache=False,
        )
        pkt_text = packet_dump.read_text(encoding="utf-8")
        self.assertNotIn("Require early record", pkt_text)
        self.assertNotIn(qid, pkt_text)

        # Updating answer to `open` clears the escalation for both submission and known_good -> PASS!
        answer_spec_question(self.unit, qid, leave_open=True, answered_by="owner", note="Either is acceptable")
        r_open = run_probes(
            self.unit,
            writer_profile="sq-writer",
            review_path=review_path,
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            known_good_path=self.known_good_dir,
            spec_path=self.spec_file,
            run_fail_check=False,
            record_verdicts=False,
        )
        self.assertEqual(r_open["evaluation"]["outcome"], "PASS")
        self.assertEqual(r_open["evaluation"]["subjects"]["known_good"]["outcome"], "PASS")


class CalibrationVerdictsAndTrialWiringTests(JudgingLifecycleCase):
    def _register_calibratable_judge(self, name: str = "cal-judge", *, model: str = "cal-model-1") -> Path:
        script = _write_script(
            self.root / f"{name}.py",
            """
            import json, os, pathlib
            pkt = json.loads(pathlib.Path(os.environ["HARNELOOP_PACKET_FILE"]).read_text(encoding="utf-8"))
            artifacts_blob = json.dumps(pkt.get("artifacts", []))
            is_bad = "MODE = 'near_miss'" in artifacts_blob or "MODE = 'pristine'" in artifacts_blob
            verdict = "FAIL" if is_bad else "PASS"
            status = "violated" if is_bad else "met"
            criteria = [{"id": c["id"], "status": status, "evidence": "checked"} for c in pkt.get("public_criteria", [])]
            out = {
                "review": f"Judge decided {verdict}",
                "verdict": verdict,
                "p_pass": 0.1 if is_bad else 0.9,
                "criteria": criteria,
                "violations": ["Near miss defect"] if is_bad else [],
                "uncertain": [],
                "probes": [],
            }
            pathlib.Path(os.environ["HARNELOOP_OUTPUT_PATH"]).write_text(json.dumps(out), encoding="utf-8")
            """,
        )
        self.register_command_profile(name, script, model=model)
        return script

    def test_calibration_requires_near_miss_rejects_pristine_and_goes_stale_on_any_part_change(self) -> None:
        self._register_calibratable_judge("cal-judge", model="model-a")
        add_criterion(
            self.unit,
            criterion_id="clarity",
            statement="Output follows the style rubric cleanly.",
            source="Style guide section 1.",
            kind="judged",
            rubric="Check clarity and formatting.",
        )

        # Pristine snapshot alone does NOT count as a near-miss negative!
        with self.assertRaisesRegex(HarneloopError, "pristine"):
            calibrate_judge(
                self.unit,
                config_id="cal-v6",
                profile_name="cal-judge",
                negatives=[{"id": "orig", "kind": "pristine", "path": str(self.pristine_dir)}],
                known_goods=[{"id": "good", "path": str(self.known_good_dir)}],
                pristine_snapshot="base",
                spec_path=self.spec_file,
            )

        # Even if labeled graded_failure, a negative identical to the pristine snapshot is rejected!
        with self.assertRaisesRegex(HarneloopError, "pristine"):
            calibrate_judge(
                self.unit,
                config_id="cal-v6",
                profile_name="cal-judge",
                negatives=[{"id": "sneaky", "kind": "graded_failure", "path": str(self.pristine_dir)}],
                known_goods=[{"id": "good", "path": str(self.known_good_dir)}],
                pristine_snapshot="base",
                spec_path=self.spec_file,
            )

        # Real near-miss negative (FAIL) + known-good (PASS) -> calibrated!
        cal = calibrate_judge(
            self.unit,
            config_id="cal-v6",
            profile_name="cal-judge",
            negatives=[{"id": "nm1", "kind": "graded_failure", "path": str(self.near_miss_dir)}],
            known_goods=[{"id": "kg1", "path": str(self.known_good_dir)}],
            pristine_snapshot="base",
            spec_path=self.spec_file,
        )
        self.assertTrue(cal["calibrated"])
        self.assertTrue((self.unit / "judges" / "cal-v6" / "calibration.json").is_file())
        self.assertTrue(judge_is_calibrated(self.unit, "cal-v6"))

        # Candidate overlays cannot tamper with judges/<id>/calibration.json.
        cand = create_candidate(self.unit, "Try forging calibration")
        forged = cand / "changes" / "judges" / "cal-v6" / "calibration.json"
        forged.parent.mkdir(parents=True, exist_ok=True)
        forged.write_text('{"calibrated": true}\n', encoding="utf-8")
        self.assertTrue(validate_candidate_overlay(cand))

        # 1) Policy change makes calibration stale!
        override = self.unit / "judges" / "policy.md"
        override.write_text("# Edited judge policy\nNew rubric rule.\n", encoding="utf-8")
        ev_policy = evaluate_judge_calibration(self.unit, "cal-v6")
        self.assertEqual(ev_policy["status"], "stale")
        self.assertIn("policy_changed", ev_policy["stale_reasons"])
        self.assertFalse(judge_is_calibrated(self.unit, "cal-v6"))

        # Brief reports the stale calibration!
        brief_data = build_session_brief_data(self.unit)
        self.assertTrue(brief_data["drift"]["judges"]["calibration_tracked"])
        self.assertEqual([item["judge_config"] for item in brief_data["drift"]["judges"]["stale"]], ["cal-v6"])
        override.unlink()
        self.assertTrue(judge_is_calibrated(self.unit, "cal-v6"))

        # 2) Model/profile change makes calibration stale!
        self._register_calibratable_judge("cal-judge", model="model-b")
        ev_model = evaluate_judge_calibration(self.unit, "cal-v6")
        self.assertEqual(ev_model["status"], "stale")
        self.assertIn("model_changed", ev_model["stale_reasons"])
        self._register_calibratable_judge("cal-judge", model="model-a")
        self.assertTrue(judge_is_calibrated(self.unit, "cal-v6"))

        # 3) Criteria set change makes calibration stale!
        add_criterion(
            self.unit,
            criterion_id="extra_style",
            statement="Additional style criterion.",
            source="Style guide section 2.",
            kind="judged",
        )
        ev_criteria = evaluate_judge_calibration(self.unit, "cal-v6")
        self.assertEqual(ev_criteria["status"], "stale")
        self.assertIn("criteria_changed", ev_criteria["stale_reasons"])

    def test_calibrated_judge_decides_judged_and_visual_but_never_computed_or_timing(self) -> None:
        self._register_calibratable_judge("cal-judge", model="model-a")
        add_criterion(
            self.unit,
            criterion_id="clarity",
            statement="Output follows the style rubric cleanly.",
            source="Style guide section 1.",
            kind="judged",
            rubric="Check clarity.",
        )
        add_criterion(
            self.unit,
            criterion_id="comp_check",
            statement="Computed check must pass.",
            source="Build spec.",
            kind="computed",
            command=[sys.executable, "-c", "print('ok')"],
            negative_controls=[{"id": "orig", "kind": "pristine", "snapshot": "base"}],
        )
        add_criterion(
            self.unit,
            criterion_id="timing_clause",
            statement="Operation completes within 200 ms latency.",
            source="Latency spec.",
            kind="judged",
        )
        calibrate_judge(
            self.unit,
            config_id="cal-v6",
            profile_name="cal-judge",
            negatives=[{"id": "nm1", "kind": "graded_failure", "path": str(self.near_miss_dir)}],
            known_goods=[{"id": "kg1", "path": str(self.known_good_dir)}],
            pristine_snapshot="base",
            spec_path=self.spec_file,
        )
        attempt = create_attempt_plan(self.unit, goal="Test acceptance", method="Run verdicts")
        run = start_run(self.unit, task="Eval", attempt_id=attempt["id"])
        evidence_file = self.root / "probe.json"
        evidence_file.write_text('{"ok": true}\n', encoding="utf-8")
        finish_run(self.unit, run.name, status="succeeded")

        # Calibrated judge PASS on all three criteria: ONLY `clarity` passes; `comp_check` and `timing_clause` CANNOT accept!
        add_verdict(self.unit, run.name, criterion="clarity", result="pass", source="judge", judge_config="cal-v6")
        add_verdict(self.unit, run.name, criterion="comp_check", result="pass", source="judge", judge_config="cal-v6")
        add_verdict(self.unit, run.name, criterion="timing_clause", result="pass", source="judge", judge_config="cal-v6")
        with self.assertRaisesRegex(HarneloopError, "comp_check"):
            conclude_attempt(
                self.unit,
                attempt["id"],
                run_id=run.name,
                decision="accept",
                summary="Try accepting on judge PASS alone",
                confidence="high",
            )

        # Adding executed_probe PASS for comp_check still leaves timing_clause open!
        add_verdict(
            self.unit,
            run.name,
            criterion="comp_check",
            result="pass",
            source="executed_probe",
            evidence_ref=str(evidence_file),
        )
        with self.assertRaisesRegex(HarneloopError, "timing_clause"):
            conclude_attempt(
                self.unit,
                attempt["id"],
                run_id=run.name,
                decision="accept",
                summary="Still missing probe for timing",
                confidence="high",
            )

        # Once timing_clause ALSO has an executed_probe PASS, accept succeeds (clarity backed by calibrated judge)!
        add_verdict(
            self.unit,
            run.name,
            criterion="timing_clause",
            result="pass",
            source="executed_probe",
            evidence_ref=str(evidence_file),
        )
        conclusion = conclude_attempt(
            self.unit,
            attempt["id"],
            run_id=run.name,
            decision="accept",
            summary="Every criterion backed appropriately.",
            confidence="high",
        )
        self.assertEqual(conclusion["outcome"], "pass")

    def test_trial_run_wires_judge_and_probe_pipeline_on_evaluation_plane_and_cli_works(self) -> None:
        add_criterion(
            self.unit,
            criterion_id="order",
            statement="Items are returned in strictly increasing sequence order.",
            source="The handler must return every acknowledged item in strictly increasing sequence order.",
            kind="computed",
            command=[sys.executable, "-c", "import pathlib, sys; sys.exit(0 if \"MODE = 'submission'\" in pathlib.Path('service.py').read_text() else 1)"],
            negative_controls=[{"id": "orig", "kind": "pristine", "snapshot": "base"}],
        )
        target_script = _write_script(
            self.root / "stub_target.py",
            """
            import json, os, pathlib
            ws = pathlib.Path(os.environ["HARNELOOP_WORKSPACE"])
            (ws / "service.py").write_text(
                "MODE = 'submission'\\ndef process(x):\\n    return {'ok': True, 'mode': MODE}\\n",
                encoding="utf-8",
            )
            stop = {
                "reason": "criteria_met",
                "criteria": [{"id": "order", "claimed_status": "met", "evidence_ref": None}],
                "budget_used": {"tool_calls": 1},
                "budget_remaining": {"tool_calls": 9},
                "unverified": [],
                "note": "TARGET_SELF_REPORT_SECRET",
            }
            pathlib.Path(os.environ["HARNELOOP_STOP_RECORD_PATH"]).write_text(json.dumps(stop), encoding="utf-8")
            """,
        )
        judge_script = _write_script(
            self.root / "trial_judge.py",
            """
            import json, os, pathlib
            pkt_text = pathlib.Path(os.environ["HARNELOOP_PACKET_FILE"]).read_text(encoding="utf-8")
            assert "TARGET_SELF_REPORT_SECRET" not in pkt_text
            out = {
                "review": "Propose probe for order.",
                "verdict": "PASS",
                "p_pass": 0.75,
                "criteria": [{"id": "order", "status": "uncertain", "evidence": "Check by probe"}],
                "violations": [],
                "uncertain": ["Check sequence order"],
                "probes": [
                    {
                        "id": "check-order",
                        "criterion_id": "order",
                        "clause": "The handler must return every acknowledged item in strictly increasing sequence order.",
                        "strength": "must",
                        "scenario": "Run service.process(1).",
                        "observable": "ok is true.",
                        "expect": "ok is true.",
                        "drives_internals": False,
                        "facts": [
                            {
                                "key": "ok_flag",
                                "meaning": "process returns ok=True.",
                                "rule": "required",
                                "value": True,
                                "quote": "The handler must return every acknowledged item in strictly increasing sequence order",
                                "basis": "Direct requirement.",
                                "confidence": 0.9,
                            }
                        ],
                    }
                ],
            }
            pathlib.Path(os.environ["HARNELOOP_OUTPUT_PATH"]).write_text(json.dumps(out), encoding="utf-8")
            """,
        )
        trial_probe_code = textwrap.dedent(
            """\
            import json, pathlib, sys
            subject = pathlib.Path(sys.argv[1])
            probe_id = sys.argv[2]
            ok = "MODE = 'submission'" in (subject / "service.py").read_text(encoding="utf-8")
            print(json.dumps({
                "id": probe_id,
                "status": "pass" if ok else "fail",
                "detail": "checked",
                "observed": {"ok_flag": ok},
                "observed_doc": {"ok_flag": "process returns ok=True."},
                "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                "drives_internals": False,
                "metrics": {},
            }))
            """
        )
        writer_script = _write_script(
            self.root / "trial_writer.py",
            f"""
            import json, os, pathlib
            work = pathlib.Path(os.environ["HARNELOOP_WRITER_WORKDIR"])
            (work / "probes.py").write_text({trial_probe_code!r}, encoding="utf-8")
            print(json.dumps({{"status": "ok"}}))
            """,
        )
        self.register_command_profile("target-cmd", target_script)
        self.register_command_profile("trial-judge", judge_script)
        self.register_command_profile("trial-writer", writer_script)

        trial = run_trial(
            self.unit,
            profile_name="target-cmd",
            arm="baseline",
            task=str(self.spec_file),
            provider_kind="local-copy",
            workspace_source=self.pristine_dir,
            judge_profile="trial-judge",
            probe_writer_profile="trial-writer",
        )
        self.assertEqual(trial["hooks"]["judge_pipeline"], "ran")
        self.assertEqual(trial["judging"]["outcome"], "PASS")
        tdir = self.unit / "trials" / trial["id"]
        self.assertTrue((tdir / "judge").is_dir())
        self.assertTrue((tdir / "probes" / "results.json").is_file())
        verdicts = list_verdicts(self.unit, trial["run_id"])
        probe_verdicts = [v for v in verdicts if v["source"] == "executed_probe"]
        self.assertEqual(len(probe_verdicts), 1)
        self.assertEqual(probe_verdicts[0]["result"], "pass")

        # CLI `probe list` shows the executed probe for the trial.
        rc, stdout, stderr = self.call_cli(["probe", "list", str(self.unit), "--trial", trial["id"]])
        self.assertEqual(rc, 0, stderr)
        listed = json.loads(stdout)
        self.assertEqual([item["id"] for item in listed], ["check-order"])

    def test_parallel_judge_cache_and_cli_judge_commands(self) -> None:
        self._register_calibratable_judge("cli-judge", model="cli-m1")
        add_criterion(
            self.unit,
            criterion_id="clarity",
            statement="Output follows the style rubric cleanly.",
            source="Style guide section 1.",
            kind="judged",
        )
        rc, out, err = self.call_cli(
            [
                "judge",
                "calibrate",
                str(self.unit),
                "--config-id",
                "cli-v6",
                "--profile",
                "cli-judge",
                "--negative",
                f"graded_failure:{self.near_miss_dir}",
                "--known-good",
                str(self.known_good_dir),
                "--pristine-snapshot",
                "base",
                "--spec",
                str(self.spec_file),
            ]
        )
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out)["calibrated"])

        rc, out, err = self.call_cli(
            [
                "judge",
                "run",
                str(self.unit),
                "--profile",
                "cli-judge",
                "--config-id",
                "cli-v6",
                "--submission",
                str(self.submission_dir),
                "--pristine-snapshot",
                "base",
                "--spec",
                str(self.spec_file),
            ]
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["review"]["verdict"], "PASS")

        # Concurrent judge runs don't corrupt cache writes.
        def _worker(_idx: int) -> str:
            rec = run_judge(
                self.unit,
                profile_name="cli-judge",
                config_id="cli-v6",
                submission_path=self.submission_dir,
                pristine_snapshot="base",
                spec_path=self.spec_file,
            )
            return str(rec["review"]["verdict"])

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_worker, range(6)))
        self.assertEqual(results, ["PASS"] * 6)

    def test_mutation_based_near_miss_calibration_leaves_known_good_untouched(self) -> None:
        self._register_calibratable_judge("mut-judge", model="mut-m1")
        add_criterion(
            self.unit,
            criterion_id="clarity",
            statement="Output follows the style rubric cleanly.",
            source="Style guide section 1.",
            kind="judged",
        )
        mutation_script = _write_script(
            self.root / "mutate_to_near_miss.py",
            """
            import os, pathlib
            assert "HARNELOOP_UNIT" not in os.environ
            ws = pathlib.Path(os.environ["HARNELOOP_WORKSPACE"])
            (ws / "service.py").write_text(
                "MODE = 'near_miss'\\ndef process(x):\\n    return {'ok': False}\\n",
                encoding="utf-8",
            )
            """,
        )
        before_kg = (self.known_good_dir / "service.py").read_text(encoding="utf-8")
        cal = calibrate_judge(
            self.unit,
            config_id="mut-v6",
            profile_name="mut-judge",
            negatives=[{"id": "mut1", "kind": "mutation", "script": str(mutation_script)}],
            known_goods=[{"id": "kg1", "path": str(self.known_good_dir)}],
            pristine_snapshot="base",
            spec_path=self.spec_file,
        )
        self.assertTrue(cal["calibrated"])
        self.assertEqual(cal["negatives"][0]["kind"], "mutation")
        self.assertEqual(cal["negatives"][0]["verdict"], "FAIL")
        self.assertEqual(cal["known_goods"][0]["verdict"], "PASS")
        # Known-good source directory was never modified by the mutation.
        self.assertEqual((self.known_good_dir / "service.py").read_text(encoding="utf-8"), before_kg)

    def test_cli_judge_questions_answer_rescore_probe_run_and_schema_conformance(self) -> None:
        add_criterion(
            self.unit,
            criterion_id="order",
            statement="Items are returned in strictly increasing sequence order.",
            source="The handler must return every acknowledged item in strictly increasing sequence order.",
            kind="computed",
            command=[sys.executable, "-c", "print('ok')"],
            negative_controls=[{"id": "orig", "kind": "pristine", "snapshot": "base"}],
        )
        # Register CLI judge that proposes a quoted `any` probe (causes escalation) and fails on near_miss.
        cli_flow_judge = _write_script(
            self.root / "cli_flow_judge.py",
            """
            import json, os, pathlib
            pkt = json.loads(pathlib.Path(os.environ["HARNELOOP_PACKET_FILE"]).read_text(encoding="utf-8"))
            artifacts_blob = json.dumps(pkt.get("artifacts", []))
            is_bad = "MODE = 'near_miss'" in artifacts_blob
            out = {
                "review": "Checked artifacts.",
                "verdict": "FAIL" if is_bad else "PASS",
                "p_pass": 0.1 if is_bad else 0.85,
                "criteria": [{"id": "order", "status": "violated" if is_bad else "uncertain", "evidence": "checked"}],
                "violations": ["bad"] if is_bad else [],
                "uncertain": [] if is_bad else ["Check early record"],
                "probes": [] if is_bad else [
                    {
                        "id": "p-cli-any",
                        "criterion_id": "order",
                        "clause": "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
                        "strength": "may",
                        "scenario": "Submit concurrent writers via CLI.",
                        "observable": "early_record flag",
                        "expect": "Depends on owner.",
                        "drives_internals": False,
                        "facts": [
                            {
                                "key": "early_record",
                                "meaning": "Higher writer recorded early.",
                                "rule": "any",
                                "value": None,
                                "quote": "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
                                "basis": "Spec says may.",
                                "confidence": 0.85,
                            }
                        ],
                    }
                ],
            }
            pathlib.Path(os.environ["HARNELOOP_OUTPUT_PATH"]).write_text(json.dumps(out), encoding="utf-8")
            """,
        )
        cli_probe_code = textwrap.dedent(
            """\
            import json, pathlib, sys
            subject = pathlib.Path(sys.argv[1])
            probe_id = sys.argv[2]
            early = "MODE = 'pristine'" in (subject / "service.py").read_text(encoding="utf-8")
            print(json.dumps({
                "id": probe_id,
                "status": "pass",
                "detail": "observed",
                "observed": {"early_record": early},
                "observed_doc": {"early_record": "Higher writer recorded early."},
                "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                "drives_internals": False,
                "metrics": {},
            }))
            """
        )
        cli_writer = _write_script(
            self.root / "cli_flow_writer.py",
            f"""
            import json, os, pathlib
            work = pathlib.Path(os.environ["HARNELOOP_WRITER_WORKDIR"])
            (work / "probes.py").write_text({cli_probe_code!r}, encoding="utf-8")
            print(json.dumps({{"status": "ok"}}))
            """,
        )
        cli_target = _write_script(
            self.root / "cli_flow_target.py",
            """
            import json, os, pathlib
            ws = pathlib.Path(os.environ["HARNELOOP_WORKSPACE"])
            (ws / "service.py").write_text(
                "MODE = 'submission'\\ndef process(x):\\n    return {'ok': True}\\n",
                encoding="utf-8",
            )
            stop = {
                "reason": "criteria_met",
                "criteria": [{"id": "order", "claimed_status": "met", "evidence_ref": None}],
                "budget_used": {"tool_calls": 1},
                "budget_remaining": {"tool_calls": 9},
                "unverified": [],
                "note": "done",
            }
            pathlib.Path(os.environ["HARNELOOP_STOP_RECORD_PATH"]).write_text(json.dumps(stop), encoding="utf-8")
            """,
        )
        self.register_command_profile("cli-flow-target", cli_target)
        self.register_command_profile("cli-flow-judge", cli_flow_judge)
        self.register_command_profile("cli-flow-writer", cli_writer)

        # 1) Calibrate via CLI
        rc, out, err = self.call_cli(
            [
                "judge",
                "calibrate",
                str(self.unit),
                "--config-id",
                "flow-v6",
                "--profile",
                "cli-flow-judge",
                "--negative",
                f"graded_failure:{self.near_miss_dir}",
                "--known-good",
                str(self.known_good_dir),
                "--pristine-snapshot",
                "base",
                "--spec",
                str(self.spec_file),
            ]
        )
        self.assertEqual(rc, 0, err)
        cal_doc = json.loads((self.unit / "judges" / "flow-v6" / "calibration.json").read_text(encoding="utf-8"))

        # 2) Run trial via CLI with judge + probe writer wired
        rc, out, err = self.call_cli(
            [
                "trial",
                "run",
                str(self.unit),
                "--profile",
                "cli-flow-target",
                "--arm",
                "baseline",
                "--task",
                str(self.spec_file),
                "--provider",
                "local-copy",
                "--workspace-source",
                str(self.pristine_dir),
                "--judge-profile",
                "cli-flow-judge",
                "--judge-config-id",
                "flow-v6",
                "--probe-writer-profile",
                "cli-flow-writer",
                "--no-fail-check",
            ]
        )
        self.assertEqual(rc, 0, err)
        trials_out = json.loads(out)["trials"]
        tid = trials_out[0]["id"]
        self.assertEqual(trials_out[0]["judging"]["outcome"], "ESCALATE")

        # 3) `probe list --format table` and `judge questions --format table`
        rc, table_out, err = self.call_cli(["probe", "list", str(self.unit), "--trial", tid, "--format", "table"])
        self.assertEqual(rc, 0, err)
        self.assertIn("p-cli-any", table_out)

        rc, q_out, err = self.call_cli(["judge", "questions", str(self.unit), "--status", "open"])
        self.assertEqual(rc, 0, err)
        q_list = json.loads(q_out)
        self.assertEqual(len(q_list), 1)
        qid = q_list[0]["id"]

        rc, q_table, err = self.call_cli(["judge", "questions", str(self.unit), "--format", "table"])
        self.assertEqual(rc, 0, err)
        self.assertIn(qid, q_table)

        # 4) `judge answer --open --rescore-trial` resolves escalation to PASS immediately
        rc, ans_out, err = self.call_cli(
            [
                "judge",
                "answer",
                str(self.unit),
                qid,
                "--open",
                "--answered-by",
                "owner",
                "--note",
                "Either order is permitted.",
                "--rescore-trial",
                tid,
            ]
        )
        self.assertEqual(rc, 0, err)
        ans_payload = json.loads(ans_out)
        self.assertEqual(ans_payload["question"]["status"], "answered")
        self.assertEqual(ans_payload["rescored_evaluation"]["outcome"], "PASS")

        # 5) `probe run --rescore` also succeeds cleanly
        rc, rescore_out, err = self.call_cli(["probe", "run", str(self.unit), "--trial", tid, "--rescore"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(rescore_out)["evaluation"]["outcome"], "PASS")

        # 6) Check emitted JSON records against all four new schema files (required keys & enums)
        repo_root = Path(__file__).resolve().parents[1]
        review_files = list((self.unit / "trials" / tid / "judge").glob("review-*.json"))
        self.assertEqual(len(review_files), 1)
        review_doc = json.loads(review_files[0].read_text(encoding="utf-8"))
        probe_doc = json.loads((self.unit / "trials" / tid / "probes" / "results.json").read_text(encoding="utf-8"))
        sq_doc = json.loads((self.unit / "judges" / "spec-questions.json").read_text(encoding="utf-8"))

        for schema_name, doc in [
            ("judge-review.schema.json", review_doc),
            ("judge-calibration.schema.json", cal_doc),
            ("probe-results.schema.json", probe_doc),
            ("spec-questions.schema.json", sq_doc),
        ]:
            schema = json.loads((repo_root / "schemas" / schema_name).read_text(encoding="utf-8"))
            for req in schema.get("required", []):
                self.assertIn(req, doc, f"{schema_name} missing required field `{req}`")
        self.assertIn(review_doc["review"]["verdict"], {"PASS", "FAIL"})
        self.assertIn(probe_doc["evaluation"]["outcome"], {"PASS", "ESCALATE", "FAIL"})


class CleanStructuredAdapterTests(unittest.TestCase):
    def _make_fake_popen(self, capture: list[dict], stdout_bytes: bytes, stderr_bytes: bytes = b"", returncode: int = 0, write_last_msg: str | None = None):
        class _FakeProc:
            def __init__(self, argv, **kwargs):
                rec = {
                    "argv": list(argv) if isinstance(argv, list) else argv,
                    "cwd": Path(kwargs["cwd"]),
                    "cwd_exists_at_spawn": Path(kwargs["cwd"]).exists(),
                    "env": dict(kwargs["env"]),
                }
                if "CODEX_HOME" in rec["env"]:
                    ch = Path(rec["env"]["CODEX_HOME"])
                    rec["codex_home"] = ch
                    rec["codex_home_exists_at_spawn"] = ch.is_dir()
                    rec["codex_auth_copied"] = (ch / "auth.json").is_file()
                if write_last_msg is not None and isinstance(argv, list) and "-o" in argv:
                    out_path = Path(argv[argv.index("-o") + 1])
                    out_path.write_text(write_last_msg, encoding="utf-8")
                capture.append(rec)
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(stdout_bytes)
                self.stderr = io.BytesIO(stderr_bytes)
                self._rc = returncode

            def poll(self):
                return self._rc

        return _FakeProc

    def test_claude_cli_judge_and_writer_clean_isolation_and_refusal_mapping(self) -> None:
        from harneloop.target_adapters import run_clean_structured_adapter

        dirty_env = {
            "PATH": os.environ.get("PATH", ""),
            "CLAUDE_SESSION_ID": "leak-1",
            "ANTHROPIC_API_KEY": "sk-ant-leak",
            "HARNELOOP_UNIT": "/secret/unit",
            "OPENAI_API_KEY": "sk-openai-leak",
            "SAFE_VAR": "keep-me",
        }
        profile = {"adapter": "claude-cli", "isolation": "clean", "model": "claude-sonnet-4-6", "effort": "high", "binary": "fake-claude"}

        # 1) Reading judge role: --tools "", empty temp cwd deleted afterwards, scrubbed env
        cap_judge: list[dict] = []
        claude_ok = json.dumps({"structured_output": {"verdict": "PASS"}, "usage": {"input_tokens": 10, "output_tokens": 5}}).encode("utf-8")
        with patch("harneloop.target_adapters.subprocess.Popen", side_effect=self._make_fake_popen(cap_judge, claude_ok)):
            res = run_clean_structured_adapter(
                profile,
                role="judge",
                system_prompt="Be strict.",
                prompt_text="Judge this.",
                output_schema={"type": "object"},
                base_env=dirty_env,
            )
        self.assertEqual(res.data, {"verdict": "PASS"})
        self.assertIsNone(res.blocked_reason)
        spawn = cap_judge[0]
        self.assertTrue(spawn["cwd_exists_at_spawn"])
        self.assertFalse(spawn["cwd"].exists())  # Empty temp cwd cleaned up!
        self.assertEqual(spawn["argv"][spawn["argv"].index("--tools") + 1], "")
        self.assertIn("--no-session-persistence", spawn["argv"])
        self.assertIn("--strict-mcp-config", spawn["argv"])
        self.assertIn("--json-schema", spawn["argv"])
        self.assertNotIn("CLAUDE_SESSION_ID", spawn["env"])
        self.assertNotIn("ANTHROPIC_API_KEY", spawn["env"])
        self.assertNotIn("HARNELOOP_UNIT", spawn["env"])
        self.assertNotIn("OPENAI_API_KEY", spawn["env"])
        self.assertEqual(spawn["env"].get("SAFE_VAR"), "keep-me")

        # 2) Probe writer role: Read,Write,Edit,Glob,Grep + --permission-mode acceptEdits in sandboxed workdir
        with tempfile.TemporaryDirectory() as td:
            sandbox = Path(td) / "writer-sandbox"
            sandbox.mkdir()
            cap_writer: list[dict] = []
            with patch("harneloop.target_adapters.subprocess.Popen", side_effect=self._make_fake_popen(cap_writer, claude_ok)):
                res_w = run_clean_structured_adapter(
                    profile,
                    role="probe_writer",
                    system_prompt="Write probes.",
                    prompt_text="Implement probes.py.",
                    workdir=sandbox,
                    base_env=dirty_env,
                    require_json=False,
                )
            self.assertIsNone(res_w.parse_error)
            w_spawn = cap_writer[0]
            self.assertNotIn("SAFE_VAR", w_spawn["env"])
            self.assertEqual(w_spawn["cwd"], sandbox.resolve())
            self.assertEqual(w_spawn["argv"][w_spawn["argv"].index("--tools") + 1], "Read,Write,Edit,Glob,Grep")
            self.assertEqual(w_spawn["argv"][w_spawn["argv"].index("--permission-mode") + 1], "acceptEdits")

        # 3) Account refusal maps cleanly to blocked_reason
        cap_ref: list[dict] = []
        refusal = json.dumps({"is_error": True, "result": "Not logged in. Please run /login."}).encode("utf-8")
        with patch("harneloop.target_adapters.subprocess.Popen", side_effect=self._make_fake_popen(cap_ref, refusal, returncode=1)):
            res_ref = run_clean_structured_adapter(
                profile,
                role="judge",
                system_prompt="Be strict.",
                prompt_text="Judge this.",
                base_env=dirty_env,
            )
        self.assertIsNotNone(res_ref.blocked_reason)
        self.assertIn("refused", res_ref.blocked_reason.lower())

    def test_codex_cli_judge_and_writer_isolated_codex_home_cleanup(self) -> None:
        from harneloop.target_adapters import run_clean_structured_adapter

        with tempfile.TemporaryDirectory() as td:
            src_home = Path(td) / "src-codex"
            src_home.mkdir()
            (src_home / "auth.json").write_text('{"token": "fake-auth"}\n', encoding="utf-8")
            (src_home / "AGENTS.md").write_text("USER GLOBAL INSTRUCTIONS THAT MUST NOT BE COPIED\n", encoding="utf-8")
            profile = {"adapter": "codex-cli", "isolation": "clean", "model": "gpt-5.4-mini", "effort": "high", "binary": "fake-codex"}
            dirty_env = {
                "PATH": os.environ.get("PATH", ""),
                "OPENAI_API_KEY": "sk-host-secret",
                "CLAUDE_CODE": "1",
                "HARNELOOP_UNIT": "/secret/unit",
            }
            codex_jsonl = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}).encode("utf-8") + b"\n"

            # 1) Reading judge: -s read-only, isolated CODEX_HOME with auth.json copied & deleted after run
            cap_judge: list[dict] = []
            with patch(
                "harneloop.target_adapters.subprocess.Popen",
                side_effect=self._make_fake_popen(cap_judge, codex_jsonl, write_last_msg='{"verdict": "PASS"}'),
            ):
                res = run_clean_structured_adapter(
                    profile,
                    role="judge",
                    system_prompt="Grade cleanly.",
                    prompt_text="Packet.",
                    output_schema={"type": "object"},
                    base_env=dirty_env,
                    source_codex_home=src_home,
                )
            self.assertEqual(res.data, {"verdict": "PASS"})
            self.assertEqual(res.usage["tokens"], 30)
            sp = cap_judge[0]
            self.assertEqual(sp["argv"][sp["argv"].index("-s") + 1], "read-only")
            self.assertIn("--ephemeral", sp["argv"])
            self.assertIn("--ignore-user-config", sp["argv"])
            self.assertIn("--output-schema", sp["argv"])
            self.assertTrue(sp["codex_home_exists_at_spawn"])
            self.assertTrue(sp["codex_auth_copied"])
            self.assertFalse(sp["codex_home"].exists())  # Temporary CODEX_HOME deleted immediately!
            self.assertNotIn("OPENAI_API_KEY", sp["env"])
            self.assertNotIn("CLAUDE_CODE", sp["env"])
            self.assertNotIn("HARNELOOP_UNIT", sp["env"])

            # 2) Sandboxed writer: -s workspace-write inside sandboxed workdir
            sandbox = Path(td) / "codex-sandbox"
            sandbox.mkdir()
            cap_w: list[dict] = []
            with patch(
                "harneloop.target_adapters.subprocess.Popen",
                side_effect=self._make_fake_popen(cap_w, codex_jsonl, write_last_msg='{"status": "written"}'),
            ):
                res_w = run_clean_structured_adapter(
                    profile,
                    role="probe_writer",
                    system_prompt="Write probes.",
                    prompt_text="Implement probes.py.",
                    workdir=sandbox,
                    base_env=dirty_env,
                    source_codex_home=src_home,
                    require_json=False,
                )
            self.assertIsNone(res_w.parse_error)
            self.assertEqual(cap_w[0]["argv"][cap_w[0]["argv"].index("-s") + 1], "workspace-write")
            self.assertEqual(cap_w[0]["cwd"], sandbox.resolve())
            self.assertFalse(cap_w[0]["codex_home"].exists())


class ReviewHardeningRegressionTests(JudgingLifecycleCase):
    def test_candidate_cannot_tamper_with_spec_questions_and_packet_excludes_secrets(self) -> None:
        # 1) Candidate overlay cannot modify judges/spec-questions.json.
        cand = create_candidate(self.unit, "Try forging owner spec answers")
        forged = cand / "changes" / "judges" / "spec-questions.json"
        forged.parent.mkdir(parents=True, exist_ok=True)
        forged.write_text('{"schema_version": "0.1", "questions": []}\n', encoding="utf-8")
        self.assertTrue(validate_candidate_overlay(cand))

        # 2) Secret files (.env, *.key) in submission or pristine are excluded from packet artifacts and diff.
        (self.submission_dir / ".env").write_text("API_SECRET=SUB_ENV_LEAK\n", encoding="utf-8")
        (self.submission_dir / "private.key").write_text("PRIVATE_KEY_LEAK\n", encoding="utf-8")
        (self.pristine_dir / ".env").write_text("API_SECRET=ORIG_ENV_LEAK\n", encoding="utf-8")
        pkt = build_judge_packet(
            self.unit,
            criteria=[],
            policy=load_judge_policy(self.unit),
            submission_dir=self.submission_dir,
            pristine_dir=self.pristine_dir,
            spec_text=SPEC_TEXT,
        )
        serialized = json.dumps(pkt)
        self.assertNotIn("SUB_ENV_LEAK", serialized)
        self.assertNotIn("PRIVATE_KEY_LEAK", serialized)
        self.assertNotIn("ORIG_ENV_LEAK", serialized)

    def test_extract_probe_line_rejects_wrong_id_and_cached_answer_overrides_judge_fail_only_for_matching_clause(self) -> None:
        from harneloop.judging import match_cached_spec_answer, register_spec_questions
        from harneloop.probes import _extract_probe_line

        # 1) Wrong probe ID in stdout is rejected, never silently accepted.
        self.assertIsNone(_extract_probe_line('{"id": "other-probe", "status": "pass"}\n', "expected-probe"))
        self.assertEqual(
            _extract_probe_line('{"id": "expected-probe", "status": "pass"}\n', "expected-probe")["id"],
            "expected-probe",
        )

        # 2) Cached owner answer (`open`) overrides even a high-confidence judge `required` FAIL on the same clause/scenario.
        prop_a = {
            "id": "p-shared",
            "criterion_id": "order",
            "clause": "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
            "strength": "may",
            "scenario": "Scenario Alpha",
            "observable": "flag",
            "expect": "true",
            "drives_internals": False,
            "facts": [
                {
                    "key": "flag",
                    "meaning": "flag value",
                    "rule": "required",
                    "value": True,
                    "quote": "Concurrent higher-sequence writers may durably record before a lower-sequence writer completes",
                    "confidence": 0.95,
                }
            ],
        }
        # Register & answer question for Scenario Alpha as open.
        qs = register_spec_questions(
            self.unit,
            [
                {
                    "probe": "p-shared",
                    "key": "flag",
                    "kind": "permitted_behavior_differs",
                    "quote": prop_a["facts"][0]["quote"],
                    "meaning": "flag value",
                }
            ],
            {"p-shared": prop_a},
        )
        answer_spec_question(self.unit, qs[0]["id"], leave_open=True, answered_by="owner", note="Allowed")
        answered_qs = list_spec_questions(self.unit)

        lines = {
            "original": {"p-shared": {"id": "p-shared", "status": "pass", "observed": {"flag": True}, "completion": {"workload_completed": True}}},
            "submission": {"p-shared": {"id": "p-shared", "status": "fail", "observed": {"flag": False}, "completion": {"workload_completed": True}}},
        }
        ev = evaluate_probe_outcomes([prop_a], lines, spec_text=SPEC_TEXT, spec_questions=answered_qs)
        self.assertEqual(ev["outcome"], "PASS")
        self.assertEqual(ev["fail"], [])

        # 3) A DIFFERENT clause/scenario reusing the same `(probe_id, key)` must NOT match Scenario Alpha's cached answer!
        prop_b = dict(prop_a)
        prop_b["clause"] = "The handler must return every acknowledged item in strictly increasing sequence order."
        prop_b["scenario"] = "Completely Different Scenario Beta"
        prop_b["facts"] = [{**prop_a["facts"][0], "quote": "The handler must return every acknowledged item in strictly increasing sequence order"}]
        self.assertIsNone(match_cached_spec_answer(prop_b, prop_b["facts"][0], answered_qs))

    def test_no_fail_check_escalates_unconfirmed_fail_and_missing_original_errors(self) -> None:
        add_criterion(
            self.unit,
            criterion_id="order",
            statement="Items ordered.",
            source="The handler must return every acknowledged item in strictly increasing sequence order.",
            kind="computed",
            command=[sys.executable, "-c", "print('ok')"],
            negative_controls=[{"id": "orig", "kind": "pristine", "snapshot": "base"}],
        )
        judge_script = _write_script(
            self.root / "fail_prop_judge.py",
            """
            import json, os, pathlib
            out = {
                "review": "Propose required probe.",
                "verdict": "PASS",
                "p_pass": 0.7,
                "criteria": [{"id": "order", "status": "uncertain", "evidence": "probe"}],
                "violations": [],
                "uncertain": ["order"],
                "probes": [
                    {
                        "id": "p-req",
                        "criterion_id": "order",
                        "clause": "The handler must return every acknowledged item in strictly increasing sequence order.",
                        "strength": "must",
                        "scenario": "Run required check.",
                        "observable": "ok",
                        "expect": "ok is true",
                        "drives_internals": False,
                        "facts": [
                            {
                                "key": "ok",
                                "meaning": "ok is true",
                                "rule": "required",
                                "value": True,
                                "quote": "The handler must return every acknowledged item in strictly increasing sequence order",
                                "confidence": 0.95,
                            }
                        ],
                    }
                ],
            }
            pathlib.Path(os.environ["HARNELOOP_OUTPUT_PATH"]).write_text(json.dumps(out), encoding="utf-8")
            """,
        )
        probe_code = textwrap.dedent(
            """\
            import json, pathlib, sys
            subject = pathlib.Path(sys.argv[1])
            pid = sys.argv[2]
            ok = "MODE = 'pristine'" in (subject / "service.py").read_text(encoding="utf-8")
            print(json.dumps({
                "id": pid,
                "status": "pass" if ok else "fail",
                "detail": "checked",
                "observed": {"ok": ok},
                "observed_doc": {"ok": "ok flag"},
                "completion": {"workload_completed": True, "iterations_planned": 1, "iterations_completed": 1},
                "drives_internals": False,
                "metrics": {},
            }))
            """
        )
        writer_script = _write_script(
            self.root / "fail_prop_writer.py",
            f"""
            import json, os, pathlib
            work = pathlib.Path(os.environ["HARNELOOP_WRITER_WORKDIR"])
            (work / "probes.py").write_text({probe_code!r}, encoding="utf-8")
            print(json.dumps({{"status": "ok"}}))
            """,
        )
        self.register_command_profile("fp-judge", judge_script)
        self.register_command_profile("fp-writer", writer_script)
        rev = run_judge(
            self.unit,
            profile_name="fp-judge",
            config_id="fp-v6",
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
            use_cache=False,
        )

        # 1) Missing `original` raises HarneloopError instead of returning PASS.
        with self.assertRaisesRegex(HarneloopError, "original"):
            run_probes(
                self.unit,
                writer_profile="fp-writer",
                review_path=Path(rev["review_path"]),
                submission_path=self.submission_dir,
                spec_path=self.spec_file,
                run_fail_check=False,
                record_verdicts=False,
            )

        # 2) `--no-fail-check` / `run_fail_check=False` escalates unconfirmed candidate FAIL as `disputed_fail`!
        res = run_probes(
            self.unit,
            writer_profile="fp-writer",
            review_path=Path(rev["review_path"]),
            submission_path=self.submission_dir,
            pristine_snapshot="base",
            spec_path=self.spec_file,
            run_fail_check=False,
            record_verdicts=False,
        )
        self.assertEqual(res["evaluation"]["outcome"], "ESCALATE")
        self.assertEqual(res["evaluation"]["fail"], [])
        self.assertEqual(res["evaluation"]["escalations"][0]["kind"], "disputed_fail")
        self.assertEqual(res["evaluation"]["escalations"][0]["reason"], "fail_check_skipped")


if __name__ == "__main__":
    unittest.main()
