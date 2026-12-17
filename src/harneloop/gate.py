"""Completion gate as a candidate-owned target-harness mechanism (rollout item 4).

Hard separation rules:
- The gate belongs strictly to the target-harness plane and is enabled only when a candidate
  declares a gate configuration (`agent-facing/gate.yaml` or `gate.yaml` with `enabled: true`).
  Baseline runs and candidates without an enabled gate configuration never execute it.
- The gate sees ONLY target-visible material: the target's own declared checks from its stop
  record and the public criteria statements (`id`, `kind`, `statement`). This module never
  reads `criteria.yaml`, evaluator check commands, expected values, controls, or proofs, and
  never produces or reads verdicts.
- Target checks are rerun in fresh temporary copies of the target workspace and the trial's
  pristine snapshot using item 2's control-running code (`harneloop.criteria.run_control_check`)
  with a scrubbed environment that excludes `HARNELOOP_UNIT` and host secrets.
"""
from __future__ import annotations

import json
import math
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import yaml

from .check_execution import check_mode, workspace_image
from .criteria import DEFAULT_TIMEOUT_SECONDS, _rmtree_force, run_control_check
from .errors import HarneloopError
from .evaluation import CRITERION_KINDS
from .profiles import profile_repair_turns
from .providers import WorkspaceHandle, WorkspaceProvider
from .target_adapters import STOP_RECORD_OUTPUT_SCHEMA, AdapterRunResult, scrub_gate_check_env
from .yamlio import read_yaml, replace_file


def _write_gate_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    import os

    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = handle.name
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(temp_path, path)
    finally:
        if temp_path and Path(temp_path).exists():
            Path(temp_path).unlink()


GATE_CONFIG_CANDIDATE_PATHS = ("agent-facing/gate.yaml", "gate.yaml")
_GATE_CONFIG_KEYS = {
    "schema_version",
    "kind",
    "enabled",
    "max_repair_turns",
    "check_timeout_seconds",
    "require_public_criteria_coverage",
    "criterion_kinds",
}


@dataclass
class GateRunOutcome:
    """Result of executing the completion gate across zero or more repair turns."""

    gate_payload: dict[str, Any]
    final_adapter_result: AdapterRunResult
    final_stop_record: dict[str, Any] | None
    final_stop_parse_error: str | None
    final_environment_blocked_reason: str | None
    timed_out: bool
    operator_stopped: bool
    cumulative_usage: dict[str, Any]
    budget_used: dict[str, int | float]
    budget_remaining: dict[str, int | float]
    transcript_paths: list[Path] = field(default_factory=list)


