"""Stop records, minimal verdict records and derived attempt outcomes.

A stop record says why a run stopped and what the stopper claimed. A verdict
records one judgement on one criterion and what backs it. Attempt outcomes are
derived from verdicts; the agent supplies only the decision and its reason.
Computed check verdicts in units with `criteria.yaml` require a current
discriminating proof from `criteria prove`; probes and judge calibration arrive
in later rollout items.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from .errors import HarneloopError
from .locking import file_lock, harness_lock_path
from .runs import STOP_RECORD_NAME, read_run, run_path
from .state import now_iso, update_state
from .versioning import hash_file
from .yamlio import read_yaml, write_yaml


STOP_REASONS = (
    "criteria_met",
    "criteria_unmet_no_approach",
    "budget_exhausted",
    "environment_blocked",
    "input_needed",
    "operator_stop",
    "error",
)
STOPPED_BY = ("target", "operator")
CLAIMED_STATUSES = ("met", "unmet", "unknown")
CRITERION_KINDS = ("computed", "judged", "visual")
JUDGED_KINDS = {"judged", "visual"}
VERDICT_RESULTS = ("pass", "fail", "inconclusive")
VERDICT_SOURCES = ("discriminating_check", "executed_probe", "check", "judge", "human")
COMPUTED_SOURCES = {"discriminating_check", "executed_probe", "check"}
VERDICTS_RECORD_NAME = "verdicts.yaml"
JUDGE_CALIBRATION_NOTE = (
    "Calibrate judges with `harneloop judge calibrate` against near-miss negatives and known-goods "
    "(`judges/<config-id>/calibration.json`); uncalibrated or stale judges cannot support `accept`."
)

_CRITERION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_RUN_ID = re.compile(r"^run-[A-Za-z0-9._-]{1,64}$")
_ARTIFACT_ID = re.compile(r"^artifact-\d+$")
_STOP_FIELDS = {"reason", "stopped_by", "criteria", "budget_used", "budget_remaining", "unverified", "note"}


def _text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise HarneloopError(f"{label} must be text")
    return value.strip() or None


def _text_list(values: Iterable[Any] | None, label: str) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise HarneloopError(f"{label} must be a list of text items")
    return [item for item in (_text(value, label) for value in values) if item]


def _run_id(value: str) -> str:
    if not isinstance(value, str) or not _RUN_ID.fullmatch(value):
        raise HarneloopError(f"Invalid run ID: {value!r}")
    return value


def validate_criterion_id(value: Any) -> str:
    if not isinstance(value, str) or not _CRITERION_ID.fullmatch(value):
        raise HarneloopError(f"Invalid criterion ID {value!r}: use letters, digits, `.`, `_` or `-`")
    return value


def parse_criterion(spec: str | Mapping[str, Any]) -> dict[str, Any]:
    """Accept `ID=KIND:STATEMENT` text or a mapping with id, kind and statement."""
    if isinstance(spec, Mapping):
        criterion_id, kind, statement = spec.get("id"), spec.get("kind", "computed"), spec.get("statement")
    else:
        if not isinstance(spec, str) or "=" not in spec or ":" not in spec.split("=", 1)[1]:
            raise HarneloopError(
                f"Criterion must use ID=KIND:STATEMENT, for example `renders=computed:The page renders`: {spec!r}"
            )
        criterion_id, rest = spec.split("=", 1)
        kind, statement = rest.split(":", 1)
        criterion_id, kind = criterion_id.strip(), kind.strip()
    criterion_id = validate_criterion_id(criterion_id)
    if kind not in CRITERION_KINDS:
        raise HarneloopError(f"Invalid criterion kind `{kind}` for `{criterion_id}`. Expected one of: {', '.join(CRITERION_KINDS)}")
    statement = _text(statement, "Criterion statement")
    if not statement:
        raise HarneloopError(f"Criterion `{criterion_id}` needs a statement")
    return {"id": criterion_id, "kind": kind, "statement": statement}


def normalize_criteria(items: Iterable[str | Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    criteria = [parse_criterion(item) for item in (items or [])]
    seen: set[str] = set()
    for criterion in criteria:
        if criterion["id"] in seen:
            raise HarneloopError(f"Criterion `{criterion['id']}` is declared more than once")
        seen.add(criterion["id"])
    return criteria


def criteria_from_success_checks(checks: Iterable[str] | None) -> list[dict[str, Any]]:
    """Legacy success checks become computed criteria, the strictest kind."""
    return [
        {"id": f"check-{index}", "kind": "computed", "statement": check}
        for index, check in enumerate((item for item in (checks or []) if item), start=1)
    ]


_TARGET_CHECK_KEYS = {"command", "name", "expected", "timeout_seconds"}


def _normalize_target_check(raw: Any, criterion_id: str) -> str | list[str] | dict[str, Any]:
    from .criteria import _normalize_command, _normalize_expected, _positive_number

    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise HarneloopError(f"Criterion `{criterion_id}` check command cannot be empty")
        return cleaned
    if isinstance(raw, list):
        if not raw or not all(isinstance(part, str) for part in raw) or not raw[0].strip():
            raise HarneloopError(f"Criterion `{criterion_id}` check argv list must contain nonempty strings")
        return list(raw)
    if isinstance(raw, Mapping):
        unknown = sorted(set(raw) - _TARGET_CHECK_KEYS)
        if unknown:
            raise HarneloopError(f"Unknown fields on check for `{criterion_id}`: {', '.join(unknown)}")
        if raw.get("command") is None:
            raise HarneloopError(f"Structured check for `{criterion_id}` requires a `command`")
        entry: dict[str, Any] = {"command": _normalize_command(raw["command"])}
        name = _text(raw.get("name"), f"Check name for `{criterion_id}`")
        if name is not None:
            entry["name"] = name
        if raw.get("expected") is not None:
            entry["expected"] = _normalize_expected(raw["expected"])
        if raw.get("timeout_seconds") is not None:
            entry["timeout_seconds"] = _positive_number(raw["timeout_seconds"], f"Check timeout_seconds for `{criterion_id}`")
        return entry
    raise HarneloopError(
        f"Each check for criterion `{criterion_id}` must be a command string, argument list, or check object"
    )


def _normalize_target_checks(raw_checks: Any, criterion_id: str) -> list[str | list[str] | dict[str, Any]]:
    if raw_checks is None:
        return []
    if isinstance(raw_checks, (str, bytes, Mapping)) or not isinstance(raw_checks, Iterable):
        raise HarneloopError(f"Criterion `{criterion_id}` `checks` must be a list of commands")
    return [_normalize_target_check(item, criterion_id) for item in raw_checks]


def _claims(criteria: Iterable[Any] | None) -> list[dict[str, Any]]:
    if criteria is None:
        return []
    if isinstance(criteria, (str, bytes, Mapping)) or not isinstance(criteria, Iterable):
        raise HarneloopError("Stop record criteria must be a list")
    claims: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in criteria:
        if not isinstance(item, Mapping) or set(item) - {"id", "claimed_status", "evidence_ref", "checks"}:
            raise HarneloopError(
                "Each stop criterion must be an object with only id, claimed_status, evidence_ref and optional checks"
            )
        criterion_id = validate_criterion_id(item.get("id"))
        if criterion_id in seen:
            raise HarneloopError(f"Criterion `{criterion_id}` is claimed more than once")
        status = item.get("claimed_status", "unknown")
        if status not in CLAIMED_STATUSES:
            raise HarneloopError(f"Invalid claimed status `{status}` for `{criterion_id}`. Expected one of: {', '.join(CLAIMED_STATUSES)}")
        claim: dict[str, Any] = {
            "id": criterion_id,
            "claimed_status": status,
            "evidence_ref": _text(item.get("evidence_ref"), "evidence_ref"),
        }
        checks = _normalize_target_checks(item.get("checks"), criterion_id)
        if checks:
            claim["checks"] = checks
        claims.append(claim)
        seen.add(criterion_id)
    return claims


def _budget(value: Mapping[str, Any] | None, label: str) -> dict[str, int | float]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise HarneloopError(f"`{label}` must map budget names to numbers")
    budget: dict[str, int | float] = {}
    for key, amount in value.items():
        if not isinstance(key, str) or not key.strip():
            raise HarneloopError(f"`{label}` budget names must be nonempty text")
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(amount) or amount < 0:
            raise HarneloopError(f"`{label}.{key}` must be a non-negative number")
        budget[key.strip()] = amount
    return budget


def budget_left(remaining: Mapping[str, Any] | None) -> bool:
    """An unrecorded remaining budget counts as budget left."""
    if not remaining:
        return True
    return any(isinstance(amount, (int, float)) and not isinstance(amount, bool) and amount > 0 for amount in remaining.values())


def cross_check_stop(stop: Mapping[str, Any], verdicts: Iterable[Any]) -> list[dict[str, Any]]:
    """Flag a `criteria_met` stop contradicted by a computed verdict, and operator stops with budget left."""
    flags: list[dict[str, Any]] = []
    if stop.get("reason") == "criteria_met":
        failing = [
            verdict
            for verdict in verdicts
            if isinstance(verdict, Mapping) and verdict.get("result") == "fail" and verdict.get("source") in COMPUTED_SOURCES
        ]
        if failing:
            flags.append(
                {
                    "kind": "false_completion",
                    "criteria": list(dict.fromkeys(str(verdict.get("criterion")) for verdict in failing)),
                    "verdict_ids": [str(verdict.get("id")) for verdict in failing],
                }
            )
    if stop.get("reason") == "operator_stop" and budget_left(stop.get("budget_remaining")):
        flags.append(
            {
                "kind": "operator_stop_with_budget",
                "budget_remaining": dict(stop.get("budget_remaining") or {}) or None,
                "note": stop.get("note"),
            }
        )
    return flags


def _stop_path(unit_root: Path, run_id: str) -> Path:
    return run_path(unit_root, _run_id(run_id)) / STOP_RECORD_NAME


def _verdicts_path(unit_root: Path, run_id: str) -> Path:
    return run_path(unit_root, _run_id(run_id)) / VERDICTS_RECORD_NAME


def read_stop(unit_root: Path, run_id: str) -> dict[str, Any] | None:
    path = _stop_path(unit_root.resolve(), run_id)
    return read_yaml(path) if path.exists() else None


def list_verdicts(unit_root: Path, run_id: str) -> list[dict[str, Any]]:
    verdicts = read_yaml(_verdicts_path(unit_root.resolve(), run_id)).get("verdicts") or []
    return [verdict for verdict in verdicts if isinstance(verdict, dict)]


def record_stop(
    unit_root: Path,
    run_id: str,
    *,
    reason: str,
    stopped_by: str | None = None,
    criteria: Iterable[Mapping[str, Any]] | None = None,
    budget_used: Mapping[str, Any] | None = None,
    budget_remaining: Mapping[str, Any] | None = None,
    unverified: Iterable[str] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Write the one stop record a run gets, cross-checked against its verdicts."""
    if reason not in STOP_REASONS:
        raise HarneloopError(f"Invalid stop reason `{reason}`. Expected one of: {', '.join(STOP_REASONS)}")
    stopper = stopped_by or ("operator" if reason == "operator_stop" else "target")
    if stopper not in STOPPED_BY:
        raise HarneloopError(f"Invalid stopped_by `{stopper}`. Expected one of: {', '.join(STOPPED_BY)}")
    if reason == "operator_stop" and stopper != "operator":
        raise HarneloopError("An `operator_stop` must be recorded with stopped_by `operator`")
    claims = _claims(criteria)
    unmet = [claim["id"] for claim in claims if claim["claimed_status"] == "unmet"]
    if reason == "criteria_met" and unmet:
        raise HarneloopError(f"A `criteria_met` stop cannot claim unmet criteria: {', '.join(unmet)}")
    used = _budget(budget_used, "budget_used")
    remaining = _budget(budget_remaining, "budget_remaining")
    note_text = _text(note, "Stop note")
    if reason == "operator_stop" and budget_left(remaining) and not note_text:
        raise HarneloopError(
            "An operator stop with budget left needs a note saying why it stopped early "
            "(record budget_remaining as zeros if nothing is left)"
        )
    unverified_items = _text_list(unverified, "unverified")

    unit_root = unit_root.resolve()
    with file_lock(harness_lock_path(unit_root, f"run-{run_id}")):
        run = read_run(unit_root, _run_id(run_id))
        path = _stop_path(unit_root, run_id)
        if path.exists():
            raise HarneloopError(f"Run `{run_id}` already has a stop record; a run stops once")
        record: dict[str, Any] = {
            "schema_version": "0.1",
            "run_id": run_id,
            "attempt_id": run.get("attempt_id"),
            "candidate_id": run.get("candidate_id"),
            "stopped_by": stopper,
            "reason": reason,
            "criteria": claims,
            "budget_used": used,
            "budget_remaining": remaining,
            "unverified": unverified_items,
            "note": note_text,
            "created_at": now_iso(),
        }
        record["cross_check"] = {"checked_at": now_iso(), "flags": cross_check_stop(record, list_verdicts(unit_root, run_id))}
        write_yaml(path, record)
    update_state(unit_root)
    return record


