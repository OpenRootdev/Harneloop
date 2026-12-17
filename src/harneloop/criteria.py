"""Unit criteria declarations, read-only pristine snapshots, and `criteria prove`.

Criteria live in `<unit>/criteria.yaml` (portable unit definition). Proofs live
in `<unit>/.evolve/criteria/proof.yaml` and recorded pristine snapshots live in
`<unit>/runtime/criteria/snapshots/<id>/` (local verification state, excluded
from portable packages and protected from candidate overlays).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml

from .errors import HarneloopError
from .evaluation import CRITERION_KINDS, validate_criterion_id
from .locking import file_lock, harness_lock_path
from .state import now_iso, update_state
from .versioning import ensure_unit, hash_file
from .yamlio import read_yaml, write_yaml


CRITERIA_FILE_NAME = "criteria.yaml"
PROOF_RELATIVE_PATH = Path(".evolve") / "criteria" / "proof.yaml"
SNAPSHOTS_RELATIVE_DIR = Path("runtime") / "criteria" / "snapshots"

CONTROL_KINDS = ("pristine", "mutation", "artifact")
POSITIVE_CONTROL_KINDS = ("workspace", "mutation", "artifact")
THRESHOLD_OPS = (">=", ">", "<=", "<", "==", "!=")

DEFAULT_TIMEOUT_SECONDS = 60.0
OUTPUT_EXCERPT_LIMIT = 2000

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_EXPECTED_KEYS = {"exit_code", "stdout_contains", "stdout_equals", "stdout_regex", "threshold"}
_THRESHOLD_KEYS = {"op", "value", "regex", "json_path"}
_CRITERION_KEYS = {
    "id",
    "statement",
    "source",
    "kind",
    "command",
    "expected",
    "timeout_seconds",
    "check_files",
    "rubric",
    "reference_images",
    "uncertainty_categories",
    "negative_controls",
    "positive_controls",
}


def criteria_path(unit_root: Path) -> Path:
    return unit_root.resolve() / CRITERIA_FILE_NAME


def proof_path(unit_root: Path) -> Path:
    return unit_root.resolve() / PROOF_RELATIVE_PATH


def snapshots_root(unit_root: Path) -> Path:
    return unit_root.resolve() / SNAPSHOTS_RELATIVE_DIR


def has_criteria_file(unit_root: Path) -> bool:
    return criteria_path(unit_root).is_file()


def _validate_safe_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or value in {".", ".."} or not _SAFE_ID.fullmatch(value):
        raise HarneloopError(f"Invalid {label} {value!r}: use letters, digits, `.`, `_` or `-`")
    if value.endswith(".") or value.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise HarneloopError(f"Invalid {label} {value!r}: reserved or trailing-dot filename is not portable")
    return value


def _read_yaml_checked(path: Path, label: str) -> dict[str, Any]:
    try:
        return read_yaml(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise HarneloopError(f"Cannot read {label} `{path.name}`: {exc}") from None


def _nonempty_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HarneloopError(f"{label} must be nonempty text")
    return value.strip()


def _optional_text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise HarneloopError(f"{label} must be text")
    return value.strip() or None


def _positive_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise HarneloopError(f"{label} must be a positive finite number")
    return float(value)


def _canonical_hash(data: Any) -> str:
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _excerpt(text: str | None, limit: int = OUTPUT_EXCERPT_LIMIT) -> str:
    if not text:
        return ""
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}... [truncated {omitted} chars]"


def _validate_relative_target(raw: Any) -> str:
    text = _nonempty_text(raw, "Artifact target")
    normalized = text.replace("\\", "/")
    path = Path(normalized)
    if path.is_absolute() or normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise HarneloopError(f"Artifact target must be a relative path inside the workspace: {raw!r}")
    parts = [part for part in path.parts if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise HarneloopError(f"Artifact target cannot escape the workspace: {raw!r}")
    return "/".join(parts)


def _resolve_unit_or_absolute_path(unit_root: Path, raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = unit_root / path
    return path.resolve()


def _normalize_command(command: Any) -> str | list[str]:
    if isinstance(command, str):
        stripped = command.strip()
        if not stripped:
            raise HarneloopError("Computed criterion `command` cannot be empty")
        return stripped
    if isinstance(command, list) and command and all(isinstance(part, str) for part in command):
        if not command[0].strip():
            raise HarneloopError("Computed criterion `command` list must start with a nonempty executable")
        return list(command)
    raise HarneloopError("Computed criterion `command` must be a nonempty command string or list of arguments")


def _normalize_expected(expected: Any) -> dict[str, Any]:
    if expected is None:
        return {"exit_code": 0}
    if not isinstance(expected, Mapping):
        raise HarneloopError("Computed criterion `expected` must be a mapping")
    unknown = sorted(set(expected) - _EXPECTED_KEYS)
    if unknown:
        raise HarneloopError(f"Unknown `expected` fields: {', '.join(unknown)}")
    normalized: dict[str, Any] = {}
    if "exit_code" in expected:
        code = expected["exit_code"]
        if code is not None and (isinstance(code, bool) or not isinstance(code, int)):
            raise HarneloopError("`expected.exit_code` must be an integer or null")
        normalized["exit_code"] = code
    else:
        normalized["exit_code"] = 0

    if expected.get("stdout_contains") is not None:
        normalized["stdout_contains"] = _nonempty_text(expected["stdout_contains"], "expected.stdout_contains")
    if expected.get("stdout_equals") is not None:
        if not isinstance(expected["stdout_equals"], str):
            raise HarneloopError("`expected.stdout_equals` must be text")
        normalized["stdout_equals"] = expected["stdout_equals"]
    if expected.get("stdout_regex") is not None:
        pattern = _nonempty_text(expected["stdout_regex"], "expected.stdout_regex")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise HarneloopError(f"Invalid `expected.stdout_regex`: {exc}") from None
        normalized["stdout_regex"] = pattern
    if expected.get("threshold") is not None:
        threshold = expected["threshold"]
        if not isinstance(threshold, Mapping):
            raise HarneloopError("`expected.threshold` must be a mapping")
        unknown_threshold = sorted(set(threshold) - _THRESHOLD_KEYS)
        if unknown_threshold:
            raise HarneloopError(f"Unknown `expected.threshold` fields: {', '.join(unknown_threshold)}")
        op = threshold.get("op")
        if op not in THRESHOLD_OPS:
            raise HarneloopError(
                f"Invalid `expected.threshold.op` `{op}`. Expected one of: {', '.join(THRESHOLD_OPS)}"
            )
        value = threshold.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise HarneloopError("`expected.threshold.value` must be a finite number")
        regex = _optional_text(threshold.get("regex"), "expected.threshold.regex")
        json_path = _optional_text(threshold.get("json_path"), "expected.threshold.json_path")
        if regex and json_path:
            raise HarneloopError("`expected.threshold` cannot set both `regex` and `json_path`")
        if regex:
            try:
                re.compile(regex)
            except re.error as exc:
                raise HarneloopError(f"Invalid `expected.threshold.regex`: {exc}") from None
        entry: dict[str, Any] = {"op": op, "value": value}
        if regex:
            entry["regex"] = regex
        if json_path:
            entry["json_path"] = json_path
        normalized["threshold"] = entry
    return normalized


def _normalize_control(raw: Any, *, positive: bool) -> dict[str, Any]:
    label = "positive control" if positive else "negative control"
    if not isinstance(raw, Mapping):
        raise HarneloopError(f"Each {label} must be a mapping")
    control_id = _validate_safe_id(raw.get("id"), f"{label} ID")
    kind = raw.get("kind")
    allowed_kinds = POSITIVE_CONTROL_KINDS if positive else CONTROL_KINDS
    if kind not in allowed_kinds:
        raise HarneloopError(
            f"Invalid {label} kind `{kind}` for `{control_id}`. Expected one of: {', '.join(allowed_kinds)}"
        )

    description = _optional_text(raw.get("description"), f"{label} description")
    normalized: dict[str, Any] = {"id": control_id, "kind": kind}
    if description:
        normalized["description"] = description

    if kind in {"pristine", "workspace"}:
        allowed = {"id", "kind", "path", "snapshot", "description"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise HarneloopError(f"Unknown fields on {kind} control `{control_id}`: {', '.join(unknown)}")
        path_val = _optional_text(raw.get("path"), f"{kind} path")
        snap_val = _optional_text(raw.get("snapshot"), f"{kind} snapshot")
        if bool(path_val) == bool(snap_val):
            raise HarneloopError(f"Control `{control_id}` ({kind}) must set exactly one of `path` or `snapshot`")
        if path_val:
            normalized["path"] = path_val
        if snap_val:
            normalized["snapshot"] = _validate_safe_id(snap_val, "snapshot ID")
        return normalized

    if kind == "mutation":
        allowed = {"id", "kind", "script", "command", "workspace", "snapshot", "timeout_seconds", "description"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise HarneloopError(f"Unknown fields on mutation control `{control_id}`: {', '.join(unknown)}")
        script_val = _optional_text(raw.get("script"), "mutation script")
        command_val = raw.get("command")
        if script_val is None and command_val is None:
            raise HarneloopError(f"Mutation control `{control_id}` requires `script` or `command`")
        if script_val:
            normalized["script"] = script_val
        if command_val is not None:
            normalized["command"] = _normalize_command(command_val)
        workspace_val = _optional_text(raw.get("workspace"), "mutation workspace")
        snap_val = _optional_text(raw.get("snapshot"), "mutation snapshot")
        if workspace_val and snap_val:
            raise HarneloopError(f"Mutation control `{control_id}` cannot set both `workspace` and `snapshot`")
        if workspace_val:
            normalized["workspace"] = workspace_val
        if snap_val:
            normalized["snapshot"] = _validate_safe_id(snap_val, "snapshot ID")
        if raw.get("timeout_seconds") is not None:
            normalized["timeout_seconds"] = _positive_number(raw["timeout_seconds"], "mutation timeout_seconds")
        return normalized

    if kind == "artifact":
        allowed = {"id", "kind", "source", "target", "workspace", "snapshot", "description"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise HarneloopError(f"Unknown fields on artifact control `{control_id}`: {', '.join(unknown)}")
        normalized["source"] = _nonempty_text(raw.get("source"), f"Artifact control `{control_id}` source")
        if raw.get("target") is not None:
            normalized["target"] = _validate_relative_target(raw["target"])
        workspace_val = _optional_text(raw.get("workspace"), "artifact workspace")
        snap_val = _optional_text(raw.get("snapshot"), "artifact snapshot")
        if workspace_val and snap_val:
            raise HarneloopError(f"Artifact control `{control_id}` cannot set both `workspace` and `snapshot`")
        if workspace_val:
            normalized["workspace"] = workspace_val
        if snap_val:
            normalized["snapshot"] = _validate_safe_id(snap_val, "snapshot ID")
        return normalized

    raise HarneloopError(f"Unsupported control kind `{kind}`")


def _normalize_controls(controls: Any, *, positive: bool) -> list[dict[str, Any]]:
    if controls is None:
        return []
    if isinstance(controls, (str, bytes, Mapping)) or not isinstance(controls, Iterable):
        raise HarneloopError(f"{'positive_controls' if positive else 'negative_controls'} must be a list")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in controls:
        control = _normalize_control(item, positive=positive)
        if control["id"] in seen:
            raise HarneloopError(f"Control `{control['id']}` is declared more than once")
        seen.add(control["id"])
        normalized.append(control)
    return normalized


def normalize_criterion_record(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise HarneloopError("Each criterion entry must be a mapping")
    unknown = sorted(set(raw) - _CRITERION_KEYS)
    if unknown:
        raise HarneloopError(f"Unknown fields on criterion: {', '.join(unknown)}")
    criterion_id = validate_criterion_id(raw.get("id"))
    statement = _nonempty_text(raw.get("statement"), f"Criterion `{criterion_id}` statement")
    source = _nonempty_text(raw.get("source"), f"Criterion `{criterion_id}` source")
    kind = raw.get("kind")
    if kind not in CRITERION_KINDS:
        raise HarneloopError(
            f"Invalid criterion kind `{kind}` for `{criterion_id}`. Expected one of: {', '.join(CRITERION_KINDS)}"
        )

    record: dict[str, Any] = {
        "id": criterion_id,
        "statement": statement,
        "source": source,
        "kind": kind,
    }
    if kind == "computed":
        if raw.get("command") is None:
            raise HarneloopError(f"Computed criterion `{criterion_id}` requires a `command`")
        if raw.get("rubric") is not None or raw.get("reference_images") is not None:
            raise HarneloopError(f"Computed criterion `{criterion_id}` cannot declare `rubric` or `reference_images`")
        record["command"] = _normalize_command(raw["command"])
        record["expected"] = _normalize_expected(raw.get("expected"))
        if raw.get("timeout_seconds") is not None:
            record["timeout_seconds"] = _positive_number(raw["timeout_seconds"], "timeout_seconds")
        check_files = raw.get("check_files")
        if check_files is not None:
            if isinstance(check_files, (str, bytes)) or not isinstance(check_files, Iterable):
                raise HarneloopError(f"Criterion `{criterion_id}` `check_files` must be a list of paths")
            cleaned = [_nonempty_text(item, "check_files entry") for item in check_files]
            if cleaned:
                record["check_files"] = cleaned
    else:
        if any(raw.get(field) is not None for field in ("command", "expected", "timeout_seconds", "check_files")):
            raise HarneloopError(
                f"Criterion `{criterion_id}` has kind `{kind}`; only computed criteria can declare command, expected, timeout_seconds or check_files"
            )
        rubric = _optional_text(raw.get("rubric"), f"Criterion `{criterion_id}` rubric")
        if rubric:
            record["rubric"] = rubric
        ref_images = raw.get("reference_images")
        if ref_images is not None:
            if kind != "visual":
                raise HarneloopError(f"Only visual criteria can declare `reference_images` (`{criterion_id}`)")
            if isinstance(ref_images, (str, bytes)) or not isinstance(ref_images, Iterable):
                raise HarneloopError(f"Criterion `{criterion_id}` `reference_images` must be a list of paths")
            cleaned_refs = [_nonempty_text(item, "reference_images entry") for item in ref_images]
            if cleaned_refs:
                record["reference_images"] = cleaned_refs

    raw_categories = raw.get("uncertainty_categories")
    if raw_categories is not None:
        if isinstance(raw_categories, (str, bytes, Mapping)) or not isinstance(raw_categories, Iterable):
            raise HarneloopError(f"Criterion `{criterion_id}` `uncertainty_categories` must be a list of category names")
        cleaned_cats: list[str] = []
        for entry in raw_categories:
            cat = _nonempty_text(entry, f"Criterion `{criterion_id}` uncertainty category")
            if cat not in cleaned_cats:
                cleaned_cats.append(cat)
        if cleaned_cats:
            record["uncertainty_categories"] = cleaned_cats

    record["negative_controls"] = _normalize_controls(raw.get("negative_controls"), positive=False)
    positive_controls = _normalize_controls(raw.get("positive_controls"), positive=True)
    if positive_controls:
        record["positive_controls"] = positive_controls
    return record


def read_criteria_document(unit_root: Path) -> dict[str, Any]:
    path = criteria_path(unit_root)
    if not path.is_file():
        return {"schema_version": "0.1", "criteria": []}
    data = _read_yaml_checked(path, "criteria file")
    raw_items = data.get("criteria")
    if raw_items is None:
        raw_items = []
    if not isinstance(raw_items, list):
        raise HarneloopError("`criteria.yaml` must contain a `criteria` list")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_items:
        criterion = normalize_criterion_record(item)
        if criterion["id"] in seen:
            raise HarneloopError(f"Criterion `{criterion['id']}` is declared more than once in `criteria.yaml`")
        seen.add(criterion["id"])
        normalized.append(criterion)
    return {"schema_version": str(data.get("schema_version") or "0.1"), "criteria": normalized}


def read_criteria(unit_root: Path) -> list[dict[str, Any]]:
    return read_criteria_document(unit_root)["criteria"]


def frozen_criteria_from_unit(unit_root: Path) -> tuple[list[dict[str, Any]], str] | None:
    """Return frozen attempt criteria and `criteria.yaml` SHA-256 when `criteria.yaml` declares criteria."""
    path = criteria_path(unit_root)
    if not path.is_file():
        return None
    items = read_criteria(unit_root)
    if not items:
        return None
    frozen = []
    for item in items:
        entry: dict[str, Any] = {
            "id": item["id"],
            "kind": item["kind"],
            "statement": item["statement"],
            "source": item["source"],
        }
        if item.get("uncertainty_categories"):
            entry["uncertainty_categories"] = list(item["uncertainty_categories"])
        frozen.append(entry)
    return frozen, hash_file(path)


def add_criterion(
    unit_root: Path,
    *,
    criterion_id: str,
    statement: str,
    source: str,
    kind: str,
    command: str | list[str] | None = None,
    expected: Mapping[str, Any] | None = None,
    timeout_seconds: float | None = None,
    check_files: Iterable[str] | None = None,
    rubric: str | None = None,
    reference_images: Iterable[str] | None = None,
    uncertainty_categories: Iterable[str] | None = None,
    negative_controls: Iterable[Mapping[str, Any]] | None = None,
    positive_controls: Iterable[Mapping[str, Any]] | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """Declare or replace one criterion in `<unit>/criteria.yaml`."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    payload: dict[str, Any] = {
        "id": criterion_id,
        "statement": statement,
        "source": source,
        "kind": kind,
    }
    if command is not None:
        payload["command"] = command
    if expected is not None:
        payload["expected"] = dict(expected)
    if timeout_seconds is not None:
        payload["timeout_seconds"] = timeout_seconds
    if check_files is not None:
        payload["check_files"] = list(check_files)
    if rubric is not None:
        payload["rubric"] = rubric
    if reference_images is not None:
        payload["reference_images"] = list(reference_images)
    if uncertainty_categories is not None:
        payload["uncertainty_categories"] = list(uncertainty_categories)
    if negative_controls is not None:
        payload["negative_controls"] = [dict(item) for item in negative_controls]
    if positive_controls is not None:
        payload["positive_controls"] = [dict(item) for item in positive_controls]

    record = normalize_criterion_record(payload)

    with file_lock(harness_lock_path(unit_root, "criteria")):
        for control in [*record.get("negative_controls", []), *record.get("positive_controls", [])]:
            snapshot_id = control.get("snapshot")
            if snapshot_id:
                _verify_snapshot(unit_root, snapshot_id)
        doc = read_criteria_document(unit_root)
        existing = doc["criteria"]
        index = next((idx for idx, item in enumerate(existing) if item["id"] == record["id"]), None)
        if index is not None:
            if not replace:
                raise HarneloopError(
                    f"Criterion `{record['id']}` already exists in `criteria.yaml`; pass --replace to update it"
                )
            existing[index] = record
        else:
            existing.append(record)
        write_yaml(criteria_path(unit_root), {"schema_version": "0.1", "criteria": existing})
    update_state(unit_root)
    return record


