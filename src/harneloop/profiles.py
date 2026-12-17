"""Unit-local target profiles (`profiles/<name>.yaml`) and capability defaults."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml

from .criteria import _validate_safe_id
from .errors import HarneloopError
from .locking import file_lock, harness_lock_path
from .state import now_iso, update_state
from .versioning import ensure_unit
from .yamlio import read_yaml, write_yaml


IMPLEMENTED_TARGET_ADAPTERS = ("claude-cli", "codex-cli", "command")
DECLARED_TARGET_ADAPTERS = ("claude-cli", "codex-cli", "command", "chat-api")
CAPABILITY_TIERS = ("small", "mid", "frontier")
ISOLATION_MODES = ("clean", "native", "production")
IMPLEMENTED_ISOLATION_MODES = ("clean",)
EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
CODEX_SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
CLAUDE_PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan")

CAPABILITY_TIER_DEFAULTS: dict[str, dict[str, Any]] = {
    "small": {
        "completion_gate": {"enabled": True, "repair_turns": 3},
        "context_policy": {"compaction_threshold": 0.5, "keep_recent_turns": 8, "history_cap": 20},
    },
    "mid": {
        "completion_gate": {"enabled": True, "repair_turns": 2},
        "context_policy": {"compaction_threshold": 0.7, "keep_recent_turns": None, "history_cap": 40},
    },
    "frontier": {
        "completion_gate": {"enabled": True, "repair_turns": 1},
        "context_policy": {"compaction_threshold": None, "keep_recent_turns": None, "history_cap": None},
    },
}

_BUDGET_KEYS = {"wall_seconds", "tool_calls", "tokens"}
_CONTEXT_KEYS = {"compaction_threshold", "history_cap", "keep_recent_turns"}


def profiles_root(unit_root: Path) -> Path:
    return unit_root.resolve() / "profiles"


def profile_path(unit_root: Path, name: str) -> Path:
    safe_name = _validate_safe_id(name, "profile name")
    return profiles_root(unit_root) / f"{safe_name}.yaml"


def _optional_text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise HarneloopError(f"{label} must be text")
    return value.strip() or None


def _normalize_command(command: Any) -> str | list[str]:
    if isinstance(command, str):
        stripped = command.strip()
        if not stripped:
            raise HarneloopError("Profile `command` cannot be empty")
        return stripped
    if isinstance(command, list) and command and all(isinstance(part, str) for part in command):
        if not command[0].strip():
            raise HarneloopError("Profile `command` list must start with a nonempty executable")
        return list(command)
    raise HarneloopError("Profile `command` must be a nonempty string or list of arguments")


def _normalize_budget(raw: Mapping[str, Any] | None) -> dict[str, int | float]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise HarneloopError("Profile `budget` must be a mapping")
    unknown = sorted(set(raw) - _BUDGET_KEYS)
    if unknown:
        raise HarneloopError(f"Unknown profile `budget` keys: {', '.join(unknown)}")
    budget: dict[str, int | float] = {}
    if raw.get("wall_seconds") is not None:
        val = raw["wall_seconds"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0:
            raise HarneloopError("Profile `budget.wall_seconds` must be a positive finite number")
        budget["wall_seconds"] = float(val) if isinstance(val, float) and not val.is_integer() else int(val) if isinstance(val, int) else float(val)
    for int_key in ("tool_calls", "tokens"):
        if raw.get(int_key) is not None:
            val = raw[int_key]
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise HarneloopError(f"Profile `budget.{int_key}` must be a positive integer")
            budget[int_key] = val
    return budget


def _normalize_context_policy(capability_tier: str, raw: Mapping[str, Any] | None) -> dict[str, Any]:
    defaults = dict(CAPABILITY_TIER_DEFAULTS[capability_tier]["context_policy"])
    if raw is None:
        return defaults
    if not isinstance(raw, Mapping):
        raise HarneloopError("Profile `context_policy` must be a mapping")
    unknown = sorted(set(raw) - _CONTEXT_KEYS)
    if unknown:
        raise HarneloopError(f"Unknown profile `context_policy` keys: {', '.join(unknown)}")
    merged = dict(defaults)
    if "compaction_threshold" in raw:
        val = raw["compaction_threshold"]
        if val is not None:
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or not (0 < float(val) <= 1.0):
                raise HarneloopError("Profile `context_policy.compaction_threshold` must be a number in (0, 1] or null")
            val = float(val)
        merged["compaction_threshold"] = val
    for int_key in ("history_cap", "keep_recent_turns"):
        if int_key in raw:
            val = raw[int_key]
            if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val <= 0):
                raise HarneloopError(f"Profile `context_policy.{int_key}` must be a positive integer or null")
            merged[int_key] = val
    return merged


def _normalize_repair_turns(value: Any, label: str = "profile repair_turns") -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HarneloopError(f"{label} must be a non-negative integer")
    return int(value)


def profile_repair_turns(profile: Mapping[str, Any]) -> int:
    """Return effective completion-gate `repair_turns` for a profile (explicit override or tier default)."""
    explicit = profile.get("repair_turns")
    if explicit is not None:
        normalized = _normalize_repair_turns(explicit)
        assert normalized is not None
        return normalized
    gate_cfg = profile.get("completion_gate")
    if isinstance(gate_cfg, Mapping) and gate_cfg.get("repair_turns") is not None:
        normalized = _normalize_repair_turns(gate_cfg.get("repair_turns"), "profile completion_gate.repair_turns")
        assert normalized is not None
        return normalized
    cap_defaults = profile.get("capability_defaults")
    if isinstance(cap_defaults, Mapping):
        gate_defaults = cap_defaults.get("completion_gate")
        if isinstance(gate_defaults, Mapping) and gate_defaults.get("repair_turns") is not None:
            normalized = _normalize_repair_turns(
                gate_defaults.get("repair_turns"),
                "profile capability_defaults.completion_gate.repair_turns",
            )
            assert normalized is not None
            return normalized
    tier = str(profile.get("capability_tier") or "mid")
    if tier not in CAPABILITY_TIER_DEFAULTS:
        tier = "mid"
    return int(CAPABILITY_TIER_DEFAULTS[tier]["completion_gate"]["repair_turns"])


def _normalize_string_list(values: Iterable[str] | None, label: str) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, bytes)):
        raise HarneloopError(f"{label} must be a list of strings")
    result: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise HarneloopError(f"{label} entries must be text")
        cleaned = item.strip()
        if cleaned:
            result.append(cleaned)
    return result


def normalize_profile_record(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise HarneloopError("Profile record must be a mapping")
    name = _validate_safe_id(raw.get("name"), "profile name")
    adapter = raw.get("adapter")
    if adapter not in DECLARED_TARGET_ADAPTERS:
        raise HarneloopError(
            f"Unknown target adapter `{adapter}`. Expected one of: {', '.join(DECLARED_TARGET_ADAPTERS)}"
        )
    tier = raw.get("capability_tier", "mid")
    if tier not in CAPABILITY_TIERS:
        raise HarneloopError(
            f"Unknown capability tier `{tier}`. Expected one of: {', '.join(CAPABILITY_TIERS)}"
        )
    isolation = raw.get("isolation", "clean")
    if isolation not in ISOLATION_MODES:
        raise HarneloopError(
            f"Unknown isolation mode `{isolation}`. Expected one of: {', '.join(ISOLATION_MODES)}"
        )
    model = _optional_text(raw.get("model"), "profile model")
    effort = _optional_text(raw.get("effort"), "profile effort")
    if effort is not None:
        if effort not in EFFORT_LEVELS:
            raise HarneloopError(
                f"Invalid effort level `{effort}`. Expected one of: {', '.join(EFFORT_LEVELS)}"
            )
        if adapter == "claude-cli" and effort not in CLAUDE_EFFORT_LEVELS:
            raise HarneloopError(
                f"Adapter `claude-cli` does not support effort `{effort}`. "
                f"Expected one of: {', '.join(CLAUDE_EFFORT_LEVELS)}"
            )
    budget = _normalize_budget(raw.get("budget"))
    context_policy = _normalize_context_policy(tier, raw.get("context_policy"))
    raw_repair_turns = raw.get("repair_turns")
    if raw_repair_turns is None and isinstance(raw.get("completion_gate"), Mapping):
        raw_repair_turns = raw["completion_gate"].get("repair_turns")
    repair_turns = _normalize_repair_turns(raw_repair_turns)
    binary = _optional_text(raw.get("binary"), "profile binary")
    extra_args = _normalize_string_list(raw.get("extra_args"), "profile extra_args")

    record: dict[str, Any] = {
        "schema_version": str(raw.get("schema_version") or "0.1"),
        "name": name,
        "adapter": adapter,
        "model": model,
        "effort": effort,
        "capability_tier": tier,
        "isolation": isolation,
        "budget": budget,
        "context_policy": context_policy,
        "capability_defaults": {
            "completion_gate": dict(CAPABILITY_TIER_DEFAULTS[tier]["completion_gate"]),
        },
    }
    if repair_turns is not None:
        record["repair_turns"] = repair_turns

    if adapter == "command":
        if raw.get("command") is None:
            raise HarneloopError("Profile with adapter `command` requires a `command`")
        record["command"] = _normalize_command(raw["command"])
    elif raw.get("command") is not None:
        raise HarneloopError(f"Adapter `{adapter}` does not accept `command`; use `binary` or `extra_args` instead")

    if raw.get("tools") is not None:
        tools = _normalize_string_list(raw.get("tools"), "profile tools")
        record["tools"] = tools
    permission_mode = _optional_text(raw.get("permission_mode"), "profile permission_mode")
    if permission_mode is not None:
        if permission_mode not in CLAUDE_PERMISSION_MODES:
            raise HarneloopError(
                f"Invalid permission_mode `{permission_mode}`. Expected one of: {', '.join(CLAUDE_PERMISSION_MODES)}"
            )
        record["permission_mode"] = permission_mode
    sandbox = _optional_text(raw.get("sandbox"), "profile sandbox")
    if sandbox is not None:
        if sandbox not in CODEX_SANDBOX_MODES:
            raise HarneloopError(
                f"Invalid sandbox `{sandbox}`. Expected one of: {', '.join(CODEX_SANDBOX_MODES)}"
            )
        record["sandbox"] = sandbox
    if binary is not None:
        record["binary"] = binary
    if extra_args:
        record["extra_args"] = extra_args
    if raw.get("created_at"):
        record["created_at"] = str(raw["created_at"])
    if raw.get("updated_at"):
        record["updated_at"] = str(raw["updated_at"])
    return record


def add_profile(
    unit_root: Path,
    *,
    name: str,
    adapter: str,
    model: str | None = None,
    effort: str | None = None,
    capability_tier: str = "mid",
    isolation: str = "clean",
    budget: Mapping[str, Any] | None = None,
    context_policy: Mapping[str, Any] | None = None,
    repair_turns: int | None = None,
    tools: Iterable[str] | None = None,
    permission_mode: str | None = None,
    sandbox: str | None = None,
    command: str | list[str] | None = None,
    binary: str | None = None,
    extra_args: Iterable[str] | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """Create or replace a unit-local target profile at `profiles/<name>.yaml`."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    payload: dict[str, Any] = {
        "schema_version": "0.1",
        "name": name,
        "adapter": adapter,
        "model": model,
        "effort": effort,
        "capability_tier": capability_tier,
        "isolation": isolation,
        "budget": dict(budget) if budget is not None else {},
        "context_policy": dict(context_policy) if context_policy is not None else None,
        "repair_turns": repair_turns,
        "tools": list(tools) if tools is not None else None,
        "permission_mode": permission_mode,
        "sandbox": sandbox,
        "command": command,
        "binary": binary,
        "extra_args": list(extra_args) if extra_args is not None else None,
    }
    record = normalize_profile_record(payload)
    timestamp = now_iso()

    with file_lock(harness_lock_path(unit_root, "profiles")):
        path = profile_path(unit_root, record["name"])
        if path.exists():
            if not replace:
                raise HarneloopError(
                    f"Profile `{record['name']}` already exists; pass --replace to update it"
                )
            existing = _read_profile_file(path)
            record["created_at"] = str(existing.get("created_at") or timestamp)
            record["updated_at"] = timestamp
        else:
            record["created_at"] = timestamp
            record["updated_at"] = timestamp
        write_yaml(path, record)
    update_state(unit_root)
    return record


