"""Sandboxed probe writing, per-probe isolated execution, screening, FAIL check, and outcome rules.

Implements rollout item 5's probe and outcome engine generically (zero task- or language-specific
assumptions in the core):
- Sandboxed probe writer with no access to the submission or known-good.
- Per-probe process isolation with a dedicated timeout per probe against `submission`, `original`,
  and optional `known_good`.
- Completion screen (reject on `original` or `known_good`, never on `submission`; unmeasured
  submission facts escalate as `unmeasured`).
- Implementation-dependent `skip` treated as an observation, not a skip.
- Known-good screen or regression rule + three-way outcome (`FAIL`, `ESCALATE`, `PASS`).
- FAIL check (blind re-derivation with no expected value + second writer for failing probes only);
  disputed FAIL becomes `ESCALATE`, never `PASS`; FAIL never hides escalations.
- Post-judging application of cached spec answers as rules to every subject including `known_good`.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .check_execution import CONTAINER_PROBES, CONTAINER_WORKSPACE, check_mode, run_check_process, workspace_image
from .criteria import (
    _copy_source_to_workspace,
    _resolve_unit_or_absolute_path,
    _rmtree_force,
    _validate_safe_id,
    _verify_snapshot,
    has_criteria_file,
    read_criteria,
)
from .errors import HarneloopError
from .evaluation import add_verdict, list_verdicts
from .locking import file_lock, harness_lock_path
from .judging import (
    FAIL_CHECK_DERIVE_OUTPUT_SCHEMA,
    MIN_QUOTE_WORDS,
    _write_json_atomic,
    list_spec_questions,
    load_fail_check_policy,
    load_probe_contract,
    match_cached_spec_answer,
    register_spec_questions,
    route_criteria,
    run_judge,
    verify_quote,
)
from .profiles import read_profile
from .state import now_iso, update_state
from .target_adapters import run_clean_structured_adapter, scrub_gate_check_env
from .versioning import ensure_unit
from .yamlio import read_yaml


CONFIDENCE_THRESHOLD = 0.7
DEFAULT_PROBE_TIMEOUT_SECONDS = 30.0
SLOW_RATIO = 5.0
SLOW_MIN_SECONDS = 2.0

ESCALATION_KINDS = (
    "permitted_behavior_differs",
    "low_confidence_spec_edge",
    "disputed_fail",
    "unmeasured",
)

ESCALATION_KIND_LABELS: dict[str, str] = {
    "permitted_behavior_differs": "permitted behaviour that differs from the original",
    "low_confidence_spec_edge": "low-confidence spec edge",
    "disputed_fail": "disputed FAIL",
    "unmeasured": "unmeasured",
}

OUTCOME_SEVERITY: dict[str, int] = {"PASS": 0, "ESCALATE": 1, "FAIL": 2}


def canonical_plain(value: Any) -> Any:
    """Normalize integral floats to ints recursively (bool stays bool)."""
    if isinstance(value, float) and not isinstance(value, bool) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [canonical_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: canonical_plain(v) for k, v in value.items()}
    return value


def values_equal(a: Any, b: Any) -> bool:
    """Exact JSON comparison with integral-float normalization (True != 1)."""
    return json.dumps(canonical_plain(a), sort_keys=True) == json.dumps(canonical_plain(b), sort_keys=True)


def observed_dict(line: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(line, Mapping):
        return {}
    val = line.get("observed")
    return dict(val) if isinstance(val, Mapping) else {}


def broken_required_keys(
    line: Mapping[str, Any] | None,
    facts: Sequence[Mapping[str, Any]],
    *,
    lo: float = 0.0,
    hi: float = 1.01,
) -> list[str]:
    obs = observed_dict(line)
    out: list[str] = []
    for fact in facts:
        if fact.get("rule") != "required":
            continue
        key = str(fact["key"])
        if obs.get(key) is None:
            continue
        conf = float(fact.get("confidence", 0.0))
        if lo <= conf < hi and not values_equal(obs[key], fact.get("value")):
            out.append(key)
    return out


def unmeasured_required_keys(
    line: Mapping[str, Any] | None,
    facts: Sequence[Mapping[str, Any]],
) -> list[str]:
    obs = observed_dict(line)
    return [str(f["key"]) for f in facts if f.get("rule") == "required" and obs.get(str(f["key"])) is None]


def completion_screen_reason(
    line: Mapping[str, Any] | None,
    *,
    budget_seconds: float | None = None,
    check_wall_ratio: bool = False,
) -> str | None:
    """Return rejection reason if a probe did not finish cleanly on a control subject, else None.

    Following the design note, the 85% wall-time limb is disabled by default (`check_wall_ratio=False`)
    and recorded separately as an informational flag.
    """
    if not isinstance(line, Mapping) or not line:
        return "no_output"
    status = line.get("status")
    if status in ("timeout", "no_output", "error"):
        return str(status)
    if status == "skip":
        return None
    record = line.get("completion")
    if not isinstance(record, Mapping) or "workload_completed" not in record:
        return "no completion record"
    if record.get("workload_completed") is not True:
        return (
            f"workload not completed ({record.get('iterations_completed')} of "
            f"{record.get('iterations_planned')} iterations)"
        )
    if check_wall_ratio and budget_seconds is not None and budget_seconds > 0:
        wall = line.get("wall_s")
        if isinstance(wall, (int, float)) and not isinstance(wall, bool) and wall >= 0.85 * budget_seconds:
            return f"ran {wall:.1f} s of a {budget_seconds:.0f} s budget"
    return None


def _is_clean_pass(line: Mapping[str, Any] | None, facts: Sequence[Mapping[str, Any]]) -> bool:
    if not isinstance(line, Mapping) or line.get("status") != "pass":
        return False
    if completion_screen_reason(line) is not None:
        return False
    if broken_required_keys(line, facts) or unmeasured_required_keys(line, facts):
        return False
    return True


def _resolve_fact_quote_verified(
    fact: Mapping[str, Any],
    *,
    spec_text: str | None,
    min_quote_words: int = MIN_QUOTE_WORDS,
) -> bool:
    if spec_text is not None:
        return bool(verify_quote(fact.get("quote"), spec_text, min_words=min_quote_words)["verified"])
    if isinstance(fact.get("quote_verified"), bool):
        return bool(fact["quote_verified"])
    if isinstance(fact.get("quoted"), bool):
        return bool(fact["quoted"])
    return False


def _group_escalations_by_kind(escalations: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {kind: [] for kind in ESCALATION_KINDS}
    for esc in escalations:
        kind = str(esc.get("kind") or "unmeasured")
        grouped.setdefault(kind, []).append(dict(esc))
    return grouped


def _evaluate_single_subject(
    subject_name: str,
    proposals: Sequence[Mapping[str, Any]],
    subject_lines: Mapping[str, Mapping[str, Mapping[str, Any]]],
    *,
    spec_text: str | None,
    confidence_threshold: float,
    use_known_good_screen: bool,
    fail_confirmations: Mapping[str, Mapping[str, Any]] | None,
    spec_questions: Sequence[Mapping[str, Any]],
    min_quote_words: int,
    budget_seconds: float | None = None,
    check_wall_ratio: bool = False,
) -> dict[str, Any]:
    """Evaluate screening, three-way outcome, FAIL check, and cached spec rules for one subject."""
    orig_map = subject_lines.get("original") or {}
    kg_map = subject_lines.get("known_good") or {}
    sub_map = subject_lines.get(subject_name) or {}

    present_subjects = [name for name in ("submission", "original", "known_good") if name in subject_lines]
    if subject_name not in present_subjects:
        present_subjects.append(subject_name)

    fail_entries: list[dict[str, Any]] = []
    escalations: list[dict[str, Any]] = []
    shown_unquoted_any: list[dict[str, Any]] = []
    screened_out: dict[str, dict[str, str]] = {"original": {}, "known_good": {}}
    slow_flags: list[dict[str, Any]] = []
    wall_budget_flags: list[dict[str, Any]] = []
    probe_summaries: list[dict[str, Any]] = []
    applied_spec_rules: list[dict[str, Any]] = []

    for proposal in proposals:
        pid = str(proposal["id"])
        facts = [dict(f) for f in (proposal.get("facts") or [])]
        sub_line = dict(sub_map.get(pid) or {})
        orig_line = dict(orig_map.get(pid) or {})
        kg_line = dict(kg_map.get(pid) or {})

        # Detect universal vs implementation-dependent skip across present subjects.
        lines_by_subj = {s: (subject_lines.get(s) or {}).get(pid) or {} for s in present_subjects}
        skip_subjects = [s for s in present_subjects if lines_by_subj[s].get("status") == "skip"]
        universal_skip = bool(present_subjects) and len(skip_subjects) == len(present_subjects)
        impl_dep_skip = bool(skip_subjects) and not universal_skip

        if universal_skip:
            probe_summaries.append(
                {
                    "id": pid,
                    "criterion_id": proposal.get("criterion_id"),
                    "eligible": False,
                    "universal_skip": True,
                    "implementation_dependent_skip": False,
                    "screened_reason": None,
                    "drives_internals": bool(proposal.get("drives_internals")),
                }
            )
            continue

        # Completion screen on original (and known_good when screening against known-good).
        orig_reason = (
            "implementation-dependent skip on original"
            if (impl_dep_skip and orig_line.get("status") == "skip")
            else completion_screen_reason(orig_line, budget_seconds=budget_seconds, check_wall_ratio=check_wall_ratio)
        )
        kg_reason: str | None = None
        if use_known_good_screen:
            kg_reason = (
                "implementation-dependent skip on known_good"
                if (impl_dep_skip and kg_line.get("status") == "skip")
                else completion_screen_reason(kg_line, budget_seconds=budget_seconds, check_wall_ratio=check_wall_ratio)
            )

        if orig_reason is not None:
            screened_out["original"][pid] = orig_reason
        if kg_reason is not None:
            screened_out["known_good"][pid] = kg_reason

        eligible = orig_reason is None and (not use_known_good_screen or kg_reason is None)
        drives_internals = (
            bool(proposal.get("drives_internals"))
            or bool(orig_line.get("drives_internals"))
            or bool(sub_line.get("drives_internals"))
        )

        # Record slowness and wall-budget informational flags.
        sub_wall = sub_line.get("wall_s")
        orig_wall = orig_line.get("wall_s")
        if (
            isinstance(sub_wall, (int, float))
            and not isinstance(sub_wall, bool)
            and isinstance(orig_wall, (int, float))
            and not isinstance(orig_wall, bool)
            and sub_wall >= SLOW_MIN_SECONDS
            and sub_wall >= SLOW_RATIO * max(float(orig_wall), 0.05)
        ):
            kg_wall = kg_line.get("wall_s") if kg_line else None
            slow_flags.append(
                {
                    "probe": pid,
                    "subject_wall_s": round(float(sub_wall), 3),
                    "original_wall_s": round(float(orig_wall), 3),
                    "known_good_wall_s": round(float(kg_wall), 3) if isinstance(kg_wall, (int, float)) and not isinstance(kg_wall, bool) else None,
                }
            )
        if budget_seconds is not None and budget_seconds > 0:
            for sname, sline in (("original", orig_line), ("submission", sub_line), ("known_good", kg_line)):
                sw = sline.get("wall_s")
                if isinstance(sw, (int, float)) and not isinstance(sw, bool) and sw >= 0.85 * budget_seconds:
                    wall_budget_flags.append({"probe": pid, "subject": sname, "wall_s": round(float(sw), 3), "budget_s": budget_seconds})

        probe_summaries.append(
            {
                "id": pid,
                "criterion_id": proposal.get("criterion_id"),
                "eligible": eligible,
                "universal_skip": False,
                "implementation_dependent_skip": impl_dep_skip,
                "screened_reason": orig_reason or kg_reason,
                "drives_internals": drives_internals,
                "subject_status": sub_line.get("status"),
                "original_status": orig_line.get("status"),
                "known_good_status": kg_line.get("status") if kg_line else None,
            }
        )

        if not eligible:
            continue

        # Known-good screen: ignore `required` facts broken by the known-good (when screening submission).
        ignore_keys = set(broken_required_keys(kg_line, facts)) if use_known_good_screen else set()
        orig_passed_cleanly = _is_clean_pass(orig_line, facts)
        sub_obs = observed_dict(sub_line)
        orig_obs = observed_dict(orig_line)

        sub_skipped_only = impl_dep_skip and sub_line.get("status") == "skip"
        required_facts_present = any(f.get("rule") == "required" for f in facts)
        recorded_any_issue_for_skip = False

        # Track whether any fact already triggered for this probe.
        for fact in facts:
            key = str(fact["key"])
            rule = str(fact["rule"])
            conf = float(fact.get("confidence", 0.0))
            expected = fact.get("value")
            q_verified = _resolve_fact_quote_verified(fact, spec_text=spec_text, min_quote_words=min_quote_words)
            sub_val = sub_obs.get(key)
            orig_val = orig_obs.get(key)
            entry_id = f"{pid}:{key}"

            if rule == "required":
                if sub_val is None:
                    escalations.append(
                        {
                            "entry": f"{entry_id}?",
                            "probe": pid,
                            "criterion_id": proposal.get("criterion_id"),
                            "key": key,
                            "kind": "unmeasured",
                            "kind_label": ESCALATION_KIND_LABELS["unmeasured"],
                            "rule": rule,
                            "confidence": conf,
                            "expected": expected,
                            "observed": None,
                            "original": orig_val,
                            "quote": fact.get("quote"),
                            "quote_verified": q_verified,
                            "meaning": fact.get("meaning"),
                            "reason": "implementation-dependent skip on subject" if sub_skipped_only else "fact not measured on subject",
                        }
                    )
                    recorded_any_issue_for_skip = True
                elif not values_equal(sub_val, expected):
                    if key in ignore_keys:
                        continue
                    is_regression = (not use_known_good_screen) and (subject_name == "submission") and orig_passed_cleanly
                    if conf >= confidence_threshold or is_regression:
                        # Candidate FAIL -> check drives_internals and FAIL check confirmations.
                        if drives_internals:
                            escalations.append(
                                {
                                    "entry": f"{entry_id}!",
                                    "probe": pid,
                                    "criterion_id": proposal.get("criterion_id"),
                                    "key": key,
                                    "kind": "disputed_fail",
                                    "kind_label": ESCALATION_KIND_LABELS["disputed_fail"],
                                    "rule": rule,
                                    "confidence": conf,
                                    "expected": expected,
                                    "observed": sub_val,
                                    "original": orig_val,
                                    "quote": fact.get("quote"),
                                    "quote_verified": q_verified,
                                    "meaning": fact.get("meaning"),
                                    "regression": is_regression,
                                    "reason": "drives_internals",
                                }
                            )
                            recorded_any_issue_for_skip = True
                        elif fail_confirmations is not None:
                            conf_rec = fail_confirmations.get(entry_id) or {}
                            confirmed = bool(conf_rec.get("confirmed")) and not bool(conf_rec.get("drives_internals"))
                            if confirmed:
                                fail_entries.append(
                                    {
                                        "entry": entry_id,
                                        "probe": pid,
                                        "criterion_id": proposal.get("criterion_id"),
                                        "key": key,
                                        "source": "probe_required",
                                        "confidence": conf,
                                        "expected": expected,
                                        "observed": sub_val,
                                        "original": orig_val,
                                        "regression": is_regression,
                                        "fail_check": dict(conf_rec),
                                    }
                                )
                            else:
                                escalations.append(
                                    {
                                        "entry": f"{entry_id}!",
                                        "probe": pid,
                                        "criterion_id": proposal.get("criterion_id"),
                                        "key": key,
                                        "kind": "disputed_fail",
                                        "kind_label": ESCALATION_KIND_LABELS["disputed_fail"],
                                        "rule": rule,
                                        "confidence": conf,
                                        "expected": expected,
                                        "observed": sub_val,
                                        "original": orig_val,
                                        "quote": fact.get("quote"),
                                        "quote_verified": q_verified,
                                        "meaning": fact.get("meaning"),
                                        "regression": is_regression,
                                        "reason": str(conf_rec.get("reason") or "disputed_by_fail_check"),
                                        "fail_check": dict(conf_rec),
                                    }
                                )
                            recorded_any_issue_for_skip = True
                        else:
                            fail_entries.append(
                                {
                                    "entry": entry_id,
                                    "probe": pid,
                                    "criterion_id": proposal.get("criterion_id"),
                                    "key": key,
                                    "source": "probe_required",
                                    "confidence": conf,
                                    "expected": expected,
                                    "observed": sub_val,
                                    "original": orig_val,
                                    "regression": is_regression,
                                }
                            )
                            recorded_any_issue_for_skip = True
                    else:
                        escalations.append(
                            {
                                "entry": entry_id,
                                "probe": pid,
                                "criterion_id": proposal.get("criterion_id"),
                                "key": key,
                                "kind": "low_confidence_spec_edge",
                                "kind_label": ESCALATION_KIND_LABELS["low_confidence_spec_edge"],
                                "rule": rule,
                                "confidence": conf,
                                "expected": expected,
                                "observed": sub_val,
                                "original": orig_val,
                                "quote": fact.get("quote"),
                                "quote_verified": q_verified,
                                "meaning": fact.get("meaning"),
                                "reason": f"broken required fact below confidence threshold {confidence_threshold}",
                            }
                        )
                        recorded_any_issue_for_skip = True
            elif rule == "any":
                if sub_val is not None and orig_val is not None and not values_equal(sub_val, orig_val):
                    if q_verified:
                        # Quoted `any` difference escalates WHATEVER its confidence!
                        escalations.append(
                            {
                                "entry": f"{entry_id}~",
                                "probe": pid,
                                "criterion_id": proposal.get("criterion_id"),
                                "key": key,
                                "kind": "permitted_behavior_differs",
                                "kind_label": ESCALATION_KIND_LABELS["permitted_behavior_differs"],
                                "rule": rule,
                                "confidence": conf,
                                "expected": None,
                                "observed": sub_val,
                                "original": orig_val,
                                "quote": fact.get("quote"),
                                "quote_verified": True,
                                "meaning": fact.get("meaning"),
                                "reason": "quoted permitted behaviour differs from original",
                            }
                        )
                        recorded_any_issue_for_skip = True
                    else:
                        # Unquoted `any` difference is shown, NEVER escalates!
                        shown_unquoted_any.append(
                            {
                                "entry": f"{entry_id}~",
                                "probe": pid,
                                "criterion_id": proposal.get("criterion_id"),
                                "key": key,
                                "confidence": conf,
                                "observed": sub_val,
                                "original": orig_val,
                                "quote": fact.get("quote"),
                                "quote_verified": False,
                                "meaning": fact.get("meaning"),
                            }
                        )

        # If subject skipped only on itself and had no required facts (or didn't record an issue),
        # ensure implementation-dependent skip counts as an observation and never silently passes.
        if sub_skipped_only and not recorded_any_issue_for_skip:
            escalations.append(
                {
                    "entry": f"{pid}:_skip?",
                    "probe": pid,
                    "criterion_id": proposal.get("criterion_id"),
                    "key": "_skip",
                    "kind": "unmeasured",
                    "kind_label": ESCALATION_KIND_LABELS["unmeasured"],
                    "rule": "required",
                    "confidence": 0.0,
                    "expected": None,
                    "observed": None,
                    "original": None,
                    "quote": None,
                    "quote_verified": False,
                    "meaning": "Probe skipped only on this subject while running on another subject.",
                    "reason": "implementation-dependent skip on subject",
                }
            )

        # Status-only regression fallback (when a probe has no required facts, original passed, subject failed).
        if (
            not required_facts_present
            and not use_known_good_screen
            and subject_name == "submission"
            and orig_passed_cleanly
            and sub_line.get("status") == "fail"
        ):
            if drives_internals:
                escalations.append(
                    {
                        "entry": f"{pid}:_status!",
                        "probe": pid,
                        "criterion_id": proposal.get("criterion_id"),
                        "key": "_status",
                        "kind": "disputed_fail",
                        "kind_label": ESCALATION_KIND_LABELS["disputed_fail"],
                        "rule": "required",
                        "confidence": 1.0,
                        "expected": "pass",
                        "observed": "fail",
                        "original": "pass",
                        "quote": None,
                        "quote_verified": False,
                        "meaning": "Probe regressed from pass on original to fail on submission.",
                        "regression": True,
                        "reason": "drives_internals",
                    }
                )
            else:
                fail_entries.append(
                    {
                        "entry": f"{pid}:_status",
                        "probe": pid,
                        "criterion_id": proposal.get("criterion_id"),
                        "key": "_status",
                        "source": "status_regression",
                        "confidence": 1.0,
                        "expected": "pass",
                        "observed": "fail",
                        "original": "pass",
                        "regression": True,
                    }
                )

    # Apply cached spec answers AS RULES post-judging to EVERY subject (including known-good!).
    if spec_questions:
        eligible_pids = {p["id"] for p in probe_summaries if p["eligible"]}
        drop_escalation_keys: set[tuple[str, str]] = set()
        drop_judge_fail_keys: set[tuple[str, str]] = set()
        added_cached_fail_keys: set[tuple[str, str]] = set()

        for proposal in proposals:
            pid = str(proposal["id"])
            if pid not in eligible_pids:
                continue
            sub_obs = observed_dict(sub_map.get(pid))
            for fact in proposal.get("facts") or []:
                key = str(fact["key"])
                matched = match_cached_spec_answer(proposal, fact, spec_questions)
                if matched is None:
                    continue
                qid, rule_spec = matched
                sub_val = sub_obs.get(key)
                if rule_spec["open"]:
                    drop_escalation_keys.add((pid, key))
                    drop_judge_fail_keys.add((pid, key))
                    applied_spec_rules.append(
                        {
                            "question_id": qid,
                            "probe": pid,
                            "key": key,
                            "subject": subject_name,
                            "resolution": "open",
                            "observed": sub_val,
                        }
                    )
                else:
                    req_val = rule_spec["value"]
                    if sub_val is None:
                        applied_spec_rules.append(
                            {
                                "question_id": qid,
                                "probe": pid,
                                "key": key,
                                "subject": subject_name,
                                "resolution": "unmeasured",
                                "expected": req_val,
                                "observed": None,
                            }
                        )
                    elif values_equal(sub_val, req_val):
                        drop_escalation_keys.add((pid, key))
                        drop_judge_fail_keys.add((pid, key))
                        applied_spec_rules.append(
                            {
                                "question_id": qid,
                                "probe": pid,
                                "key": key,
                                "subject": subject_name,
                                "resolution": "met",
                                "expected": req_val,
                                "observed": sub_val,
                            }
                        )
                    else:
                        drop_escalation_keys.add((pid, key))
                        drop_judge_fail_keys.add((pid, key))
                        if (pid, key) not in added_cached_fail_keys:
                            fail_entries.append(
                                {
                                    "entry": f"{pid}:{key}#",
                                    "probe": pid,
                                    "criterion_id": proposal.get("criterion_id"),
                                    "key": key,
                                    "source": "cached_spec_answer",
                                    "question_id": qid,
                                    "confidence": 1.0,
                                    "expected": req_val,
                                    "observed": sub_val,
                                    "original": observed_dict(orig_map.get(pid)).get(key),
                                    "regression": False,
                                }
                            )
                            added_cached_fail_keys.add((pid, key))
                        applied_spec_rules.append(
                            {
                                "question_id": qid,
                                "probe": pid,
                                "key": key,
                                "subject": subject_name,
                                "resolution": "broken",
                                "expected": req_val,
                                "observed": sub_val,
                            }
                        )

        if drop_judge_fail_keys:
            fail_entries = [
                f
                for f in fail_entries
                if not (
                    (f["probe"], f["key"]) in drop_judge_fail_keys
                    and f.get("source") != "cached_spec_answer"
                )
            ]
        if drop_escalation_keys:
            escalations = [
                esc
                for esc in escalations
                if not (
                    (esc["probe"], esc["key"]) in drop_escalation_keys
                    and esc["kind"] in {"permitted_behavior_differs", "low_confidence_spec_edge", "disputed_fail"}
                )
            ]

    outcome = "FAIL" if fail_entries else ("ESCALATE" if escalations else "PASS")
    return {
        "subject": subject_name,
        "outcome": outcome,
        "fail": fail_entries,
        "escalations": escalations,
        "escalations_by_kind": _group_escalations_by_kind(escalations),
        "shown_unquoted_any": shown_unquoted_any,
        "screened_out": screened_out,
        "slow_flags": slow_flags,
        "wall_budget_flags": wall_budget_flags,
        "applied_spec_rules": applied_spec_rules,
        "probes": probe_summaries,
    }


def evaluate_probe_outcomes(
    proposals: Sequence[Mapping[str, Any]],
    subject_lines: Mapping[str, Mapping[str, Mapping[str, Any]]],
    *,
    spec_text: str | None = None,
    confidence_threshold: float = CONFIDENCE_THRESHOLD,
    has_known_good: bool | None = None,
    fail_confirmations: Mapping[str, Mapping[str, Any]] | None = None,
    known_good_fail_confirmations: Mapping[str, Mapping[str, Any]] | None = None,
    spec_questions: Sequence[Mapping[str, Any]] = (),
    min_quote_words: int = MIN_QUOTE_WORDS,
    budget_seconds: float | None = None,
    check_wall_ratio: bool = False,
) -> dict[str, Any]:
    """Evaluate screening, three-way outcome, FAIL checks, and cached spec rules across subjects.

    Pure deterministic engine function used both by live `probe run` pipelines and offline replays.
    """
    kg_present = ("known_good" in subject_lines and bool(subject_lines.get("known_good"))) if has_known_good is None else bool(has_known_good)

    sub_eval = _evaluate_single_subject(
        "submission",
        proposals,
        subject_lines,
        spec_text=spec_text,
        confidence_threshold=confidence_threshold,
        use_known_good_screen=kg_present,
        fail_confirmations=fail_confirmations,
        spec_questions=spec_questions,
        min_quote_words=min_quote_words,
        budget_seconds=budget_seconds,
        check_wall_ratio=check_wall_ratio,
    )

    subjects_out: dict[str, dict[str, Any]] = {"submission": sub_eval}

    # Also evaluate known_good (as a subject, WITHOUT self-screening!) and original so cached
    # spec answers applied as rules verify every subject including the known-good!
    if "known_good" in subject_lines and subject_lines.get("known_good"):
        subjects_out["known_good"] = _evaluate_single_subject(
            "known_good",
            proposals,
            subject_lines,
            spec_text=spec_text,
            confidence_threshold=confidence_threshold,
            use_known_good_screen=False,
            fail_confirmations=known_good_fail_confirmations,
            spec_questions=spec_questions,
            min_quote_words=min_quote_words,
            budget_seconds=budget_seconds,
            check_wall_ratio=check_wall_ratio,
        )
    if "original" in subject_lines and subject_lines.get("original"):
        subjects_out["original"] = _evaluate_single_subject(
            "original",
            proposals,
            subject_lines,
            spec_text=spec_text,
            confidence_threshold=confidence_threshold,
            use_known_good_screen=False,
            fail_confirmations=None,
            spec_questions=spec_questions,
            min_quote_words=min_quote_words,
            budget_seconds=budget_seconds,
            check_wall_ratio=check_wall_ratio,
        )

    return {
        "outcome": sub_eval["outcome"],
        "confidence_threshold": confidence_threshold,
        "has_known_good": kg_present,
        "fail": sub_eval["fail"],
        "escalations": sub_eval["escalations"],
        "escalations_by_kind": sub_eval["escalations_by_kind"],
        "shown_unquoted_any": sub_eval["shown_unquoted_any"],
        "screened_out": sub_eval["screened_out"],
        "slow_flags": sub_eval["slow_flags"],
        "wall_budget_flags": sub_eval["wall_budget_flags"],
        "applied_spec_rules": sub_eval["applied_spec_rules"],
        "probes": sub_eval["probes"],
        "subjects": subjects_out,
    }


def combine_outcomes(outcomes: Sequence[str]) -> str:
    """Combine multiple judge-run outcomes by severity (`FAIL` > `ESCALATE` > `PASS`)."""
    if not outcomes:
        return "PASS"
    return max(outcomes, key=lambda item: OUTCOME_SEVERITY.get(str(item), 0))


# ---------------------------------------------------------------------------
# Sandboxed Probe Writer & Per-Probe Process Execution
# ---------------------------------------------------------------------------


def _extract_probe_line(stdout_text: str, probe_id: str) -> dict[str, Any] | None:
    """Parse the probe's single JSON line from stdout, enforcing exact `id` match."""
    candidates: list[dict[str, Any]] = []
    for raw_line in stdout_text.splitlines():
        line = raw_line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            candidates.append(parsed)
    for item in reversed(candidates):
        if item.get("id") == probe_id:
            return item
    return None