def _resolve_evidence(unit_root: Path, run: Mapping[str, Any], reference: str) -> dict[str, Any]:
    run_id = run.get("id")
    if _ARTIFACT_ID.fullmatch(reference):
        artifact = next((item for item in run.get("artifacts") or [] if item.get("id") == reference), None)
        if artifact is None:
            raise HarneloopError(f"Artifact `{reference}` does not exist in run `{run_id}`")
        stored = (unit_root / str(artifact.get("stored_path"))).resolve()
        if not stored.is_relative_to(unit_root) or not stored.is_file():
            raise HarneloopError(f"Stored file for artifact `{reference}` in run `{run_id}` is missing")
        return {"kind": "artifact", "artifact_id": reference, "path": artifact["stored_path"], "sha256": hash_file(stored)}
    path = Path(reference).expanduser()
    if not path.is_absolute() and not path.exists():
        path = unit_root / path
    path = path.resolve()
    if not path.is_file():
        raise HarneloopError(f"Verdict evidence must be an artifact ID from run `{run_id}` or an existing file: {reference}")
    stored_path = path.relative_to(unit_root).as_posix() if path.is_relative_to(unit_root) else str(path)
    return {"kind": "file", "path": stored_path, "sha256": hash_file(path)}


def add_verdict(
    unit_root: Path,
    run_id: str,
    *,
    criterion: str,
    result: str,
    source: str,
    evidence_ref: str | None = None,
    negative_control: str | None = None,
    judge_config: str | None = None,
    reviewer: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Append one per-criterion verdict to a finished run and re-check its stop record."""
    criterion = validate_criterion_id(criterion)
    if result not in VERDICT_RESULTS:
        raise HarneloopError(f"Invalid verdict result `{result}`. Expected one of: {', '.join(VERDICT_RESULTS)}")
    if source not in VERDICT_SOURCES:
        raise HarneloopError(f"Invalid verdict source `{source}`. Expected one of: {', '.join(VERDICT_SOURCES)}")
    evidence_ref = _text(evidence_ref, "evidence_ref")
    negative_control = _text(negative_control, "negative_control")
    judge_config = _text(judge_config, "judge_config")
    reviewer = _text(reviewer, "reviewer")
    unit_root = unit_root.resolve()
    if source == "discriminating_check" and not negative_control:
        from .criteria import criterion_proof_status

        proof_info = criterion_proof_status(unit_root, criterion)
        if proof_info is not None and proof_info.get("status") == "discriminating":
            proof_data = proof_info.get("proof") or {}
            control_ids = [str(item.get("id")) for item in proof_data.get("negative_controls") or [] if item.get("id")]
            negative_control = f"proved: {', '.join(control_ids)}" if control_ids else "proved discriminating"
        else:
            raise HarneloopError(
                "A `discriminating_check` verdict must name the negative control the check rejected (--negative-control)"
            )
    if source in COMPUTED_SOURCES and not evidence_ref:
        raise HarneloopError(f"A `{source}` verdict needs evidence: a run artifact ID or an existing file with the check or probe output")
    if source == "judge" and not judge_config:
        raise HarneloopError("A `judge` verdict must name its judge configuration (--judge-config)")
    if source == "human" and not reviewer:
        raise HarneloopError("A `human` verdict must name the reviewer (--reviewer)")

    with file_lock(harness_lock_path(unit_root, f"run-{run_id}")):
        run = read_run(unit_root, _run_id(run_id))
        if run.get("status") == "running":
            raise HarneloopError(f"Run must be finished before verdicts are recorded: {run_id}")
        evidence = _resolve_evidence(unit_root, run, evidence_ref) if evidence_ref else None
        verdicts = list_verdicts(unit_root, run_id)
        verdict: dict[str, Any] = {
            "id": f"verdict-{len(verdicts) + 1:04d}",
            "run_id": run_id,
            "attempt_id": run.get("attempt_id"),
            "criterion": criterion,
            "result": result,
            "source": source,
            "evidence_ref": evidence_ref,
            "evidence": evidence,
            "negative_control": negative_control,
            "judge_config": judge_config,
            "reviewer": reviewer,
            "note": _text(note, "Verdict note"),
            "created_at": now_iso(),
        }
        verdicts.append(verdict)
        write_yaml(_verdicts_path(unit_root, run_id), {"schema_version": "0.1", "run_id": run_id, "verdicts": verdicts})
        stop_path = _stop_path(unit_root, run_id)
        if stop_path.exists():
            stop = read_yaml(stop_path)
            stop["cross_check"] = {"checked_at": now_iso(), "flags": cross_check_stop(stop, verdicts)}
            write_yaml(stop_path, stop)
    update_state(unit_root)
    return verdict


def judge_calibrated(unit_root: Path, judge_config: str | None) -> bool:
    """Return True iff `judges/<judge_config>/calibration.json` passed and is not stale."""
    from .judging import judge_is_calibrated

    return judge_is_calibrated(unit_root, judge_config)


def _decides(
    unit_root: Path,
    verdict: Mapping[str, Any],
    kind: str,
    *,
    criteria_enforced: bool = False,
    proof_info: Mapping[str, Any] | None = None,
    criterion_categories: Iterable[str] = (),
) -> bool:
    source, result = verdict.get("source"), verdict.get("result")
    if result not in {"pass", "fail"}:
        return False
    if source == "executed_probe":
        return True
    if source in {"discriminating_check", "check"}:
        if result == "fail":
            return True
        if criteria_enforced:
            return proof_info is not None and proof_info.get("status") == "discriminating"
        return source == "discriminating_check"
    if source == "human":
        return result == "fail" or kind in JUDGED_KINDS
    if source == "judge":
        if kind not in JUDGED_KINDS:
            return False
        if list(criterion_categories):
            return False
        return judge_calibrated(unit_root, verdict.get("judge_config"))
    return False


def _evidence_intact(unit_root: Path, verdict: Mapping[str, Any]) -> bool:
    evidence = verdict.get("evidence")
    if not isinstance(evidence, Mapping):
        return True
    path = Path(str(evidence.get("path")))
    path = path if path.is_absolute() else unit_root / path
    return path.is_file() and hash_file(path) == evidence.get("sha256")


def _not_deciding(
    unit_root: Path,
    verdict: Mapping[str, Any],
    kind: str,
    *,
    criteria_enforced: bool = False,
    proof_info: Mapping[str, Any] | None = None,
    criterion_categories: Iterable[str] = (),
) -> str:
    verdict_id, source = verdict.get("id"), verdict.get("source")
    if verdict.get("result") == "inconclusive":
        return f"{verdict_id} is inconclusive"
    if source in {"check", "discriminating_check"}:
        if criteria_enforced:
            if proof_info is None:
                return f"{verdict_id}: criterion has no discriminating proof; run `harneloop criteria prove`"
            status = proof_info.get("status")
            if status == "unproven":
                return f"{verdict_id}: criterion proof is unproven; run `harneloop criteria prove`"
            if status == "non_discriminating":
                return f"{verdict_id}: criterion check is not discriminating ({proof_info.get('reason')})"
            if status == "stale":
                reasons = ", ".join(proof_info.get("stale_reasons") or [])
                return f"{verdict_id}: criterion proof is stale ({reasons}); rerun `harneloop criteria prove`"
            if status == "undeclared":
                return f"{verdict_id}: criterion is not declared in `criteria.yaml`; declare and prove it first"
            if status == "invalid":
                return f"{verdict_id}: {proof_info.get('reason')}"
            return f"{verdict_id}: criterion is `{proof_info.get('kind')}`, not a proved computed check"
        return f"{verdict_id}: a `check` pass isn't proven to discriminate"
    if source == "judge":
        if kind not in JUDGED_KINDS:
            return f"{verdict_id}: judge verdicts don't decide {kind} criteria"
        cats = list(criterion_categories)
        if cats:
            return (
                f"{verdict_id}: criterion touches probe-required categories ({', '.join(cats)}); "
                "a judge verdict alone cannot decide it without an executed probe or computation"
            )
        from .judging import evaluate_judge_calibration

        cal = evaluate_judge_calibration(unit_root, verdict.get("judge_config"))
        cfg = verdict.get("judge_config")
        if cal["status"] == "stale":
            reasons = ", ".join(cal.get("stale_reasons") or [])
            return f"{verdict_id}: judge `{cfg}` calibration is stale ({reasons}); rerun `harneloop judge calibrate`"
        if cal["status"] == "failed":
            return f"{verdict_id}: judge `{cfg}` failed calibration ({cal.get('reason')})"
        return f"{verdict_id}: judge `{cfg}` is uncalibrated"
    if source == "human":
        return f"{verdict_id}: a person's review doesn't decide {kind} criteria"
    return f"{verdict_id}: source `{source}` doesn't decide {kind} criteria"


def _criterion_status(
    unit_root: Path,
    kind: str,
    verdicts: list[dict[str, Any]],
    *,
    criteria_enforced: bool = False,
    proof_info: Mapping[str, Any] | None = None,
    criterion_categories: Iterable[str] = (),
) -> tuple[str, str]:
    cats = list(criterion_categories)
    if not verdicts:
        return "inconclusive", "no verdict"
    failing = [
        verdict
        for verdict in verdicts
        if verdict.get("result") == "fail"
        and _decides(
            unit_root,
            verdict,
            kind,
            criteria_enforced=criteria_enforced,
            proof_info=proof_info,
            criterion_categories=cats,
        )
    ]
    if failing:
        return "fail", ", ".join(f"{verdict.get('id')} ({verdict.get('source')})" for verdict in failing)
    passing: list[dict[str, Any]] = []
    reasons: list[str] = []
    for verdict in verdicts:
        if verdict.get("result") == "pass" and _decides(
            unit_root,
            verdict,
            kind,
            criteria_enforced=criteria_enforced,
            proof_info=proof_info,
            criterion_categories=cats,
        ):
            if _evidence_intact(unit_root, verdict):
                passing.append(verdict)
            else:
                reasons.append(f"evidence changed after {verdict.get('id')}")
        else:
            reasons.append(
                _not_deciding(
                    unit_root,
                    verdict,
                    kind,
                    criteria_enforced=criteria_enforced,
                    proof_info=proof_info,
                    criterion_categories=cats,
                )
            )
    if passing:
        return "pass", ", ".join(f"{verdict.get('id')} ({verdict.get('source')})" for verdict in passing)
    return "inconclusive", "; ".join(dict.fromkeys(reasons))


def derive_outcome(
    unit_root: Path,
    run_id: str,
    declared: Iterable[Mapping[str, Any]],
    *,
    criteria_source: str | None = None,
    criteria_yaml_sha256: str | None = None,
) -> dict[str, Any]:
    """Derive per-criterion statuses and the attempt outcome from a run's verdicts.

    The criteria are the attempt's declared criteria plus any criterion the stop
    record claims or a verdict names; criteria that weren't declared count as computed.
    For criteria declared in `criteria.yaml` (or attempts frozen from `criteria.yaml`),
    computed check verdicts support `pass` only when their criterion has a current
    discriminating proof matching the frozen `criteria.yaml`.
    """
    from .criteria import criteria_path, evaluate_criteria_proofs, has_criteria_file, read_criteria
    from .judging import detect_criterion_categories

    unit_root = unit_root.resolve()
    stop = read_stop(unit_root, run_id)
    verdicts = list_verdicts(unit_root, run_id)
    criteria = [
        {
            "id": item["id"],
            "kind": item.get("kind", "computed"),
            "statement": item.get("statement"),
            **({"source": item["source"]} if item.get("source") else {}),
            **({"uncertainty_categories": list(item["uncertainty_categories"])} if item.get("uncertainty_categories") else {}),
        }
        for item in declared
    ]
    known = {criterion["id"] for criterion in criteria}
    for criterion_id in [claim.get("id") for claim in (stop or {}).get("criteria") or []] + [verdict.get("criterion") for verdict in verdicts]:
        if criterion_id and criterion_id not in known:
            criteria.append({"id": criterion_id, "kind": "computed", "statement": None})
            known.add(criterion_id)

    has_file = has_criteria_file(unit_root)
    frozen_from_file = criteria_source == "criteria.yaml"
    proof_map: dict[str, dict[str, Any]] = {}
    criteria_by_id: dict[str, dict[str, Any]] = {}
    criteria_error: str | None = None
    if has_file:
        try:
            proof_map = evaluate_criteria_proofs(unit_root)
            criteria_by_id = {item["id"]: item for item in read_criteria(unit_root)}
            if frozen_from_file and criteria_yaml_sha256 and hash_file(criteria_path(unit_root)) != criteria_yaml_sha256:
                criteria_error = (
                    "`criteria.yaml` changed after this attempt plan froze criteria; "
                    "create a new attempt plan for the updated criteria"
                )
        except (HarneloopError, OSError, ValueError) as exc:
            criteria_error = f"`criteria.yaml` or proof record is invalid: {exc}"
    elif frozen_from_file:
        criteria_error = "`criteria.yaml` was removed after the attempt plan froze criteria from it"

    for criterion in criteria:
        own = [verdict for verdict in verdicts if verdict.get("criterion") == criterion["id"]]
        in_criteria_file = criterion["id"] in proof_map
        enforced_here = frozen_from_file or in_criteria_file or (has_file and criteria_error is not None)
        proof_info: dict[str, Any] | None = None
        if enforced_here:
            if criteria_error is not None:
                proof_info = {
                    "id": criterion["id"],
                    "kind": criterion["kind"],
                    "status": "invalid",
                    "discriminating": False,
                    "stale_reasons": [],
                    "reason": criteria_error,
                }
            elif in_criteria_file:
                proof_info = proof_map[criterion["id"]]
            else:
                proof_info = {
                    "id": criterion["id"],
                    "kind": criterion["kind"],
                    "status": "undeclared",
                    "discriminating": False,
                    "stale_reasons": [],
                    "reason": f"Criterion `{criterion['id']}` is not declared in `criteria.yaml`.",
                }
            criterion["proof_status"] = proof_info["status"]
        full_crit = criteria_by_id.get(criterion["id"], criterion)
        crit_categories = detect_criterion_categories(full_crit)
        if crit_categories:
            criterion["uncertainty_categories"] = crit_categories
        criterion["status"], criterion["basis"] = _criterion_status(
            unit_root,
            criterion["kind"],
            own,
            criteria_enforced=enforced_here,
            proof_info=proof_info,
            criterion_categories=crit_categories,
        )
    statuses = [criterion["status"] for criterion in criteria]
    if statuses and all(status == "pass" for status in statuses):
        outcome = "pass"
    elif "pass" in statuses:
        outcome = "partial"
    elif "fail" in statuses:
        outcome = "fail"
    else:
        outcome = "inconclusive"
    return {
        "outcome": outcome,
        "criteria": criteria,
        "verdict_ids": [str(verdict.get("id")) for verdict in verdicts],
        "stop_reason": stop.get("reason") if stop else None,
        "stop_flags": [flag["kind"] for flag in cross_check_stop(stop, verdicts)] if stop else [],
    }


def parse_stop_record(data: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the top-level fields of a JSON stop record, such as an adapter's structured output."""
    unknown = sorted(set(data) - _STOP_FIELDS)
    if unknown:
        raise HarneloopError(f"Stop record has unknown fields: {', '.join(unknown)}")
    if "reason" not in data:
        raise HarneloopError("Stop record needs a `reason`")
    return dict(data)