def _read_profile_file(path: Path) -> dict[str, Any]:
    try:
        data = read_yaml(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise HarneloopError(f"Cannot read profile `{path.name}`: {exc}") from None
    return normalize_profile_record(data)


def read_profile(unit_root: Path, name: str) -> dict[str, Any]:
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    path = profile_path(unit_root, name)
    if not path.is_file():
        raise HarneloopError(f"Profile does not exist: {name}")
    return _read_profile_file(path)


def list_profiles(unit_root: Path) -> list[dict[str, Any]]:
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    root = profiles_root(unit_root)
    if not root.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.yaml")):
        if path.is_file():
            records.append(_read_profile_file(path))
    return records


def test_profile(
    unit_root: Path,
    name: str,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Check whether a profile's isolation mode and adapter are ready without spending a model call."""
    profile = read_profile(unit_root, name)
    isolation = profile["isolation"]
    adapter = profile["adapter"]
    if isolation not in IMPLEMENTED_ISOLATION_MODES:
        return {
            "ok": False,
            "profile": profile["name"],
            "adapter": adapter,
            "isolation": isolation,
            "status": "not_implemented",
            "detail": (
                f"Isolation mode `{isolation}` is not implemented yet; "
                f"supported mode(s): {', '.join(IMPLEMENTED_ISOLATION_MODES)}."
            ),
            "checks": [],
        }
    if adapter not in IMPLEMENTED_TARGET_ADAPTERS:
        return {
            "ok": False,
            "profile": profile["name"],
            "adapter": adapter,
            "isolation": isolation,
            "status": "not_implemented",
            "detail": (
                f"Adapter `{adapter}` is not implemented yet; "
                f"supported adapter(s): {', '.join(IMPLEMENTED_TARGET_ADAPTERS)}."
            ),
            "checks": [],
        }

    from .target_adapters import test_adapter_health

    result = test_adapter_health(profile, env=env)
    result["profile"] = profile["name"]
    result["isolation"] = isolation
    return result