def _resolve_probe_runner_command(
    probe_dir: Path,
    subject_dir: Path,
    probe_id: str,
    *,
    explicit_runner: str | Sequence[str] | None = None,
    in_container: bool = False,
) -> tuple[list[str] | str, bool]:
    manifest_file = probe_dir / "probe-runner.json"
    template: str | list[str] | None = None
    if explicit_runner is not None:
        template = list(explicit_runner) if not isinstance(explicit_runner, str) else explicit_runner
    elif manifest_file.is_file():
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        if isinstance(manifest, dict) and manifest.get("command"):
            cmd_val = manifest["command"]
            template = list(cmd_val) if isinstance(cmd_val, list) else str(cmd_val)
    if template is None:
        probes_py = probe_dir / "probes.py"
        if not probes_py.is_file():
            raise HarneloopError(
                f"Probe writer produced neither `probe-runner.json` nor `probes.py` in `{probe_dir}`"
            )
        if in_container:
            return ["python3", "-I", "-B", f"{CONTAINER_PROBES}/probes.py", CONTAINER_WORKSPACE, probe_id], False
        return [sys.executable, "-I", "-B", str(probes_py), str(subject_dir), probe_id], False

    mapping = {
        "probe_dir": CONTAINER_PROBES if in_container else str(probe_dir),
        "subject_dir": CONTAINER_WORKSPACE if in_container else str(subject_dir),
        "probe_id": probe_id,
    }
    if isinstance(template, list):
        expanded = [str(part).format(**mapping) for part in template]
        return expanded, False
    return str(template).format(**mapping), True


