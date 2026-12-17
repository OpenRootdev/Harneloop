"""Trial orchestration (`trial run|status|stop`), workspace preparation, and hooks for items 4–5."""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .attempts import attempt_criteria, read_attempt
from .candidate import OPEN_CANDIDATE_STATUSES, candidate_digest, read_candidate
from .criteria import (
    DEFAULT_TIMEOUT_SECONDS,
    _copy_source_to_workspace,
    _excerpt,
    _rmtree_force,
    _run_subprocess,
    _validate_safe_id,
    criterion_proof_status,
    evaluate_check_output,
    has_criteria_file,
    read_criteria,
)
from .errors import HarneloopError
from .evaluation import (
    STOP_REASONS,
    _budget as validate_budget_map,
    add_verdict,
    budget_left,
    list_verdicts,
    read_stop,
    record_stop,
)
from .gate import (
    GateRunOutcome,
    effective_repair_turns,
    load_candidate_gate_config,
    public_criteria_view,
    run_completion_gate,
)
from .locking import file_lock, harness_lock_path
from .paths import is_secret_path
from .profiles import IMPLEMENTED_ISOLATION_MODES, IMPLEMENTED_TARGET_ADAPTERS, read_profile
from .providers import ExportedArtifact, WorkspaceHandle, WorkspaceProvider, build_provider
from .runs import add_artifact, finish_run, read_run, start_run
from .state import _latest_attempt, now_iso, update_state
from .target_adapters import (
    STOP_RECORD_OUTPUT_SCHEMA,
    AdapterRunResult,
    TargetAdapterSession,
    run_target_adapter,
)
from .versioning import ensure_unit, hash_file, validate_candidate_overlay
from .yamlio import read_yaml, replace_file, write_yaml


TRIAL_ARMS = ("baseline", "candidate")
TERMINAL_TRIAL_STATUSES = {"completed", "stopped", "failed"}
_TRIAL_ID = re.compile(r"^trial-[A-Za-z0-9._-]{1,64}$")


@dataclass
class TrialHookContext:
    """Context passed to rollout item 4 (completion gate) and item 5 (judge/probe) hooks."""

    unit_root: Path
    trial_id: str
    trial_dir: Path
    run_id: str
    attempt_id: str | None
    arm: str
    candidate_id: str | None
    profile: dict[str, Any]
    task_ref: str
    provider: WorkspaceProvider
    workspace: WorkspaceHandle
    exported_dir: Path
    exported_artifacts: list[ExportedArtifact]
    stop_record: dict[str, Any] | None
    verdicts: list[dict[str, Any]]


CompletionGateHook = Callable[[TrialHookContext], dict[str, Any] | None]
JudgePipelineHook = Callable[[TrialHookContext], list[dict[str, Any]] | None]


def _validate_trial_id(trial_id: Any) -> str:
    safe = _validate_safe_id(trial_id, "trial ID")
    if not _TRIAL_ID.fullmatch(safe):
        raise HarneloopError(f"Invalid trial ID: {trial_id!r}")
    return safe


def trials_root(unit_root: Path) -> Path:
    return unit_root.resolve() / "trials"


def trial_path(unit_root: Path, trial_id: str) -> Path:
    safe_id = _validate_trial_id(trial_id)
    root = trials_root(unit_root).resolve()
    path = root / safe_id
    if path.is_symlink():
        raise HarneloopError(f"Trial path cannot be a symlink: {safe_id}")
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise HarneloopError(f"Trial path escapes `trials/`: {trial_id!r}")
    if not resolved.is_dir():
        raise HarneloopError(f"Trial does not exist: {safe_id}")
    return resolved


def next_trial_id(unit_root: Path) -> str:
    root = trials_root(unit_root)
    root.mkdir(parents=True, exist_ok=True)
    existing: list[int] = []
    for path in root.iterdir():
        if path.is_dir() and path.name.startswith("trial-"):
            try:
                existing.append(int(path.name.removeprefix("trial-")))
            except ValueError:
                continue
    return f"trial-{(max(existing, default=0) + 1):04d}"