def public_criteria_view(criteria: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Strip criteria down to strictly target-visible public fields (`id`, `kind`, `statement`)."""
    public: list[dict[str, str]] = []
    for item in criteria:
        if not isinstance(item, Mapping):
            continue
        cid = item.get("id")
        statement = item.get("statement")
        if not isinstance(cid, str) or not cid.strip() or not isinstance(statement, str) or not statement.strip():
            continue
        kind = str(item.get("kind") or "computed")
        public.append({"id": cid.strip(), "kind": kind, "statement": statement.strip()})
    return public


def normalize_gate_config(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize a candidate's `gate.yaml` configuration."""
    if not isinstance(raw, Mapping):
        raise HarneloopError("Completion gate config (`gate.yaml`) must be a YAML mapping")
    unknown = sorted(set(raw) - _GATE_CONFIG_KEYS)
    if unknown:
        hint = ""
        if "repair_turns" in unknown:
            hint = " (use `max_repair_turns` in `gate.yaml` to cap the profile's `repair_turns`, or `--repair-turns` on `profile add`)"
        raise HarneloopError(f"Unknown fields in `gate.yaml`: {', '.join(unknown)}{hint}")

    kind = str(raw.get("kind") or "completion_gate")
    if kind != "completion_gate":
        raise HarneloopError(f"Unsupported gate kind `{kind}`; expected `completion_gate`")

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise HarneloopError("`gate.yaml` field `enabled` must be a boolean")

    max_repair_turns: int | None = None
    if raw.get("max_repair_turns") is not None:
        val = raw["max_repair_turns"]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise HarneloopError("`gate.yaml` field `max_repair_turns` must be a non-negative integer")
        max_repair_turns = int(val)

    timeout = raw.get("check_timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise HarneloopError("`gate.yaml` field `check_timeout_seconds` must be a positive finite number")

    require_coverage = raw.get("require_public_criteria_coverage", True)
    if not isinstance(require_coverage, bool):
        raise HarneloopError("`gate.yaml` field `require_public_criteria_coverage` must be a boolean")

    raw_kinds = raw.get("criterion_kinds")
    if raw_kinds is None:
        criterion_kinds = list(CRITERION_KINDS)
    else:
        if isinstance(raw_kinds, (str, bytes, Mapping)) or not isinstance(raw_kinds, Iterable):
            raise HarneloopError("`gate.yaml` field `criterion_kinds` must be a list of criterion kinds")
        criterion_kinds = []
        for entry in raw_kinds:
            if entry not in CRITERION_KINDS:
                raise HarneloopError(
                    f"Invalid criterion kind `{entry}` in `gate.yaml`. Expected one of: {', '.join(CRITERION_KINDS)}"
                )
            if entry not in criterion_kinds:
                criterion_kinds.append(str(entry))
        if not criterion_kinds:
            raise HarneloopError("`gate.yaml` field `criterion_kinds` cannot be empty")

    return {
        "schema_version": str(raw.get("schema_version") or "0.1"),
        "kind": kind,
        "enabled": enabled,
        "max_repair_turns": max_repair_turns,
        "check_timeout_seconds": float(timeout),
        "require_public_criteria_coverage": require_coverage,
        "criterion_kinds": criterion_kinds,
    }


def load_candidate_gate_config(candidate_bundle: Path | None) -> tuple[dict[str, Any] | None, str | None]:
    """Load an optional completion-gate config strictly from a candidate's staged bundle."""
    if candidate_bundle is None or not candidate_bundle.is_dir():
        return None, None
    found: list[tuple[str, Path]] = []
    for rel in GATE_CONFIG_CANDIDATE_PATHS:
        candidate_file = candidate_bundle / rel
        if candidate_file.is_file():
            found.append((rel, candidate_file))
    if not found:
        return None, None
    if len(found) > 1:
        names = ", ".join(rel for rel, _ in found)
        raise HarneloopError(
            f"Candidate declares multiple gate configs ({names}); declare only one (`agent-facing/gate.yaml` recommended)"
        )
    rel_path, file_path = found[0]
    try:
        raw = read_yaml(file_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise HarneloopError(f"Cannot read candidate gate config `{rel_path}`: {exc}") from None
    return normalize_gate_config(raw), rel_path


def effective_repair_turns(profile: Mapping[str, Any], gate_config: Mapping[str, Any]) -> int:
    """Compute effective repair turns from the profile (tier default or override), capped by gate.yaml."""
    turns = profile_repair_turns(profile)
    cap = gate_config.get("max_repair_turns")
    if cap is not None:
        turns = min(turns, int(cap))
    return max(0, turns)


def _sanitize_control_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Keep check outputs and status while omitting internal host paths."""
    result: dict[str, Any] = {
        "execution_mode": raw.get("execution_mode", "host"),
        "check_passed": bool(raw.get("check_passed")),
        "exit_code": raw.get("exit_code"),
        "timed_out": bool(raw.get("timed_out")),
        "duration_seconds": float(raw.get("duration_seconds") or 0.0),
        "stdout_excerpt": str(raw.get("stdout_excerpt") or ""),
        "stderr_excerpt": str(raw.get("stderr_excerpt") or ""),
        "evaluation_detail": str(raw.get("evaluation_detail") or ""),
    }
    if "rejected" in raw:
        result["rejected"] = bool(raw.get("rejected"))
    return result


def _parse_declared_check(entry: Any, default_timeout: float) -> tuple[str | list[str], dict[str, Any], float, str | None]:
    if isinstance(entry, Mapping):
        command = entry["command"]
        expected = dict(entry.get("expected") or {"exit_code": 0})
        raw_timeout = entry.get("timeout_seconds")
        # Cap target-declared timeout_seconds at gate.yaml's check_timeout_seconds.
        timeout = min(float(raw_timeout), default_timeout) if raw_timeout is not None else default_timeout
        name = str(entry["name"]) if entry.get("name") else None
        return command, expected, timeout, name
    return entry, {"exit_code": 0}, default_timeout, None


def _format_command(command: str | list[str]) -> str:
    if isinstance(command, list):
        return " ".join(command)
    return command


def evaluate_target_check_plan(
    *,
    unit_root: Path,
    provider: WorkspaceProvider,
    workspace: WorkspaceHandle,
    stop_record: Mapping[str, Any],
    public_criteria: Sequence[Mapping[str, str]],
    gate_config: Mapping[str, Any],
    candidate_dir: Path | None,
    base_env: Mapping[str, str] | None,
    wall_deadline: float | None,
    stop_request_path: Path,
) -> tuple[dict[str, Any], str | None]:
    """Rerun the target's declared checks against temporary copies of the workspace and pristine snapshot.

    Returns `(report, interrupted_reason)` where `interrupted_reason` is None, `"budget_exhausted"`,
    or `"operator_stopped"`.
    """
    default_timeout = float(gate_config.get("check_timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
    require_coverage = bool(gate_config.get("require_public_criteria_coverage", True))
    allowed_kinds = set(gate_config.get("criterion_kinds") or CRITERION_KINDS)

    docker_image = workspace_image(workspace.to_metadata(), provider=provider.provider_kind)
    check_env, _ = scrub_gate_check_env(base_env)
    if candidate_dir is not None and candidate_dir.is_dir() and any(candidate_dir.iterdir()):
        check_env["HARNELOOP_CANDIDATE_DIR"] = str(candidate_dir)

    staged_submission_temp: Path | None = None
    try:
        if workspace.workspace_path is not None and workspace.workspace_path.is_dir():
            submission_source = workspace.workspace_path
        else:
            staged_submission_temp = Path(tempfile.mkdtemp(prefix="harneloop-gate-sub-"))
            submission_source = staged_submission_temp / "workspace"
            submission_source.mkdir(parents=True, exist_ok=True)
            provider.export(workspace, None, submission_source)

        checks_log: list[dict[str, Any]] = []
        failing: list[dict[str, Any]] = []
        non_discriminating: list[dict[str, Any]] = []
        discriminating: list[dict[str, Any]] = []
        covered_criteria: set[str] = set()
        interrupted_reason: str | None = None

        raw_claims = stop_record.get("criteria") or []
        for claim in raw_claims:
            if not isinstance(claim, Mapping):
                continue
            cid = str(claim.get("id") or "")
            claimed_status = str(claim.get("claimed_status") or "unknown")
            declared_checks = claim.get("checks") or []
            for idx, raw_check in enumerate(declared_checks):
                if stop_request_path.is_file():
                    interrupted_reason = "operator_stopped"
                    break
                if wall_deadline is not None:
                    rem_wall = wall_deadline - time.monotonic()
                    if rem_wall <= 0:
                        interrupted_reason = "budget_exhausted"
                        break
                else:
                    rem_wall = None

                cmd, expected, check_timeout, check_name = _parse_declared_check(raw_check, default_timeout)
                eff_timeout = min(check_timeout, max(0.1, rem_wall)) if rem_wall is not None else check_timeout

                # 1. Run target check on a temporary copy of the target's submission workspace.
                sub_raw = run_control_check(
                    unit_root,
                    command=cmd,
                    expected=expected,
                    timeout_seconds=eff_timeout,
                    control={"id": f"submission-{cid}-{idx}", "kind": "workspace", "path": str(submission_source)},
                    positive=True,
                    check_env_base=check_env,
                    expose_unit_env=False,
                    docker_image=docker_image,
                    stop_request_path=stop_request_path,
                )
                if sub_raw.get("operator_stopped") or stop_request_path.is_file():
                    interrupted_reason = "operator_stopped"
                    break
                sub_summary = _sanitize_control_result(sub_raw)

                if wall_deadline is not None:
                    rem_wall = wall_deadline - time.monotonic()
                    if rem_wall <= 0:
                        interrupted_reason = "budget_exhausted"
                        break
                else:
                    rem_wall = None

                # 2. Run the SAME target check on a temporary copy of the pristine snapshot.
                eff_timeout_pristine = min(check_timeout, max(0.1, rem_wall)) if rem_wall is not None else check_timeout
                prist_raw = run_control_check(
                    unit_root,
                    command=cmd,
                    expected=expected,
                    timeout_seconds=eff_timeout_pristine,
                    control={"id": f"pristine-{cid}-{idx}", "kind": "pristine", "snapshot": workspace.snapshot_id},
                    positive=False,
                    check_env_base=check_env,
                    expose_unit_env=False,
                    docker_image=docker_image,
                    stop_request_path=stop_request_path,
                )
                if prist_raw.get("operator_stopped") or stop_request_path.is_file():
                    interrupted_reason = "operator_stopped"
                    break
                prist_summary = _sanitize_control_result(prist_raw)

                entry_record: dict[str, Any] = {
                    "criterion": cid,
                    "check_index": idx,
                    "command": cmd,
                    "command_display": _format_command(cmd),
                    "submission": sub_summary,
                    "pristine": prist_summary,
                }
                if check_name:
                    entry_record["name"] = check_name

                if not sub_summary["check_passed"]:
                    entry_record["status"] = "failing"
                    entry_record["reason"] = f"Check failed on submission workspace ({sub_summary['evaluation_detail']})."
                    failing.append(entry_record)
                elif prist_summary["check_passed"]:
                    entry_record["status"] = "non_discriminating"
                    entry_record["reason"] = "Check also passed on the pristine snapshot."
                    non_discriminating.append(entry_record)
                elif not prist_summary.get("rejected"):
                    entry_record["status"] = "non_discriminating"
                    entry_record["reason"] = (
                        f"Check did not cleanly reject the pristine snapshot ({prist_summary['evaluation_detail']})."
                    )
                    non_discriminating.append(entry_record)
                else:
                    entry_record["status"] = "discriminating"
                    entry_record["reason"] = "Passed on submission workspace and rejected the pristine snapshot."
                    discriminating.append(entry_record)
                    if claimed_status == "met":
                        covered_criteria.add(cid)

                checks_log.append(entry_record)
            if interrupted_reason is not None:
                break

        uncovered: list[dict[str, str]] = []
        if require_coverage:
            for item in public_criteria:
                if item["kind"] in allowed_kinds and item["id"] not in covered_criteria:
                    uncovered.append({"id": item["id"], "kind": item["kind"], "statement": item["statement"]})

        passed = (interrupted_reason is None) and not failing and not non_discriminating and not uncovered
        report: dict[str, Any] = {
            "execution_mode": check_mode(docker_image),
            "passed": passed,
            "failing": failing,
            "non_discriminating": non_discriminating,
            "uncovered": uncovered,
            "discriminating": [
                {
                    "criterion": item["criterion"],
                    "check_index": item["check_index"],
                    "command": item["command"],
                    "command_display": item["command_display"],
                }
                for item in discriminating
            ],
            "checks": checks_log,
        }
        return report, interrupted_reason
    finally:
        if staged_submission_temp is not None and staged_submission_temp.exists():
            _rmtree_force(staged_submission_temp)


def render_gate_feedback(
    *,
    task_text: str,
    round_number: int,
    repair_turn: int,
    max_repair_turns: int,
    report: Mapping[str, Any],
    public_criteria: Sequence[Mapping[str, str]],
) -> str:
    """Render target-facing completion-gate feedback containing ONLY target-visible information."""
    lines = [
        f"# Completion Gate Feedback (Round {round_number} — Repair Turn {repair_turn} of {max_repair_turns})",
        "",
        "Your previous `criteria_met` stop did not pass the completion gate. Continue working in the same workspace to resolve every item below.",
        "",
        "## Original Task",
        "",
        task_text,
        "",
        "## Gate Report",
    ]

    # Rebuild from public IDs and fixed explanations. Operator diagnostics,
    # raw output, commands and arbitrary reason strings are not a feedback API.
    public = {item["id"]: item for item in public_criteria_view(public_criteria)}
    for category, title, explanation in (
        ("failing", "Failing Checks", "did not pass on your submission"),
        ("non_discriminating", "Non-Discriminating Checks", "did not reject the pristine snapshot"),
    ):
        entries = report.get(category) or []
        if entries:
            lines.extend(["", f"### {title}", ""])
        for entry in entries:
            cid = entry.get("criterion")
            label = f"Criterion {cid}" if cid in public else "Unmapped criterion"
            index = entry.get("check_index")
            check = f"check {index + 1}" if type(index) is int and index >= 0 else "declared check"
            lines.append(f"- {label}: {check} {explanation}.")

    uncovered = [public[item["id"]] for item in report.get("uncovered") or [] if item.get("id") in public]
    if uncovered:
        lines.extend(["", "### Uncovered Public Criteria (no discriminating target check yet)", ""])
        for item in uncovered:
            lines.append(f"- {item['id']} ({item['kind']}): {item['statement']}")

    if public:
        lines.extend(["", "## Public Criteria", ""])
        for item in public.values():
            lines.append(f"- {item['id']} ({item['kind']}): {item['statement']}")

    lines.extend(
        [
            "",
            "## Required Next Step",
            "",
            "1. Fix any failing behavior or weak/missing checks directly in the current workspace.",
            "2. Ensure every public criterion has at least one command check that passes on your workspace and fails on the unmodified pristine starting state.",
            "3. When you stop, return a **new JSON stop record** (listing your updated check commands under `criteria[*].checks`) matching this schema:",
            "```json",
            json.dumps(STOP_RECORD_OUTPUT_SCHEMA, indent=2),
            "```",
        ]
    )
    return "\n".join(lines) + "\n"


def _turn_metric(adapter_result: AdapterRunResult, target_stop: Mapping[str, Any] | None, metric: str) -> int | float:
    measured = adapter_result.usage.get(metric)
    if isinstance(measured, (int, float)) and not isinstance(measured, bool) and measured > 0:
        return measured
    if isinstance(target_stop, Mapping) and isinstance(target_stop.get("budget_used"), Mapping):
        reported = target_stop["budget_used"].get(metric)
        if isinstance(reported, (int, float)) and not isinstance(reported, bool) and reported > 0:
            return reported
    return 0


def _merge_usage(
    cumulative_usage: dict[str, Any],
    adapter_result: AdapterRunResult,
    target_stop: Mapping[str, Any] | None,
    elapsed_wall: float,
) -> dict[str, int | float]:
    turn_used: dict[str, int | float] = {"wall_seconds": round(adapter_result.duration_seconds, 4)}
    for key in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "num_turns", "cost_usd"):
        val = adapter_result.usage.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            cumulative_usage[key] = round(float(cumulative_usage.get(key, 0)) + float(val), 6) if key == "cost_usd" else int(cumulative_usage.get(key, 0)) + int(val)

    for metric in ("tokens", "tool_calls"):
        delta = _turn_metric(adapter_result, target_stop, metric)
        if delta > 0:
            turn_used[metric] = delta
            prev = cumulative_usage.get(metric, 0)
            total = prev + delta
            cumulative_usage[metric] = int(total) if isinstance(prev, int) and isinstance(delta, int) else round(float(total), 4)

    # Preserve any extra custom target budget_used keys
    if isinstance(target_stop, Mapping) and isinstance(target_stop.get("budget_used"), Mapping):
        for key, val in target_stop["budget_used"].items():
            if key in {"wall_seconds", "tokens", "tool_calls"}:
                continue
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                turn_used[str(key)] = val
                prev = cumulative_usage.get(str(key), 0)
                cumulative_usage[str(key)] = prev + val

    cumulative_usage["wall_seconds"] = round(elapsed_wall, 4)
    return turn_used


def _compute_cumulative_budgets(
    profile_budget: Mapping[str, Any],
    cumulative_usage: Mapping[str, Any],
    elapsed_wall: float,
    *,
    timed_out: bool,
) -> tuple[dict[str, int | float], dict[str, int | float]]:
    used: dict[str, int | float] = {"wall_seconds": round(elapsed_wall, 4)}
    for key, val in cumulative_usage.items():
        if key in {"tokens", "tool_calls"} or key in profile_budget:
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                used[str(key)] = val
    used["wall_seconds"] = round(elapsed_wall, 4)

    remaining: dict[str, int | float] = {}
    for key, limit in profile_budget.items():
        if not isinstance(limit, (int, float)) or isinstance(limit, bool):
            continue
        spent = float(used.get(key, 0))
        left = max(0.0, float(limit) - spent)
        if key == "wall_seconds" and timed_out:
            left = 0.0
        remaining[key] = int(left) if isinstance(limit, int) and float(left).is_integer() else round(left, 4)
    return used, remaining


def _budget_exhausted_metric(
    profile_budget: Mapping[str, Any],
    used: Mapping[str, int | float],
    wall_deadline: float | None,
) -> str | None:
    if wall_deadline is not None and time.monotonic() >= wall_deadline:
        return "wall_seconds"
    for metric in ("tokens", "tool_calls"):
        limit = profile_budget.get(metric)
        if isinstance(limit, (int, float)) and not isinstance(limit, bool):
            if float(used.get(metric, 0)) >= float(limit):
                return metric
    return None


def run_completion_gate(
    *,
    unit_root: Path,
    trial_id: str,
    candidate_id: str,
    config_path: str,
    gate_config: Mapping[str, Any],
    profile: Mapping[str, Any],
    task_text: str,
    public_criteria: Sequence[Mapping[str, str]],
    provider: WorkspaceProvider,
    workspace: WorkspaceHandle,
    candidate_dir: Path | None,
    initial_result: AdapterRunResult,
    trial_started: float,
    stop_request_path: Path,
    base_env: Mapping[str, str] | None,
    relaunch_target: Callable[[int, str, float | None, Mapping[str, int | float]], AdapterRunResult],
    gate_json_path: Path | None = None,
) -> GateRunOutcome:
    """Execute the candidate-owned completion gate loop after Turn 0 finishes."""
    profile_budget = profile.get("budget") or {}
    wall_limit_raw = profile_budget.get("wall_seconds")
    wall_deadline = (trial_started + float(wall_limit_raw)) if wall_limit_raw is not None else None
    max_repairs = effective_repair_turns(profile, gate_config)

    cumulative_usage: dict[str, Any] = {}
    _merge_usage(cumulative_usage, initial_result, initial_result.stop_record, time.monotonic() - trial_started)
    transcripts: list[Path] = [initial_result.transcript_path]

    current_result = initial_result
    current_stop = initial_result.stop_record
    current_parse_error = initial_result.stop_parse_error
    current_blocked = initial_result.environment_blocked_reason
    any_timed_out = initial_result.timed_out
    any_operator_stopped = initial_result.operator_stopped

    def _finish_outcome(
        *,
        ran: bool,
        status: str,
        rounds: list[dict[str, Any]],
        repair_turns_used: int,
        final_report: dict[str, Any] | None,
        skipped_reason: str | None = None,
    ) -> GateRunOutcome:
        elapsed = time.monotonic() - trial_started
        cumulative_usage["wall_seconds"] = round(elapsed, 4)
        used, remaining = _compute_cumulative_budgets(
            profile_budget,
            cumulative_usage,
            elapsed,
            timed_out=any_timed_out,
        )
        payload: dict[str, Any] = {
            "schema_version": "0.1",
            "trial_id": trial_id,
            "arm": "candidate",
            "execution_mode": check_mode(workspace_image(workspace.to_metadata(), provider=provider.provider_kind)),
            "candidate_id": candidate_id,
            "config_path": config_path,
            "enabled": True,
            "ran": ran,
            "status": status,
            "rounds_run": len(rounds),
            "repair_turns_used": repair_turns_used,
            "max_repair_turns": max_repairs,
            "public_criteria": list(public_criteria),
            "final_report": final_report,
            "rounds": rounds,
            "budget_used": used,
            "budget_remaining": remaining,
        }
        if skipped_reason:
            payload["skipped_reason"] = skipped_reason
        if gate_json_path is not None:
            _write_gate_json_atomic(gate_json_path, payload)
        return GateRunOutcome(
            gate_payload=payload,
            final_adapter_result=current_result,
            final_stop_record=current_stop,
            final_stop_parse_error=current_parse_error,
            final_environment_blocked_reason=current_blocked,
            timed_out=any_timed_out,
            operator_stopped=any_operator_stopped,
            cumulative_usage=cumulative_usage,
            budget_used=used,
            budget_remaining=remaining,
            transcript_paths=transcripts,
        )

    # Gate runs ONLY when the target's stop record claims `criteria_met`.
    if (
        any_operator_stopped
        or any_timed_out
        or current_blocked is not None
        or current_stop is None
        or current_stop.get("reason") != "criteria_met"
    ):
        reason_label = (
            "operator_stop"
            if any_operator_stopped
            else (
                "budget_exhausted"
                if any_timed_out
                else (
                    "environment_blocked"
                    if current_blocked is not None
                    else (str(current_stop.get("reason")) if isinstance(current_stop, Mapping) else "error")
                )
            )
        )
        return _finish_outcome(
            ran=False,
            status="skipped_non_criteria_met",
            rounds=[],
            repair_turns_used=0,
            final_report=None,
            skipped_reason=f"Initial stop reason was `{reason_label}`, not `criteria_met`.",
        )

    rounds: list[dict[str, Any]] = []
    repair_turns_used = 0
    final_report: dict[str, Any] | None = None

    while True:
        round_num = len(rounds) + 1
        checks_started = time.monotonic()
        report, interrupted = evaluate_target_check_plan(
            unit_root=unit_root,
            provider=provider,
            workspace=workspace,
            stop_record=current_stop,
            public_criteria=public_criteria,
            gate_config=gate_config,
            candidate_dir=candidate_dir,
            base_env=base_env,
            wall_deadline=wall_deadline,
            stop_request_path=stop_request_path,
        )
        checks_wall_seconds = round(time.monotonic() - checks_started, 4)
        final_report = report

        elapsed_now = time.monotonic() - trial_started
        used_now, remaining_now = _compute_cumulative_budgets(
            profile_budget,
            cumulative_usage,
            elapsed_now,
            timed_out=any_timed_out,
        )

        round_entry: dict[str, Any] = {
            "round": round_num,
            "checked_stop_reason": str(current_stop.get("reason")),
            "report": report,
            "feedback": None,
            "repair_turn": None,
            "new_stop_record": None,
            "budget_used": {
                "checks_wall_seconds": checks_wall_seconds,
                "turn": {},
                "cumulative": dict(used_now),
            },
        }
        rounds.append(round_entry)

        if interrupted == "operator_stopped":
            any_operator_stopped = True
            return _finish_outcome(
                ran=True,
                status="operator_stopped",
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )
        if interrupted == "budget_exhausted":
            any_timed_out = True
            return _finish_outcome(
                ran=True,
                status="budget_exhausted",
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )

        if report["passed"]:
            return _finish_outcome(
                ran=True,
                status="passed",
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )

        if repair_turns_used >= max_repairs:
            return _finish_outcome(
                ran=True,
                status="exhausted",
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )

        if stop_request_path.is_file():
            any_operator_stopped = True
            return _finish_outcome(
                ran=True,
                status="operator_stopped",
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )

        exhausted_metric = _budget_exhausted_metric(profile_budget, used_now, wall_deadline)
        if exhausted_metric is not None:
            if exhausted_metric == "wall_seconds":
                any_timed_out = True
            return _finish_outcome(
                ran=True,
                status="budget_exhausted",
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )

        rem_wall = (wall_deadline - time.monotonic()) if wall_deadline is not None else None
        if rem_wall is not None and rem_wall <= 0:
            any_timed_out = True
            return _finish_outcome(
                ran=True,
                status="budget_exhausted",
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )

        # Grant one repair turn in the same workspace.
        repair_turns_used += 1
        feedback = render_gate_feedback(
            task_text=task_text,
            round_number=round_num,
            repair_turn=repair_turns_used,
            max_repair_turns=max_repairs,
            report=report,
            public_criteria=public_criteria,
        )
        round_entry["feedback"] = feedback

        repair_result = relaunch_target(repair_turns_used, feedback, rem_wall, remaining_now)
        transcripts.append(repair_result.transcript_path)
        current_result = repair_result
        current_stop = repair_result.stop_record
        current_parse_error = repair_result.stop_parse_error
        current_blocked = repair_result.environment_blocked_reason

        turn_used = _merge_usage(
            cumulative_usage,
            repair_result,
            repair_result.stop_record,
            time.monotonic() - trial_started,
        )
        cum_used, _ = _compute_cumulative_budgets(
            profile_budget,
            cumulative_usage,
            time.monotonic() - trial_started,
            timed_out=repair_result.timed_out,
        )
        round_entry["budget_used"] = {
            "checks_wall_seconds": checks_wall_seconds,
            "turn": turn_used,
            "cumulative": cum_used,
        }
        round_entry["repair_turn"] = {
            "turn": repair_turns_used,
            "invocation_mode": repair_result.invocation_mode,
            "session_id": repair_result.session_id,
            "transcript": repair_result.transcript_path.name,
            "stderr": repair_result.stderr_path.name,
            "timed_out": repair_result.timed_out,
            "operator_stopped": repair_result.operator_stopped,
            "environment_blocked_reason": repair_result.environment_blocked_reason,
            "duration_seconds": repair_result.duration_seconds,
        }

        if gate_json_path is not None:
            _write_gate_json_atomic(
                gate_json_path,
                {
                    "schema_version": "0.1",
                    "trial_id": trial_id,
                    "arm": "candidate",
                    "execution_mode": check_mode(workspace_image(workspace.to_metadata(), provider=provider.provider_kind)),
                    "candidate_id": candidate_id,
                    "config_path": config_path,
                    "enabled": True,
                    "ran": True,
                    "status": "running",
                    "rounds_run": len(rounds),
                    "repair_turns_used": repair_turns_used,
                    "max_repair_turns": max_repairs,
                    "public_criteria": list(public_criteria),
                    "final_report": final_report,
                    "rounds": rounds,
                    "budget_used": cum_used,
                    "budget_remaining": remaining_now,
                },
            )

        if repair_result.operator_stopped:
            any_operator_stopped = True
            round_entry["new_stop_record"] = {"reason": "operator_stop"}
            return _finish_outcome(
                ran=True,
                status="operator_stopped",
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )
        if repair_result.timed_out:
            any_timed_out = True
            round_entry["new_stop_record"] = {"reason": "budget_exhausted"}
            return _finish_outcome(
                ran=True,
                status="budget_exhausted",
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )
        if repair_result.environment_blocked_reason is not None:
            round_entry["new_stop_record"] = {
                "reason": "environment_blocked",
                "note": repair_result.environment_blocked_reason,
            }
            return _finish_outcome(
                ran=True,
                status="stopped_on_target_stop",
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )
        if repair_result.stop_record is None:
            round_entry["new_stop_record"] = {
                "reason": "error",
                "note": repair_result.stop_parse_error or "Target exited without a valid stop record.",
            }
            return _finish_outcome(
                ran=True,
                status="stopped_on_target_stop",
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )

        round_entry["new_stop_record"] = dict(repair_result.stop_record)
        if repair_result.stop_record.get("reason") != "criteria_met":
            gate_status = (
                "budget_exhausted"
                if repair_result.stop_record.get("reason") == "budget_exhausted"
                else "stopped_on_target_stop"
            )
            return _finish_outcome(
                ran=True,
                status=gate_status,
                rounds=rounds,
                repair_turns_used=repair_turns_used,
                final_report=final_report,
            )