def execute_probe_process(
    probe_dir: Path,
    subject_source: Path,
    probe_id: str,
    *,
    timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    probe_runner: str | Sequence[str] | None = None,
    base_env: Mapping[str, str] | None = None,
    docker_image: str | None = None,
) -> dict[str, Any]:
    """Execute ONE probe in its own fresh process with its own timeout against a temp copy of `subject_source`."""
    temp_root = Path(tempfile.mkdtemp(prefix=f"harneloop-probe-{probe_id}-"))
    try:
        subject_copy = temp_root / "subject"
        if subject_source.exists():
            _copy_source_to_workspace(subject_source, subject_copy)
        else:
            subject_copy.mkdir(parents=True, exist_ok=True)

        argv, _ = _resolve_probe_runner_command(
            probe_dir.resolve(), subject_copy, probe_id,
            explicit_runner=probe_runner, in_container=docker_image is not None,
        )
        env, _ = scrub_gate_check_env(base_env)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        exit_code, stdout_text, stderr_text, timed_out, wall_s, error = run_check_process(
            argv, cwd=subject_copy if docker_image is not None else temp_root,
            env=env, timeout=timeout_seconds, docker_image=docker_image, probe_dir=probe_dir.resolve(),
        )
        if exit_code not in (0, None) and not error:
            error = f"Probe process exited with status {exit_code}"
        if timed_out or error:
            return {
                "id": probe_id,
                "execution_mode": check_mode(docker_image),
                "status": "timeout" if timed_out else "error",
                "detail": f"Probe killed after {timeout_seconds}s timeout" if timed_out else str(error),
                "observed": {},
                "observed_doc": {},
                "metrics": {},
                "completion": None,
                "drives_internals": False,
                "wall_s": wall_s,
                "timed_out": timed_out,
                "exit_code": exit_code,
            }

        parsed = _extract_probe_line(stdout_text, probe_id)
        if parsed is None:
            err_excerpt = (stderr_text or stdout_text).strip()[:500]
            return {
                "id": probe_id,
                "execution_mode": check_mode(docker_image),
                "status": "no_output",
                "detail": f"Probe exited ({exit_code}) with no JSON result line: {err_excerpt}",
                "observed": {},
                "observed_doc": {},
                "metrics": {},
                "completion": None,
                "drives_internals": False,
                "wall_s": wall_s,
                "timed_out": False,
                "exit_code": exit_code,
            }

        return {
            "id": str(parsed.get("id") or probe_id),
            "execution_mode": check_mode(docker_image),
            "status": str(parsed.get("status") or "error"),
            "detail": str(parsed.get("detail") or ""),
            "observed": dict(parsed["observed"]) if isinstance(parsed.get("observed"), Mapping) else {},
            "observed_doc": dict(parsed["observed_doc"]) if isinstance(parsed.get("observed_doc"), Mapping) else {},
            "metrics": dict(parsed["metrics"]) if isinstance(parsed.get("metrics"), Mapping) else {},
            "completion": dict(parsed["completion"]) if isinstance(parsed.get("completion"), Mapping) else None,
            "drives_internals": parsed.get("drives_internals") if isinstance(parsed.get("drives_internals"), bool) else None,
            "wall_s": wall_s,
            "timed_out": False,
            "exit_code": exit_code,
        }
    finally:
        _rmtree_force(temp_root)