def _write_json_atomic(path: Path, data: Any) -> None:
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
            json.dump(data, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(temp_path, path)
    finally:
        if temp_path and Path(temp_path).exists():
            Path(temp_path).unlink()


def _pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _check_public_input(unit_root: Path, path: Path, *, material_root: Path | None = None) -> None:
    """Do not stage evaluation records as tasks, workspace roots or candidate input."""
    resolved = path.resolve()
    scope = (material_root or unit_root).resolve()
    if material_root is not None and not resolved.is_relative_to(scope):
        raise HarneloopError("Target-facing material must stay inside its declared directory")
    relative = resolved.relative_to(scope) if resolved.is_relative_to(scope) else resolved
    if material_root is None and resolved.is_relative_to(unit_root):
        if not relative.parts or relative.parts[0].lower() in {
            ".evolve", "runtime", "trials", "judges", "candidates", "profiles", "criteria.yaml",
            "benchmarks", "attempts", "controls", "versions", "provenance",
        }:
            raise HarneloopError("Trial inputs cannot use evaluation or control records")
    if material_root is not None and (path.is_symlink() or material_root.is_symlink()):
        raise HarneloopError("Do not use linked files as target-facing material")
    if any(_private_input_name(part) for part in relative.parts):
        raise HarneloopError("Keep evaluation-only inputs outside target-facing material")


def _private_input_name(name: str) -> bool:
    item = Path(name.casefold())
    return is_secret_path(item) or item.name == "auth.json" or item.stem.replace("_", "-") in {
        "evaluation-only", "hidden-grader", "hidden-grades", "grader-results",
    }


def _check_public_workspace(unit_root: Path, source: Path) -> None:
    """Reject common evaluation exports before copying any part of the tree."""
    _check_public_input(unit_root, source)
    if unit_root.resolve().is_relative_to(source.resolve()):
        raise HarneloopError("A workspace cannot contain the operator unit or its evaluation records")
    if not source.is_dir():
        return
    for child in source.rglob("*"):
        if _private_input_name(child.name):
            raise HarneloopError("Keep evaluation-only files outside the target workspace")
        if child.is_symlink() or getattr(child, "is_junction", lambda: False)():
            raise HarneloopError("Use a workspace without links to external or evaluation-only files")


def _resolve_task_text(unit_root: Path, task_ref: str) -> tuple[str, str]:
    cleaned = task_ref.strip()
    if not cleaned:
        raise HarneloopError("Trial `--task` cannot be empty")
    candidate = Path(cleaned).expanduser()
    if candidate.is_file():
        _check_public_input(unit_root, candidate)
        return cleaned, candidate.read_text(encoding="utf-8").strip()
    unit_candidate = unit_root / cleaned
    if unit_candidate.is_file():
        _check_public_input(unit_root, unit_candidate)
        return cleaned, unit_candidate.read_text(encoding="utf-8").strip()
    return cleaned, cleaned


def _collect_target_facing_material(
    unit_root: Path,
    *,
    arm: str,
    candidate_id: str | None,
) -> tuple[str, list[dict[str, str]], Path | None]:
    """Assemble target-facing instructions and stage candidate bundle for the candidate arm only."""
    instructions_by_rel: dict[str, str] = {}
    agent_facing_root = unit_root / "agent-facing"
    if agent_facing_root.is_dir():
        for file_path in sorted(agent_facing_root.rglob("*"), key=lambda p: p.relative_to(agent_facing_root).as_posix()):
            if file_path.is_file() and file_path.suffix.lower() in {".md", ".txt"}:
                _check_public_input(unit_root, file_path, material_root=agent_facing_root)
                rel = f"agent-facing/{file_path.relative_to(agent_facing_root).as_posix()}"
                instructions_by_rel[rel] = file_path.read_text(encoding="utf-8").strip()

    injected_files: list[dict[str, str]] = []
    candidate_bundle: Path | None = None

    if arm == "candidate" and candidate_id is not None:
        cand_root = unit_root / "candidates" / candidate_id
        changes_root = cand_root / "changes"
        blocked = validate_candidate_overlay(cand_root)
        if blocked:
            raise HarneloopError(f"Candidate `{candidate_id}` modifies protected paths: {', '.join(sorted(blocked))}")
        candidate_bundle = Path(tempfile.mkdtemp(prefix=f"harneloop-cand-{candidate_id}-"))
        try:
            if changes_root.is_dir():
                for file_path in sorted(changes_root.rglob("*"), key=lambda p: p.relative_to(changes_root).as_posix()):
                    if not file_path.is_file():
                        continue
                    rel = file_path.relative_to(changes_root).as_posix()
                    # Inject target-facing material (agent-facing/, tools/, prompts/, gate.yaml, or top-level instruction docs)
                    is_target_facing = (
                        rel.startswith("agent-facing/")
                        or rel.startswith("tools/")
                        or rel.startswith("prompts/")
                        or rel in {"AGENTS.md", "UNIT_AGENT.md", "gate.yaml"}
                    )
                    if not is_target_facing:
                        continue
                    _check_public_input(unit_root, file_path, material_root=changes_root)
                    staged = candidate_bundle / rel
                    staged.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(file_path, staged)
                    injected_files.append({"path": rel, "sha256": hash_file(file_path)})
                    if file_path.suffix.lower() in {".md", ".txt"}:
                        instructions_by_rel[rel] = file_path.read_text(encoding="utf-8").strip()
        except BaseException:
            _rmtree_force(candidate_bundle)
            raise

    sections: list[str] = []
    for rel in sorted(instructions_by_rel):
        text = instructions_by_rel[rel]
        if text:
            sections.append(f"### {rel}\n\n{text}")
    return "\n\n".join(sections), injected_files, candidate_bundle


def _render_target_prompts(
    *,
    task_text: str,
    harness_material: str,
    criteria: list[dict[str, Any]],
    workspace_path: Path | None,
    arm: str,
    container_id: str | None = None,
    container_workdir: str | None = None,
    candidate_dir: Path | None = None,
) -> tuple[str, str]:
    system_lines = [
        "You are executing an isolated Harneloop trial task.",
        "Work only within the provided workspace and satisfy every declared criterion.",
        "When you stop, return a single JSON object matching the required stop-record schema.",
        f"Valid stop reasons: {', '.join(r for r in STOP_REASONS if r != 'operator_stop')}.",
    ]
    if workspace_path is not None:
        system_lines.append(f"Workspace directory: {workspace_path}")
    if container_id:
        system_lines.append(f"Docker container: {container_id} (workdir: {container_workdir or '/workspace'})")
    system_prompt = "\n".join(system_lines)

    prompt_lines = [
        f"# Trial Task ({arm} arm)",
        "",
        task_text,
    ]
    if workspace_path is not None:
        prompt_lines.extend(["", f"Workspace path: `{workspace_path}`"])
    if container_id:
        prompt_lines.extend(
            ["", f"Docker container: `{container_id}` (workdir: `{container_workdir or '/workspace'}`)"]
        )
    if candidate_dir is not None and candidate_dir.is_dir() and any(candidate_dir.iterdir()):
        prompt_lines.extend(["", f"Candidate target-facing bundle: `{candidate_dir}`"])
    if harness_material:
        prompt_lines.extend(["", "## Target-Facing Harness Instructions", "", harness_material])
    if criteria:
        prompt_lines.extend(["", "## Declared Criteria", ""])
        for item in criteria:
            prompt_lines.append(f"- `{item['id']}` ({item['kind']}): {item['statement']}")
    prompt_lines.extend(
        [
            "",
            "## Stop Record Contract",
            "",
            "Return a JSON stop record matching this schema when you stop:",
            "```json",
            json.dumps(STOP_RECORD_OUTPUT_SCHEMA, indent=2),
            "```",
        ]
    )
    return system_prompt, "\n".join(prompt_lines) + "\n"


def _compute_budgets(
    profile_budget: Mapping[str, Any],
    adapter_result: AdapterRunResult,
    target_stop: Mapping[str, Any] | None,
) -> tuple[dict[str, int | float], dict[str, int | float]]:
    used: dict[str, int | float] = {}
    if isinstance(target_stop, Mapping) and isinstance(target_stop.get("budget_used"), Mapping):
        for key, val in target_stop["budget_used"].items():
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                used[str(key)] = val
    used["wall_seconds"] = round(adapter_result.duration_seconds, 4)
    for metric in ("tokens", "tool_calls"):
        measured = adapter_result.usage.get(metric)
        if isinstance(measured, (int, float)) and not isinstance(measured, bool) and measured > 0:
            used[metric] = measured

    remaining: dict[str, int | float] = {}
    if isinstance(target_stop, Mapping) and isinstance(target_stop.get("budget_remaining"), Mapping):
        for key, val in target_stop["budget_remaining"].items():
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                remaining[str(key)] = val

    for key, limit in profile_budget.items():
        if not isinstance(limit, (int, float)) or isinstance(limit, bool):
            continue
        spent = used.get(key, 0)
        left = max(0.0, float(limit) - float(spent))
        if key == "wall_seconds" and adapter_result.timed_out:
            left = 0.0
        remaining[key] = int(left) if isinstance(limit, int) and float(left).is_integer() else round(left, 4)
    return used, remaining


def _run_computed_criteria_on_export(
    unit_root: Path,
    trial_dir: Path,
    run_id: str,
    exported_dir: Path,
    criteria: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Evaluate all computed criteria in `criteria.yaml` against a temporary copy of `exported_dir`."""
    computed = [item for item in criteria if item.get("kind") == "computed"]
    if not computed:
        return []
    checks_dir = trial_dir / "checks"
    checks_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []

    for criterion in computed:
        cid = str(criterion["id"])
        eval_temp = Path(tempfile.mkdtemp(prefix=f"harneloop-eval-{cid}-"))
        try:
            eval_ws = eval_temp / "workspace"
            if exported_dir.is_dir() and any(exported_dir.iterdir()):
                _copy_source_to_workspace(exported_dir, eval_ws)
            else:
                eval_ws.mkdir(parents=True, exist_ok=True)

            cmd = criterion["command"]
            timeout = float(criterion.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
            check_env = {
                **os.environ,
                "HARNELOOP_UNIT": str(unit_root),
                "HARNELOOP_WORKSPACE": str(eval_ws),
            }
            code, stdout, stderr, timed_out, duration, run_error = _run_subprocess(
                cmd,
                shell=isinstance(cmd, str),
                cwd=eval_ws,
                env=check_env,
                timeout=timeout,
            )
            if run_error is not None or timed_out or code is None:
                verdict_result = "inconclusive"
                detail = f"check did not complete cleanly: {run_error or 'unknown error'}"
            else:
                passed, detail = evaluate_check_output(criterion["expected"], code, stdout, stderr)
                verdict_result = "pass" if passed else "fail"

            check_record = {
                "criterion": cid,
                "result": verdict_result,
                "detail": detail,
                "exit_code": code,
                "timed_out": timed_out,
                "duration_seconds": duration,
                "stdout_excerpt": _excerpt(stdout),
                "stderr_excerpt": _excerpt(stderr),
            }
            check_file = checks_dir / f"{cid}.json"
            _write_json_atomic(check_file, check_record)
            artifact = add_artifact(
                unit_root,
                run_id,
                check_file,
                kind="criterion_check",
                description=f"Computed check output for `{cid}`",
                name=f"check-{cid}.json",
            )
            check_record["artifact_id"] = artifact["id"]
            results.append(check_record)
        finally:
            _rmtree_force(eval_temp)
    return results


def _gate_summary_from_payload(
    *,
    enabled: bool,
    ran: bool,
    status: str,
    config_path: str | None = None,
    rounds: int = 0,
    repair_turns_used: int = 0,
    max_repair_turns: int = 0,
    final_report: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    failing = list((final_report or {}).get("failing") or [])
    non_disc = list((final_report or {}).get("non_discriminating") or [])
    uncovered = list((final_report or {}).get("uncovered") or [])
    return {
        "enabled": enabled,
        "ran": ran,
        "config_path": config_path,
        "rounds": rounds,
        "repair_turns_used": repair_turns_used,
        "max_repair_turns": max_repair_turns,
        "status": status,
        "final_failing_count": len(failing),
        "final_non_discriminating_count": len(non_disc),
        "final_uncovered_count": len(uncovered),
        "final_failing_criteria": list(dict.fromkeys(str(item["criterion"]) for item in failing if isinstance(item, Mapping) and item.get("criterion"))),
        "final_non_discriminating_criteria": list(
            dict.fromkeys(str(item["criterion"]) for item in non_disc if isinstance(item, Mapping) and item.get("criterion"))
        ),
        "final_uncovered_criteria": list(
            dict.fromkeys(str(item["id"]) for item in uncovered if isinstance(item, Mapping) and item.get("id"))
        ),
    }


def _read_stop_request(stop_request_path: Path) -> dict[str, Any]:
    if not stop_request_path.is_file():
        return {}
    try:
        data = json.loads(stop_request_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _cleanup_dangling_workspace(trial_data: Mapping[str, Any]) -> None:
    ws = trial_data.get("workspace")
    if not isinstance(ws, Mapping):
        return
    container_id = ws.get("container_id")
    if container_id:
        docker_bin = shutil.which("docker")
        if docker_bin:
            import subprocess

            subprocess.run([docker_bin, "rm", "-f", str(container_id)], capture_output=True, timeout=20, check=False)
    raw_temp = ws.get("temp_root")
    if isinstance(raw_temp, str) and raw_temp.strip():
        temp_candidate = Path(raw_temp).resolve()
        system_temp = Path(tempfile.gettempdir()).resolve()
        if (
            temp_candidate.exists()
            and temp_candidate.is_relative_to(system_temp)
            and temp_candidate.name.startswith("harneloop-")
        ):
            _rmtree_force(temp_candidate)


def _validate_trial_request(
    unit_root: Path, profile_name: str, arm: str, candidate_id: str | None,
) -> dict[str, Any]:
    if arm not in TRIAL_ARMS:
        raise HarneloopError(f"Invalid trial arm `{arm}`. Expected one of: {', '.join(TRIAL_ARMS)}")
    if arm == "baseline" and candidate_id is not None:
        raise HarneloopError("Baseline arm trials cannot pass `--candidate-id`")
    if arm == "candidate" and not candidate_id:
        raise HarneloopError("Candidate arm trials require `--candidate-id`")

    profile = read_profile(unit_root, profile_name)
    if profile["isolation"] not in IMPLEMENTED_ISOLATION_MODES:
        raise HarneloopError(
            f"Isolation mode `{profile['isolation']}` is not implemented yet; only `clean` isolation is supported."
        )
    if profile["adapter"] not in IMPLEMENTED_TARGET_ADAPTERS:
        raise HarneloopError(
            f"Target adapter `{profile['adapter']}` is not implemented yet; supported: {', '.join(IMPLEMENTED_TARGET_ADAPTERS)}."
        )
    return profile


def _allocate_trial_directory(unit_root: Path) -> tuple[str, Path]:
    with file_lock(harness_lock_path(unit_root, "trials")):
        trial_id = next_trial_id(unit_root)
        directory = trials_root(unit_root) / trial_id
        directory.mkdir(parents=True, exist_ok=False)
    return trial_id, directory


def _save_preparation(unit_root: Path, directory: Path, record: dict[str, Any]) -> dict[str, Any] | None:
    """Do not overwrite a terminal record if an operator stopped a slow setup."""
    with file_lock(harness_lock_path(unit_root, f"trial-{directory.name}")):
        current = read_yaml(directory / "trial.yaml")
        if current.get("status") in TERMINAL_TRIAL_STATUSES:
            return current
        write_yaml(directory / "trial.yaml", record)
    return None


def run_trial(
    unit_root: Path,
    *,
    profile_name: str,
    arm: str,
    task: str,
    candidate_id: str | None = None,
    attempt_id: str | None = None,
    provider_kind: str | None = None,
    workspace_source: Path | None = None,
    docker_image: str | None = None,
    docker_workdir: str | None = None,
    docker_mount_mode: str | None = None,
    export_paths: Sequence[str] | None = None,
    keep_workspace: bool = False,
    completion_gate_hook: CompletionGateHook | None = None,
    judge_hook: JudgePipelineHook | None = None,
    judge_profile: str | None = None,
    judge_config_id: str | None = None,
    probe_writer_profile: str | None = None,
    derive_profile: str | None = None,
    judge_policy: Path | None = None,
    known_good_path: Path | None = None,
    judge_spec_path: Path | None = None,
    probe_runner: str | Sequence[str] | None = None,
    probe_timeout_seconds: float = 30.0,
    run_fail_check: bool = True,
    judge_include_self_report: bool = False,
    judge_use_cache: bool = True,
    base_env: Mapping[str, str] | None = None,
    source_codex_home: Path | None = None,
    task_is_text: bool = False,
    _reserved_trial_id: str | None = None,
    _on_allocated: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Execute one isolated trial, evaluate computed criteria, and link run/stop/verdicts."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    profile = _validate_trial_request(unit_root, profile_name, arm, candidate_id)

    candidate_sha: str | None = None
    if candidate_id is not None:
        candidate_sha = candidate_digest(unit_root, candidate_id)
        candidate_rec = read_candidate(unit_root, candidate_id)
        cand_status = str(candidate_rec.get("status", "draft"))
        if cand_status not in OPEN_CANDIDATE_STATUSES or cand_status == "needs_rebase":
            raise HarneloopError(f"Candidate `{candidate_id}` cannot be tested while its status is `{cand_status}`")

    resolved_attempt_id: str | None = None
    if attempt_id is not None:
        read_attempt(unit_root, attempt_id)
        resolved_attempt_id = attempt_id
    else:
        latest = _latest_attempt(unit_root)
        if latest and latest.get("id"):
            resolved_attempt_id = str(latest["id"])

    if task_is_text:
        task_ref, task_text = "inline", task.strip()
        if not task_text:
            raise HarneloopError("Trial task cannot be empty")
    else:
        task_ref, task_text = _resolve_task_text(unit_root, task)
    criteria = read_criteria(unit_root) if has_criteria_file(unit_root) else []
    if criteria:
        public_criteria = public_criteria_view(criteria)
    elif resolved_attempt_id is not None:
        public_criteria = public_criteria_view(attempt_criteria(read_attempt(unit_root, resolved_attempt_id)))
    else:
        public_criteria = []

    provider_overrides: dict[str, Any] = {}
    if workspace_source is not None:
        provider_overrides["source_path"] = str(workspace_source)
    if docker_image is not None:
        provider_overrides["image"] = docker_image
    if docker_workdir is not None:
        provider_overrides["workdir"] = docker_workdir
    if docker_mount_mode is not None:
        provider_overrides["mount_mode"] = docker_mount_mode
    if export_paths is not None:
        provider_overrides["export_paths"] = list(export_paths)

    provider, provider_cfg = build_provider(unit_root, provider_kind, config=provider_overrides)
    if provider_cfg.get("source_path"):
        source = Path(provider_cfg["source_path"]).expanduser()
        _check_public_workspace(unit_root, source if source.is_absolute() else unit_root / source)
    effective_export_paths: list[str] = list(provider_cfg.get("export_paths") or [])

    if judge_hook is None and judge_profile is not None:
        from .probes import build_trial_judge_hook

        judge_hook = build_trial_judge_hook(
            judge_profile=judge_profile,
            judge_config_id=judge_config_id,
            probe_writer_profile=probe_writer_profile,
            derive_profile=derive_profile,
            policy_path=judge_policy,
            known_good_path=known_good_path,
            spec_path=judge_spec_path,
            probe_runner=probe_runner,
            probe_timeout_seconds=probe_timeout_seconds,
            run_fail_check_flag=run_fail_check,
            include_self_report=judge_include_self_report,
            use_cache=judge_use_cache,
            base_env=base_env,
            source_codex_home=source_codex_home,
        )

    trial_id, tdir = (
        (_reserved_trial_id, trial_path(unit_root, _reserved_trial_id))
        if _reserved_trial_id is not None else _allocate_trial_directory(unit_root)
    )
    # Normal and detached callers enter exactly the same run/stop lifecycle.
    with file_lock(harness_lock_path(unit_root, f"trial-{trial_id}")):
        if _reserved_trial_id is not None:
            reservation = read_yaml(tdir / "trial.yaml")
            if reservation.get("status") in TERMINAL_TRIAL_STATUSES:
                return reservation
            if not reservation.get("launching") or reservation.get("pid") != os.getpid():
                raise HarneloopError(f"Trial {trial_id} is not reserved by this worker")
        run_dir = start_run(
            unit_root,
            task=f"trial:{trial_id}:{arm}:{task_ref}",
            candidate_id=candidate_id,
            attempt_id=resolved_attempt_id,
        )
        run_id = run_dir.name
        created_at = reservation["created_at"] if _reserved_trial_id is not None else now_iso()

        trial_record: dict[str, Any] = {
            "schema_version": "0.1",
            "id": trial_id,
            "status": "running",
            "pid": os.getpid(),
            "profile": profile["name"],
            "adapter": profile["adapter"],
            "isolation": profile["isolation"],
            "arm": arm,
            "candidate_id": candidate_id,
            "candidate_sha256": candidate_sha,
            "task_ref": task_ref,
            "attempt_id": resolved_attempt_id,
            "run_id": run_id,
            "provider": provider.provider_kind,
            "workspace": None,
            "isolation_fingerprint": None,
            "injected_files": [],
            "created_at": created_at,
            "finished_at": None,
            "stop_reason": None,
            "timed_out": False,
            "usage": {},
            "timing": {},
            "exported_artifacts": [],
            "verdict_summary": {},
            "completion_gate": _gate_summary_from_payload(
                enabled=False,
                ran=False,
                status="not_applicable" if arm == "baseline" else "pending",
            ),
            "hooks": {
                "completion_gate": "not_applicable" if arm == "baseline" else "pending",
                "judge_pipeline": "pending" if judge_hook is not None else "not_configured",
            },
        }
        write_yaml(tdir / "trial.yaml", trial_record)

    handle: WorkspaceHandle | None = None
    candidate_bundle: Path | None = None
    adapter_session: TargetAdapterSession | None = None
    stop_request_path = tdir / "stop_request.json"
    exported_dir = tdir / "exported"

    try:
        # Publish only after trial.yaml exists, before workspace or target operations.
        if _on_allocated is not None:
            _on_allocated(trial_id)
        # 1. Prepare workspace + pristine snapshot (reusing item 2's snapshot code).
        source_opt = Path(provider_cfg["source_path"]) if provider_cfg.get("source_path") else None
        snapshot_id = f"{trial_id}-pristine"
        handle = provider.create(
            unit_root,
            snapshot_id=snapshot_id,
            source_path=source_opt,
            force_snapshot=True,
        )
        # A custom provider may have generated a workspace instead of
        # copying the declared public source. Check it before invoking the target.
        if handle.provider == "command" and handle.workspace_path is not None:
            _check_public_workspace(unit_root, handle.workspace_path)
        trial_record["workspace"] = handle.to_metadata()
        stopped = _save_preparation(unit_root, tdir, trial_record)
        if stopped:
            return stopped

        # 2. Assemble target-facing material under the candidate lock (freezing digest + staged files atomically).
        if arm == "candidate" and candidate_id is not None:
            with file_lock(harness_lock_path(unit_root, f"candidate-{candidate_id}")):
                current_sha = candidate_digest(unit_root, candidate_id)
                if current_sha != candidate_sha:
                    raise HarneloopError(
                        f"Candidate `{candidate_id}` changed while trial `{trial_id}` was preparing; rerun the trial"
                    )
                harness_material, injected_files, candidate_bundle = _collect_target_facing_material(
                    unit_root,
                    arm=arm,
                    candidate_id=candidate_id,
                )
        else:
            harness_material, injected_files, candidate_bundle = _collect_target_facing_material(
                unit_root,
                arm=arm,
                candidate_id=candidate_id,
            )

        # Completion gate config belongs strictly to the candidate arm; baseline never reads or runs it.
        gate_config: dict[str, Any] | None = None
        gate_config_path: str | None = None
        if arm == "candidate":
            gate_config, gate_config_path = load_candidate_gate_config(candidate_bundle)
        gate_enabled = bool(
            arm == "candidate"
            and completion_gate_hook is None
            and gate_config is not None
            and gate_config.get("enabled") is True
        )

        trial_record["injected_files"] = injected_files
        system_prompt, prompt_text = _render_target_prompts(
            task_text=task_text,
            harness_material=harness_material,
            criteria=public_criteria,
            workspace_path=handle.workspace_path,
            arm=arm,
            container_id=handle.container_id,
            container_workdir=handle.container_workdir,
            candidate_dir=candidate_bundle,
        )
        stopped = _save_preparation(unit_root, tdir, trial_record)
        if stopped:
            return stopped

        # 3. Launch target through clean adapter, keeping a session open for candidate gate repair turns.
        adapter_session = TargetAdapterSession(adapter=str(profile["adapter"]), allow_resume=gate_enabled)
        trial_started = time.monotonic()
        initial_result = run_target_adapter(
            profile,
            unit_root=unit_root,
            trial_id=trial_id,
            trial_dir=tdir,
            arm=arm,
            candidate_id=candidate_id,
            task_ref=task_ref,
            system_prompt=system_prompt,
            prompt_text=prompt_text,
            workspace_path=handle.workspace_path,
            candidate_dir=candidate_bundle,
            stop_request_path=stop_request_path,
            provider_kind=provider.provider_kind,
            container_id=handle.container_id,
            container_workdir=handle.container_workdir,
            base_env=base_env,
            source_codex_home=source_codex_home,
            session=adapter_session,
            turn_index=0,
        )

        # 4. Run candidate-owned completion gate (target-harness plane, strictly before final export/verdicts).
        gate_outcome: GateRunOutcome | None = None
        if gate_enabled:
            assert candidate_id is not None and gate_config is not None and gate_config_path is not None

            def _relaunch_for_repair(
                repair_turn: int,
                feedback: str,
                rem_wall: float | None,
                remaining_budget: Mapping[str, int | float],
            ) -> AdapterRunResult:
                return run_target_adapter(
                    profile,
                    unit_root=unit_root,
                    trial_id=trial_id,
                    trial_dir=tdir,
                    arm=arm,
                    candidate_id=candidate_id,
                    task_ref=task_ref,
                    system_prompt=system_prompt,
                    prompt_text=feedback,
                    workspace_path=handle.workspace_path,
                    candidate_dir=candidate_bundle,
                    stop_request_path=stop_request_path,
                    provider_kind=provider.provider_kind,
                    container_id=handle.container_id,
                    container_workdir=handle.container_workdir,
                    base_env=base_env,
                    source_codex_home=source_codex_home,
                    session=adapter_session,
                    turn_index=repair_turn,
                    feedback_text=feedback,
                    wall_limit_override=rem_wall,
                    remaining_budget=remaining_budget,
                )

            gate_outcome = run_completion_gate(
                unit_root=unit_root,
                trial_id=trial_id,
                candidate_id=candidate_id,
                config_path=gate_config_path,
                gate_config=gate_config,
                profile=profile,
                task_text=task_text,
                public_criteria=public_criteria,
                provider=provider,
                workspace=handle,
                candidate_dir=candidate_bundle,
                initial_result=initial_result,
                trial_started=trial_started,
                stop_request_path=stop_request_path,
                base_env=base_env,
                relaunch_target=_relaunch_for_repair,
                gate_json_path=tdir / "gate.json",
            )

        if gate_outcome is not None:
            adapter_result = gate_outcome.final_adapter_result
            final_raw_stop = gate_outcome.final_stop_record
            final_parse_error = gate_outcome.final_stop_parse_error
            final_blocked_reason = gate_outcome.final_environment_blocked_reason
            final_timed_out = gate_outcome.timed_out
            final_operator_stopped = gate_outcome.operator_stopped
            final_usage = dict(gate_outcome.cumulative_usage)
            budget_used = dict(gate_outcome.budget_used)
            budget_remaining = dict(gate_outcome.budget_remaining)
            all_transcripts = list(gate_outcome.transcript_paths)
            total_duration = round(time.monotonic() - trial_started, 4)
        else:
            adapter_result = initial_result
            final_raw_stop = initial_result.stop_record
            final_parse_error = initial_result.stop_parse_error
            final_blocked_reason = initial_result.environment_blocked_reason
            final_timed_out = initial_result.timed_out
            final_operator_stopped = initial_result.operator_stopped
            final_usage = dict(initial_result.usage)
            budget_used, budget_remaining = _compute_budgets(
                profile.get("budget") or {},
                initial_result,
                initial_result.stop_record,
            )
            all_transcripts = [initial_result.transcript_path]
            total_duration = initial_result.duration_seconds

        # 5-12. Finalize exports, artifacts, stop record, verdicts (separate evaluation plane), and trial.yaml
        # under the per-trial lock so a concurrent `trial stop` cannot finish the run mid-finalization.
        with file_lock(harness_lock_path(unit_root, f"trial-{trial_id}")):
            existing_trial = read_yaml(tdir / "trial.yaml")
            if existing_trial.get("status") in TERMINAL_TRIAL_STATUSES:
                return existing_trial

            trial_record["isolation_fingerprint"] = initial_result.isolation_fingerprint
            trial_record["usage"] = final_usage
            trial_record["timing"] = {"duration_seconds": total_duration}
            trial_record["timed_out"] = final_timed_out

            # Attach all turn transcripts as run artifacts.
            if read_run(unit_root, run_id).get("status") == "running":
                for idx, tpath in enumerate(all_transcripts):
                    if tpath.is_file():
                        add_artifact(
                            unit_root,
                            run_id,
                            tpath,
                            kind="trial_transcript",
                            description=(
                                f"Raw target transcript for {trial_id}"
                                if idx == 0
                                else f"Target repair-turn {idx} transcript for {trial_id}"
                            ),
                            name=tpath.name,
                        )

            stop_kwargs: dict[str, Any]
            run_final_status: str

            if final_operator_stopped:
                req = _read_stop_request(stop_request_path)
                req_rem = req.get("budget_remaining")
                if isinstance(req_rem, Mapping):
                    budget_remaining = dict(req_rem)
                stop_note = req.get("note") or "Stopped by operator via `harneloop trial stop`."
                stop_kwargs = {
                    "reason": "operator_stop",
                    "stopped_by": "operator",
                    "criteria": [],
                    "budget_used": budget_used,
                    "budget_remaining": budget_remaining,
                    "unverified": ["Trial stopped before completion by operator."],
                    "note": stop_note,
                }
                run_final_status = "stopped"
            elif final_timed_out:
                limit_val = (profile.get("budget") or {}).get("wall_seconds")
                stop_kwargs = {
                    "reason": "budget_exhausted",
                    "stopped_by": "target",
                    "criteria": [],
                    "budget_used": budget_used,
                    "budget_remaining": budget_remaining,
                    "unverified": ["Target killed when wall-time budget expired."],
                    "note": f"Wall-time budget of {limit_val}s exceeded.",
                }
                run_final_status = "stopped"
            elif final_blocked_reason is not None:
                stop_kwargs = {
                    "reason": "environment_blocked",
                    "stopped_by": "target",
                    "criteria": [],
                    "budget_used": budget_used,
                    "budget_remaining": budget_remaining,
                    "unverified": ["Target could not run due to environment or account block."],
                    "note": final_blocked_reason,
                }
                run_final_status = "stopped"
            elif final_raw_stop is not None:
                stop_kwargs = {
                    "reason": final_raw_stop["reason"],
                    "stopped_by": final_raw_stop.get("stopped_by") or "target",
                    "criteria": final_raw_stop.get("criteria") or [],
                    "budget_used": budget_used,
                    "budget_remaining": budget_remaining,
                    "unverified": final_raw_stop.get("unverified") or [],
                    "note": final_raw_stop.get("note"),
                }
                run_final_status = "succeeded" if final_raw_stop["reason"] == "criteria_met" else (
                    "failed" if final_raw_stop["reason"] == "error" else "stopped"
                )
            else:
                err_detail = final_parse_error or "Target exited without producing a stop record."
                stop_kwargs = {
                    "reason": "error",
                    "stopped_by": "target",
                    "criteria": [],
                    "budget_used": budget_used,
                    "budget_remaining": budget_remaining,
                    "unverified": ["Target produced no valid stop record."],
                    "note": f"Missing or malformed stop record: {err_detail}",
                }
                run_final_status = "failed"

            exported_artifacts: list[ExportedArtifact] = []
            export_error: str | None = None
            try:
                exported_artifacts = provider.export(handle, effective_export_paths or None, exported_dir)
            except HarneloopError as exc:
                export_error = str(exc)
                exported_dir.mkdir(parents=True, exist_ok=True)
            if read_run(unit_root, run_id).get("status") == "running":
                for item in exported_artifacts:
                    add_artifact(
                        unit_root,
                        run_id,
                        item.exported_path,
                        kind="trial_export",
                        description=f"Exported workspace artifact `{item.relative_path}`",
                        name=f"export-{item.relative_path.replace('/', '__')}",
                    )
            trial_record["exported_artifacts"] = [item.to_dict() for item in exported_artifacts]
            if export_error:
                trial_record["export_warning"] = export_error

            if arm == "candidate":
                if completion_gate_hook is not None:
                    gate_ctx = TrialHookContext(
                        unit_root=unit_root,
                        trial_id=trial_id,
                        trial_dir=tdir,
                        run_id=run_id,
                        attempt_id=resolved_attempt_id,
                        arm=arm,
                        candidate_id=candidate_id,
                        profile=profile,
                        task_ref=task_ref,
                        provider=provider,
                        workspace=handle,
                        exported_dir=exported_dir,
                        exported_artifacts=exported_artifacts,
                        stop_record=stop_kwargs,
                        verdicts=[],
                    )
                    gate_payload = completion_gate_hook(gate_ctx) or {"status": "completed", "rounds": []}
                    hook_status = str(gate_payload.get("status") or "ran")
                    rounds_list = gate_payload.get("rounds") if isinstance(gate_payload.get("rounds"), list) else []
                    trial_record["completion_gate"] = _gate_summary_from_payload(
                        enabled=True,
                        ran=bool(gate_payload.get("ran", True)),
                        status=hook_status,
                        config_path=gate_config_path,
                        rounds=int(gate_payload.get("rounds_run", len(rounds_list))),
                        repair_turns_used=int(gate_payload.get("repair_turns_used", 0)),
                        max_repair_turns=int(gate_payload.get("max_repair_turns", 0)),
                        final_report=gate_payload.get("final_report") if isinstance(gate_payload.get("final_report"), Mapping) else None,
                    )
                    trial_record["hooks"]["completion_gate"] = hook_status
                elif gate_outcome is not None:
                    gate_payload = gate_outcome.gate_payload
                    trial_record["completion_gate"] = _gate_summary_from_payload(
                        enabled=True,
                        ran=bool(gate_payload["ran"]),
                        status=str(gate_payload["status"]),
                        config_path=gate_config_path,
                        rounds=int(gate_payload["rounds_run"]),
                        repair_turns_used=int(gate_payload["repair_turns_used"]),
                        max_repair_turns=int(gate_payload["max_repair_turns"]),
                        final_report=gate_payload.get("final_report"),
                    )
                    trial_record["hooks"]["completion_gate"] = str(gate_payload["status"])
                else:
                    inactive_status = "disabled" if gate_config is not None else "not_configured"
                    max_turns = effective_repair_turns(profile, gate_config) if gate_config is not None else 0
                    gate_payload = {
                        "schema_version": "0.1",
                        "trial_id": trial_id,
                        "arm": "candidate",
                        "candidate_id": candidate_id,
                        "config_path": gate_config_path,
                        "enabled": False,
                        "ran": False,
                        "status": inactive_status,
                        "rounds_run": 0,
                        "repair_turns_used": 0,
                        "max_repair_turns": max_turns,
                        "public_criteria": public_criteria,
                        "final_report": None,
                        "rounds": [],
                    }
                    trial_record["completion_gate"] = _gate_summary_from_payload(
                        enabled=False,
                        ran=False,
                        status=inactive_status,
                        config_path=gate_config_path,
                        rounds=0,
                        repair_turns_used=0,
                        max_repair_turns=max_turns,
                    )
                    trial_record["hooks"]["completion_gate"] = inactive_status
                _write_json_atomic(tdir / "gate.json", gate_payload)
            else:
                trial_record["completion_gate"] = _gate_summary_from_payload(
                    enabled=False,
                    ran=False,
                    status="not_applicable",
                )
                trial_record["hooks"]["completion_gate"] = "not_applicable"

            computed_checks: list[dict[str, Any]] = []
            if read_run(unit_root, run_id).get("status") == "running":
                computed_checks = _run_computed_criteria_on_export(unit_root, tdir, run_id, exported_dir, criteria)

            existing_stop = read_stop(unit_root, run_id)
            if existing_stop is not None:
                stored_stop = existing_stop
            else:
                try:
                    stored_stop = record_stop(unit_root, run_id, **stop_kwargs)
                except HarneloopError as exc:
                    stored_stop = record_stop(
                        unit_root,
                        run_id,
                        reason="error",
                        stopped_by="target",
                        criteria=[],
                        budget_used=budget_used,
                        budget_remaining=budget_remaining,
                        unverified=["Target stop record failed validation."],
                        note=f"Malformed stop record rejected by framework: {exc}",
                    )
                    run_final_status = "failed"

            if read_run(unit_root, run_id).get("status") == "running":
                finish_run(
                    unit_root,
                    run_id,
                    status=run_final_status,
                    summary=f"Trial {trial_id} ({arm}) stopped with `{stored_stop['reason']}`.",
                )

            recorded_verdicts: list[dict[str, Any]] = []
            for check in computed_checks:
                cid = check["criterion"]
                proof_info = criterion_proof_status(unit_root, cid)
                source = "discriminating_check" if (proof_info and proof_info.get("status") == "discriminating") else "check"
                verdict = add_verdict(
                    unit_root,
                    run_id,
                    criterion=cid,
                    result=check["result"],
                    source=source,
                    evidence_ref=check["artifact_id"],
                    note=check["detail"],
                )
                recorded_verdicts.append(verdict)

            judge_hook_status = "not_configured"
            judging_summary: dict[str, Any] | None = None
            if judge_hook is not None:
                judge_ctx = TrialHookContext(
                    unit_root=unit_root,
                    trial_id=trial_id,
                    trial_dir=tdir,
                    run_id=run_id,
                    attempt_id=resolved_attempt_id,
                    arm=arm,
                    candidate_id=candidate_id,
                    profile=profile,
                    task_ref=task_ref,
                    provider=provider,
                    workspace=handle,
                    exported_dir=exported_dir,
                    exported_artifacts=exported_artifacts,
                    stop_record=read_stop(unit_root, run_id),
                    verdicts=recorded_verdicts,
                )
                extra_verdicts = judge_hook(judge_ctx) or []
                persisted_ids = {str(item.get("id")) for item in list_verdicts(unit_root, run_id)}
                for item in extra_verdicts:
                    if not isinstance(item, Mapping):
                        continue
                    item_id = item.get("id")
                    if item_id and str(item_id) in persisted_ids:
                        continue
                    persisted = add_verdict(
                        unit_root,
                        run_id,
                        criterion=str(item["criterion"]),
                        result=str(item["result"]),
                        source=str(item["source"]),
                        evidence_ref=item.get("evidence_ref"),
                        negative_control=item.get("negative_control"),
                        judge_config=item.get("judge_config"),
                        reviewer=item.get("reviewer"),
                        note=item.get("note"),
                    )
                    persisted_ids.add(str(persisted["id"]))
                    recorded_verdicts.append(persisted)
                judge_hook_status = "ran"
                trial_record["hooks"]["judge_pipeline"] = "ran"
                summary_file = tdir / "judge" / "summary.json"
                if summary_file.is_file():
                    try:
                        loaded_summary = json.loads(summary_file.read_text(encoding="utf-8"))
                        if isinstance(loaded_summary, dict):
                            judging_summary = loaded_summary
                            trial_record["judging"] = judging_summary
                    except (OSError, ValueError):
                        pass

            final_stop = read_stop(unit_root, run_id) or stored_stop
            all_verdicts = list_verdicts(unit_root, run_id)
            _write_json_atomic(tdir / "stop.json", final_stop)
            verdicts_doc: dict[str, Any] = {
                "schema_version": "0.1",
                "trial_id": trial_id,
                "run_id": run_id,
                "verdicts": all_verdicts,
                "pending_non_computed": [
                    {"id": item["id"], "kind": item["kind"]}
                    for item in criteria
                    if item.get("kind") != "computed"
                ],
                "judge_hook": {"status": judge_hook_status, "hook": "rollout_item_5"},
            }
            if judging_summary is not None:
                verdicts_doc["judging"] = judging_summary
            _write_json_atomic(tdir / "verdicts.json", verdicts_doc)

            trial_final_status = (
                "stopped"
                if final_stop.get("reason") == "operator_stop"
                else ("failed" if final_stop.get("reason") == "error" else "completed")
            )
            trial_record.update(
                {
                    "status": trial_final_status,
                    "finished_at": now_iso(),
                    "stop_reason": final_stop.get("reason"),
                    "stop_flags": [flag.get("kind") for flag in (final_stop.get("cross_check") or {}).get("flags") or []],
                    "verdict_summary": {
                        "total": len(all_verdicts),
                        "pass": sum(1 for v in all_verdicts if v.get("result") == "pass"),
                        "fail": sum(1 for v in all_verdicts if v.get("result") == "fail"),
                        "inconclusive": sum(1 for v in all_verdicts if v.get("result") == "inconclusive"),
                    },
                }
            )
            write_yaml(tdir / "trial.yaml", trial_record)
            update_state(unit_root)
            return trial_record
    except Exception as exc:
        # Leave a consistent record if something fails unexpectedly mid-trial.
        if read_stop(unit_root, run_id) is None:
            try:
                err_stop = record_stop(
                    unit_root,
                    run_id,
                    reason="error",
                    stopped_by="target",
                    note=f"Trial runner exception: {exc}",
                )
                _write_json_atomic(tdir / "stop.json", err_stop)
            except HarneloopError:
                pass
        try:
            if read_run(unit_root, run_id).get("status") == "running":
                finish_run(unit_root, run_id, status="failed", summary=f"Trial {trial_id} failed: {exc}")
        except HarneloopError:
            pass
        with file_lock(harness_lock_path(unit_root, f"trial-{trial_id}")):
            current = read_yaml(tdir / "trial.yaml")
            if current.get("status") in TERMINAL_TRIAL_STATUSES:
                return current
            trial_record["status"] = "failed"
            trial_record["stop_reason"] = "error"
            trial_record["error"] = str(exc)
            trial_record["finished_at"] = now_iso()
            write_yaml(tdir / "trial.yaml", trial_record)
        raise
    finally:
        if adapter_session is not None:
            adapter_session.close()
        if handle is not None and not keep_workspace:
            provider.cleanup(handle)
        if candidate_bundle is not None and candidate_bundle.exists():
            _rmtree_force(candidate_bundle)


def run_trials(unit_root: Path, *, trials: int = 1, persistent: bool = False, **kwargs: Any) -> dict[str, Any]:
    """Run `trials` sequential trials with the same configuration."""
    if isinstance(trials, bool) or not isinstance(trials, int) or trials <= 0:
        raise HarneloopError("`--trials` must be a positive integer")
    if persistent and trials > 1:
        from .trial_queue import start_queue

        return start_queue(unit_root, trials, kwargs)
    records = [run_trial(unit_root, **kwargs) for _ in range(trials)]
    return {
        "schema_version": "0.1",
        "count": len(records),
        "trials": records,
    }


def _describe_trial_status(unit_root: Path, trial_dir: Path) -> dict[str, Any]:
    record = read_yaml(trial_dir / "trial.yaml")
    if not record:
        return {"id": trial_dir.name, "state": "corrupt", "status": "unknown", "process_alive": False}
    raw_status = str(record.get("status") or "unknown")
    pid = record.get("pid")
    alive = _pid_alive(pid) if raw_status == "running" else False
    live_state = raw_status
    if raw_status == "running" and not alive:
        live_state = "interrupted"
    stop_json_path = trial_dir / "stop.json"
    verdicts_json_path = trial_dir / "verdicts.json"
    return {
        **record,
        "state": live_state,
        "process_alive": alive,
        "has_stop_record": stop_json_path.is_file(),
        "has_verdicts": verdicts_json_path.is_file(),
        "resumable_or_stoppable": live_state in {"running", "interrupted"},
    }


def trial_status(unit_root: Path, trial_id: str | None = None) -> dict[str, Any] | list[dict[str, Any]]:
    """Return status for one trial or all trials in the unit, detecting interrupted runs."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    if trial_id is not None:
        return _describe_trial_status(unit_root, trial_path(unit_root, trial_id))
    root = trials_root(unit_root)
    if not root.is_dir():
        return []
    return [
        _describe_trial_status(unit_root, path)
        for path in sorted(root.glob("trial-*"))
        if path.is_dir() and (path / "trial.yaml").is_file()
    ]


def stop_trial(
    unit_root: Path,
    trial_id: str,
    *,
    note: str | None = None,
    budget_remaining: Mapping[str, Any] | None = None,
    wait_seconds: float = 15.0,
) -> dict[str, Any]:
    """Stop a running or interrupted trial and record an `operator_stop`."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    validated_budget = validate_budget_map(budget_remaining, "budget_remaining") if budget_remaining is not None else None
    note_text = note.strip() if isinstance(note, str) else None
    if budget_left(validated_budget) and not note_text:
        raise HarneloopError(
            "An operator stop with budget left needs a note saying why it stopped early "
            "(pass --note or record --budget-remaining as zeros if nothing is left)"
        )

    tdir = trial_path(unit_root, trial_id)
    current = _describe_trial_status(unit_root, tdir)
    if current["status"] in TERMINAL_TRIAL_STATUSES:
        raise HarneloopError(f"Trial `{trial_id}` is already finished (`{current['status']}`)")

    stop_request_path = tdir / "stop_request.json"
    _write_json_atomic(
        stop_request_path,
        {
            "requested_at": now_iso(),
            "note": note_text,
            "budget_remaining": validated_budget,
        },
    )

    if current["process_alive"]:
        deadline = time.monotonic() + max(0.5, float(wait_seconds))
        while time.monotonic() < deadline:
            updated = read_yaml(tdir / "trial.yaml")
            if updated.get("status") in TERMINAL_TRIAL_STATUSES:
                return _describe_trial_status(unit_root, tdir)
            time.sleep(0.05)

    # Process is dead (interrupted) or did not finish in time: finalize consistently under lock.
    with file_lock(harness_lock_path(unit_root, f"trial-{trial_id}")):
        record = read_yaml(tdir / "trial.yaml")
        if record.get("status") in TERMINAL_TRIAL_STATUSES:
            return _describe_trial_status(unit_root, tdir)
        run_id = record.get("run_id")
        stored_stop: dict[str, Any] | None = None
        if run_id:
            existing_stop = read_stop(unit_root, str(run_id))
            if existing_stop is None:
                stored_stop = record_stop(
                    unit_root,
                    str(run_id),
                    reason="operator_stop",
                    stopped_by="operator",
                    budget_remaining=dict(budget_remaining) if budget_remaining is not None else {},
                    unverified=["Trial stopped by operator."],
                    note=note_text,
                )
            else:
                stored_stop = existing_stop
            try:
                run_rec = read_run(unit_root, str(run_id))
                if run_rec.get("status") == "running":
                    finish_run(
                        unit_root,
                        str(run_id),
                        status="stopped",
                        summary=f"Trial {trial_id} stopped by operator: {note_text or 'no note'}",
                    )
            except HarneloopError:
                pass
        if stored_stop is None:
            stored_stop = {
                "schema_version": "0.1",
                "run_id": run_id,
                "stopped_by": "operator",
                "reason": "operator_stop",
                "criteria": [],
                "budget_used": {},
                "budget_remaining": dict(budget_remaining) if budget_remaining is not None else {},
                "unverified": ["Trial stopped by operator."],
                "note": note_text,
                "created_at": now_iso(),
                "cross_check": {"checked_at": now_iso(), "flags": []},
            }
        _write_json_atomic(tdir / "stop.json", stored_stop)
        _cleanup_dangling_workspace(record)
        if record.pop("launching", None):
            (tdir / ".launch.json").unlink(missing_ok=True)
        record["status"] = "stopped"
        record["stop_reason"] = "operator_stop"
        record["finished_at"] = now_iso()
        write_yaml(tdir / "trial.yaml", record)
    update_state(unit_root)
    return _describe_trial_status(unit_root, tdir)