def _rmtree_force(path: Path) -> None:
    if not path.exists():
        return

    def _fix_permissions(func: Any, target: str, _exc: Any) -> None:
        target_path = Path(target)
        try:
            if target_path.parent.exists():
                os.chmod(target_path.parent, target_path.parent.stat().st_mode | stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        try:
            os.chmod(target_path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_fix_permissions)
    else:
        shutil.rmtree(path, onerror=_fix_permissions)


def _make_tree_writable(root: Path) -> None:
    if root.is_file() and not root.is_symlink():
        os.chmod(root, root.stat().st_mode | stat.S_IWRITE | stat.S_IREAD)
        return
    for current, dirs, files in os.walk(root):
        current_path = Path(current)
        try:
            os.chmod(current_path, current_path.stat().st_mode | stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        except OSError:
            pass
        for name in files:
            file_path = current_path / name
            if not file_path.is_symlink():
                try:
                    os.chmod(file_path, file_path.stat().st_mode | stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
        for name in dirs:
            dir_path = current_path / name
            if not dir_path.is_symlink():
                try:
                    os.chmod(dir_path, dir_path.stat().st_mode | stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
                except OSError:
                    pass


def _make_tree_readonly(root: Path) -> None:
    if root.is_file() and not root.is_symlink():
        os.chmod(root, root.stat().st_mode & ~0o222)
        return
    for current, _, files in os.walk(root, topdown=False):
        current_path = Path(current)
        for name in files:
            file_path = current_path / name
            if not file_path.is_symlink():
                mode = file_path.stat().st_mode
                os.chmod(file_path, mode & ~0o222)
        if os.name != "nt" and not current_path.is_symlink():
            mode = current_path.stat().st_mode
            os.chmod(current_path, mode & ~0o222)


def _reject_directory_symlinks(root: Path) -> None:
    if not root.is_dir():
        return
    for current, dirs, _ in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in dirs:
            candidate = current_path / name
            if candidate.is_symlink() or (hasattr(candidate, "is_junction") and candidate.is_junction()):
                raise HarneloopError(f"Directory symlinks and junctions are not supported in control paths: {candidate}")


def _hash_tree(root: Path) -> tuple[str, list[dict[str, Any]]]:
    if root.is_symlink():
        if root.is_dir():
            raise HarneloopError(f"Directory symlinks are not supported in control paths: {root}")
        if root.is_file():
            entry = {
                "path": root.name,
                "type": "symlink_file",
                "target": os.readlink(root),
                "size": root.stat().st_size,
                "sha256": hash_file(root),
            }
        else:
            entry = {"path": root.name, "type": "dangling_symlink", "target": os.readlink(root)}
        return _canonical_hash({"kind": "symlink", "entries": [entry]}), [entry]
    if root.is_file():
        entry = {"path": root.name, "type": "file", "size": root.stat().st_size, "sha256": hash_file(root)}
        return _canonical_hash({"kind": "file", "entries": [entry]}), [entry]
    if not root.is_dir():
        raise HarneloopError(f"Path does not exist: {root}")
    _reject_directory_symlinks(root)
    entries: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            if path.is_dir():
                raise HarneloopError(f"Directory symlinks are not supported in control paths: {path}")
            if path.is_file():
                entries.append(
                    {
                        "path": rel,
                        "type": "symlink_file",
                        "target": os.readlink(path),
                        "size": path.stat().st_size,
                        "sha256": hash_file(path),
                    }
                )
            else:
                entries.append({"path": rel, "type": "dangling_symlink", "target": os.readlink(path)})
        elif path.is_file():
            entries.append({"path": rel, "type": "file", "size": path.stat().st_size, "sha256": hash_file(path)})
        elif path.is_dir():
            entries.append({"path": rel, "type": "dir"})
    return _canonical_hash({"kind": "directory", "entries": entries}), entries


def _snapshot_dir(unit_root: Path, snapshot_id: str) -> Path:
    safe_id = _validate_safe_id(snapshot_id, "snapshot ID")
    return snapshots_root(unit_root) / safe_id


def record_pristine_snapshot(
    unit_root: Path,
    source_path: Path,
    snapshot_id: str = "default",
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Capture a read-only pristine snapshot under `runtime/criteria/snapshots/<id>/`."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    safe_id = _validate_safe_id(snapshot_id, "snapshot ID")
    source = Path(source_path).expanduser().resolve()
    if not source.exists():
        raise HarneloopError(f"Pristine snapshot source does not exist: {source}")
    snap_storage = snapshots_root(unit_root).resolve()
    if source.is_dir() and (snap_storage == source or snap_storage.is_relative_to(source)):
        raise HarneloopError("Pristine snapshot source cannot contain the snapshot storage directory")
    if source.is_dir():
        _reject_directory_symlinks(source)

    with file_lock(harness_lock_path(unit_root, "criteria")):
        root = snapshots_root(unit_root)
        root.mkdir(parents=True, exist_ok=True)
        destination = _snapshot_dir(unit_root, safe_id)
        if destination.exists() and not force:
            raise HarneloopError(
                f"Pristine snapshot `{safe_id}` already exists; choose a different name or pass --force"
            )

        staging = Path(tempfile.mkdtemp(prefix=f".snap-{safe_id}-", dir=root))
        backup: Path | None = None
        try:
            files_root = staging / "files"
            if source.is_dir():
                shutil.copytree(source, files_root, ignore_dangling_symlinks=True)
                source_kind = "directory"
            else:
                files_root.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, files_root / source.name)
                source_kind = "file"
            _make_tree_writable(files_root)
            tree_sha256, entries = _hash_tree(files_root)
            _make_tree_readonly(files_root)
            file_entries = [entry for entry in entries if entry.get("type") in {"file", "symlink_file"}]
            manifest: dict[str, Any] = {
                "schema_version": "0.1",
                "snapshot_id": safe_id,
                "kind": source_kind,
                "source_path": str(source),
                "stored_path": destination.relative_to(unit_root).as_posix(),
                "tree_sha256": tree_sha256,
                "file_count": len(file_entries),
                "files": file_entries,
                "created_at": now_iso(),
            }
            manifest_file = staging / "manifest.yaml"
            write_yaml(manifest_file, manifest)
            _make_tree_readonly(manifest_file)
            if destination.exists():
                backup = root / f".backup-{safe_id}-{os.getpid()}-{int(time.time() * 1000)}"
                shutil.move(str(destination), str(backup))
            try:
                shutil.move(str(staging), str(destination))
            except Exception:
                if backup is not None and backup.exists() and not destination.exists():
                    shutil.move(str(backup), str(destination))
                raise
            if backup is not None and backup.exists():
                _rmtree_force(backup)
        except Exception:
            _rmtree_force(staging)
            raise
    return manifest


def _verify_snapshot(unit_root: Path, snapshot_id: str) -> tuple[Path, dict[str, Any]]:
    snap_dir = _snapshot_dir(unit_root, snapshot_id)
    manifest_file = snap_dir / "manifest.yaml"
    files_dir = snap_dir / "files"
    if not manifest_file.is_file() or not files_dir.is_dir():
        raise HarneloopError(f"Pristine snapshot `{snapshot_id}` does not exist")
    manifest = _read_yaml_checked(manifest_file, f"snapshot `{snapshot_id}` manifest")
    actual_hash, _ = _hash_tree(files_dir)
    if actual_hash != manifest.get("tree_sha256"):
        raise HarneloopError(
            f"Pristine snapshot `{snapshot_id}` integrity check failed: stored files do not match manifest"
        )
    return files_dir, manifest


def _expand_unit_vars(token: str, unit_root: Path) -> str:
    root_text = str(unit_root)
    return (
        token.replace("${HARNELOOP_UNIT}", root_text)
        .replace("$HARNELOOP_UNIT", root_text)
        .replace("%HARNELOOP_UNIT%", root_text)
    )


def _is_interpreter_or_stdlib(path: Path) -> bool:
    try:
        resolved = path.resolve()
        if resolved == Path(sys.executable).resolve():
            return True
        if resolved.is_relative_to(Path(sys.prefix).resolve()):
            return True
    except OSError:
        return False
    return False


def _collect_check_files(unit_root: Path, criterion: Mapping[str, Any]) -> list[dict[str, str]]:
    found: dict[str, Path] = {}
    for explicit in criterion.get("check_files") or []:
        resolved = _resolve_unit_or_absolute_path(unit_root, str(explicit))
        key = resolved.relative_to(unit_root).as_posix() if resolved.is_relative_to(unit_root) else str(resolved)
        found[key] = resolved

    command = criterion.get("command")
    if isinstance(command, list):
        tokens = [str(part) for part in command]
    elif isinstance(command, str):
        try:
            tokens = shlex.split(command, posix=(os.name != "nt"))
        except ValueError:
            tokens = command.split()
    else:
        tokens = []

    for index, raw_token in enumerate(tokens):
        cleaned = _expand_unit_vars(raw_token.strip().strip("\"'"), unit_root)
        if not cleaned or cleaned.startswith("-"):
            continue
        candidate = Path(cleaned).expanduser()
        if candidate.is_absolute():
            if candidate.is_file() and not _is_interpreter_or_stdlib(candidate):
                resolved = candidate.resolve()
                key = resolved.relative_to(unit_root).as_posix() if resolved.is_relative_to(unit_root) else str(resolved)
                found[key] = resolved
            continue
        if index == 0 and "/" not in cleaned and "\\" not in cleaned:
            continue
        unit_candidate = (unit_root / candidate).resolve()
        if unit_candidate.is_relative_to(unit_root) and unit_candidate.is_file():
            found[unit_candidate.relative_to(unit_root).as_posix()] = unit_candidate

    entries: list[dict[str, str]] = []
    for key in sorted(found):
        target = found[key]
        if target.is_file():
            entries.append({"path": key, "sha256": hash_file(target)})
        else:
            entries.append({"path": key, "sha256": "missing"})
    return entries


def _check_digest(unit_root: Path, criterion: Mapping[str, Any]) -> tuple[str, list[dict[str, str]]]:
    check_files = _collect_check_files(unit_root, criterion)
    digest = _canonical_hash(
        {
            "command": criterion.get("command"),
            "expected": criterion.get("expected"),
            "timeout_seconds": criterion.get("timeout_seconds"),
            "check_files": check_files,
        }
    )
    return digest, check_files


def _control_digest(unit_root: Path, control: Mapping[str, Any], *, strict: bool) -> str:
    kind = control.get("kind")
    fingerprint: dict[str, Any] = {
        key: control.get(key)
        for key in ("id", "kind", "path", "snapshot", "script", "command", "source", "target", "timeout_seconds")
        if key in control
    }
    try:
        if kind in {"pristine", "workspace"}:
            if control.get("snapshot"):
                _, manifest = _verify_snapshot(unit_root, str(control["snapshot"]))
                fingerprint["snapshot_sha256"] = manifest["tree_sha256"]
            elif control.get("path"):
                target = _resolve_unit_or_absolute_path(unit_root, str(control["path"]))
                if not target.exists():
                    raise HarneloopError(f"Control `{control.get('id')}` path does not exist: {target}")
                fingerprint["content_sha256"], _ = _hash_tree(target)
        elif kind == "mutation":
            if control.get("script"):
                script_path = _resolve_unit_or_absolute_path(unit_root, str(control["script"]))
                if not script_path.is_file():
                    raise HarneloopError(f"Mutation script for `{control.get('id')}` does not exist: {script_path}")
                fingerprint["script_sha256"] = hash_file(script_path)
            if control.get("snapshot"):
                _, manifest = _verify_snapshot(unit_root, str(control["snapshot"]))
                fingerprint["snapshot_sha256"] = manifest["tree_sha256"]
        elif kind == "artifact":
            source_path = _resolve_unit_or_absolute_path(unit_root, str(control["source"]))
            if not source_path.exists():
                raise HarneloopError(f"Artifact source for `{control.get('id')}` does not exist: {source_path}")
            fingerprint["source_sha256"], _ = _hash_tree(source_path)
            if control.get("snapshot"):
                _, manifest = _verify_snapshot(unit_root, str(control["snapshot"]))
                fingerprint["snapshot_sha256"] = manifest["tree_sha256"]
    except (HarneloopError, OSError) as exc:
        if strict:
            raise
        fingerprint["error"] = str(exc)
    return _canonical_hash(fingerprint)


def _controls_digest(unit_root: Path, criterion: Mapping[str, Any], *, strict: bool) -> str:
    neg = [
        {"id": control["id"], "sha256": _control_digest(unit_root, control, strict=strict)}
        for control in criterion.get("negative_controls") or []
    ]
    pos = [
        {"id": control["id"], "sha256": _control_digest(unit_root, control, strict=strict)}
        for control in criterion.get("positive_controls") or []
    ]
    return _canonical_hash({"negative_controls": neg, "positive_controls": pos})


def _extract_json_path(payload: Any, dotted_path: str) -> Any:
    cursor = payload
    for segment in dotted_path.split("."):
        if isinstance(cursor, Mapping) and segment in cursor:
            cursor = cursor[segment]
        elif isinstance(cursor, list):
            try:
                cursor = cursor[int(segment)]
            except (ValueError, IndexError):
                raise ValueError(f"JSON path `{dotted_path}` failed at `{segment}`") from None
        else:
            raise ValueError(f"JSON path `{dotted_path}` not found at `{segment}`")
    return cursor


def _compare_threshold(actual: float, op: str, expected_value: float) -> bool:
    if op == ">=":
        return actual >= expected_value
    if op == ">":
        return actual > expected_value
    if op == "<=":
        return actual <= expected_value
    if op == "<":
        return actual < expected_value
    if op == "==":
        return actual == expected_value
    if op == "!=":
        return actual != expected_value
    raise HarneloopError(f"Unsupported threshold operator `{op}`")


def evaluate_check_output(expected: Mapping[str, Any], exit_code: int, stdout: str, stderr: str) -> tuple[bool, str]:
    expected_code = expected.get("exit_code")
    if expected_code is not None and exit_code != expected_code:
        return False, f"exit code {exit_code} != expected {expected_code}"
    if "stdout_equals" in expected and stdout.strip() != str(expected["stdout_equals"]).strip():
        return False, "stdout did not match expected exact text"
    if "stdout_contains" in expected and str(expected["stdout_contains"]) not in stdout:
        return False, f"stdout did not contain {expected['stdout_contains']!r}"
    if "stdout_regex" in expected and re.search(str(expected["stdout_regex"]), stdout) is None:
        return False, f"stdout did not match regex {expected['stdout_regex']!r}"
    threshold = expected.get("threshold")
    if isinstance(threshold, Mapping):
        try:
            if "json_path" in threshold:
                parsed = json.loads(stdout)
                raw_value = _extract_json_path(parsed, str(threshold["json_path"]))
                if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
                    raise ValueError(f"value at `{threshold['json_path']}` is not numeric: {raw_value!r}")
                actual = float(raw_value)
            elif "regex" in threshold:
                match = re.search(str(threshold["regex"]), stdout)
                if match is None:
                    raise ValueError(f"regex {threshold['regex']!r} did not match stdout")
                captured = next((group for group in match.groups() if group is not None), None)
                raw_text = captured if captured is not None else match.group(0)
                actual = float(raw_text)
            else:
                actual = float(stdout.strip())
            if not math.isfinite(actual):
                raise ValueError(f"non-finite value {actual!r}")
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return False, f"threshold extraction failed: {exc}"
        op = str(threshold["op"])
        bound = float(threshold["value"])
        if not _compare_threshold(actual, op, bound):
            return False, f"value {actual} failed threshold {op} {bound}"
        return True, f"matched expected result (value {actual} {op} {bound})"
    return True, "matched expected result"


def _copy_source_to_workspace(source: Path, destination: Path) -> None:
    resolved_source = source.resolve()
    resolved_dest = destination.resolve()
    if resolved_source.is_dir():
        if resolved_dest == resolved_source or resolved_dest.is_relative_to(resolved_source):
            raise HarneloopError(
                f"Control or workspace source directory cannot contain the temporary copy directory: {resolved_source}"
            )
        _reject_directory_symlinks(resolved_source)
        shutil.copytree(resolved_source, destination, ignore_dangling_symlinks=True)
    elif resolved_source.is_file():
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copy2(resolved_source, destination / resolved_source.name)
    else:
        raise HarneloopError(f"Control source does not exist: {source}")
    _make_tree_writable(destination)


def _mutation_invocation(control: Mapping[str, Any], unit_root: Path) -> tuple[str | list[str], bool, Path | None]:
    script_path: Path | None = None
    if control.get("script"):
        script_path = _resolve_unit_or_absolute_path(unit_root, str(control["script"]))
        if not script_path.is_file():
            raise HarneloopError(f"Mutation script does not exist: {script_path}")
    if control.get("command") is not None:
        command = control["command"]
        return command, isinstance(command, str), script_path
    assert script_path is not None
    suffix = script_path.suffix.lower()
    if suffix == ".py":
        return [sys.executable, str(script_path)], False, script_path
    if suffix == ".ps1":
        shell = shutil.which("pwsh") or shutil.which("powershell") or "pwsh"
        return [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)], False, script_path
    if suffix == ".sh":
        return ["sh", str(script_path)], False, script_path
    if os.name == "nt" and suffix in {".bat", ".cmd"}:
        return ["cmd", "/c", str(script_path)], False, script_path
    return [str(script_path)], False, script_path


def _kill_subprocess_tree(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except OSError:
            pass
    else:
        import signal

        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=2)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass


def _run_subprocess(
    command: str | list[str],
    *,
    shell: bool,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    stop_request_path: Path | None = None,
) -> tuple[int | None, str, str, bool, float, str | None]:
    import threading

    started = time.monotonic()
    popen_kwargs: dict[str, Any] = {
        "shell": shell,
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(command, **popen_kwargs)
    except OSError as exc:
        duration = round(time.monotonic() - started, 4)
        return None, "", "", False, duration, str(exc)

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def _drain(stream: Any, bucket: list[bytes]) -> None:
        if stream is None:
            return
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            bucket.append(chunk)

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    stopped = False
    while proc.poll() is None:
        if stop_request_path is not None and stop_request_path.is_file():
            stopped = True
            _kill_subprocess_tree(proc)
            break
        if (time.monotonic() - started) >= timeout:
            timed_out = True
            _kill_subprocess_tree(proc)
            break
        time.sleep(0.05)

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)
    for stream in (proc.stdout, proc.stderr):
        try:
            if stream and not stream.closed:
                stream.close()
        except OSError:
            pass
    duration = round(time.monotonic() - started, 4)
    stdout = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr = b"".join(err_chunks).decode("utf-8", errors="replace")
    if stopped:
        return None, stdout, stderr, False, duration, "operator_stopped"
    if timed_out:
        return None, stdout, stderr, True, duration, f"timed out after {timeout}s"
    return proc.poll(), stdout, stderr, False, duration, None


def _run_control(
    unit_root: Path,
    criterion: Mapping[str, Any],
    control: Mapping[str, Any],
    *,
    positive: bool,
    prove_workspace: Path | None,
    check_env_base: Mapping[str, str] | None = None,
    expose_unit_env: bool = True,
    stop_request_path: Path | None = None,
) -> dict[str, Any]:
    kind = str(control["kind"])
    control_sha = _control_digest(unit_root, control, strict=True)
    record: dict[str, Any] = {
        "id": control["id"],
        "kind": kind,
        "control_sha256": control_sha,
    }
    temp_dir = Path(tempfile.mkdtemp(prefix="harneloop-prove-"))
    try:
        temp_workspace = temp_dir / "workspace"
        base_workspace: Path | None = None

        if kind in {"pristine", "workspace"}:
            if control.get("snapshot"):
                files_dir, _ = _verify_snapshot(unit_root, str(control["snapshot"]))
                _copy_source_to_workspace(files_dir, temp_workspace)
                record["snapshot"] = control["snapshot"]
            else:
                source = _resolve_unit_or_absolute_path(unit_root, str(control["path"]))
                if not source.exists():
                    raise HarneloopError(f"Control `{control['id']}` path does not exist: {source}")
                _copy_source_to_workspace(source, temp_workspace)
                record["source_path"] = str(source)
        elif kind == "mutation":
            if control.get("snapshot"):
                files_dir, _ = _verify_snapshot(unit_root, str(control["snapshot"]))
                _copy_source_to_workspace(files_dir, temp_workspace)
                record["snapshot"] = control["snapshot"]
            else:
                base_workspace = (
                    _resolve_unit_or_absolute_path(unit_root, str(control["workspace"]))
                    if control.get("workspace")
                    else (prove_workspace.resolve() if prove_workspace is not None else None)
                )
                if base_workspace is None:
                    raise HarneloopError(
                        f"Mutation control `{control['id']}` needs a workspace to copy: "
                        "pass `--workspace <dir>` to `harneloop criteria prove` or set `workspace`/`snapshot` on the control"
                    )
                if not base_workspace.exists():
                    raise HarneloopError(f"Workspace for mutation control `{control['id']}` does not exist: {base_workspace}")
                _copy_source_to_workspace(base_workspace, temp_workspace)
                record["workspace_path"] = str(base_workspace)

            mut_cmd, mut_shell, script_path = _mutation_invocation(control, unit_root)
            mut_env = {
                **os.environ,
                "HARNELOOP_UNIT": str(unit_root),
                "HARNELOOP_WORKSPACE": str(temp_workspace),
            }
            if script_path is not None:
                mut_env["HARNELOOP_MUTATION_SCRIPT"] = str(script_path)
            mut_timeout = float(control.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
            mut_code, mut_out, mut_err, mut_timed_out, _, mut_error = _run_subprocess(
                mut_cmd,
                shell=mut_shell,
                cwd=temp_workspace,
                env=mut_env,
                timeout=mut_timeout,
            )
            record["mutation_exit_code"] = mut_code
            record["mutation_stdout_excerpt"] = _excerpt(mut_out)
            record["mutation_stderr_excerpt"] = _excerpt(mut_err)
            if mut_timed_out or mut_error or mut_code != 0:
                detail = mut_error or f"mutation exited with code {mut_code}"
                record["applied"] = False
                record["check_passed"] = False
                if not positive:
                    record["rejected"] = False
                record["exit_code"] = None
                record["timed_out"] = mut_timed_out
                record["duration_seconds"] = 0.0
                record["stdout_excerpt"] = ""
                record["stderr_excerpt"] = ""
                record["evaluation_detail"] = f"mutation failed to apply: {detail}"
                return record
        elif kind == "artifact":
            if control.get("snapshot"):
                files_dir, _ = _verify_snapshot(unit_root, str(control["snapshot"]))
                _copy_source_to_workspace(files_dir, temp_workspace)
                record["snapshot"] = control["snapshot"]
            else:
                base_workspace = (
                    _resolve_unit_or_absolute_path(unit_root, str(control["workspace"]))
                    if control.get("workspace")
                    else (prove_workspace.resolve() if prove_workspace is not None else None)
                )
                if base_workspace is not None:
                    if not base_workspace.exists():
                        raise HarneloopError(f"Workspace for artifact control `{control['id']}` does not exist: {base_workspace}")
                    _copy_source_to_workspace(base_workspace, temp_workspace)
                    record["workspace_path"] = str(base_workspace)
                else:
                    temp_workspace.mkdir(parents=True, exist_ok=True)
            artifact_source = _resolve_unit_or_absolute_path(unit_root, str(control["source"]))
            if not artifact_source.exists():
                raise HarneloopError(f"Artifact source for `{control['id']}` does not exist: {artifact_source}")
            target_rel = _validate_relative_target(control.get("target") or artifact_source.name)
            destination = (temp_workspace / target_rel).resolve()
            if not destination.is_relative_to(temp_workspace.resolve()):
                raise HarneloopError(f"Artifact target escapes temporary workspace: {target_rel}")
            if destination.is_dir():
                _rmtree_force(destination)
            elif destination.exists() or destination.is_symlink():
                destination.unlink()
            if artifact_source.is_dir():
                _reject_directory_symlinks(artifact_source)
                shutil.copytree(artifact_source, destination, ignore_dangling_symlinks=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(artifact_source, destination)
            _make_tree_writable(destination)
            record["source_path"] = str(artifact_source)
            record["target"] = target_rel

        record["applied"] = True
        check_command = criterion["command"]
        check_shell = isinstance(check_command, str)
        check_timeout = float(criterion.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
        base_check_env = dict(os.environ if check_env_base is None else check_env_base)
        check_env = {
            **base_check_env,
            "HARNELOOP_WORKSPACE": str(temp_workspace),
        }
        if expose_unit_env:
            check_env["HARNELOOP_UNIT"] = str(unit_root)
        else:
            check_env.pop("HARNELOOP_UNIT", None)
        code, stdout, stderr, timed_out, duration, run_error = _run_subprocess(
            check_command,
            shell=check_shell,
            cwd=temp_workspace,
            env=check_env,
            timeout=check_timeout,
            stop_request_path=stop_request_path,
        )
        record["exit_code"] = code
        record["timed_out"] = timed_out
        record["operator_stopped"] = run_error == "operator_stopped"
        record["duration_seconds"] = duration
        record["stdout_excerpt"] = _excerpt(stdout)
        record["stderr_excerpt"] = _excerpt(stderr)

        if timed_out or run_error is not None or code is None:
            record["check_passed"] = False
            if not positive:
                record["rejected"] = False
            record["evaluation_detail"] = f"check did not complete cleanly: {run_error or 'unknown error'}"
            return record

        passed, detail = evaluate_check_output(criterion["expected"], code, stdout, stderr)
        record["check_passed"] = passed
        if not positive:
            record["rejected"] = not passed
        record["evaluation_detail"] = detail
        return record
    finally:
        _rmtree_force(temp_dir)


def run_control_check(
    unit_root: Path,
    *,
    command: str | list[str],
    control: Mapping[str, Any],
    expected: Mapping[str, Any] | None = None,
    timeout_seconds: float | None = None,
    positive: bool = True,
    prove_workspace: Path | None = None,
    check_env_base: Mapping[str, str] | None = None,
    expose_unit_env: bool = True,
    stop_request_path: Path | None = None,
) -> dict[str, Any]:
    """Run one check command against one normalized control in a fresh temporary copy."""
    unit_root = unit_root.resolve()
    normalized_control = _normalize_control(control, positive=positive)
    criterion_spec: dict[str, Any] = {
        "command": _normalize_command(command),
        "expected": _normalize_expected(expected),
    }
    if timeout_seconds is not None:
        criterion_spec["timeout_seconds"] = _positive_number(timeout_seconds, "timeout_seconds")
    return _run_control(
        unit_root,
        criterion_spec,
        normalized_control,
        positive=positive,
        prove_workspace=prove_workspace,
        check_env_base=check_env_base,
        expose_unit_env=expose_unit_env,
        stop_request_path=stop_request_path,
    )


def read_proofs(unit_root: Path) -> dict[str, Any]:
    path = proof_path(unit_root)
    if not path.is_file():
        return {"schema_version": "0.1", "updated_at": None, "criteria_yaml_sha256": None, "criteria": {}}
    data = _read_yaml_checked(path, "criteria proof file")
    entries = data.get("criteria")
    if not isinstance(entries, dict):
        entries = {}
    return {
        "schema_version": str(data.get("schema_version") or "0.1"),
        "updated_at": data.get("updated_at"),
        "criteria_yaml_sha256": data.get("criteria_yaml_sha256"),
        "criteria": entries,
    }


def prove_criteria(
    unit_root: Path,
    *,
    workspace: Path | None = None,
    criterion_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Run every computed criterion's check against its controls in temporary copies and save the proof."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    cpath = criteria_path(unit_root)
    if not cpath.is_file():
        raise HarneloopError(
            "No `criteria.yaml` found in this harness unit. Declare criteria with `harneloop criteria add` first."
        )
    criteria = read_criteria(unit_root)
    criteria_yaml_sha = hash_file(cpath)
    by_id = {item["id"]: item for item in criteria}
    selected_ids = [validate_criterion_id(item) for item in (criterion_ids or [])]
    if selected_ids:
        targets: list[dict[str, Any]] = []
        for cid in dict.fromkeys(selected_ids):
            item = by_id.get(cid)
            if item is None:
                raise HarneloopError(f"Criterion `{cid}` is not declared in `criteria.yaml`")
            if item["kind"] != "computed":
                raise HarneloopError(
                    f"Criterion `{cid}` has kind `{item['kind']}`; `criteria prove` proves only `computed` criteria"
                )
            targets.append(item)
        skipped_non_computed: list[str] = []
    else:
        targets = [item for item in criteria if item["kind"] == "computed"]
        skipped_non_computed = [item["id"] for item in criteria if item["kind"] != "computed"]

    prove_workspace = workspace.expanduser().resolve() if workspace is not None else None
    if prove_workspace is not None and not prove_workspace.exists():
        raise HarneloopError(f"Workspace path does not exist: {prove_workspace}")

    proved_at = now_iso()
    results: list[dict[str, Any]] = []

    for criterion in targets:
        cid = criterion["id"]
        check_sha, check_files = _check_digest(unit_root, criterion)
        controls_sha = _controls_digest(unit_root, criterion, strict=True)
        neg_controls = criterion.get("negative_controls") or []
        pos_controls = criterion.get("positive_controls") or []

        neg_results = [
            _run_control(unit_root, criterion, control, positive=False, prove_workspace=prove_workspace)
            for control in neg_controls
        ]
        pos_results = [
            _run_control(unit_root, criterion, control, positive=True, prove_workspace=prove_workspace)
            for control in pos_controls
        ]

        reasons: list[str] = []
        if not neg_controls:
            reasons.append("No negative controls declared; a computed criterion with no controls is not discriminating.")
        else:
            not_rejected = [item for item in neg_results if not item.get("rejected")]
            if not_rejected:
                details = ", ".join(
                    f"`{item['id']}` ({item.get('evaluation_detail') or 'not rejected'})" for item in not_rejected
                )
                reasons.append(f"Failed to reject negative control(s): {details}.")
        failed_pos = [item for item in pos_results if not item.get("check_passed")]
        if failed_pos:
            details = ", ".join(
                f"`{item['id']}` ({item.get('evaluation_detail') or 'failed'})" for item in failed_pos
            )
            reasons.append(f"Failed positive control(s): {details}.")

        discriminating = not reasons
        if discriminating:
            summary = f"Rejected {len(neg_results)}/{len(neg_results)} negative controls"
            if pos_results:
                summary += f" and passed {len(pos_results)}/{len(pos_results)} positive controls"
            summary += "."
        else:
            summary = " ".join(reasons)

        entry: dict[str, Any] = {
            "criterion_id": cid,
            "kind": "computed",
            "discriminating": discriminating,
            "proved_at": proved_at,
            "reason": summary,
            "criteria_yaml_sha256": criteria_yaml_sha,
            "check_sha256": check_sha,
            "controls_sha256": controls_sha,
            "check_files": check_files,
            "negative_controls": neg_results,
            "positive_controls": pos_results,
        }
        results.append(entry)

    with file_lock(harness_lock_path(unit_root, "criteria")):
        if not cpath.is_file() or hash_file(cpath) != criteria_yaml_sha:
            raise HarneloopError("`criteria.yaml` changed while `criteria prove` was running; rerun `harneloop criteria prove`")
        for criterion, entry in zip(targets, results):
            post_check_sha, _ = _check_digest(unit_root, criterion)
            post_controls_sha = _controls_digest(unit_root, criterion, strict=True)
            if post_check_sha != entry["check_sha256"] or post_controls_sha != entry["controls_sha256"]:
                raise HarneloopError(
                    f"Check or controls for `{criterion['id']}` changed while `criteria prove` was running; "
                    "rerun `harneloop criteria prove`"
                )
        stored = read_proofs(unit_root)
        stored_map = dict(stored.get("criteria") or {})
        for entry in results:
            stored_map[entry["criterion_id"]] = entry
        stored_map = {cid: value for cid, value in stored_map.items() if cid in by_id}
        write_yaml(
            proof_path(unit_root),
            {
                "schema_version": "0.1",
                "updated_at": proved_at,
                "criteria_yaml_sha256": criteria_yaml_sha,
                "criteria": stored_map,
            },
        )
    update_state(unit_root)
    return {
        "schema_version": "0.1",
        "proved_at": proved_at,
        "criteria_yaml_sha256": criteria_yaml_sha,
        "all_discriminating": all(item["discriminating"] for item in results) if results else True,
        "results": results,
        "skipped_non_computed": skipped_non_computed,
    }


def evaluate_criteria_proofs(unit_root: Path) -> dict[str, dict[str, Any]]:
    """Compute live proof status (`discriminating`, `non_discriminating`, `stale`, `unproven`, `not_computed`)."""
    unit_root = unit_root.resolve()
    cpath = criteria_path(unit_root)
    if not cpath.is_file():
        return {}
    criteria = read_criteria(unit_root)
    current_yaml_sha = hash_file(cpath)
    proofs = read_proofs(unit_root).get("criteria") or {}
    statuses: dict[str, dict[str, Any]] = {}

    for criterion in criteria:
        cid = criterion["id"]
        kind = criterion["kind"]
        if kind != "computed":
            statuses[cid] = {
                "id": cid,
                "kind": kind,
                "status": "not_computed",
                "discriminating": None,
                "stale_reasons": [],
                "reason": "Evaluated by calibrated judge or human review, not `criteria prove`.",
                "proved_at": None,
                "proof": None,
            }
            continue
        proof = proofs.get(cid)
        if not isinstance(proof, Mapping):
            statuses[cid] = {
                "id": cid,
                "kind": kind,
                "status": "unproven",
                "discriminating": False,
                "stale_reasons": [],
                "reason": "No proof recorded; run `harneloop criteria prove`.",
                "proved_at": None,
                "proof": None,
            }
            continue

        stale_reasons: list[str] = []
        if proof.get("criteria_yaml_sha256") != current_yaml_sha:
            stale_reasons.append("criteria.yaml changed")
        current_check_sha, _ = _check_digest(unit_root, criterion)
        if proof.get("check_sha256") != current_check_sha:
            stale_reasons.append("check command or files changed")
        current_controls_sha = _controls_digest(unit_root, criterion, strict=False)
        if proof.get("controls_sha256") != current_controls_sha:
            stale_reasons.append("controls changed")

        if stale_reasons:
            statuses[cid] = {
                "id": cid,
                "kind": kind,
                "status": "stale",
                "discriminating": False,
                "stale_reasons": stale_reasons,
                "reason": f"Proof is stale ({', '.join(stale_reasons)}); rerun `harneloop criteria prove`.",
                "proved_at": proof.get("proved_at"),
                "proof": dict(proof),
            }
        elif proof.get("discriminating") is True:
            statuses[cid] = {
                "id": cid,
                "kind": kind,
                "status": "discriminating",
                "discriminating": True,
                "stale_reasons": [],
                "reason": str(proof.get("reason") or "Proved discriminating."),
                "proved_at": proof.get("proved_at"),
                "proof": dict(proof),
            }
        else:
            statuses[cid] = {
                "id": cid,
                "kind": kind,
                "status": "non_discriminating",
                "discriminating": False,
                "stale_reasons": [],
                "reason": str(proof.get("reason") or "Criterion check is not discriminating."),
                "proved_at": proof.get("proved_at"),
                "proof": dict(proof),
            }
    return statuses


def criterion_proof_status(unit_root: Path, criterion_id: str) -> dict[str, Any] | None:
    """Return the live proof status for one criterion if `criteria.yaml` exists, else None."""
    unit_root = unit_root.resolve()
    if not has_criteria_file(unit_root):
        return None
    statuses = evaluate_criteria_proofs(unit_root)
    if criterion_id in statuses:
        return statuses[criterion_id]
    return {
        "id": criterion_id,
        "kind": "computed",
        "status": "undeclared",
        "discriminating": False,
        "stale_reasons": [],
        "reason": f"Criterion `{criterion_id}` is not declared in `criteria.yaml`; declare and prove it first.",
        "proved_at": None,
        "proof": None,
    }


def list_criteria(unit_root: Path) -> list[dict[str, Any]]:
    """List declared criteria together with their live proof status."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    if not has_criteria_file(unit_root):
        return []
    criteria = read_criteria(unit_root)
    statuses = evaluate_criteria_proofs(unit_root)
    rows: list[dict[str, Any]] = []
    for item in criteria:
        state = statuses[item["id"]]
        rows.append(
            {
                **item,
                "proof_status": state["status"],
                "discriminating": state["discriminating"],
                "proved_at": state["proved_at"],
                "proof_reason": state["reason"],
                "stale_reasons": state["stale_reasons"],
            }
        )
    return rows
