"""Resumable sequential CLI trial slots. A paused queue never retries on its own."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .candidate import candidate_digest
from .criteria import _collect_check_files, _hash_tree, _resolve_unit_or_absolute_path, has_criteria_file, read_criteria
from .errors import HarneloopError
from .locking import file_lock, harness_lock_path
from .profiles import profile_path
from .providers import build_provider
from .state import _latest_attempt, now_iso
from .trials import (
    TERMINAL_TRIAL_STATUSES,
    _check_public_input,
    _check_public_workspace,
    _pid_alive,
    run_trial,
    trial_path,
)
from .versioning import ensure_unit, hash_file
from .yamlio import read_yaml, write_yaml


_PATHS = {"workspace_source", "judge_policy", "known_good_path", "judge_spec_path"}
# Explicitly exclude base_env, user homes, adapter objects, and callback hooks.
_FIELDS = _PATHS | {
    "profile_name", "arm", "task", "task_is_text", "candidate_id", "attempt_id",
    "provider_kind", "docker_image", "docker_workdir", "docker_mount_mode", "export_paths",
    "keep_workspace", "judge_profile", "judge_config_id", "probe_writer_profile",
    "derive_profile", "probe_timeout_seconds", "run_fail_check", "judge_include_self_report",
    "judge_use_cache",
}
_RATE = re.compile(
    r"\b(?:usage[\s_-]+limits?|rate[\s_-]*limits?|quota|too many requests|credit balance|"
    r"(?:purchase|buy) more credits)\b", re.IGNORECASE,
)
_RETRY = re.compile(
    r"\b(?:retry|try again|resets?)(?:\s+in|[- ]after:?)?\s+(\d{1,6})\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b",
    re.IGNORECASE,
)


def _path(unit: Path, queue_id: str) -> Path:
    if not re.fullmatch(r"queue-[0-9]{4,}", queue_id):
        raise HarneloopError("Invalid trial queue ID")
    root = unit / "trials" / "queues"
    path = root / f"{queue_id}.yaml"
    if path.is_symlink() or not path.resolve().is_relative_to(unit.resolve()):
        raise HarneloopError("Invalid queue path")
    return path


def _read(unit: Path, queue_id: str) -> dict[str, Any]:
    path = _path(unit, queue_id)
    if not path.is_file():
        raise HarneloopError(f"No trial queue {queue_id}")
    record = read_yaml(path)
    args = record.get("arguments")
    requested = record.get("requested")
    completed = record.get("completed")
    blocked = record.get("blocked")
    if (
        record.get("id") != queue_id
        or not isinstance(args, dict)
        or args.keys() - _FIELDS
        or not {"task", "profile_name", "arm"} <= args.keys()
        or type(requested) is not int or requested <= 1
        or not isinstance(completed, list) or not isinstance(blocked, list)
        or len(completed) > requested
        or record.get("status") not in {"new", "running", "paused", "blocked", "interrupted", "completed", "stopped"}
        or (record["status"] == "completed") != (len(completed) == requested)
        or any(not isinstance(tid, str) or not re.fullmatch(r"trial-[0-9]+", tid)
               for tid in completed + blocked)
        or len(set(completed + blocked)) != len(completed) + len(blocked)
    ):
        raise HarneloopError("Invalid trial queue record")
    return record


def _save(unit: Path, record: dict[str, Any]) -> None:
    record["updated_at"] = now_iso()
    write_yaml(_path(unit, record["id"]), record)


def _arguments(unit: Path, raw: dict[str, Any]) -> dict[str, Any]:
    if raw.keys() - _FIELDS:
        raise HarneloopError("Cannot persist a trial queue with private overrides or in-process hooks")
    args = {k: v for k, v in raw.items() if v is not None}
    for key in args.keys() & _PATHS:
        # Provider workspace paths are relative to the unit, not the CLI's cwd.
        path = (_resolve_unit_or_absolute_path(unit, str(args[key])) if key == "workspace_source"
                else Path(args[key]).expanduser().resolve())
        args[key] = str(path)
    # Freeze whether this was a file or text now. A resumed client can have
    # a different working directory (and unrelated files with the same name).
    if not args.get("task_is_text"):
        ref = args["task"].strip()
        paths = (Path(ref).expanduser(), unit / ref)
        source = next((p for p in paths if p.is_file()), None)
        if source is not None:
            _check_public_input(unit, source)
            args["task"] = str(source.resolve())
        else:
            args["task_is_text"] = True
    return args


def _fingerprint(unit: Path, args: dict[str, Any]) -> str:
    paths = [unit / "criteria.yaml", unit / "environment" / "contract.yaml"]
    for field in ("profile_name", "judge_profile", "probe_writer_profile", "derive_profile"):
        if args.get(field):
            paths.append(profile_path(unit, args[field]))
    if not args.get("task_is_text"):
        paths.append(Path(args["task"]))
    for field in ("judge_policy", "judge_spec_path"):
        if args.get(field):
            paths.append(Path(args[field]))
    candidate = candidate_digest(unit, args["candidate_id"]) if args.get("candidate_id") else None
    _, contract = build_provider(unit, args.get("provider_kind"), config={"source_path": args.get("workspace_source")})
    trees = [unit / "agent-facing"]
    if contract.get("source_path"):
        source = _resolve_unit_or_absolute_path(unit, str(contract["source_path"]))
        _check_public_workspace(unit, source)
        trees.append(source)
    if args.get("known_good_path"):
        trees.append(Path(args["known_good_path"]))
    content = [hash_file(path) if path.is_file() else None for path in paths]
    content.extend(_hash_tree(path)[0] if path.exists() else None for path in trees)
    checks = [
        _collect_check_files(unit, item)
        for item in (read_criteria(unit) if has_criteria_file(unit) else []) if item["kind"] == "computed"
    ]
    attempt = args.get("attempt_id") or (_latest_attempt(unit) or {}).get("id")
    frozen = [args, content, candidate, checks, attempt]
    return hashlib.sha256(json.dumps(frozen, sort_keys=True).encode()).hexdigest()


def _report(unit: Path, record: dict[str, Any]) -> dict[str, Any]:
    completed = record["completed"]
    ids = list(completed)
    if record["status"] in {"paused", "blocked", "stopped"} and record["last_trial_id"]:
        ids.append(record["last_trial_id"])
    return {
        "schema_version": "0.1",
        "queue_id": record["id"], "queue_status": record["status"],
        "requested": record["requested"], "completed_count": len(completed),
        "pending": record["requested"] - len(completed),
        "active_trial_id": record.get("active_trial_id"),
        "blocked_trial_ids": record["blocked"],
        "resume_at": record.get("resume_at"), "resume_hint": record.get("resume_hint"),
        "count": len(ids),
        "trials": [read_yaml(trial_path(unit, item) / "trial.yaml") for item in ids],
    }


def _observed_status(record: dict[str, Any]) -> str:
    if record["status"] == "running" and not _pid_alive(record.get("pid")):
        return "interrupted"
    return record["status"]


def queue_status(unit: Path, queue_id: str) -> dict[str, Any]:
    unit = unit.resolve()
    ensure_unit(unit)
    record = _read(unit, queue_id)
    record["status"] = _observed_status(record)
    return _report(unit, record)


def list_queues(unit: Path) -> list[dict[str, Any]]:
    """Recover queue IDs even if the original client closed before getting a report."""
    unit = unit.resolve()
    ensure_unit(unit)
    root = _path(unit, "queue-0001").parent
    rows = []
    for path in sorted(root.glob("queue-*.yaml")):
        record = _read(unit, path.stem)
        rows.append({
            "queue_id": record["id"], "queue_status": _observed_status(record),
            "completed_count": len(record["completed"]), "requested": record["requested"],
            "pending": record["requested"] - len(record["completed"]),
            "active_trial_id": record.get("active_trial_id"), "resume_at": record.get("resume_at"),
        })
    return rows


def _finish_slot(unit: Path, record: dict[str, Any], trial: dict[str, Any]) -> None:
    tid = trial["id"]
    if tid != record.get("active_trial_id"):
        raise HarneloopError("Cannot reconcile trial queue: active trial does not match the evidence")
    # Keep the durable active ID until all evidence was read and the next
    # state was saved. The outer error handler must not persist a half-slot.
    current = record
    record = deepcopy(current)
    record.update(last_trial_id=tid, active_trial_id=None, resume_at=None, resume_hint=None)
    if trial.get("stop_reason") == "environment_blocked":
        record["blocked"].append(tid)
        try:
            stop = json.loads((trial_path(unit, tid) / "stop.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HarneloopError(f"Resolve missing or unreadable stop evidence for {tid}") from exc
        if not isinstance(stop, dict) or stop.get("reason") != "environment_blocked":
            raise HarneloopError(f"Resolve inconsistent stop evidence for {tid}")
        note = str(stop.get("note") or "")
        if _RATE.search(note):
            hint = _RETRY.search(note)
            seconds = 3600
            if hint:
                seconds = int(hint[1]) * {"s": 1, "m": 60, "h": 3600}[hint[2][0].lower()]
            record.update(
                status="paused",
                resume_at=(datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds"),
                resume_hint="provider_interval" if hint else "one_hour_estimate",
            )
        else:
            record["status"] = "blocked"
    elif trial.get("status") != "completed":
        record["status"] = "stopped"
    else:
        record["completed"].append(tid)
        record["status"] = "completed" if len(record["completed"]) == record["requested"] else "running"
    if record["status"] != "running":
        record["pid"] = None
    _save(unit, record)
    current.update(record)


def start_queue(unit: Path, trials: int, kwargs: dict[str, Any]) -> dict[str, Any]:
    unit = unit.resolve()
    ensure_unit(unit)
    args = _arguments(unit, kwargs)
    digest = _fingerprint(unit, args)
    with file_lock(harness_lock_path(unit, "trial-queues")):
        root = unit / "trials" / "queues"
        allocated = [int(p.stem[6:]) for p in root.glob("queue-*.yaml") if p.stem[6:].isdigit()]
        queue_id = f"queue-{max(allocated, default=0)+1:04d}"
        _save(unit, {
            "schema_version": "0.1", "id": queue_id, "status": "new", "requested": trials,
            "created_at": now_iso(), "arguments": args, "fingerprint": digest,
            "completed": [], "blocked": [], "last_trial_id": None, "active_trial_id": None,
        })
    return resume_queue(unit, queue_id)


def resume_queue(unit: Path, queue_id: str) -> dict[str, Any]:
    """An explicit resume attests that the operator's quota or environment is ready."""
    unit = unit.resolve()
    ensure_unit(unit)
    _path(unit, queue_id)
    lock = harness_lock_path(unit, f"trial-{queue_id}")
    with file_lock(lock):
        record = _read(unit, queue_id)
        if record["status"] == "completed":
            return _report(unit, record)
        if record["status"] == "running" and _pid_alive(record.get("pid")):
            raise HarneloopError(f"Trial queue {queue_id} is already running")
        if record.get("active_trial_id"):
            # A crash can happen after trial finalization and before the queue
            # advances. Reconcile from trial.yaml, never assume an unfinished
            # process is safe to repeat.
            tid = record["active_trial_id"]
            path = trial_path(unit, tid) / "trial.yaml"
            trial = read_yaml(path) if path.is_file() else {}
            if trial.get("status") not in TERMINAL_TRIAL_STATUSES:
                raise HarneloopError(f"Resolve interrupted trial {tid} before resuming the queue")
            _finish_slot(unit, record, trial)
            if record["status"] != "running":
                return _report(unit, record)
        if record["status"] == "stopped":
            raise HarneloopError("This trial queue was stopped; start a new one")
        args = dict(record["arguments"])
        if args.keys() - _FIELDS or _fingerprint(unit, args) != record["fingerprint"]:
            raise HarneloopError("Queue inputs, workspace or settings changed; start a new queue")
        for field in args.keys() & _PATHS:
            args[field] = Path(args[field])
        record.update(status="running", pid=os.getpid(), resume_at=None, resume_hint=None)
        _save(unit, record)

    def allocated(tid: str) -> None:
        with file_lock(lock):
            record["active_trial_id"] = tid
            _save(unit, record)

    try:
        while record["status"] == "running":
            trial = run_trial(unit, _on_allocated=allocated, **args)
            with file_lock(lock):
                _finish_slot(unit, record, trial)
            if record["status"] == "running" and _fingerprint(unit, record["arguments"]) != record["fingerprint"]:
                raise HarneloopError("Queue inputs, workspace or settings changed; start a new queue")
    except Exception:
        with file_lock(lock):
            record.update(status="interrupted", pid=None)
            _save(unit, record)
        raise
    return _report(unit, record)
