"""Detect where the recorded lifecycle has drifted from the work, for `brief`.

Reads records defensively: an unreadable file is reported, never raised, because
the brief is rewritten on every lifecycle state change.
"""
from __future__ import annotations

import json
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from .candidate import OPEN_CANDIDATE_STATUSES
from .errors import HarneloopError
from .evaluation import JUDGE_CALIBRATION_NOTE, STOP_RECORD_NAME, VERDICTS_RECORD_NAME, cross_check_stop, judge_calibrated
from .preferences import DEFAULT_PREFERENCES, load_preferences
from .yamlio import read_yaml


DEFAULT_STALE_CANDIDATE_DAYS: int = DEFAULT_PREFERENCES["brief"]["stale_candidate_days"]


def _whole_days(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        days = int(value)
    except (TypeError, ValueError):
        return None
    return days if days >= 0 and str(days) == str(value).strip() else None


def stale_candidate_days(override: int | None = None) -> int:
    """Use the override, else the `brief.stale_candidate_days` preference, else the default."""
    if override is not None:
        days = _whole_days(override)
        if days is None:
            raise HarneloopError("The stale-candidate threshold must be a non-negative whole number of days")
        return days
    try:
        configured = (load_preferences().get("brief") or {}).get("stale_candidate_days")
    except (OSError, ValueError, yaml.YAMLError):
        configured = None
    days = _whole_days(configured)
    return DEFAULT_STALE_CANDIDATE_DAYS if days is None else days


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class _Reader:
    def __init__(self, unit_root: Path) -> None:
        self.unit_root = unit_root
        self.unreadable: list[str] = []

    def read(self, path: Path) -> dict[str, Any]:
        for attempt in range(3):
            try:
                return read_yaml(path)
            except PermissionError:
                time.sleep(0.02)
            except (OSError, ValueError, yaml.YAMLError):
                break
        self.unreadable.append(path.relative_to(self.unit_root).as_posix())
        return {}

    def read_json(self, path: Path) -> dict[str, Any]:
        for attempt in range(3):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
                break
            except PermissionError:
                time.sleep(0.02)
            except (OSError, ValueError):
                break
        self.unreadable.append(path.relative_to(self.unit_root).as_posix())
        return {}


def _referenced_runs(unit_root: Path, reader: _Reader) -> set[str]:
    """Runs used as candidate evidence or benchmark rows have been taken into the lifecycle."""
    paths = [*unit_root.glob("candidates/cand-*/evidence/evidence-*.yaml"), *unit_root.glob(".evolve/benchmarks/*/results/*.yaml")]
    return {str(record["run_id"]) for record in (reader.read(path) for path in sorted(paths)) if record.get("run_id")}


def _stale_candidates(unit_root: Path, reader: _Reader, days: int, now: datetime) -> list[dict[str, Any]]:
    stale: list[dict[str, Any]] = []
    for path in sorted(unit_root.glob("candidates/cand-*/candidate.yaml")):
        record = reader.read(path)
        status = str(record.get("status", "draft"))
        if not record or status not in OPEN_CANDIDATE_STATUSES:
            continue
        base = record.get("base_version")
        evidence = [reader.read(item) for item in sorted((path.parent / "evidence").glob("evidence-*.yaml"))]
        if any(item and item.get("candidate_base_version", base) == base for item in evidence):
            continue
        rebases = [item for item in record.get("rebase_history") or [] if isinstance(item, dict)]
        since = _parse_time(rebases[-1].get("rebased_at")) if rebases else None
        since = since or _parse_time(record.get("created_at"))
        if since is None or now - since <= timedelta(days=days):
            continue
        stale.append(
            {
                "id": record.get("id") or path.parent.name,
                "status": status,
                "summary": record.get("summary"),
                "since": since.isoformat().replace("+00:00", "Z"),
                "age_days": (now - since).days,
            }
        )
    return stale


def _criteria_drift(unit_root: Path, reader: _Reader) -> dict[str, Any]:
    from .criteria import (
        CRITERIA_FILE_NAME,
        PROOF_RELATIVE_PATH,
        criteria_path,
        evaluate_criteria_proofs,
        proof_path,
        read_criteria,
    )

    result: dict[str, Any] = {
        "declared": 0,
        "computed": 0,
        "unproven": [],
        "non_discriminating": [],
        "stale": [],
    }
    cpath = criteria_path(unit_root)
    if not cpath.is_file():
        return result
    try:
        declared = read_criteria(unit_root)
    except (HarneloopError, OSError, ValueError, yaml.YAMLError):
        reader.unreadable.append(CRITERIA_FILE_NAME)
        return result

    result["declared"] = len(declared)
    result["computed"] = sum(1 for item in declared if item.get("kind") == "computed")
    ppath = proof_path(unit_root)
    try:
        statuses = evaluate_criteria_proofs(unit_root)
    except (HarneloopError, OSError, ValueError, yaml.YAMLError):
        reader.unreadable.append(PROOF_RELATIVE_PATH.as_posix() if ppath.exists() else CRITERIA_FILE_NAME)
        return result

    for item in declared:
        if item.get("kind") != "computed":
            continue
        cid = item["id"]
        info = statuses.get(cid)
        if not info:
            continue
        status = info.get("status")
        if status == "unproven":
            result["unproven"].append({"id": cid, "kind": "computed", "reason": info.get("reason")})
        elif status == "non_discriminating":
            result["non_discriminating"].append({"id": cid, "kind": "computed", "reason": info.get("reason")})
        elif status == "stale":
            result["stale"].append(
                {
                    "id": cid,
                    "kind": "computed",
                    "reasons": list(info.get("stale_reasons") or []),
                    "reason": info.get("reason"),
                }
            )
    return result


def _unresolved_gate_trials(unit_root: Path, reader: _Reader) -> list[dict[str, Any]]:
    """Find trials where the completion gate ran and the final stop still had unresolved checks."""
    unresolved: list[dict[str, Any]] = []
    for gate_file in sorted(unit_root.glob("trials/trial-*/gate.json")):
        gate = reader.read_json(gate_file)
        if not gate or not gate.get("ran"):
            continue
        final_report = gate.get("final_report")
        if not isinstance(final_report, dict):
            continue
        trial_file = gate_file.parent / "trial.yaml"
        trial = reader.read(trial_file) if trial_file.is_file() else {}
        stop_reason = trial.get("stop_reason")
        if stop_reason is None:
            stop_file = gate_file.parent / "stop.json"
            if stop_file.is_file():
                stop_reason = reader.read_json(stop_file).get("reason")
        # Only flag trials whose final stop still claimed completion (or had no conflicting non-met stop).
        if stop_reason is not None and stop_reason != "criteria_met":
            continue
        uncovered = list(
            dict.fromkeys(
                str(item.get("id"))
                for item in (final_report.get("uncovered") or [])
                if isinstance(item, dict) and item.get("id")
            )
        )
        non_discriminating = list(
            dict.fromkeys(
                str(item.get("criterion"))
                for item in (final_report.get("non_discriminating") or [])
                if isinstance(item, dict) and item.get("criterion")
            )
        )
        failing = list(
            dict.fromkeys(
                str(item.get("criterion"))
                for item in (final_report.get("failing") or [])
                if isinstance(item, dict) and item.get("criterion")
            )
        )
        if not (uncovered or non_discriminating or failing):
            continue
        unresolved.append(
            {
                "trial_id": str(gate.get("trial_id") or trial.get("id") or gate_file.parent.name),
                "run_id": trial.get("run_id"),
                "attempt_id": trial.get("attempt_id"),
                "candidate_id": gate.get("candidate_id") or trial.get("candidate_id"),
                "gate_status": gate.get("status"),
                "rounds": int(gate.get("rounds_run") or len(gate.get("rounds") or [])),
                "stop_reason": stop_reason or "criteria_met",
                "uncovered": uncovered,
                "non_discriminating": non_discriminating,
                "failing": failing,
            }
        )
    return unresolved


def _collect_open_escalations(unit_root: Path, reader: _Reader) -> dict[str, Any]:
    """Collect open probe escalations across trials and runs, grouped by escalation kind."""
    from .probes import ESCALATION_KIND_LABELS, ESCALATION_KINDS

    by_kind: dict[str, list[dict[str, Any]]] = {kind: [] for kind in ESCALATION_KINDS}
    items: list[dict[str, Any]] = []
    sources = [
        *sorted(unit_root.glob("trials/trial-*/probes/results.json")),
        *sorted(unit_root.glob("runtime/runs/run-*/probes/results.json")),
        *sorted(unit_root.glob("judges/*/probes/results.json")),
    ]
    for path in sources:
        doc = reader.read_json(path)
        if not doc:
            continue
        evaluation = doc.get("evaluation")
        if not isinstance(evaluation, dict):
            continue
        for esc in evaluation.get("escalations") or []:
            if not isinstance(esc, dict):
                continue
            kind = str(esc.get("kind") or "unmeasured")
            entry = {
                "trial_id": doc.get("trial_id"),
                "run_id": doc.get("run_id"),
                "probe": esc.get("probe"),
                "key": esc.get("key"),
                "kind": kind,
                "kind_label": ESCALATION_KIND_LABELS.get(kind, kind),
                "reason": esc.get("reason"),
                "quote": esc.get("quote"),
                "source_path": path.relative_to(unit_root).as_posix(),
            }
            by_kind.setdefault(kind, []).append(entry)
            items.append(entry)
    return {
        "total": len(items),
        "counts_by_kind": {kind: len(by_kind.get(kind) or []) for kind in ESCALATION_KINDS},
        "by_kind": by_kind,
        "items": items,
    }


def _collect_open_spec_questions(unit_root: Path, reader: _Reader) -> dict[str, Any]:
    """Collect open spec questions from `judges/spec-questions.json`."""
    qfile = unit_root / "judges" / "spec-questions.json"
    if not qfile.is_file():
        return {"open_count": 0, "total_count": 0, "open": []}
    doc = reader.read_json(qfile)
    questions = [q for q in (doc.get("questions") or []) if isinstance(q, dict)]
    open_qs = [
        {
            "id": q.get("id"),
            "clause": q.get("clause"),
            "scenario": q.get("scenario"),
            "question": q.get("question"),
            "escalation_kind": q.get("escalation_kind"),
            "fact_count": len(q.get("facts") or []),
        }
        for q in questions
        if q.get("status") == "open"
    ]
    return {"open_count": len(open_qs), "total_count": len(questions), "open": open_qs}


def _collect_judge_drift(unit_root: Path, judge_verdicts: Counter[str], reader: _Reader) -> dict[str, Any]:
    """Evaluate real judge calibration records (`judges/<config-id>/calibration.json`) and verdicts."""
    from .judging import evaluate_judge_calibration

    stored_ids: set[str] = set()
    judges_dir = unit_root / "judges"
    if judges_dir.is_dir():
        for cal_file in sorted(judges_dir.glob("*/calibration.json")):
            stored_ids.add(cal_file.parent.name)

    all_configs = sorted(set(judge_verdicts) | stored_ids)
    uncalibrated: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    calibrated: list[dict[str, Any]] = []

    for config in all_configs:
        status_info = evaluate_judge_calibration(unit_root, config)
        verdict_count = int(judge_verdicts.get(config, 0))
        status = status_info["status"]
        if status == "calibrated":
            calibrated.append({"judge_config": config, "verdicts": verdict_count})
        elif status == "stale":
            stale.append(
                {
                    "judge_config": config,
                    "verdicts": verdict_count,
                    "stale_reasons": list(status_info.get("stale_reasons") or []),
                    "reason": status_info.get("reason"),
                }
            )
            if verdict_count > 0:
                uncalibrated.append({"judge_config": config, "verdicts": verdict_count})
        elif status == "invalid":
            reader.unreadable.append(f"judges/{config}/calibration.json")
            if verdict_count > 0:
                uncalibrated.append({"judge_config": config, "verdicts": verdict_count})
        else:
            # uncalibrated or failed
            if verdict_count > 0 or status == "failed":
                uncalibrated.append({"judge_config": config, "verdicts": verdict_count})

    return {
        "calibration_tracked": True,
        "calibrated": calibrated,
        "uncalibrated": uncalibrated,
        "stale": stale,
        "note": JUDGE_CALIBRATION_NOTE,
    }


def collect_drift(unit_root: Path, stale_after_days: int | None = None, now: datetime | None = None) -> dict[str, Any]:
    unit_root = unit_root.resolve()
    days = stale_candidate_days(stale_after_days)
    now = now or datetime.now(UTC)
    reader = _Reader(unit_root)
    referenced = _referenced_runs(unit_root, reader)
    without_conclusion: list[dict[str, Any]] = []
    false_completions: list[dict[str, Any]] = []
    operator_stops: list[dict[str, Any]] = []
    judge_verdicts: Counter[str] = Counter()

    for run_file in sorted(unit_root.glob("runtime/runs/run-*/run.yaml")):
        run = reader.read(run_file)
        run_id = str(run.get("id") or run_file.parent.name)
        if run and run.get("status") != "running" and run.get("evaluation_status") != "completed" and run_id not in referenced:
            without_conclusion.append(
                {"run_id": run_id, "attempt_id": run.get("attempt_id"), "status": run.get("status"), "finished_at": run.get("finished_at")}
            )
        verdicts_file = run_file.parent / VERDICTS_RECORD_NAME
        verdicts = reader.read(verdicts_file).get("verdicts") if verdicts_file.exists() else []
        verdicts = [verdict for verdict in verdicts or [] if isinstance(verdict, dict)]
        judge_verdicts.update(str(verdict.get("judge_config")) for verdict in verdicts if verdict.get("source") == "judge")
        stop_file = run_file.parent / STOP_RECORD_NAME
        stop = reader.read(stop_file) if stop_file.exists() else {}
        for flag in cross_check_stop(stop, verdicts) if stop else []:
            if flag["kind"] == "false_completion":
                false_completions.append(
                    {"run_id": run_id, "attempt_id": run.get("attempt_id"), "criteria": flag["criteria"], "verdict_ids": flag["verdict_ids"]}
                )
            else:
                operator_stops.append(
                    {"run_id": run_id, "attempt_id": run.get("attempt_id"), "budget_remaining": flag["budget_remaining"], "note": flag["note"]}
                )

    stale = _stale_candidates(unit_root, reader, days, now)
    criteria = _criteria_drift(unit_root, reader)
    unresolved_gate = _unresolved_gate_trials(unit_root, reader)
    judges = _collect_judge_drift(unit_root, judge_verdicts, reader)
    escalations = _collect_open_escalations(unit_root, reader)
    spec_questions = _collect_open_spec_questions(unit_root, reader)
    unreadable = sorted(set(reader.unreadable))
    criteria_issue_count = len(criteria["unproven"]) + len(criteria["non_discriminating"]) + len(criteria["stale"])
    judge_issue_ids = {item["judge_config"] for item in judges["uncalibrated"]} | {item["judge_config"] for item in judges["stale"]}
    return {
        "stale_after_days": days,
        "runs_without_conclusion": without_conclusion,
        "stale_candidates": stale,
        "false_completion_stops": false_completions,
        "operator_stops_with_budget": operator_stops,
        "unresolved_gate_trials": unresolved_gate,
        "criteria": criteria,
        "judges": judges,
        "escalations": escalations,
        "spec_questions": spec_questions,
        "unreadable_records": unreadable,
        "count": (
            len(without_conclusion)
            + len(stale)
            + len(false_completions)
            + len(operator_stops)
            + len(unresolved_gate)
            + criteria_issue_count
            + len(judge_issue_ids)
            + int(escalations["total"])
            + int(spec_questions["open_count"])
            + len(unreadable)
        ),
    }


def render_drift_lines(drift: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for item in drift.get("runs_without_conclusion") or []:
        if item.get("attempt_id"):
            lines.append(f"- Run `{item['run_id']}` (attempt `{item['attempt_id']}`) finished `{item.get('status')}` with no attempt conclusion.")
        else:
            lines.append(
                f"- Run `{item['run_id']}` finished `{item.get('status')}` with no attempt conclusion, candidate evidence, or benchmark row."
            )
    for item in drift.get("stale_candidates") or []:
        lines.append(
            f"- Candidate `{item['id']}` (`{item.get('status')}`) has had no evidence for {item.get('age_days')} days "
            f"(threshold: {drift.get('stale_after_days')})."
        )
    for item in drift.get("false_completion_stops") or []:
        criteria = ", ".join(f"`{criterion}`" for criterion in item.get("criteria") or [])
        lines.append(
            f"- Run `{item['run_id']}`: `false_completion`. The stop claimed `criteria_met`, but computed verdicts failed "
            f"{criteria} ({', '.join(item.get('verdict_ids') or [])})."
        )
    for item in drift.get("operator_stops_with_budget") or []:
        remaining = item.get("budget_remaining")
        budget = ", ".join(f"{key}={value}" for key, value in remaining.items()) if remaining else "not recorded"
        lines.append(f"- Run `{item['run_id']}`: operator stop with budget left ({budget}). Note: {item.get('note') or 'none'}")
    for item in drift.get("unresolved_gate_trials") or []:
        parts: list[str] = []
        if item.get("uncovered"):
            parts.append(f"uncovered criteria ({', '.join(f'`{cid}`' for cid in item['uncovered'])})")
        if item.get("non_discriminating"):
            parts.append(f"non-discriminating checks ({', '.join(f'`{cid}`' for cid in item['non_discriminating'])})")
        if item.get("failing"):
            parts.append(f"failing checks ({', '.join(f'`{cid}`' for cid in item['failing'])})")
        cand = f"`{item['candidate_id']}`, " if item.get("candidate_id") else ""
        lines.append(
            f"- Trial `{item['trial_id']}` ({cand}gate `{item.get('gate_status')}` after {item.get('rounds', 0)} rounds): "
            f"final stop still had {'; '.join(parts)}."
        )
    criteria = drift.get("criteria") or {}
    for item in criteria.get("unproven") or []:
        lines.append(f"- Criterion `{item['id']}` (`computed`) is unproven. Run `harneloop criteria prove` before accepting it.")
    for item in criteria.get("non_discriminating") or []:
        lines.append(f"- Criterion `{item['id']}` (`computed`) is non-discriminating: {item.get('reason') or 'failed negative controls'}")
    for item in criteria.get("stale") or []:
        reasons = ", ".join(item.get("reasons") or []) or "inputs changed"
        lines.append(f"- Criterion `{item['id']}` (`computed`) proof is stale ({reasons}). Rerun `harneloop criteria prove`.")
    judges = drift.get("judges") or {}
    stale_judge_ids = {item["judge_config"] for item in (judges.get("stale") or [])}
    for item in judges.get("stale") or []:
        reasons = ", ".join(item.get("stale_reasons") or []) or "inputs changed"
        lines.append(
            f"- Judge `{item['judge_config']}` calibration is stale ({reasons}). Rerun `harneloop judge calibrate`."
        )
    for item in judges.get("uncalibrated") or []:
        if item["judge_config"] in stale_judge_ids:
            continue
        lines.append(f"- Judge `{item['judge_config']}` ({item['verdicts']} verdicts) is uncalibrated. {judges.get('note')}")
    escalations = drift.get("escalations") or {}
    by_kind = escalations.get("by_kind") or {}
    for kind, entries in by_kind.items():
        if not entries:
            continue
        label = entries[0].get("kind_label") or kind
        sample = ", ".join(f"`{e.get('probe')}:{e.get('key')}`" for e in entries[:5])
        extra = f" (+{len(entries) - 5} more)" if len(entries) > 5 else ""
        lines.append(f"- Open escalations — {label} ({len(entries)}): {sample}{extra}.")
    spec_questions = drift.get("spec_questions") or {}
    for q in spec_questions.get("open") or []:
        lines.append(
            f"- Open spec question `{q.get('id')}` ({q.get('escalation_kind')}): {q.get('question')} "
            f"(answer with `harneloop judge answer`)."
        )
    for path in drift.get("unreadable_records") or []:
        lines.append(f"- Unreadable record: `{path}`.")
    return lines
