"""Start a trial without tying its lifetime or file handles to an MCP client."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from .errors import HarneloopError
from .locking import file_lock, harness_lock_path
from .state import now_iso
from .trials import (
    TERMINAL_TRIAL_STATUSES,
    _allocate_trial_directory,
    _validate_trial_request,
    _write_json_atomic,
    run_trial,
    trial_path,
)
from .versioning import ensure_unit
from .yamlio import read_yaml, write_yaml


def _failed(directory: Path, record: dict[str, Any], error: str) -> None:
    """A dispatch failure precedes run creation: there is no invented verdict."""
    (directory / ".launch.json").unlink(missing_ok=True)
    record.update(status="failed", stop_reason="error", error=error, finished_at=now_iso())
    record.pop("launching", None)
    write_yaml(directory / "trial.yaml", record)


def _reap(worker: subprocess.Popen, directory: Path, lock: Path) -> None:
    """Catch a worker that exited before it could even import this module."""
    worker.wait()
    request = directory / ".launch.json"
    if not request.is_file():
        return  # The worker claimed its request, or the operator stopped it.
    with file_lock(lock):
        if not request.is_file():
            return
        record = read_yaml(directory / "trial.yaml")
        if (
            record.get("launching")
            and record.get("pid") == worker.pid
            and record.get("status") == "running"
        ):
            _failed(directory, record, "Trial worker exited before accepting the request")


def launch_trial(
    unit_root: Path,
    *,
    profile_name: str,
    arm: str,
    task: str,
    candidate_id: str | None = None,
    attempt_id: str | None = None,
    provider_kind: str | None = None,
    workspace_source: Path | None = None,
) -> dict[str, str]:
    """Allocate the normal trial ID now; a detached Python worker owns run_trial."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    profile = _validate_trial_request(unit_root, profile_name, arm, candidate_id)
    request = {
        "profile_name": profile_name, "arm": arm, "task": task,
        "candidate_id": candidate_id, "attempt_id": attempt_id,
        "provider_kind": provider_kind,
        "workspace_source": str(workspace_source) if workspace_source is not None else None,
    }
    trial_id, directory = _allocate_trial_directory(unit_root)
    record = {
        "schema_version": "0.1", "id": trial_id, "status": "running", "launching": True,
        "profile": profile_name, "adapter": profile["adapter"], "isolation": profile["isolation"],
        "arm": arm, "candidate_id": candidate_id, "attempt_id": attempt_id,
        "created_at": now_iso(), "finished_at": None, "run_id": None, "stop_reason": None,
    }
    options: dict[str, Any] = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt" else {"start_new_session": True}
    )
    # Publish the PID before releasing the worker. Never put task text on a
    # process command line, nor let the worker inherit the MCP transport.
    lock = harness_lock_path(unit_root, f"trial-{trial_id}")
    with file_lock(lock):
        try:
            _write_json_atomic(directory / ".launch.json", request)
            worker = subprocess.Popen(
                [sys.executable, "-m", "harneloop.trial_worker", str(unit_root), trial_id],
                cwd=Path(__file__).resolve().parents[1], close_fds=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                **options,
            )
            record["pid"] = worker.pid
            write_yaml(directory / "trial.yaml", record)
        except OSError as exc:
            _failed(directory, record, "Could not launch the trial worker")
            raise HarneloopError(f"Trial {trial_id} could not start") from exc
    # Reap finished children in long-running servers, without joining them at EOF.
    threading.Thread(
        target=_reap, args=(worker, directory, lock), name=f"reap-{trial_id}", daemon=True
    ).start()
    return {"trial_id": trial_id, "status": "running"}


def _execute(unit_root: Path, trial_id: str) -> int:
    directory = trial_path(unit_root, trial_id)
    lock = harness_lock_path(unit_root, f"trial-{trial_id}")
    request_path = directory / ".launch.json"
    try:
        with file_lock(lock):
            record = read_yaml(directory / "trial.yaml")
            if not record.get("launching") or not request_path.is_file():
                return 1
            if record.get("status") in TERMINAL_TRIAL_STATUSES:
                request_path.unlink(missing_ok=True)
                return 0
            # A Windows venv launcher can delegate to another interpreter PID.
            # Claim the one-use request under the same lock as trial stop.
            record["pid"] = os.getpid()
            write_yaml(directory / "trial.yaml", record)
            request = json.loads(request_path.read_text(encoding="utf-8"))
            request_path.unlink()
        source = request.get("workspace_source")
        run_trial(
            unit_root, _reserved_trial_id=trial_id, task_is_text=True, task=request["task"],
            profile_name=request["profile_name"], arm=request["arm"],
            attempt_id=request.get("attempt_id"), candidate_id=request.get("candidate_id"),
            provider_kind=request.get("provider_kind"),
            workspace_source=Path(source) if source is not None else None,
        )
        return 0
    except Exception as exc:
        # run_trial handles failures after start_run. Handle earlier failures
        # without replacing an already recorded operator stop or verdict.
        with file_lock(lock):
            record = read_yaml(directory / "trial.yaml")
            if record.get("pid") == os.getpid() and record.get("status") not in TERMINAL_TRIAL_STATUSES:
                detail = str(exc) if isinstance(exc, HarneloopError) else "Trial setup failed"
                _failed(directory, record, detail)
        return 1


if __name__ == "__main__":
    raise SystemExit(_execute(Path(sys.argv[1]).resolve(), sys.argv[2]))