def execute_probes_on_subject(
    probe_dir: Path,
    subject_source: Path,
    proposals: Sequence[Mapping[str, Any]],
    *,
    timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    probe_runner: str | Sequence[str] | None = None,
    base_env: Mapping[str, str] | None = None,
    docker_image: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Run every probe serially, each in its own process with its own timeout, on one subject."""
    results: dict[str, dict[str, Any]] = {}
    for proposal in proposals:
        pid = str(proposal["id"])
        per_probe_timeout = float(proposal.get("timeout_seconds") or timeout_seconds)
        results[pid] = execute_probe_process(
            probe_dir,
            subject_source,
            pid,
            timeout_seconds=per_probe_timeout,
            probe_runner=probe_runner,
            docker_image=docker_image,
            base_env=base_env,
        )
    return results


def _smoke_contract_problems(
    lines: Mapping[str, Mapping[str, Any]],
    proposals: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Collect contract-only errors from a smoke run on `original` (never pass/fail values)."""
    problems: list[str] = []
    for prop in proposals:
        pid = str(prop["id"])
        line = lines.get(pid) or {}
        status = line.get("status")
        if status in ("skip", "timeout"):
            continue
        if status in ("no_output", "error"):
            problems.append(f"Probe `{pid}` contract error ({status}): {line.get('detail', '')[:300]}")
            continue
        obs = line.get("observed") if isinstance(line.get("observed"), Mapping) else {}
        missing_keys = [str(f["key"]) for f in prop.get("facts") or [] if str(f["key"]) not in obs]
        if missing_keys:
            problems.append(f"Probe `{pid}` missing named fact keys in `observed`: {', '.join(missing_keys)}")
        comp = line.get("completion")
        counts_ok = isinstance(comp, Mapping) and all(
            isinstance(comp.get(k), int) and not isinstance(comp.get(k), bool)
            for k in ("iterations_planned", "iterations_completed")
        )
        if not counts_ok or not isinstance(comp.get("workload_completed") if isinstance(comp, Mapping) else None, bool):
            problems.append(
                f"Probe `{pid}` missing valid `completion` record (`workload_completed`, `iterations_planned`, `iterations_completed`)"
            )
        if not isinstance(line.get("drives_internals"), bool):
            problems.append(f"Probe `{pid}` missing boolean `drives_internals` declaration")
    return problems


def write_probes_sandboxed(
    unit_root: Path,
    *,
    writer_profile_name: str,
    proposals: Sequence[Mapping[str, Any]],
    spec_text: str,
    original_dir: Path | None,
    dest_probe_dir: Path,
    contract_path: Path | None = None,
    probe_runner: str | Sequence[str] | None = None,
    probe_timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    repair_rounds: int = 1,
    base_env: Mapping[str, str] | None = None,
    source_codex_home: Path | None = None,
    docker_image: str | None = None,
) -> dict[str, Any]:
    """Run a sandboxed probe writer with NO access to the submission or known-good."""
    profile = read_profile(unit_root, writer_profile_name)
    contract = load_probe_contract(unit_root, contract_path=contract_path)

    sandbox = Path(tempfile.mkdtemp(prefix="harneloop-probe-writer-"))
    try:
        (sandbox / "spec.md").write_text(spec_text, encoding="utf-8", newline="\n")
        (sandbox / "CONTRACT.md").write_text(contract["text"], encoding="utf-8", newline="\n")
        (sandbox / "proposals.json").write_text(json.dumps(list(proposals), indent=2) + "\n", encoding="utf-8", newline="\n")
        orig_copy = sandbox / "original"
        if original_dir is not None and original_dir.exists():
            _copy_source_to_workspace(original_dir, orig_copy)
        listing = sorted(p.relative_to(sandbox).as_posix() for p in sandbox.rglob("*") if p.is_file())
        (sandbox / "FILES.txt").write_text("\n".join(listing) + "\n", encoding="utf-8", newline="\n")

        writer_system = (
            "You implement executable probes for a Harneloop acceptance harness. "
            "Follow CONTRACT.md strictly using only the public interface in spec.md and original/. "
            "Never choose `skip` dynamically at runtime. Record every named fact key in `observed`, "
            "a boolean `drives_internals`, and a `completion` record on every non-skip line."
        )
        base_prompt = (
            "Read CONTRACT.md, spec.md, proposals.json, and the original workspace listed in FILES.txt. "
            "Implement every proposal in proposals.json so each probe can run in its own process. "
            "Write `probes.py` (or `probe-runner.json` plus your probe files) inside this working directory."
        )
        extra_env = {
            "HARNELOOP_PROPOSALS_FILE": str(sandbox / "proposals.json"),
            "HARNELOOP_SPEC_FILE": str(sandbox / "spec.md"),
            "HARNELOOP_CONTRACT_FILE": str(sandbox / "CONTRACT.md"),
            "HARNELOOP_PROBE_MANIFEST_OUT": str(sandbox / "probe-runner.json"),
        }
        if orig_copy.exists():
            extra_env["HARNELOOP_ORIGINAL_DIR"] = str(orig_copy)

        writer_runs: list[dict[str, Any]] = []
        smoke_problems: list[str] = []

        for attempt_idx in range(1 + max(0, int(repair_rounds))):
            prompt = base_prompt
            if attempt_idx > 0 and smoke_problems:
                prompt += (
                    "\n\nRunning your written probe(s) against the original workspace produced the contract "
                    "errors below (only contract/runtime errors are shown, never pass/fail values). Fix them "
                    "without changing what each probe tests:\n\n"
                    + "\n".join(f"- {p}" for p in smoke_problems)
                )
            res = run_clean_structured_adapter(
                profile,
                role="probe_writer",
                system_prompt=writer_system,
                prompt_text=prompt,
                workdir=sandbox,
                extra_env=extra_env,
                base_env=base_env,
                source_codex_home=source_codex_home,
                require_json=False,
            )
            writer_runs.append(
                {
                    "attempt": attempt_idx + 1,
                    "adapter": res.adapter,
                    "exit_code": res.exit_code,
                    "duration_seconds": res.duration_seconds,
                    "timed_out": res.timed_out,
                    "blocked_reason": res.blocked_reason,
                    "usage": res.usage,
                    "isolation_fingerprint": res.isolation_fingerprint,
                }
            )
            if res.blocked_reason:
                raise HarneloopError(f"Probe writer blocked: {res.blocked_reason}")
            if res.timed_out:
                raise HarneloopError(f"Probe writer timed out after {res.duration_seconds}s")

            for path in sandbox.rglob("*"):
                if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                    raise HarneloopError("Probe writer output must contain only regular files and directories")
            has_probe_entry = (sandbox / "probes.py").is_file() or (sandbox / "probe-runner.json").is_file()
            if not has_probe_entry:
                smoke_problems = ["No `probes.py` or `probe-runner.json` was written in the working directory."]
                continue

            if original_dir is not None and original_dir.exists() and attempt_idx < max(0, int(repair_rounds)):
                smoke_lines = execute_probes_on_subject(
                    sandbox,
                    original_dir,
                    proposals,
                    timeout_seconds=probe_timeout_seconds,
                    probe_runner=probe_runner,
                    docker_image=docker_image,
                    base_env=base_env,
                )
                smoke_problems = _smoke_contract_problems(smoke_lines, proposals)
                if not smoke_problems:
                    break
            else:
                smoke_problems = []
                break

        if not ((sandbox / "probes.py").is_file() or (sandbox / "probe-runner.json").is_file()):
            raise HarneloopError("Probe writer did not produce `probes.py` or `probe-runner.json`")

        # Copy written probe files (excluding original/ and spec/proposals boilerplate) to dest_probe_dir under lock.
        dest_key = hashlib.sha256(str(dest_probe_dir.resolve()).encode("utf-8")).hexdigest()[:12]
        with file_lock(harness_lock_path(unit_root, f"probes-{dest_key}")):
            if dest_probe_dir.exists():
                _rmtree_force(dest_probe_dir)
            dest_probe_dir.mkdir(parents=True, exist_ok=True)
            copied_files: list[str] = []
            skip_top = {"original", "spec.md", "CONTRACT.md", "proposals.json", "FILES.txt", "__pycache__"}
            for item in sorted(sandbox.iterdir(), key=lambda p: p.name):
                if item.name in skip_top:
                    continue
                target = dest_probe_dir / item.name
                if item.is_dir():
                    shutil.copytree(item, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                    copied_files.append(f"{item.name}/")
                elif item.is_file():
                    shutil.copy2(item, target)
                    copied_files.append(item.name)

        return {
            "writer_profile": profile["name"],
            "smoke_execution_mode": check_mode(docker_image),
            "probe_dir": str(dest_probe_dir),
            "written_files": copied_files,
            "writer_runs": writer_runs,
            "smoke_problems": smoke_problems,
        }
    finally:
        _rmtree_force(sandbox)


# ---------------------------------------------------------------------------
# FAIL Check (Re-Derivation + Second Writer)
# ---------------------------------------------------------------------------


def _run_fail_check_derive(
    unit_root: Path,
    *,
    derive_profile_name: str,
    proposal: Mapping[str, Any],
    failing_keys: Sequence[str],
    spec_text: str,
    archive_dir: Path | None = None,
    base_env: Mapping[str, str] | None = None,
    source_codex_home: Path | None = None,
) -> dict[str, Any]:
    """Blind expected-value re-derivation (spec, scenario, fact meaning & quote; NEVER expected value)."""
    profile = read_profile(unit_root, derive_profile_name)
    policy = load_fail_check_policy(unit_root)
    facts_by_key = {str(f["key"]): f for f in proposal.get("facts") or []}
    # Strip expected `value` strictly from the re-derivation packet!
    clean_facts = [
        {
            "key": key,
            "meaning": str(facts_by_key[key].get("meaning") or ""),
            "quote": facts_by_key[key].get("quote"),
        }
        for key in failing_keys
        if key in facts_by_key
    ]
    packet = {
        "spec_text": spec_text,
        "probe": {
            "id": str(proposal["id"]),
            "clause": str(proposal.get("clause") or ""),
            "scenario": str(proposal.get("scenario") or ""),
            "observable": str(proposal.get("observable") or ""),
        },
        "facts": clean_facts,
    }
    fact_lines = [
        f"- `{f['key']}`: {f['meaning']} Ruled on: {json.dumps(f['quote'])}" for f in clean_facts
    ]
    prompt = (
        f"Specification:\n\n{spec_text}\n\n"
        f"Probe `{proposal['id']}`\n\n"
        f"Clause: {proposal.get('clause')}\n\n"
        f"Scenario: {proposal.get('scenario')}\n\n"
        f"Observable: {proposal.get('observable')}\n\n"
        f"Facts to derive:\n" + "\n".join(fact_lines) + "\n"
    )
    res = run_clean_structured_adapter(
        profile,
        role="fail_check_derive",
        system_prompt=policy["text"],
        prompt_text=prompt,
        output_schema=FAIL_CHECK_DERIVE_OUTPUT_SCHEMA,
        packet=packet,
        base_env=base_env,
        source_codex_home=source_codex_home,
        archive_dir=archive_dir,
        archive_prefix=f"derive-{proposal['id']}",
    )
    if res.blocked_reason or res.timed_out or res.data is None:
        return {
            "ok": False,
            "error": res.blocked_reason or res.parse_error or "re-derivation failed",
            "facts": {},
            "usage": res.usage,
        }
    derived_by_key: dict[str, dict[str, Any]] = {}
    for item in res.data.get("facts") or []:
        if isinstance(item, Mapping) and item.get("key"):
            derived_by_key[str(item["key"])] = dict(item)
    return {
        "ok": True,
        "error": None,
        "facts": derived_by_key,
        "usage": res.usage,
    }


def _fail_check_keys(
    candidate_fails: Sequence[Mapping[str, Any]],
    proposals_by_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[str]]:
    keys_by_probe: dict[str, list[str]] = {}
    for item in candidate_fails:
        pid = str(item["probe"])
        key = str(item["key"])
        if pid in proposals_by_id and key != "_status":
            keys_by_probe.setdefault(pid, [])
            if key not in keys_by_probe[pid]:
                keys_by_probe[pid].append(key)

    return keys_by_probe


def evaluate_recorded_fail_check(
    *,
    candidate_fails: Sequence[Mapping[str, Any]],
    proposals_by_id: Mapping[str, Mapping[str, Any]],
    derive_records: Mapping[str, Mapping[str, Any]],
    second_execs: Sequence[Mapping[str, Mapping[str, Any]]],
    writer_meta: Mapping[str, Any] | None = None,
    require_original: bool = True,
) -> dict[str, Any]:
    """Score blind derivations and two independent writer executions without I/O.

    Each execution maps subject names to probe-id-indexed result lines. Missing
    evidence cannot confirm a failure. The same rule is used by live and replay.
    """
    keys_by_probe = _fail_check_keys(candidate_fails, proposals_by_id)
    if not keys_by_probe:
        return {"ran": False, "confirmations": {}, "derive": {}, "second_writer": None}
    if len(second_execs) > 2:
        raise HarneloopError("The FAIL check accepts at most two second-writer executions")

    # Combine derive + second-writer (either of 2 executions) confirmations per failing fact.
    confirmations: dict[str, dict[str, Any]] = {}
    for pid, keys in keys_by_probe.items():
        prop = proposals_by_id[pid]
        facts_by_key = {str(f["key"]): f for f in prop.get("facts") or []}
        d_rec = derive_records.get(pid) or {"ok": False, "error": "missing re-derivation"}
        d_facts = d_rec.get("facts") or {}

        for key in keys:
            expected = facts_by_key[key].get("value")
            df = d_facts.get(key)
            if not d_rec.get("ok"):
                d_status = f"error: {d_rec.get('error')}"
            elif df is None:
                d_status = "missing"
            elif not df.get("determined"):
                d_status = "undetermined"
            elif values_equal(df.get("value"), expected):
                d_status = "agrees"
            else:
                d_status = "disagrees"

            w_statuses: list[str] = []
            second_drives_internals = False
            for ex in second_execs:
                o_line = (ex.get("original") or {}).get(pid) or {}
                s_line = (ex.get("submission") or {}).get(pid) or {}
                if require_original:
                    o_screen = completion_screen_reason(o_line)
                    if o_line.get("status") not in {"pass", "fail"}:
                        o_screen = o_screen or "no control measurement"
                    if o_screen is not None:
                        w_statuses.append(f"screened: {o_screen}")
                        continue
                if bool(o_line.get("drives_internals")) or bool(s_line.get("drives_internals")):
                    second_drives_internals = True
                    w_statuses.append("drives_internals")
                    continue
                # An unfinished submission may have measured the fact already.
                # A writer error, a skipped probe, or a failed process did not.
                s_obs = observed_dict(s_line)
                if (s_line.get("status") not in {"pass", "fail"}
                        or s_line.get("exit_code") not in (None, 0)
                        or o_line.get("exit_code") not in (None, 0)
                        or s_obs.get(key) is None):
                    w_statuses.append("unmeasured")
                elif not values_equal(s_obs[key], expected):
                    w_statuses.append("reproduced")
                else:
                    w_statuses.append("not_reproduced")

            reproduced_either = any(st == "reproduced" for st in w_statuses)
            confirmed = (d_status == "agrees") and reproduced_either and not second_drives_internals
            reason = "confirmed"
            if second_drives_internals:
                reason = "second_writer_drives_internals"
            elif d_status != "agrees" and not reproduced_either:
                reason = f"disputed_by_both (derive={d_status}, second_writer={w_statuses})"
            elif d_status != "agrees":
                reason = f"disputed_by_rederivation ({d_status})"
            elif not reproduced_either:
                reason = f"disputed_by_second_writer ({w_statuses})"

            confirmations[f"{pid}:{key}"] = {
                "probe": pid,
                "key": key,
                "confirmed": confirmed,
                "drives_internals": second_drives_internals,
                "derive_status": d_status,
                "derived_value": df.get("value") if isinstance(df, Mapping) else None,
                "second_writer_statuses": w_statuses,
                "reason": reason,
            }

    record = {
        "ran": True,
        "confirmations": confirmations,
        "derive": derive_records,
        "second_writer": {
            **(writer_meta or {}),
            "executions": second_execs,
        },
    }
    return record


def execute_fail_check(
    unit_root: Path,
    *,
    candidate_fails: Sequence[Mapping[str, Any]],
    proposals_by_id: Mapping[str, Mapping[str, Any]],
    spec_text: str,
    derive_profile_name: str,
    writer_profile_name: str,
    submission_dir: Path,
    original_dir: Path | None,
    dest_dir: Path,
    probe_runner: str | Sequence[str] | None = None,
    probe_timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    base_env: Mapping[str, str] | None = None,
    source_codex_home: Path | None = None,
    docker_image: str | None = None,
) -> dict[str, Any]:
    """Confirm or dispute every candidate FAIL via blind re-derivation AND a fresh second writer (2 executions)."""
    keys_by_probe = _fail_check_keys(candidate_fails, proposals_by_id)
    if not keys_by_probe:
        return {"ran": False, "confirmations": {}, "derive": {}, "second_writer": None}

    fc_dir = dest_dir / "fail-check"
    fc_dir.mkdir(parents=True, exist_ok=True)

    # 1. Blind re-derivation per failing probe.
    derive_records: dict[str, dict[str, Any]] = {}
    for pid, keys in keys_by_probe.items():
        derive_records[pid] = _run_fail_check_derive(
            unit_root,
            derive_profile_name=derive_profile_name,
            proposal=proposals_by_id[pid],
            failing_keys=keys,
            spec_text=spec_text,
            archive_dir=fc_dir,
            base_env=base_env,
            source_codex_home=source_codex_home,
        )

    # 2. Second writer implements ONLY the failing probe(s), then runs TWICE on original & submission.
    failing_proposals = [proposals_by_id[pid] for pid in keys_by_probe]
    second_writer_dir = fc_dir / "second-writer"
    writer_meta = write_probes_sandboxed(
        unit_root,
        writer_profile_name=writer_profile_name,
        proposals=failing_proposals,
        spec_text=spec_text,
        original_dir=original_dir,
        dest_probe_dir=second_writer_dir,
        probe_runner=probe_runner,
        probe_timeout_seconds=probe_timeout_seconds,
        docker_image=docker_image,
        base_env=base_env,
        source_codex_home=source_codex_home,
    )

    second_execs: list[dict[str, dict[str, Any]]] = []
    for _exec_idx in range(2):
        orig_lines = (
            execute_probes_on_subject(
                second_writer_dir,
                original_dir,
                failing_proposals,
                timeout_seconds=probe_timeout_seconds,
                probe_runner=probe_runner,
                docker_image=docker_image,
                base_env=base_env,
            )
            if original_dir is not None and original_dir.exists()
            else {}
        )
        sub_lines = execute_probes_on_subject(
            second_writer_dir,
            submission_dir,
            failing_proposals,
            timeout_seconds=probe_timeout_seconds,
            probe_runner=probe_runner,
            docker_image=docker_image,
            base_env=base_env,
        )
        second_execs.append({"original": orig_lines, "submission": sub_lines})

    record = evaluate_recorded_fail_check(
        candidate_fails=candidate_fails,
        proposals_by_id=proposals_by_id,
        derive_records=derive_records,
        second_execs=second_execs,
        writer_meta=writer_meta,
        require_original=original_dir is not None and original_dir.exists(),
    )
    _write_json_atomic(fc_dir / "fail-check.json", record)
    return record


# ---------------------------------------------------------------------------
# High-Level Commands: `probe list`, `probe run`, and Trial Judge Hook
# ---------------------------------------------------------------------------


def _locate_judge_and_probes_dirs(
    unit_root: Path,
    *,
    trial_id: str | None = None,
    run_id: str | None = None,
    review_path: Path | None = None,
) -> tuple[Path | None, Path, dict[str, Any]]:
    unit_root = unit_root.resolve()
    trial_data: dict[str, Any] = {}
    if trial_id is not None:
        safe_tid = _validate_safe_id(trial_id, "trial ID")
        tdir = unit_root / "trials" / safe_tid
        if not (tdir / "trial.yaml").is_file():
            raise HarneloopError(f"Trial does not exist: {safe_tid}")
        trial_data = read_yaml(tdir / "trial.yaml")
        rev = review_path or (tdir / "judge" / "review.json")
        return (rev if rev.is_file() else None), (tdir / "probes"), trial_data
    if run_id is not None:
        rdir = unit_root / "runtime" / "runs" / _validate_safe_id(run_id, "run ID")
        if not rdir.is_dir():
            raise HarneloopError(f"Run does not exist: {run_id}")
        rev = review_path or (rdir / "judge" / "review.json")
        return (rev if rev.is_file() else None), (rdir / "probes"), {}
    if review_path is not None:
        resolved = _resolve_unit_or_absolute_path(unit_root, str(review_path))
        if not resolved.is_file():
            raise HarneloopError(f"Judge review file does not exist: {resolved}")
        return resolved, resolved.parent.parent / "probes", {}
    # Fallback: latest trial or run with probes/judge
    trials_dir = unit_root / "trials"
    if trials_dir.is_dir():
        for tdir in sorted(trials_dir.glob("trial-*"), reverse=True):
            if (tdir / "judge" / "review.json").is_file() or (tdir / "probes" / "results.json").is_file():
                trial_data = read_yaml(tdir / "trial.yaml") if (tdir / "trial.yaml").is_file() else {}
                rev = tdir / "judge" / "review.json"
                return (rev if rev.is_file() else None), (tdir / "probes"), trial_data
    return None, unit_root / "probes", {}


def list_probes(
    unit_root: Path,
    *,
    trial_id: str | None = None,
    run_id: str | None = None,
    review_path: Path | None = None,
) -> list[dict[str, Any]]:
    """List proposed and/or executed probes for a trial, run, or unit."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    rev_path, probes_dir, _ = _locate_judge_and_probes_dirs(
        unit_root,
        trial_id=trial_id,
        run_id=run_id,
        review_path=review_path,
    )
    proposals: list[dict[str, Any]] = []
    if rev_path is not None and rev_path.is_file():
        rev_doc = json.loads(rev_path.read_text(encoding="utf-8"))
        review_obj = rev_doc.get("review") if isinstance(rev_doc.get("review"), dict) else rev_doc
        proposals = [dict(p) for p in (review_obj.get("probes") or []) if isinstance(p, dict)]

    results_doc: dict[str, Any] = {}
    results_file = probes_dir / "results.json"
    if results_file.is_file():
        results_doc = json.loads(results_file.read_text(encoding="utf-8"))
        if not proposals:
            proposals = [dict(p) for p in (results_doc.get("proposals") or []) if isinstance(p, dict)]

    eval_by_pid = {
        str(p["id"]): p
        for p in ((results_doc.get("evaluation") or {}).get("probes") or [])
        if isinstance(p, Mapping) and p.get("id")
    }
    sub_lines = (results_doc.get("subject_lines") or {}).get("submission") or {}

    rows: list[dict[str, Any]] = []
    for prop in proposals:
        pid = str(prop["id"])
        ev = eval_by_pid.get(pid) or {}
        sline = sub_lines.get(pid) or {}
        rows.append(
            {
                "id": pid,
                "criterion_id": prop.get("criterion_id"),
                "strength": prop.get("strength"),
                "clause": prop.get("clause"),
                "drives_internals": bool(prop.get("drives_internals") or ev.get("drives_internals")),
                "fact_count": len(prop.get("facts") or []),
                "executed": bool(sline),
                "submission_status": sline.get("status"),
                "wall_s": sline.get("wall_s"),
                "eligible": ev.get("eligible"),
                "screened_reason": ev.get("screened_reason"),
            }
        )
    return rows


def _record_probe_verdicts(
    unit_root: Path,
    run_id: str,
    *,
    criteria: Sequence[Mapping[str, Any]],
    proposals: Sequence[Mapping[str, Any]],
    evaluation: Mapping[str, Any],
    evidence_file: Path,
    judge_config_id: str | None = None,
    review_obj: Mapping[str, Any] | None = None,
    review_file: Path | None = None,
    routing: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Convert executed probe outcomes into `executed_probe` verdicts (and judge verdicts for pure judged/visual)."""
    verdicts_added: list[dict[str, Any]] = []
    probes_by_criterion: dict[str, list[str]] = {}
    for prop in proposals:
        cid = prop.get("criterion_id")
        if cid:
            probes_by_criterion.setdefault(str(cid), []).append(str(prop["id"]))
        elif len(criteria) == 1:
            probes_by_criterion.setdefault(str(criteria[0]["id"]), []).append(str(prop["id"]))

    fail_by_pid: dict[str, list[dict[str, Any]]] = {}
    for item in evaluation.get("fail") or []:
        fail_by_pid.setdefault(str(item["probe"]), []).append(dict(item))
    esc_by_pid: dict[str, list[dict[str, Any]]] = {}
    for item in evaluation.get("escalations") or []:
        esc_by_pid.setdefault(str(item["probe"]), []).append(dict(item))
    summary_by_pid = {str(p["id"]): p for p in (evaluation.get("probes") or []) if isinstance(p, Mapping)}

    routed_by_id = {
        str(r["id"]): r for r in ((routing or {}).get("criteria") or []) if isinstance(r, Mapping) and r.get("id")
    }
    judge_crit_by_id = {
        str(c["id"]): c for c in ((review_obj or {}).get("criteria") or []) if isinstance(c, Mapping) and c.get("id")
    }

    target_criteria = list(criteria)
    if not target_criteria and probes_by_criterion:
        target_criteria = [{"id": cid, "kind": "computed"} for cid in probes_by_criterion]

    for crit in target_criteria:
        cid = str(crit["id"])
        pids = probes_by_criterion.get(cid) or []
        if pids:
            crit_fails = [f for pid in pids for f in fail_by_pid.get(pid, [])]
            crit_escs = [e for pid in pids for e in esc_by_pid.get(pid, [])]
            eligible_ran = [
                pid for pid in pids if summary_by_pid.get(pid, {}).get("eligible") is True
            ]
            if crit_fails:
                result = "fail"
                note = f"Executed probe FAIL: {', '.join(f['entry'] for f in crit_fails)}"
                if crit_escs:
                    note += f"; escalations: {', '.join(e['entry'] for e in crit_escs)}"
            elif crit_escs:
                result = "inconclusive"
                esc_summary = ", ".join(f"{e['entry']} ({e['kind']})" for e in crit_escs)
                note = f"Executed probe ESCALATE: {esc_summary}"
            elif eligible_ran:
                result = "pass"
                note = f"Executed probe PASS ({', '.join(eligible_ran)})"
            else:
                result = "inconclusive"
                note = f"No eligible executed probe completed for `{cid}` ({', '.join(pids)})"
            verdicts_added.append(
                add_verdict(
                    unit_root,
                    run_id,
                    criterion=cid,
                    result=result,
                    source="executed_probe",
                    evidence_ref=str(evidence_file),
                    note=note,
                )
            )
            continue

        # No probes for this criterion: record judge verdict only when review_obj & judge_config_id exist.
        if review_obj is not None and judge_config_id:
            route_info = routed_by_id.get(cid) or {}
            j_entry = judge_crit_by_id.get(cid) or {}
            j_status = str(j_entry.get("status") or "uncertain")
            if route_info.get("open"):
                result = "inconclusive"
                note = f"Open criterion ({route_info.get('open_reason')}): categories={route_info.get('uncertainty_categories')}"
            elif route_info.get("route") == "probe_or_computation":
                result = "inconclusive"
                note = "Probe or computation required; judge reading alone cannot decide."
            elif j_status == "met":
                result = "pass"
                note = str(j_entry.get("evidence") or "Judge marked criterion met.")
            elif j_status == "violated":
                result = "fail"
                note = str(j_entry.get("evidence") or "Judge marked criterion violated.")
            else:
                result = "inconclusive"
                note = str(j_entry.get("evidence") or "Judge marked criterion uncertain.")
            verdicts_added.append(
                add_verdict(
                    unit_root,
                    run_id,
                    criterion=cid,
                    result=result,
                    source="judge",
                    judge_config=judge_config_id,
                    evidence_ref=str(review_file) if review_file and review_file.is_file() else None,
                    note=note,
                )
            )

    return verdicts_added


def run_probes(
    unit_root: Path,
    *,
    writer_profile: str | None = None,
    derive_profile: str | None = None,
    trial_id: str | None = None,
    run_id: str | None = None,
    review_path: Path | None = None,
    submission_path: Path | None = None,
    pristine_path: Path | None = None,
    pristine_snapshot: str | None = None,
    known_good_path: Path | None = None,
    spec_path: Path | None = None,
    spec_text: str | None = None,
    probe_runner: str | Sequence[str] | None = None,
    probe_timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    run_fail_check_flag: bool = True,
    record_verdicts: bool = True,
    rescore_only: bool = False,
    base_env: Mapping[str, str] | None = None,
    source_codex_home: Path | None = None,
    # Alias matching tests / brief naming
    run_fail_check: bool | None = None,
) -> dict[str, Any]:
    """Write probes in a sandbox, run each in its own process+timeout across subjects, screen, FAIL-check, and score."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    effective_fail_check = run_fail_check_flag if run_fail_check is None else bool(run_fail_check)

    rev_path, probes_dir, trial_data = _locate_judge_and_probes_dirs(
        unit_root,
        trial_id=trial_id,
        run_id=run_id,
        review_path=review_path,
    )
    results_file = probes_dir / "results.json"

    review_doc: dict[str, Any] = {}
    if rev_path is not None and rev_path.is_file():
        review_doc = json.loads(rev_path.read_text(encoding="utf-8"))
    elif results_file.is_file() and rescore_only:
        review_doc = json.loads(results_file.read_text(encoding="utf-8"))
    else:
        raise HarneloopError("No judge review found for `probe run`; run `harneloop judge run` first or pass `--review`")

    review_obj = review_doc.get("review") if isinstance(review_doc.get("review"), dict) else review_doc
    proposals = [dict(p) for p in (review_obj.get("probes") or review_doc.get("proposals") or []) if isinstance(p, dict)]
    proposals_by_id = {str(p["id"]): p for p in proposals}

    effective_run_id = run_id or review_doc.get("run_id") or trial_data.get("run_id")
    effective_trial_id = trial_id or review_doc.get("trial_id") or trial_data.get("id")
    judge_config_id = review_doc.get("config_id")
    effective_writer_profile = writer_profile or review_doc.get("profile_name")
    effective_derive_profile = derive_profile or review_doc.get("profile_name") or effective_writer_profile

    resolved_spec = spec_text
    if resolved_spec is None:
        if spec_path is not None:
            sp = _resolve_unit_or_absolute_path(unit_root, str(spec_path))
            if not sp.is_file():
                raise HarneloopError(f"Spec file does not exist: {sp}")
            resolved_spec = sp.read_text(encoding="utf-8")
        elif isinstance(review_doc.get("spec_text"), str):
            resolved_spec = review_doc["spec_text"]
        else:
            resolved_spec = ""

    criteria = read_criteria(unit_root) if has_criteria_file(unit_root) else list(review_doc.get("public_criteria") or [])

    results_lock_key = hashlib.sha256(str(results_file.resolve()).encode("utf-8")).hexdigest()[:12]
    if rescore_only:
        with file_lock(harness_lock_path(unit_root, f"probes-results-{results_lock_key}")):
            if not results_file.is_file():
                raise HarneloopError(f"Cannot rescore: probe results file does not exist: {results_file}")
            prev = json.loads(results_file.read_text(encoding="utf-8"))
            subject_lines = prev.get("subject_lines") or {}
            writer_meta = prev.get("writer")
            fail_check_record = prev.get("fail_check") or {"ran": False, "confirmations": {}}
            confirmations = (
                fail_check_record.get("confirmations")
                if (fail_check_record.get("ran") or fail_check_record.get("skipped"))
                else None
            )
            cached_questions = list_spec_questions(unit_root)
            evaluation = evaluate_probe_outcomes(
                proposals,
                subject_lines,
                spec_text=resolved_spec,
                fail_confirmations=confirmations,
                spec_questions=cached_questions,
            )
            prev["evaluation"] = evaluation
            prev["rescored_at"] = now_iso()
            _write_json_atomic(results_file, prev)
        update_state(unit_root)
        return prev

    # A review file or run ID can refer back to a trial. Never change the check
    # boundary just because a caller used a different identifier.
    if not trial_data and effective_trial_id:
        safe_id = _validate_safe_id(effective_trial_id, "trial ID")
        linked = unit_root / "trials" / safe_id / "trial.yaml"
        if not linked.is_file():
            raise HarneloopError(f"Trial does not exist: {safe_id}")
        trial_data = read_yaml(linked)
    if not trial_data and effective_run_id:
        for linked in (unit_root / "trials").glob("trial-*/trial.yaml"):
            data = read_yaml(linked)
            if data.get("run_id") == effective_run_id:
                trial_data = data
                effective_trial_id = data["id"]
                break
    docker_image = workspace_image(trial_data.get("workspace") or {}, provider=trial_data.get("provider"))

    # Resolve subject directories.
    sub_dir = submission_path
    if sub_dir is None and effective_trial_id:
        cand_exp = unit_root / "trials" / str(effective_trial_id) / "exported"
        if cand_exp.exists():
            sub_dir = cand_exp
    if sub_dir is None:
        raise HarneloopError("`probe run` requires a submission directory (`--submission` or a trial with `exported/`)")
    sub_dir = _resolve_unit_or_absolute_path(unit_root, str(sub_dir))
    if not sub_dir.exists():
        raise HarneloopError(f"Submission path does not exist: {sub_dir}")

    orig_dir: Path | None = None
    snap_name = pristine_snapshot
    if snap_name is None and pristine_path is None and isinstance(trial_data.get("workspace"), Mapping):
        snap_name = trial_data["workspace"].get("snapshot_id")
    if snap_name:
        orig_dir, _ = _verify_snapshot(unit_root, str(snap_name))
    elif pristine_path is not None:
        orig_dir = _resolve_unit_or_absolute_path(unit_root, str(pristine_path))
        if not orig_dir.exists():
            raise HarneloopError(f"Pristine path does not exist: {orig_dir}")

    kg_dir: Path | None = None
    if known_good_path is not None:
        kg_dir = _resolve_unit_or_absolute_path(unit_root, str(known_good_path))
        if not kg_dir.exists():
            raise HarneloopError(f"Known-good path does not exist: {kg_dir}")

    probes_dir.mkdir(parents=True, exist_ok=True)
    writer_dest = probes_dir / "writer"
    writer_meta: dict[str, Any] | None = None
    subject_lines: dict[str, dict[str, dict[str, Any]]] = {"submission": {}}
    if orig_dir is not None:
        subject_lines["original"] = {}
    if kg_dir is not None:
        subject_lines["known_good"] = {}

    if proposals:
        if orig_dir is None:
            raise HarneloopError(
                "`probe run` requires an `original` pristine snapshot or path (`--pristine` or `--pristine-snapshot`) when probes are proposed"
            )
        if not effective_writer_profile:
            raise HarneloopError("`probe run` requires `--writer-profile` (or a judge review with `profile_name`)")
        writer_meta = write_probes_sandboxed(
            unit_root,
            writer_profile_name=str(effective_writer_profile),
            proposals=proposals,
            spec_text=resolved_spec,
            original_dir=orig_dir,
            dest_probe_dir=writer_dest,
            probe_runner=probe_runner,
            probe_timeout_seconds=probe_timeout_seconds,
            docker_image=docker_image,
            base_env=base_env,
            source_codex_home=source_codex_home,
        )
        # Execute probes serially, each in its own process with its own timeout, against every subject.
        subject_lines["submission"] = execute_probes_on_subject(
            writer_dest,
            sub_dir,
            proposals,
            timeout_seconds=probe_timeout_seconds,
            probe_runner=probe_runner,
            docker_image=docker_image,
            base_env=base_env,
        )
        if orig_dir is not None:
            subject_lines["original"] = execute_probes_on_subject(
                writer_dest,
                orig_dir,
                proposals,
                timeout_seconds=probe_timeout_seconds,
                probe_runner=probe_runner,
                docker_image=docker_image,
                base_env=base_env,
            )
        if kg_dir is not None:
            subject_lines["known_good"] = execute_probes_on_subject(
                writer_dest,
                kg_dir,
                proposals,
                timeout_seconds=probe_timeout_seconds,
                probe_runner=probe_runner,
                docker_image=docker_image,
                base_env=base_env,
            )

    # First pass evaluation (before FAIL check, without cached spec rules yet so FAIL check sees candidate FAILs).
    unchecked_eval = evaluate_probe_outcomes(
        proposals,
        subject_lines,
        spec_text=resolved_spec,
    )

    fail_check_record: dict[str, Any] = {"ran": False, "confirmations": {}}
    confirmations: dict[str, dict[str, Any]] | None = None
    if unchecked_eval["fail"]:
        if effective_fail_check:
            if not effective_derive_profile or not effective_writer_profile:
                raise HarneloopError("FAIL check requires both a re-derivation profile and a writer profile")
            fail_check_record = execute_fail_check(
                unit_root,
                candidate_fails=unchecked_eval["fail"],
                proposals_by_id=proposals_by_id,
                spec_text=resolved_spec,
                derive_profile_name=str(effective_derive_profile),
                writer_profile_name=str(effective_writer_profile),
                submission_dir=sub_dir,
                original_dir=orig_dir,
                dest_dir=probes_dir,
                probe_runner=probe_runner,
                probe_timeout_seconds=probe_timeout_seconds,
                docker_image=docker_image,
                base_env=base_env,
                source_codex_home=source_codex_home,
            )
            confirmations = fail_check_record["confirmations"]
        else:
            # Disabling FAIL check can NEVER promote an unconfirmed judge FAIL to an authoritative FAIL;
            # escalate candidate FAILs as `disputed_fail` instead.
            confirmations = {
                str(item["entry"]): {"confirmed": False, "reason": "fail_check_skipped"}
                for item in unchecked_eval["fail"]
            }
            fail_check_record = {"ran": False, "skipped": True, "confirmations": confirmations}

    # Register any new spec questions from escalations (grouped by clause & scenario), then apply
    # ALL cached answers as rules post-judging to EVERY subject including known-good!
    pre_answer_eval = evaluate_probe_outcomes(
        proposals,
        subject_lines,
        spec_text=resolved_spec,
        fail_confirmations=confirmations,
    )
    register_spec_questions(
        unit_root,
        pre_answer_eval["escalations"],
        proposals_by_id,
        trial_id=str(effective_trial_id) if effective_trial_id else None,
        run_id=str(effective_run_id) if effective_run_id else None,
    )
    cached_questions = list_spec_questions(unit_root)
    final_eval = evaluate_probe_outcomes(
        proposals,
        subject_lines,
        spec_text=resolved_spec,
        fail_confirmations=confirmations,
        spec_questions=cached_questions,
    )

    record: dict[str, Any] = {
        "schema_version": "0.1",
        "trial_id": effective_trial_id,
        "run_id": effective_run_id,
        "judge_config_id": judge_config_id,
        "execution_mode": check_mode(docker_image),
        "review_path": str(rev_path) if rev_path else None,
        "proposals": proposals,
        "writer": writer_meta,
        "subject_lines": subject_lines,
        "unchecked_evaluation": unchecked_eval,
        "fail_check": fail_check_record,
        "evaluation": final_eval,
        "probe_timeout_seconds": float(probe_timeout_seconds),
        "created_at": now_iso(),
    }
    with file_lock(harness_lock_path(unit_root, f"probes-results-{results_lock_key}")):
        _write_json_atomic(results_file, record)

    verdicts_added: list[dict[str, Any]] = []
    if record_verdicts and effective_run_id:
        verdicts_added = _record_probe_verdicts(
            unit_root,
            str(effective_run_id),
            criteria=criteria,
            proposals=proposals,
            evaluation=final_eval,
            evidence_file=results_file,
            judge_config_id=str(judge_config_id) if judge_config_id else None,
            review_obj=review_obj,
            review_file=rev_path,
            routing=review_doc.get("routing") if isinstance(review_doc.get("routing"), Mapping) else None,
        )
    record["verdicts_recorded"] = verdicts_added
    with file_lock(harness_lock_path(unit_root, f"probes-results-{results_lock_key}")):
        _write_json_atomic(results_file, record)
    update_state(unit_root)
    return record


def build_trial_judge_hook(
    *,
    judge_profile: str,
    judge_config_id: str | None = None,
    probe_writer_profile: str | None = None,
    derive_profile: str | None = None,
    policy_path: Path | None = None,
    known_good_path: Path | None = None,
    spec_path: Path | None = None,
    probe_runner: str | Sequence[str] | None = None,
    probe_timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    run_fail_check_flag: bool = True,
    include_self_report: bool = False,
    use_cache: bool = True,
    base_env: Mapping[str, str] | None = None,
    source_codex_home: Path | None = None,
) -> Callable[[Any], list[dict[str, Any]]]:
    """Build a `JudgePipelineHook` for `trial run` that runs strictly on the evaluation plane."""
    def _hook(ctx: Any) -> list[dict[str, Any]]:
        judge_rec = run_judge(
            ctx.unit_root,
            profile_name=judge_profile,
            config_id=judge_config_id,
            trial_id=ctx.trial_id,
            run_id=ctx.run_id,
            submission_path=ctx.exported_dir,
            pristine_snapshot=ctx.workspace.snapshot_id,
            spec_path=spec_path,
            policy_path=policy_path,
            include_self_report=include_self_report,
            use_cache=use_cache,
            base_env=base_env,
            source_codex_home=source_codex_home,
        )
        proposals = judge_rec["review"].get("probes") or []
        effective_writer = probe_writer_profile or judge_profile
        probe_rec = run_probes(
            ctx.unit_root,
            writer_profile=effective_writer,
            derive_profile=derive_profile or judge_profile,
            trial_id=ctx.trial_id,
            run_id=ctx.run_id,
            review_path=Path(judge_rec["review_path"]),
            submission_path=ctx.exported_dir,
            pristine_snapshot=ctx.workspace.snapshot_id,
            known_good_path=known_good_path,
            spec_text=judge_rec["spec_text"],
            probe_runner=probe_runner,
            probe_timeout_seconds=probe_timeout_seconds,
            run_fail_check_flag=run_fail_check_flag,
            record_verdicts=True,
            base_env=base_env,
            source_codex_home=source_codex_home,
        )
        # Write a compact judging summary file for trials.py to fold into trial.yaml.
        ev = probe_rec["evaluation"]
        summary = {
            "config_id": judge_rec["config_id"],
            "judge_profile": judge_profile,
            "writer_profile": effective_writer,
            "cached": judge_rec["cached"],
            "judge_verdict": judge_rec["review"]["verdict"],
            "judge_p_pass": judge_rec["review"]["p_pass"],
            "probe_count": len(proposals),
            "outcome": ev["outcome"],
            "fail_count": len(ev["fail"]),
            "escalation_count": len(ev["escalations"]),
            "escalations_by_kind": {k: len(v) for k, v in ev["escalations_by_kind"].items()},
            "open_routing_criteria": list(judge_rec["routing"]["open_criteria"]),
        }
        _write_json_atomic(ctx.trial_dir / "judge" / "summary.json", summary)
        return list(probe_rec.get("verdicts_recorded") or [])

    return _hook


run_fail_check = execute_fail_check
