"""Clean target runtime adapters (`codex-cli`, `claude-cli`, `command`).

Only `clean` isolation mode is implemented here; `native` and `production` are explicitly
reported as not implemented. Temporary auth homes (`CODEX_HOME`), exchange directories, and
empty Claude working directories are created outside the harness unit and repository and
always deleted afterwards. Multi-turn sessions (`TargetAdapterSession`) allow completion-gate
repair turns to reuse native adapter resume when available, falling back to a fresh invocation
in the same workspace otherwise.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .criteria import _rmtree_force
from .errors import HarneloopError
from .evaluation import STOP_REASONS, _claims, parse_stop_record
from .profiles import IMPLEMENTED_ISOLATION_MODES, IMPLEMENTED_TARGET_ADAPTERS
from .providers import _kill_process_tree


SCRUBBED_CLAUDE_PREFIXES = ("CLAUDE_", "ANTHROPIC_")
SCRUBBED_CODEX_PREFIXES = ("CODEX_",)
SCRUBBED_HARNELOOP_PREFIXES = ("HARNELOOP_",)
SCRUBBED_COMMON_SECRET_KEYS = {
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "HF_TOKEN",
    "HUGGINGFACE_HUB_TOKEN",
    "FIRECRAWL_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "TOGETHER_API_KEY",
    "STRIPE_SECRET_KEY",
}
SCRUBBED_SECRET_SUFFIXES = (
    "_API_KEY",
    "_SECRET",
    "_SECRET_KEY",
    "_TOKEN",
    "_PASSWORD",
    "_PASSWD",
    "_ACCESS_KEY",
    "_ACCESS_KEY_ID",
    "_PRIVATE_KEY",
    "_CREDENTIAL",
    "_CREDENTIALS",
)

TARGET_STOP_REASONS = tuple(reason for reason in STOP_REASONS if reason != "operator_stop")

# Strict JSON Schema compatible with both Codex `--output-schema` (OpenAI strict mode)
# and Claude CLI `--json-schema`.
STOP_RECORD_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["reason", "criteria", "budget_used", "budget_remaining", "unverified", "note"],
    "properties": {
        "reason": {"type": "string", "enum": list(TARGET_STOP_REASONS)},
        "criteria": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "claimed_status", "evidence_ref", "checks"],
                "properties": {
                    "id": {"type": "string"},
                    "claimed_status": {"type": "string", "enum": ["met", "unmet", "unknown"]},
                    "evidence_ref": {"type": ["string", "null"]},
                    "checks": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "budget_used": {
            "type": "object",
            "additionalProperties": False,
            "required": ["wall_seconds", "tool_calls", "tokens"],
            "properties": {
                "wall_seconds": {"type": ["number", "null"]},
                "tool_calls": {"type": ["number", "null"]},
                "tokens": {"type": ["number", "null"]},
            },
        },
        "budget_remaining": {
            "type": "object",
            "additionalProperties": False,
            "required": ["wall_seconds", "tool_calls", "tokens"],
            "properties": {
                "wall_seconds": {"type": ["number", "null"]},
                "tool_calls": {"type": ["number", "null"]},
                "tokens": {"type": ["number", "null"]},
            },
        },
        "unverified": {"type": "array", "items": {"type": "string"}},
        "note": {"type": ["string", "null"]},
    },
}

_CLAUDE_REFUSAL_PATTERNS = (
    re.compile(r"\b(?:usage|rate)[\s_-]+limits?\b|\btoo many requests\b", re.IGNORECASE),
    re.compile(r"\brefus(?:ed|al|ing)\b", re.IGNORECASE),
    re.compile(r"\bnot\s+logged\s+in\b", re.IGNORECASE),
    re.compile(r"\bplease\s+run\s+/login\b", re.IGNORECASE),
    re.compile(r"\bauthentication\s+(?:error|failed|required)\b", re.IGNORECASE),
    re.compile(r"\bunauthorized\b", re.IGNORECASE),
    re.compile(r"\bnot\s+(?:permitted|allowed|authorized)\b", re.IGNORECASE),
    re.compile(r"\bsubscription\b.*\b(?:blocked|disabled|refused|not\s+supported|required)\b", re.IGNORECASE),
    re.compile(r"\bcredit\s+balance\b|\bquota\b|\brate\s*limit\b", re.IGNORECASE),
    re.compile(r"\b(?:401|403)\b.*\b(?:forbidden|unauthorized|denied)\b", re.IGNORECASE),
    re.compile(r"\bclaude\s+-p\b.*\b(?:refused|blocked|disabled|unavailable)\b", re.IGNORECASE),
)


@dataclass
class TargetAdapterSession:
    """Adapter-scoped state kept alive across an initial turn and completion-gate repair turns."""

    adapter: str
    allow_resume: bool = False
    session_id: str | None = None
    codex_home: Path | None = None
    codex_has_auth: bool = False
    claude_cwd: Path | None = None
    cleanup_paths: list[Path] = field(default_factory=list)
    turns_run: int = 0

    def close(self) -> None:
        for path in list(self.cleanup_paths):
            if path.exists():
                _rmtree_force(path)
        self.cleanup_paths.clear()
        self.codex_home = None
        self.claude_cwd = None


@dataclass
class TargetInvocation:
    argv: list[str] | str
    shell: bool
    cwd: Path
    env: dict[str, str]
    stdin_text: str | None
    isolation_fingerprint: dict[str, Any]
    cleanup_paths: list[Path] = field(default_factory=list)
    stop_record_file: Path | None = None
    last_message_file: Path | None = None
    usage_file: Path | None = None
    invocation_mode: str = "initial"
    session_id: str | None = None


@dataclass
class AdapterRunResult:
    adapter: str
    exit_code: int | None
    duration_seconds: float
    timed_out: bool
    operator_stopped: bool
    stop_record: dict[str, Any] | None
    stop_parse_error: str | None
    environment_blocked_reason: str | None
    usage: dict[str, Any]
    transcript_path: Path
    stderr_path: Path
    isolation_fingerprint: dict[str, Any]
    command_summary: list[str] | str
    session_id: str | None = None
    invocation_mode: str = "initial"


def scrub_claude_env(base_env: Mapping[str, str] | None = None) -> tuple[dict[str, str], list[str]]:
    """Return a copy of `base_env` with every `CLAUDE_*` and `ANTHROPIC_*` variable removed."""
    source = dict(os.environ if base_env is None else base_env)
    cleaned: dict[str, str] = {}
    removed: list[str] = []
    for key, value in source.items():
        upper = key.upper()
        if any(upper.startswith(prefix) for prefix in SCRUBBED_CLAUDE_PREFIXES):
            removed.append(key)
            continue
        cleaned[key] = value
    return cleaned, sorted(removed)


def _scrub_prefixes(
    base_env: Mapping[str, str] | None,
    prefixes: tuple[str, ...],
    *,
    keep_upper: set[str] | None = None,
    extra_exact_upper: set[str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    source = dict(os.environ if base_env is None else base_env)
    keep = keep_upper or set()
    blocked_exact = SCRUBBED_COMMON_SECRET_KEYS | (extra_exact_upper or set())
    cleaned: dict[str, str] = {}
    removed: list[str] = []
    for key, value in source.items():
        upper = key.upper()
        is_secret_suffix = any(upper.endswith(suffix) for suffix in SCRUBBED_SECRET_SUFFIXES)
        if upper not in keep and (
            upper in blocked_exact
            or is_secret_suffix
            or any(upper.startswith(prefix) for prefix in prefixes)
        ):
            removed.append(key)
            continue
        cleaned[key] = value
    return cleaned, sorted(removed)


def scrub_gate_check_env(base_env: Mapping[str, str] | None = None) -> tuple[dict[str, str], list[str]]:
    """Minimal environment for host checks, probes, and command adapters.

    The caller adds only the documented role-specific exchange variables.
    A clean environment is not a filesystem sandbox.
    """
    allowed = {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
        "LANG", "LC_ALL", "LC_CTYPE", "TZ", "PYTHONUTF8", "PYTHONIOENCODING",
    }
    source = os.environ if base_env is None else base_env
    kept = {key: value for key, value in source.items() if key.upper() in allowed}
    return kept, sorted(set(source) - set(kept))


def prepare_codex_home(source_codex_home: Path | None = None) -> tuple[Path, bool]:
    """Create a temporary `CODEX_HOME` outside the unit/repo containing only a copy of `auth.json`."""
    if source_codex_home is None:
        env_home = os.environ.get("CODEX_HOME")
        source_codex_home = Path(env_home).expanduser() if env_home else (Path.home() / ".codex")
    source_codex_home = source_codex_home.resolve()
    temp_home = Path(tempfile.mkdtemp(prefix="harneloop-codex-home-"))
    try:
        if os.name != "nt":
            try:
                os.chmod(temp_home, 0o700)
            except OSError:
                pass
        auth_src = source_codex_home / "auth.json"
        copied_auth = False
        if auth_src.is_file():
            auth_dst = temp_home / "auth.json"
            shutil.copy2(auth_src, auth_dst)
            if os.name != "nt":
                try:
                    os.chmod(auth_dst, 0o600)
                except OSError:
                    pass
            copied_auth = True
        return temp_home, copied_auth
    except Exception:
        _rmtree_force(temp_home)
        raise


def build_clean_codex_invocation(
    profile: Mapping[str, Any],
    *,
    workspace_path: Path | None,
    prompt_text: str,
    schema_path: Path,
    last_message_path: Path,
    candidate_dir: Path | None = None,
    base_env: Mapping[str, str] | None = None,
    source_codex_home: Path | None = None,
    allow_resume: bool = False,
    resume_session_id: str | None = None,
    codex_home_override: Path | None = None,
    has_auth_override: bool | None = None,
) -> TargetInvocation:
    """Build a clean `codex exec` (or `codex exec resume`) invocation with isolated temporary `CODEX_HOME`."""
    if profile.get("isolation", "clean") != "clean":
        raise HarneloopError(f"Only `clean` isolation is implemented; got `{profile.get('isolation')}`")
    binary = str(profile.get("binary") or shutil.which("codex") or "codex")

    cleanup_paths: list[Path] = []
    if codex_home_override is not None:
        temp_codex_home = codex_home_override.resolve()
        has_auth_file = (
            bool(has_auth_override) if has_auth_override is not None else (temp_codex_home / "auth.json").is_file()
        )
    else:
        if source_codex_home is None and base_env is not None and base_env.get("CODEX_HOME"):
            source_codex_home = Path(base_env["CODEX_HOME"]).expanduser()
        temp_codex_home, has_auth_file = prepare_codex_home(source_codex_home)
        cleanup_paths.append(temp_codex_home)

    try:
        if workspace_path is None:
            effective_cwd = Path(tempfile.mkdtemp(prefix="harneloop-codex-cwd-"))
            cleanup_paths.append(effective_cwd)
        else:
            effective_cwd = workspace_path

        # When auth.json was copied into isolated CODEX_HOME, also scrub host API keys and HARNELOOP_* vars.
        keep_keys = set() if has_auth_file else {"CODEX_API_KEY", "OPENAI_API_KEY"}
        extra_scrub = {"OPENAI_API_KEY", "CODEX_API_KEY"} if has_auth_file else set()
        env, removed = _scrub_prefixes(
            base_env,
            (*SCRUBBED_CLAUDE_PREFIXES, *SCRUBBED_CODEX_PREFIXES, *SCRUBBED_HARNELOOP_PREFIXES),
            keep_upper=keep_keys,
            extra_exact_upper=extra_scrub,
        )
        env["CODEX_HOME"] = str(temp_codex_home)

        sandbox = profile.get("sandbox") or "workspace-write"
        is_resume = bool(resume_session_id and resume_session_id.strip())

        if is_resume:
            assert resume_session_id is not None
            argv: list[str] = [
                binary,
                "exec",
                "resume",
                "--ignore-user-config",
                "--ignore-rules",
                "--skip-git-repo-check",
                "--json",
                "--output-schema",
                str(schema_path),
                "-o",
                str(last_message_path),
            ]
            if profile.get("model"):
                argv.extend(["-m", str(profile["model"])])
            if profile.get("effort"):
                argv.extend(["-c", f'model_reasoning_effort="{profile["effort"]}"'])
            for extra in profile.get("extra_args") or []:
                argv.append(str(extra))
            argv.append(resume_session_id.strip())
            argv.append("-")
            ephemeral = False
            mode = "resume"
        else:
            argv = [binary, "exec"]
            ephemeral = not allow_resume
            if ephemeral:
                argv.append("--ephemeral")
            argv.extend(
                [
                    "--ignore-user-config",
                    "--ignore-rules",
                    "--skip-git-repo-check",
                    "--json",
                    "--output-schema",
                    str(schema_path),
                    "-o",
                    str(last_message_path),
                    "-C",
                    str(effective_cwd),
                ]
            )
            if candidate_dir is not None and candidate_dir.is_dir() and any(candidate_dir.iterdir()):
                argv.extend(["--add-dir", str(candidate_dir)])
            if profile.get("model"):
                argv.extend(["-m", str(profile["model"])])
            if profile.get("effort"):
                argv.extend(["-c", f'model_reasoning_effort="{profile["effort"]}"'])
            argv.extend(["-s", str(sandbox)])
            for extra in profile.get("extra_args") or []:
                argv.append(str(extra))
            argv.append("-")
            mode = "initial"

        fingerprint: dict[str, Any] = {
            "mode": "clean",
            "adapter": "codex-cli",
            "ephemeral": ephemeral,
            "ignore_user_config": True,
            "isolated_codex_home": True,
            "auth_file_copied": has_auth_file,
            "global_agents_md_excluded": True,
            "scrubbed_env_count": len(removed),
            "model": profile.get("model"),
            "effort": profile.get("effort"),
            "sandbox": sandbox,
            "resume": is_resume,
        }
        if is_resume:
            fingerprint["resume_session_id"] = resume_session_id
        return TargetInvocation(
            argv=argv,
            shell=False,
            cwd=effective_cwd,
            env=env,
            stdin_text=prompt_text,
            isolation_fingerprint=fingerprint,
            cleanup_paths=cleanup_paths,
            last_message_file=last_message_path,
            invocation_mode=mode,
            session_id=resume_session_id if is_resume else None,
        )
    except Exception:
        for path in cleanup_paths:
            if path.exists():
                _rmtree_force(path)
        raise


def build_clean_claude_invocation(
    profile: Mapping[str, Any],
    *,
    workspace_path: Path | None,
    system_prompt: str,
    prompt_text: str,
    candidate_dir: Path | None = None,
    base_env: Mapping[str, str] | None = None,
    empty_cwd: Path | None = None,
    allow_resume: bool = False,
    session_id: str | None = None,
    resume_session_id: str | None = None,
) -> TargetInvocation:
    """Build a clean `claude -p` (or `claude -p --resume`) invocation with scrubbed env and empty cwd."""
    if profile.get("isolation", "clean") != "clean":
        raise HarneloopError(f"Only `clean` isolation is implemented; got `{profile.get('isolation')}`")
    binary = str(profile.get("binary") or shutil.which("claude") or "claude")
    env, removed = scrub_claude_env(base_env)
    # Also avoid leaking host CODEX_*, HARNELOOP_*, or unrelated secret tokens into a clean Claude target.
    env, removed_extra = _scrub_prefixes(
        env,
        (*SCRUBBED_CODEX_PREFIXES, *SCRUBBED_HARNELOOP_PREFIXES),
        extra_exact_upper={"OPENAI_API_KEY", "CODEX_API_KEY"},
    )
    removed_all = sorted(set(removed) | set(removed_extra))

    cleanup_paths: list[Path] = []
    if empty_cwd is None:
        cwd = Path(tempfile.mkdtemp(prefix="harneloop-claude-cwd-"))
        cleanup_paths.append(cwd)
    else:
        cwd = empty_cwd.resolve()
        cwd.mkdir(parents=True, exist_ok=True)

    tools_cfg = profile.get("tools")
    if tools_cfg is None:
        tools_arg = "Read,Write,Edit,Glob,Grep" if workspace_path is not None else ""
    elif isinstance(tools_cfg, list):
        tools_arg = ",".join(str(item) for item in tools_cfg)
    else:
        tools_arg = str(tools_cfg)

    effort = str(profile.get("effort") or "medium")
    inline_schema = json.dumps(STOP_RECORD_OUTPUT_SCHEMA, separators=(",", ":"))
    is_resume = bool(resume_session_id and resume_session_id.strip())
    effective_session_id: str | None = None

    argv: list[str] = [
        binary,
        "-p",
        "--safe-mode",
        "--tools",
        tools_arg,
        "--system-prompt",
        system_prompt,
        "--strict-mcp-config",
    ]
    if is_resume:
        assert resume_session_id is not None
        effective_session_id = resume_session_id.strip()
        argv.extend(["--resume", effective_session_id])
        no_persistence = False
        mode = "resume"
    elif allow_resume:
        effective_session_id = (session_id or str(uuid.uuid4())).strip()
        argv.extend(["--session-id", effective_session_id])
        no_persistence = False
        mode = "initial"
    else:
        argv.append("--no-session-persistence")
        no_persistence = True
        mode = "initial"

    argv.extend(
        [
            "--disable-slash-commands",
            "--output-format",
            "json",
            "--effort",
            effort,
            "--json-schema",
            inline_schema,
        ]
    )
    if profile.get("model"):
        argv.extend(["--model", str(profile["model"])])
    if profile.get("permission_mode"):
        argv.extend(["--permission-mode", str(profile["permission_mode"])])
    if workspace_path is not None:
        argv.extend(["--add-dir", str(workspace_path)])
    if candidate_dir is not None and candidate_dir.is_dir() and any(candidate_dir.iterdir()):
        argv.extend(["--add-dir", str(candidate_dir)])
    for extra in profile.get("extra_args") or []:
        argv.append(str(extra))

    fingerprint: dict[str, Any] = {
        "mode": "clean",
        "adapter": "claude-cli",
        "safe_mode": True,
        "empty_cwd": True,
        "strict_mcp_config": True,
        "no_session_persistence": no_persistence,
        "disable_slash_commands": True,
        "scrubbed_env_count": len(removed_all),
        "tools": tools_arg,
        "model": profile.get("model"),
        "effort": effort,
        "permission_mode": profile.get("permission_mode"),
        "resume": is_resume,
    }
    if effective_session_id:
        fingerprint["session_id"] = effective_session_id
    return TargetInvocation(
        argv=argv,
        shell=False,
        cwd=cwd,
        env=env,
        stdin_text=prompt_text,
        isolation_fingerprint=fingerprint,
        cleanup_paths=cleanup_paths,
        invocation_mode=mode,
        session_id=effective_session_id,
    )


def _sanitize_task_env_value(task_ref: str, unit_root: Path | None) -> str:
    """Avoid leaking absolute host or unit-root paths via `HARNELOOP_TASK`."""
    cleaned = task_ref.strip()
    if not cleaned:
        return ""
    candidate = Path(cleaned).expanduser()
    if candidate.is_absolute():
        if unit_root is not None:
            try:
                resolved = candidate.resolve()
                resolved_unit = unit_root.resolve()
                if resolved.is_relative_to(resolved_unit):
                    return resolved.relative_to(resolved_unit).as_posix()
            except OSError:
                pass
        return candidate.name or "task"
    return cleaned


def build_clean_command_invocation(
    profile: Mapping[str, Any],
    *,
    unit_root: Path | None = None,
    trial_id: str,
    arm: str,
    candidate_id: str | None,
    task_ref: str,
    workspace_path: Path | None,
    prompt_file: Path,
    candidate_dir: Path | None,
    schema_path: Path,
    stop_record_file: Path,
    usage_file: Path,
    provider_kind: str | None = None,
    container_id: str | None = None,
    container_workdir: str | None = None,
    base_env: Mapping[str, str] | None = None,
    turn_index: int = 0,
    feedback_file: Path | None = None,
    remaining_budget: Mapping[str, int | float] | None = None,
) -> TargetInvocation:
    """Build a clean `command` target invocation with scrubbed env and target-visible contract only."""
    if profile.get("isolation", "clean") != "clean":
        raise HarneloopError(f"Only `clean` isolation is implemented; got `{profile.get('isolation')}`")
    command = profile.get("command")
    if not command:
        raise HarneloopError("Profile with adapter `command` has no `command` configured")
    # Never leak unit root (`HARNELOOP_UNIT`), criteria, proofs, or host secrets to target commands.
    env, removed = scrub_gate_check_env(base_env)
    env.update(
        {
            "HARNELOOP_TRIAL_ID": trial_id,
            "HARNELOOP_ARM": arm,
            "HARNELOOP_CANDIDATE_ID": candidate_id or "",
            "HARNELOOP_TASK": _sanitize_task_env_value(task_ref, unit_root),
            "HARNELOOP_TURN": str(turn_index),
            "HARNELOOP_PROMPT_FILE": str(prompt_file),
            "HARNELOOP_OUTPUT_SCHEMA": str(schema_path),
            "HARNELOOP_STOP_RECORD_PATH": str(stop_record_file),
            "HARNELOOP_USAGE_PATH": str(usage_file),
        }
    )
    if turn_index > 0:
        env["HARNELOOP_REPAIR_TURN"] = str(turn_index)
    if feedback_file is not None:
        env["HARNELOOP_FEEDBACK_FILE"] = str(feedback_file)
    if provider_kind:
        env["HARNELOOP_PROVIDER"] = provider_kind
    if workspace_path is not None:
        env["HARNELOOP_WORKSPACE"] = str(workspace_path)
    if container_id:
        env["HARNELOOP_DOCKER_CONTAINER_ID"] = container_id
    if container_workdir:
        env["HARNELOOP_DOCKER_WORKDIR"] = container_workdir
    if candidate_dir is not None and arm == "candidate":
        env["HARNELOOP_CANDIDATE_DIR"] = str(candidate_dir)
    else:
        env.pop("HARNELOOP_CANDIDATE_DIR", None)

    budget_source: Mapping[str, Any] = remaining_budget if remaining_budget is not None else (profile.get("budget") or {})
    if budget_source.get("wall_seconds") is not None:
        env["HARNELOOP_BUDGET_WALL_SECONDS"] = str(budget_source["wall_seconds"])
    if budget_source.get("tool_calls") is not None:
        env["HARNELOOP_BUDGET_TOOL_CALLS"] = str(budget_source["tool_calls"])
    if budget_source.get("tokens") is not None:
        env["HARNELOOP_BUDGET_TOKENS"] = str(budget_source["tokens"])

    cwd = workspace_path if workspace_path is not None and workspace_path.is_dir() else prompt_file.parent
    argv: list[str] | str = list(command) if isinstance(command, list) else str(command)
    mode = "fresh_repair" if turn_index > 0 else "initial"
    fingerprint = {
        "mode": "clean",
        "adapter": "command",
        "scrubbed_env_count": len(removed),
        "command_kind": "argv" if isinstance(argv, list) else "shell",
        "turn": turn_index,
        "resume": False,
    }
    return TargetInvocation(
        argv=argv,
        shell=isinstance(argv, str),
        cwd=cwd,
        env=env,
        stdin_text=None,
        isolation_fingerprint=fingerprint,
        cleanup_paths=[],
        stop_record_file=stop_record_file,
        usage_file=usage_file,
        invocation_mode=mode,
    )


def _strip_null_budget_entries(raw_budget: Any) -> dict[str, int | float]:
    if not isinstance(raw_budget, Mapping):
        return {}
    cleaned: dict[str, int | float] = {}
    for key, val in raw_budget.items():
        if val is None:
            continue
        cleaned[str(key)] = val
    return cleaned


def _extract_json_from_text(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    # Check fenced JSON block if present
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, re.DOTALL)
    if match:
        try:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    # Try last JSON line in newline-delimited output
    for line in reversed(stripped.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
    return None


def _normalize_parsed_stop(data: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    try:
        candidate = dict(data)
        if "budget_used" in candidate:
            candidate["budget_used"] = _strip_null_budget_entries(candidate["budget_used"])
        if "budget_remaining" in candidate:
            candidate["budget_remaining"] = _strip_null_budget_entries(candidate["budget_remaining"])
        parsed = parse_stop_record(candidate)
        if parsed.get("reason") not in STOP_REASONS:
            return None, f"Invalid stop reason `{parsed.get('reason')}`"
        claims = _claims(parsed.get("criteria"))
        unmet = [claim["id"] for claim in claims if claim["claimed_status"] == "unmet"]
        if parsed.get("reason") == "criteria_met" and unmet:
            return None, f"A `criteria_met` stop cannot claim unmet criteria: {', '.join(unmet)}"
        parsed["criteria"] = claims
        return parsed, None
    except HarneloopError as exc:
        return None, str(exc)


def parse_codex_output(stdout: str, *, last_message_path: Path | None) -> tuple[dict[str, Any] | None, dict[str, Any], str | None]:
    """Parse Codex `--json` JSONL events and optional `-o` final structured message."""
    input_tokens = 0
    output_tokens = 0
    cached_input_tokens = 0
    tool_calls = 0
    last_agent_text: str | None = None
    session_id: str | None = None

    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str) and event["thread_id"].strip():
            session_id = event["thread_id"].strip()
        elif isinstance(event.get("session_id"), str) and event["session_id"].strip():
            session_id = event["session_id"].strip()
        usage = event.get("usage")
        if isinstance(usage, dict):
            input_tokens += int(usage.get("input_tokens") or 0)
            output_tokens += int(usage.get("output_tokens") or 0)
            cached_input_tokens += int(usage.get("cached_input_tokens") or 0)
        item = event.get("item")
        if isinstance(item, dict):
            item_type = str(item.get("type") or "")
            if event.get("type") == "item.completed" and item_type in {
                "command_execution",
                "mcp_tool_call",
                "file_change",
                "web_search",
                "tool_call",
                "function_call",
            }:
                tool_calls += 1
            if item_type in {"agent_message", "assistant_message"} and isinstance(item.get("text"), str):
                last_agent_text = item["text"]

    usage_summary: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_input_tokens": cached_input_tokens,
        "tokens": input_tokens + output_tokens,
        "tool_calls": tool_calls,
    }
    if session_id is not None:
        usage_summary["session_id"] = session_id

    raw_stop_obj: dict[str, Any] | None = None
    if last_message_path is not None and last_message_path.is_file():
        text = last_message_path.read_text(encoding="utf-8", errors="replace")
        raw_stop_obj = _extract_json_from_text(text)
    if raw_stop_obj is None and last_agent_text:
        raw_stop_obj = _extract_json_from_text(last_agent_text)

    if raw_stop_obj is None:
        return None, usage_summary, "Codex target did not emit a valid JSON stop record"
    stop, err = _normalize_parsed_stop(raw_stop_obj)
    return stop, usage_summary, err


_CODEX_BLOCKED_PATTERNS = (
    re.compile(r"\b(?:usage|rate)[\s_-]+limits?\b|\btoo many requests\b", re.IGNORECASE),
    re.compile(r"\brate[\s-]+limit", re.IGNORECASE),
    re.compile(r"\bquota\b", re.IGNORECASE),
    re.compile(r"\b(?:not\s+logged\s+in|unauthori[sz]ed|authentication|log\s*in\s+again)\b", re.IGNORECASE),
    re.compile(r"\b(?:purchase|buy)\s+more\s+credits\b", re.IGNORECASE),
)


def codex_failure_message(stdout: str) -> str | None:
    """Return the last `error`/`turn.failed` message from Codex `--json` events, if any."""
    message: str | None = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "error" and isinstance(event.get("message"), str):
            message = event["message"]
        elif event.get("type") == "turn.failed":
            error = event.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                message = error["message"]
    return message


def codex_blocked_reason(stdout: str) -> str | None:
    """Map a Codex usage-limit, quota or login failure to an `environment_blocked` reason."""
    message = codex_failure_message(stdout)
    if not message:
        return None
    if any(pattern.search(message) for pattern in _CODEX_BLOCKED_PATTERNS):
        return f"Codex CLI blocked: {message.strip()[:500]}"
    return None


def is_claude_refusal(
    exit_code: int | None,
    stdout: str,
    stderr: str,
    parsed_json: Mapping[str, Any] | None = None,
) -> str | None:
    """Detect whether a `claude -p` invocation was refused/blocked by auth or account policy."""
    is_error = bool(parsed_json.get("is_error")) if isinstance(parsed_json, Mapping) else False
    if exit_code == 0 and not is_error:
        return None
    parts: list[str] = []
    if isinstance(parsed_json, Mapping):
        for key in ("result", "error", "message", "subtype"):
            val = parsed_json.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
    if stderr.strip():
        parts.append(stderr.strip())
    if stdout.strip() and not parts:
        parts.append(stdout.strip())
    combined = "\n".join(parts)
    if not combined:
        return None
    for pattern in _CLAUDE_REFUSAL_PATTERNS:
        if pattern.search(combined):
            excerpt = combined[:400].replace("\r\n", " ").replace("\n", " ").strip()
            return f"Claude CLI refused headless execution: {excerpt}"
    return None


def parse_claude_output(
    stdout: str,
    stderr: str,
    exit_code: int | None,
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None, str | None]:
    """Parse Claude CLI `--output-format json` output; returns (stop, usage, parse_err, blocked_reason)."""
    parsed_json: dict[str, Any] | None = None
    stripped = stdout.strip()
    if stripped:
        try:
            decoded = json.loads(stripped)
            if isinstance(decoded, dict):
                parsed_json = decoded
            elif isinstance(decoded, list):
                for item in reversed(decoded):
                    if isinstance(item, dict) and item.get("type") == "result":
                        parsed_json = item
                        break
        except ValueError:
            parsed_json = None

    usage_summary: dict[str, Any] = {"tokens": 0, "tool_calls": 0}
    if isinstance(parsed_json, dict):
        raw_session = parsed_json.get("session_id")
        if isinstance(raw_session, str) and raw_session.strip():
            usage_summary["session_id"] = raw_session.strip()
        raw_usage = parsed_json.get("usage")
        if isinstance(raw_usage, dict):
            in_tok = int(raw_usage.get("input_tokens") or 0)
            out_tok = int(raw_usage.get("output_tokens") or 0)
            cache_read = int(raw_usage.get("cache_read_input_tokens") or 0)
            cache_create = int(raw_usage.get("cache_creation_input_tokens") or 0)
            usage_summary.update(
                {
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": cache_create,
                    "tokens": in_tok + out_tok + cache_read + cache_create,
                }
            )
        if isinstance(parsed_json.get("num_turns"), int):
            usage_summary["num_turns"] = parsed_json["num_turns"]
        if isinstance(parsed_json.get("total_cost_usd"), (int, float)):
            usage_summary["cost_usd"] = float(parsed_json["total_cost_usd"])

    blocked = is_claude_refusal(exit_code, stdout, stderr, parsed_json)
    if blocked is not None:
        return None, usage_summary, None, blocked

    raw_stop: dict[str, Any] | None = None
    if isinstance(parsed_json, dict):
        if isinstance(parsed_json.get("structured_output"), dict):
            raw_stop = parsed_json["structured_output"]
        elif isinstance(parsed_json.get("result"), dict):
            raw_stop = parsed_json["result"]
        elif isinstance(parsed_json.get("result"), str):
            raw_stop = _extract_json_from_text(parsed_json["result"])
    if raw_stop is None:
        raw_stop = _extract_json_from_text(stdout)

    if raw_stop is None:
        return None, usage_summary, "Claude CLI target did not emit a valid JSON stop record", None
    stop, err = _normalize_parsed_stop(raw_stop)
    return stop, usage_summary, err, None


def _parse_command_output(
    stdout: str,
    *,
    stop_record_file: Path | None,
    usage_file: Path | None,
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None]:
    usage_summary: dict[str, Any] = {}
    if usage_file is not None and usage_file.is_file():
        try:
            raw_usage = json.loads(usage_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw_usage, dict):
                usage_summary = raw_usage
        except ValueError:
            pass

    if stop_record_file is not None and stop_record_file.is_file():
        raw_text = stop_record_file.read_text(encoding="utf-8", errors="replace")
        try:
            raw_obj = json.loads(raw_text)
        except ValueError as exc:
            return None, usage_summary, f"Malformed JSON in stop record file: {exc}"
        if not isinstance(raw_obj, dict):
            return None, usage_summary, "Stop record file must contain a JSON object"
        stop, err = _normalize_parsed_stop(raw_obj)
        return stop, usage_summary, err

    raw_obj = _extract_json_from_text(stdout)
    if raw_obj is None:
        return None, usage_summary, "Command target did not write or print a JSON stop record"
    stop, err = _normalize_parsed_stop(raw_obj)
    return stop, usage_summary, err


def test_adapter_health(profile: Mapping[str, Any], *, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Verify an adapter is installed and logged in without spending a model call."""
    adapter = str(profile["adapter"])
    checks: list[dict[str, Any]] = []

    if adapter == "command":
        command = profile.get("command")
        if not command:
            return {"ok": False, "adapter": adapter, "status": "misconfigured", "detail": "No command declared.", "checks": checks}
        if isinstance(command, list):
            exe = command[0]
            resolved = shutil.which(exe) or (exe if Path(exe).exists() else None)
            exe_ok = resolved is not None
            checks.append({"name": "executable", "ok": exe_ok, "detail": resolved or f"Not found: {exe}"})
            if len(command) >= 2 and Path(command[1]).suffix in {".py", ".sh", ".ps1", ".js", ".ts", ".bat", ".cmd"}:
                script_exists = Path(command[1]).is_file()
                checks.append({"name": "script", "ok": script_exists, "detail": command[1]})
        else:
            checks.append({"name": "command", "ok": bool(command.strip()), "detail": "Shell command configured"})
        ok = all(item["ok"] for item in checks)
        return {
            "ok": ok,
            "adapter": adapter,
            "status": "ready" if ok else "unavailable",
            "detail": "Command adapter is ready." if ok else "Command adapter executable or script is missing.",
            "checks": checks,
        }

    if adapter == "codex-cli":
        binary_cfg = profile.get("binary") or "codex"
        resolved = shutil.which(str(binary_cfg)) or (str(binary_cfg) if Path(str(binary_cfg)).is_file() else None)
        checks.append({"name": "installed", "ok": resolved is not None, "detail": resolved or f"`{binary_cfg}` not found on PATH"})
        if resolved is None:
            return {"ok": False, "adapter": adapter, "status": "not_installed", "detail": f"`{binary_cfg}` is not installed.", "checks": checks}

        run_env = dict(os.environ if env is None else env)
        try:
            ver = subprocess.run([resolved, "--version"], capture_output=True, text=True, env=run_env, timeout=10, check=False)
            checks.append({"name": "version", "ok": ver.returncode == 0, "detail": (ver.stdout or ver.stderr).strip()})
        except (OSError, subprocess.TimeoutExpired) as exc:
            checks.append({"name": "version", "ok": False, "detail": str(exc)})

        codex_home = Path(run_env.get("CODEX_HOME") or (Path.home() / ".codex"))
        has_api_key = bool(run_env.get("OPENAI_API_KEY") or run_env.get("CODEX_API_KEY"))
        has_auth_file = (codex_home / "auth.json").is_file()
        login_ok = False
        login_detail = ""
        try:
            status_proc = subprocess.run(
                [resolved, "login", "status"],
                capture_output=True,
                text=True,
                env=run_env,
                timeout=10,
                check=False,
            )
            login_detail = (status_proc.stdout or status_proc.stderr).strip()
            login_ok = status_proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired) as exc:
            login_detail = str(exc)

        auth_ok = login_ok or has_api_key or has_auth_file
        checks.append(
            {
                "name": "auth",
                "ok": auth_ok,
                "detail": login_detail or ("API key present" if has_api_key else ("auth.json present" if has_auth_file else "Not logged in")),
            }
        )
        ok = all(item["ok"] for item in checks)
        return {
            "ok": ok,
            "adapter": adapter,
            "status": "ready" if ok else "not_logged_in",
            "detail": "Codex CLI is installed and authenticated (no model call spent)." if ok else "Codex CLI check failed.",
            "checks": checks,
        }

    if adapter == "claude-cli":
        binary_cfg = profile.get("binary") or "claude"
        resolved = shutil.which(str(binary_cfg)) or (str(binary_cfg) if Path(str(binary_cfg)).is_file() else None)
        checks.append({"name": "installed", "ok": resolved is not None, "detail": resolved or f"`{binary_cfg}` not found on PATH"})
        if resolved is None:
            return {"ok": False, "adapter": adapter, "status": "not_installed", "detail": f"`{binary_cfg}` is not installed.", "checks": checks}

        scrubbed_env, _ = scrub_claude_env(env)
        try:
            ver = subprocess.run([resolved, "--version"], capture_output=True, text=True, env=scrubbed_env, timeout=10, check=False)
            checks.append({"name": "version", "ok": ver.returncode == 0, "detail": (ver.stdout or ver.stderr).strip()})
        except (OSError, subprocess.TimeoutExpired) as exc:
            checks.append({"name": "version", "ok": False, "detail": str(exc)})

        auth_ok = False
        auth_detail = "Not logged in"
        try:
            auth_proc = subprocess.run(
                [resolved, "auth", "status"],
                capture_output=True,
                text=True,
                env=scrubbed_env,
                timeout=10,
                check=False,
            )
            raw_out = (auth_proc.stdout or "").strip()
            try:
                parsed = json.loads(raw_out) if raw_out else {}
            except ValueError:
                parsed = {}
            if isinstance(parsed, dict) and parsed.get("loggedIn") is True:
                auth_ok = True
                auth_detail = f"Logged in ({parsed.get('authMethod', 'stored')})"
            else:
                auth_detail = (
                    f"loggedIn={parsed.get('loggedIn')} authMethod={parsed.get('authMethod')}"
                    if isinstance(parsed, dict) and "loggedIn" in parsed
                    else ((auth_proc.stderr or raw_out or "Not logged in").strip()[:200])
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            auth_detail = str(exc)

        checks.append({"name": "auth", "ok": auth_ok, "detail": auth_detail})
        ok = all(item["ok"] for item in checks)
        return {
            "ok": ok,
            "adapter": adapter,
            "status": "ready" if ok else "not_logged_in",
            "detail": "Claude CLI is installed and authenticated (no model call spent)." if ok else f"Claude CLI not ready: {auth_detail}",
            "checks": checks,
        }

    return {
        "ok": False,
        "adapter": adapter,
        "status": "not_implemented",
        "detail": f"Adapter `{adapter}` is not implemented.",
        "checks": checks,
    }


def run_target_adapter(
    profile: Mapping[str, Any],
    *,
    unit_root: Path,
    trial_id: str,
    trial_dir: Path,
    arm: str,
    candidate_id: str | None,
    task_ref: str,
    system_prompt: str,
    prompt_text: str,
    workspace_path: Path | None,
    candidate_dir: Path | None,
    stop_request_path: Path,
    provider_kind: str | None = None,
    container_id: str | None = None,
    container_workdir: str | None = None,
    base_env: Mapping[str, str] | None = None,
    source_codex_home: Path | None = None,
    session: TargetAdapterSession | None = None,
    turn_index: int = 0,
    feedback_text: str | None = None,
    wall_limit_override: float | None = None,
    remaining_budget: Mapping[str, int | float] | None = None,
) -> AdapterRunResult:
    """Launch the target adapter in clean isolation, enforcing wall-time budget and stop signals.

    When `session` is provided with `allow_resume=True`, adapter-scoped resources (such as the
    isolated temporary `CODEX_HOME` or empty Claude working directory) are reused across repair
    turns so native resume can run, and the caller must call `session.close()` in `finally:`.
    Runtime exchange files are staged outside `unit_root` so no unit path leaks into target env.
    """
    isolation = str(profile.get("isolation") or "clean")
    if isolation not in IMPLEMENTED_ISOLATION_MODES:
        raise HarneloopError(
            f"Isolation mode `{isolation}` is not implemented yet; only `clean` isolation is supported."
        )
    adapter = str(profile["adapter"])
    if adapter not in IMPLEMENTED_TARGET_ADAPTERS:
        raise HarneloopError(
            f"Target adapter `{adapter}` is not implemented yet; supported: {', '.join(IMPLEMENTED_TARGET_ADAPTERS)}."
        )

    trial_dir.mkdir(parents=True, exist_ok=True)
    suffix = "" if turn_index == 0 else f"-repair-{turn_index}"
    transcript_path = trial_dir / (
        f"transcript{suffix}.jsonl" if adapter == "codex-cli" else f"transcript{suffix}.log"
    )
    stderr_path = trial_dir / f"stderr{suffix}.log"

    # Archive prompt / schema / feedback in trial_dir, while passing temp exchange paths outside unit_root.
    archive_schema = trial_dir / "stop-output-schema.json"
    schema_text = json.dumps(STOP_RECORD_OUTPUT_SCHEMA, indent=2) + "\n"
    archive_schema.write_text(schema_text, encoding="utf-8", newline="\n")
    (trial_dir / f"prompt{suffix}.md").write_text(prompt_text, encoding="utf-8", newline="\n")
    if feedback_text is not None:
        (trial_dir / f"feedback-round-{turn_index}.md").write_text(feedback_text, encoding="utf-8", newline="\n")

    exchange_dir = Path(tempfile.mkdtemp(prefix=f"harneloop-exchange-{trial_id}-t{turn_index}-"))
    owns_session = session is None
    active_session = session if session is not None else TargetAdapterSession(adapter=adapter, allow_resume=False)
    invocation: TargetInvocation | None = None

    try:
        schema_path = exchange_dir / "stop-output-schema.json"
        schema_path.write_text(schema_text, encoding="utf-8", newline="\n")
        prompt_file = exchange_dir / f"prompt{suffix}.md"
        prompt_file.write_text(prompt_text, encoding="utf-8", newline="\n")
        feedback_file: Path | None = None
        if feedback_text is not None:
            feedback_file = exchange_dir / f"feedback-round-{turn_index}.md"
            feedback_file.write_text(feedback_text, encoding="utf-8", newline="\n")

        if adapter == "codex-cli":
            last_msg_path = exchange_dir / f"codex-last-message{suffix}.json"
            if active_session.allow_resume and active_session.codex_home is None:
                effective_src = source_codex_home
                if effective_src is None and base_env is not None and base_env.get("CODEX_HOME"):
                    effective_src = Path(base_env["CODEX_HOME"]).expanduser()
                home_dir, has_auth = prepare_codex_home(effective_src)
                active_session.codex_home = home_dir
                active_session.codex_has_auth = has_auth
                active_session.cleanup_paths.append(home_dir)

            resume_id = (
                active_session.session_id
                if (turn_index > 0 and active_session.allow_resume and active_session.session_id and active_session.codex_home)
                else None
            )
            invocation = build_clean_codex_invocation(
                profile,
                workspace_path=workspace_path,
                prompt_text=prompt_text,
                schema_path=schema_path,
                last_message_path=last_msg_path,
                candidate_dir=candidate_dir,
                base_env=base_env,
                source_codex_home=source_codex_home,
                allow_resume=active_session.allow_resume,
                resume_session_id=resume_id,
                codex_home_override=active_session.codex_home,
                has_auth_override=active_session.codex_has_auth if active_session.codex_home is not None else None,
            )
            if turn_index > 0 and resume_id is None:
                invocation.invocation_mode = "fresh_repair"
        elif adapter == "claude-cli":
            if active_session.allow_resume and active_session.claude_cwd is None:
                cwd_dir = Path(tempfile.mkdtemp(prefix="harneloop-claude-cwd-"))
                active_session.claude_cwd = cwd_dir
                active_session.cleanup_paths.append(cwd_dir)

            resume_id = (
                active_session.session_id
                if (turn_index > 0 and active_session.allow_resume and active_session.session_id and active_session.claude_cwd)
                else None
            )
            planned_session_id: str | None = None
            if turn_index == 0 and active_session.allow_resume:
                planned_session_id = active_session.session_id or str(uuid.uuid4())
            invocation = build_clean_claude_invocation(
                profile,
                workspace_path=workspace_path,
                system_prompt=system_prompt,
                prompt_text=prompt_text,
                candidate_dir=candidate_dir,
                base_env=base_env,
                empty_cwd=active_session.claude_cwd,
                allow_resume=active_session.allow_resume and (turn_index == 0 or resume_id is not None),
                session_id=planned_session_id,
                resume_session_id=resume_id,
            )
            if turn_index > 0 and resume_id is None:
                invocation.invocation_mode = "fresh_repair"
        else:
            invocation = build_clean_command_invocation(
                profile,
                unit_root=unit_root,
                trial_id=trial_id,
                arm=arm,
                candidate_id=candidate_id,
                task_ref=task_ref,
                workspace_path=workspace_path,
                prompt_file=prompt_file,
                candidate_dir=candidate_dir,
                schema_path=schema_path,
                stop_record_file=exchange_dir / f"target-stop{suffix}.json",
                usage_file=exchange_dir / f"target-usage{suffix}.json",
                provider_kind=provider_kind,
                container_id=container_id,
                container_workdir=container_workdir,
                base_env=base_env,
                turn_index=turn_index,
                feedback_file=feedback_file,
                remaining_budget=remaining_budget,
            )

        if wall_limit_override is not None:
            wall_limit: float | None = max(0.0, float(wall_limit_override))
        else:
            wall_budget = (profile.get("budget") or {}).get("wall_seconds")
            wall_limit = float(wall_budget) if wall_budget is not None else None

        popen_kwargs: dict[str, Any] = {
            "shell": invocation.shell,
            "cwd": invocation.cwd,
            "env": invocation.env,
            "stdin": subprocess.PIPE if invocation.stdin_text is not None else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        started = time.monotonic()
        active_session.turns_run += 1
        try:
            proc = subprocess.Popen(invocation.argv, **popen_kwargs)
        except OSError as exc:
            transcript_path.write_text("", encoding="utf-8")
            stderr_path.write_text(f"{exc}\n", encoding="utf-8")
            return AdapterRunResult(
                adapter=adapter,
                exit_code=None,
                duration_seconds=round(time.monotonic() - started, 4),
                timed_out=False,
                operator_stopped=False,
                stop_record=None,
                stop_parse_error=f"Failed to launch `{adapter}` target: {exc}",
                environment_blocked_reason=f"Target executable unavailable: {exc}",
                usage={},
                transcript_path=transcript_path,
                stderr_path=stderr_path,
                isolation_fingerprint=invocation.isolation_fingerprint,
                command_summary=invocation.argv,
                session_id=invocation.session_id,
                invocation_mode=invocation.invocation_mode,
            )

        if invocation.stdin_text is not None and proc.stdin is not None:
            def _feed_stdin(handle: Any, payload: bytes) -> None:
                try:
                    handle.write(payload)
                    handle.flush()
                except OSError:
                    pass
                finally:
                    try:
                        handle.close()
                    except OSError:
                        pass

            threading.Thread(
                target=_feed_stdin,
                args=(proc.stdin, invocation.stdin_text.encode("utf-8")),
                daemon=True,
            ).start()

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []

        def _drain(stream: Any, bucket: list[bytes], dest: Path) -> None:
            with dest.open("wb") as sink:
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    bucket.append(chunk)
                    sink.write(chunk)
                    sink.flush()

        t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks, transcript_path), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks, stderr_path), daemon=True)
        t_out.start()
        t_err.start()

        timed_out = False
        operator_stopped = False
        while proc.poll() is None:
            if stop_request_path.is_file():
                operator_stopped = True
                _kill_process_tree(proc)
                break
            if wall_limit is not None and (time.monotonic() - started) >= wall_limit:
                timed_out = True
                _kill_process_tree(proc)
                break
            time.sleep(0.05)

        t_out.join(timeout=5.0)
        t_err.join(timeout=5.0)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream and not stream.closed:
                    stream.close()
            except OSError:
                pass
        duration = round(time.monotonic() - started, 4)
        exit_code = proc.poll()

        stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")

        if operator_stopped or timed_out:
            return AdapterRunResult(
                adapter=adapter,
                exit_code=exit_code,
                duration_seconds=duration,
                timed_out=timed_out,
                operator_stopped=operator_stopped,
                stop_record=None,
                stop_parse_error=None,
                environment_blocked_reason=None,
                usage={"wall_seconds": duration},
                transcript_path=transcript_path,
                stderr_path=stderr_path,
                isolation_fingerprint=invocation.isolation_fingerprint,
                command_summary=invocation.argv,
                session_id=invocation.session_id,
                invocation_mode=invocation.invocation_mode,
            )

        blocked_reason: str | None = None
        if adapter == "codex-cli":
            stop_rec, usage, parse_err = parse_codex_output(stdout_text, last_message_path=invocation.last_message_file)
            if stop_rec is None:
                blocked_reason = codex_blocked_reason(stdout_text)
                failure = codex_failure_message(stdout_text)
                if failure and parse_err and blocked_reason is None:
                    parse_err = f"{parse_err}; Codex reported: {failure.strip()[:500]}"
            if invocation.last_message_file is not None and invocation.last_message_file.is_file():
                shutil.copy2(invocation.last_message_file, trial_dir / invocation.last_message_file.name)
        elif adapter == "claude-cli":
            stop_rec, usage, parse_err, blocked_reason = parse_claude_output(stdout_text, stderr_text, exit_code)
        else:
            stop_rec, usage, parse_err = _parse_command_output(
                stdout_text,
                stop_record_file=invocation.stop_record_file,
                usage_file=invocation.usage_file,
            )
            if invocation.stop_record_file is not None and invocation.stop_record_file.is_file():
                shutil.copy2(invocation.stop_record_file, trial_dir / invocation.stop_record_file.name)
            if invocation.usage_file is not None and invocation.usage_file.is_file():
                shutil.copy2(invocation.usage_file, trial_dir / invocation.usage_file.name)

        detected_session_id = usage.pop("session_id", None) if isinstance(usage, dict) else None
        effective_sid = detected_session_id or invocation.session_id
        if effective_sid and active_session.allow_resume:
            active_session.session_id = str(effective_sid)

        usage["wall_seconds"] = duration
        return AdapterRunResult(
            adapter=adapter,
            exit_code=exit_code,
            duration_seconds=duration,
            timed_out=False,
            operator_stopped=False,
            stop_record=stop_rec,
            stop_parse_error=parse_err,
            environment_blocked_reason=blocked_reason,
            usage=usage,
            transcript_path=transcript_path,
            stderr_path=stderr_path,
            isolation_fingerprint=invocation.isolation_fingerprint,
            command_summary=invocation.argv,
            session_id=str(effective_sid) if effective_sid else None,
            invocation_mode=invocation.invocation_mode,
        )
    finally:
        if invocation is not None:
            for path in invocation.cleanup_paths:
                if path.exists():
                    _rmtree_force(path)
        if exchange_dir.exists():
            _rmtree_force(exchange_dir)
        if owns_session:
            active_session.close()


@dataclass
class StructuredAdapterResult:
    """Result from running a clean adapter for judging, re-derivation, or sandboxed probe writing."""

    adapter: str
    role: str
    exit_code: int | None
    duration_seconds: float
    timed_out: bool
    data: dict[str, Any] | None
    parse_error: str | None
    blocked_reason: str | None
    usage: dict[str, Any]
    stdout_text: str
    stderr_text: str
    isolation_fingerprint: dict[str, Any]
    command_summary: list[str] | str


def _parse_codex_structured(stdout: str, *, last_message_path: Path | None) -> tuple[dict[str, Any] | None, dict[str, Any], str | None]:
    input_tokens = 0
    output_tokens = 0
    cached_input_tokens = 0
    tool_calls = 0
    last_agent_text: str | None = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        usage = event.get("usage")
        if isinstance(usage, dict):
            input_tokens += int(usage.get("input_tokens") or 0)
            output_tokens += int(usage.get("output_tokens") or 0)
            cached_input_tokens += int(usage.get("cached_input_tokens") or 0)
        item = event.get("item")
        if isinstance(item, dict):
            item_type = str(item.get("type") or "")
            if event.get("type") == "item.completed" and item_type in {
                "command_execution",
                "mcp_tool_call",
                "file_change",
                "web_search",
                "tool_call",
                "function_call",
            }:
                tool_calls += 1
            if item_type in {"agent_message", "assistant_message"} and isinstance(item.get("text"), str):
                last_agent_text = item["text"]
    usage_summary: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_input_tokens": cached_input_tokens,
        "tokens": input_tokens + output_tokens,
        "tool_calls": tool_calls,
    }
    raw_obj: dict[str, Any] | None = None
    if last_message_path is not None and last_message_path.is_file():
        raw_obj = _extract_json_from_text(last_message_path.read_text(encoding="utf-8", errors="replace"))
    if raw_obj is None and last_agent_text:
        raw_obj = _extract_json_from_text(last_agent_text)
    if raw_obj is None:
        return None, usage_summary, "Codex adapter did not emit a valid JSON object"
    return raw_obj, usage_summary, None


def _parse_claude_structured(
    stdout: str,
    stderr: str,
    exit_code: int | None,
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None, str | None]:
    parsed_json: dict[str, Any] | None = None
    stripped = stdout.strip()
    if stripped:
        try:
            decoded = json.loads(stripped)
            if isinstance(decoded, dict):
                parsed_json = decoded
            elif isinstance(decoded, list):
                for item in reversed(decoded):
                    if isinstance(item, dict) and item.get("type") == "result":
                        parsed_json = item
                        break
        except ValueError:
            parsed_json = None

    usage_summary: dict[str, Any] = {"tokens": 0, "tool_calls": 0}
    if isinstance(parsed_json, dict):
        raw_usage = parsed_json.get("usage")
        if isinstance(raw_usage, dict):
            in_tok = int(raw_usage.get("input_tokens") or 0)
            out_tok = int(raw_usage.get("output_tokens") or 0)
            cache_read = int(raw_usage.get("cache_read_input_tokens") or 0)
            cache_create = int(raw_usage.get("cache_creation_input_tokens") or 0)
            usage_summary.update(
                {
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": cache_create,
                    "tokens": in_tok + out_tok + cache_read + cache_create,
                }
            )
        if isinstance(parsed_json.get("num_turns"), int):
            usage_summary["num_turns"] = parsed_json["num_turns"]
        if isinstance(parsed_json.get("total_cost_usd"), (int, float)):
            usage_summary["cost_usd"] = float(parsed_json["total_cost_usd"])

    blocked = is_claude_refusal(exit_code, stdout, stderr, parsed_json)
    if blocked is not None:
        return None, usage_summary, None, blocked

    raw_obj: dict[str, Any] | None = None
    if isinstance(parsed_json, dict):
        if isinstance(parsed_json.get("structured_output"), dict):
            raw_obj = parsed_json["structured_output"]
        elif isinstance(parsed_json.get("result"), dict):
            raw_obj = parsed_json["result"]
        elif isinstance(parsed_json.get("result"), str):
            raw_obj = _extract_json_from_text(parsed_json["result"])
    if raw_obj is None:
        raw_obj = _extract_json_from_text(stdout)
    if raw_obj is None:
        return None, usage_summary, "Claude CLI adapter did not emit a valid JSON object", None
    return raw_obj, usage_summary, None, None


def run_clean_structured_adapter(
    profile: Mapping[str, Any],
    *,
    role: str,
    system_prompt: str,
    prompt_text: str,
    output_schema: Mapping[str, Any] | None = None,
    packet: Mapping[str, Any] | None = None,
    workdir: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
    timeout_seconds: float | None = None,
    base_env: Mapping[str, str] | None = None,
    source_codex_home: Path | None = None,
    archive_dir: Path | None = None,
    archive_prefix: str = "adapter",
    require_json: bool = True,
) -> StructuredAdapterResult:
    """Invoke a clean adapter (`claude-cli`, `codex-cli`, `command`) for evaluation/writer roles.

    - Reading roles (`judge`, `fail_check_derive`) run with no tools (`claude-cli --tools ""`,
      `codex-cli -s read-only`) in an empty temporary working directory.
    - Sandboxed writer roles (`probe_writer`) run inside `workdir` (`claude-cli` with
      `Read,Write,Edit,Glob,Grep` and `acceptEdits`, `codex-cli -s workspace-write`), with no
      access to `HARNELOOP_UNIT`, the submission, or any known-good.
    """
    isolation = str(profile.get("isolation") or "clean")
    if isolation not in IMPLEMENTED_ISOLATION_MODES:
        raise HarneloopError(
            f"Isolation mode `{isolation}` is not implemented yet; only `clean` isolation is supported."
        )
    adapter = str(profile["adapter"])
    if adapter not in IMPLEMENTED_TARGET_ADAPTERS:
        raise HarneloopError(
            f"Adapter `{adapter}` is not implemented yet; supported: {', '.join(IMPLEMENTED_TARGET_ADAPTERS)}."
        )

    exchange_dir = Path(tempfile.mkdtemp(prefix=f"harneloop-{role}-"))
    cleanup_paths: list[Path] = [exchange_dir]
    try:
        prompt_file = exchange_dir / "prompt.md"
        prompt_file.write_text(prompt_text, encoding="utf-8", newline="\n")
        system_file = exchange_dir / "system-prompt.md"
        system_file.write_text(system_prompt, encoding="utf-8", newline="\n")
        packet_file: Path | None = None
        if packet is not None:
            packet_file = exchange_dir / "packet.json"
            packet_file.write_text(json.dumps(packet, indent=2) + "\n", encoding="utf-8", newline="\n")
        schema_file: Path | None = None
        if output_schema is not None:
            schema_file = exchange_dir / "output-schema.json"
            schema_file.write_text(json.dumps(output_schema, indent=2) + "\n", encoding="utf-8", newline="\n")

        output_file = exchange_dir / "output.json"
        usage_file = exchange_dir / "usage.json"
        last_msg_file = exchange_dir / "codex-last-message.json"

        argv: list[str] | str
        shell = False
        stdin_text: str | None = None
        run_cwd: Path
        env: dict[str, str]
        fingerprint: dict[str, Any]

        if adapter == "claude-cli":
            binary = str(profile.get("binary") or shutil.which("claude") or "claude")
            env, removed = scrub_claude_env(base_env)
            env, removed_extra = _scrub_prefixes(
                env,
                (*SCRUBBED_CODEX_PREFIXES, *SCRUBBED_HARNELOOP_PREFIXES),
                extra_exact_upper={"OPENAI_API_KEY", "CODEX_API_KEY"},
            )
            removed_all = sorted(set(removed) | set(removed_extra))
            if workdir is not None:
                run_cwd = workdir.resolve()
                tools_arg = "Read,Write,Edit,Glob,Grep"
            else:
                run_cwd = Path(tempfile.mkdtemp(prefix=f"harneloop-claude-{role}-cwd-"))
                cleanup_paths.append(run_cwd)
                tools_arg = ""
            effort = str(profile.get("effort") or "high")
            argv = [
                binary,
                "-p",
                "--safe-mode",
                "--tools",
                tools_arg,
                "--system-prompt",
                system_prompt,
                "--strict-mcp-config",
                "--no-session-persistence",
                "--disable-slash-commands",
                "--output-format",
                "json",
                "--effort",
                effort,
            ]
            if output_schema is not None:
                argv.extend(["--json-schema", json.dumps(output_schema, separators=(",", ":"))])
            if profile.get("model"):
                argv.extend(["--model", str(profile["model"])])
            if role == "probe_writer":
                argv.extend(["--permission-mode", str(profile.get("permission_mode") or "acceptEdits")])
            for extra in profile.get("extra_args") or []:
                argv.append(str(extra))
            stdin_text = prompt_text
            fingerprint = {
                "mode": "clean",
                "adapter": "claude-cli",
                "role": role,
                "tools": tools_arg,
                "model": profile.get("model"),
                "effort": effort,
                "scrubbed_env_count": len(removed_all),
                "sandboxed_workdir": workdir is not None,
            }
        elif adapter == "codex-cli":
            binary = str(profile.get("binary") or shutil.which("codex") or "codex")
            effective_src = source_codex_home
            if effective_src is None and base_env is not None and base_env.get("CODEX_HOME"):
                effective_src = Path(base_env["CODEX_HOME"]).expanduser()
            temp_codex_home, has_auth_file = prepare_codex_home(effective_src)
            cleanup_paths.append(temp_codex_home)
            if workdir is not None:
                run_cwd = workdir.resolve()
                sandbox = "workspace-write"
            else:
                run_cwd = Path(tempfile.mkdtemp(prefix=f"harneloop-codex-{role}-cwd-"))
                cleanup_paths.append(run_cwd)
                sandbox = "read-only"
            keep_keys = set() if has_auth_file else {"CODEX_API_KEY", "OPENAI_API_KEY"}
            extra_scrub = {"OPENAI_API_KEY", "CODEX_API_KEY"} if has_auth_file else set()
            env, removed = _scrub_prefixes(
                base_env,
                (*SCRUBBED_CLAUDE_PREFIXES, *SCRUBBED_CODEX_PREFIXES, *SCRUBBED_HARNELOOP_PREFIXES),
                keep_upper=keep_keys,
                extra_exact_upper=extra_scrub,
            )
            env["CODEX_HOME"] = str(temp_codex_home)
            argv = [
                binary,
                "exec",
                "--ephemeral",
                "--ignore-user-config",
                "--ignore-rules",
                "--skip-git-repo-check",
                "--json",
                "-o",
                str(last_msg_file),
                "-C",
                str(run_cwd),
                "-s",
                sandbox,
            ]
            if schema_file is not None:
                argv.extend(["--output-schema", str(schema_file)])
            if profile.get("model"):
                argv.extend(["-m", str(profile["model"])])
            if profile.get("effort"):
                argv.extend(["-c", f'model_reasoning_effort="{profile["effort"]}"'])
            for extra in profile.get("extra_args") or []:
                argv.append(str(extra))
            argv.append("-")
            stdin_text = f"{system_prompt.strip()}\n\n{prompt_text}"
            fingerprint = {
                "mode": "clean",
                "adapter": "codex-cli",
                "role": role,
                "sandbox": sandbox,
                "isolated_codex_home": True,
                "auth_file_copied": has_auth_file,
                "model": profile.get("model"),
                "effort": profile.get("effort"),
                "scrubbed_env_count": len(removed),
            }
        else:
            command = profile.get("command")
            if not command:
                raise HarneloopError("Profile with adapter `command` has no `command` configured")
            env, removed = scrub_gate_check_env(base_env)
            env.update(
                {
                    "HARNELOOP_ROLE": role,
                    "HARNELOOP_PROMPT_FILE": str(prompt_file),
                    "HARNELOOP_SYSTEM_PROMPT_FILE": str(system_file),
                    "HARNELOOP_OUTPUT_PATH": str(output_file),
                    "HARNELOOP_USAGE_PATH": str(usage_file),
                }
            )
            if packet_file is not None:
                env["HARNELOOP_PACKET_FILE"] = str(packet_file)
            if schema_file is not None:
                env["HARNELOOP_OUTPUT_SCHEMA"] = str(schema_file)
            if workdir is not None:
                env["HARNELOOP_WRITER_WORKDIR"] = str(workdir.resolve())
            if extra_env:
                for k, v in extra_env.items():
                    env[str(k)] = str(v)
            run_cwd = workdir.resolve() if workdir is not None else exchange_dir
            argv = list(command) if isinstance(command, list) else str(command)
            shell = isinstance(argv, str)
            fingerprint = {
                "mode": "clean",
                "adapter": "command",
                "role": role,
                "scrubbed_env_count": len(removed),
                "command_kind": "argv" if isinstance(argv, list) else "shell",
            }

        if role == "probe_writer" and adapter != "command":
            # Keep platform-specific paths used by the trusted local CLI, not an
            # arbitrary ambient environment. The command adapter is already narrow.
            essential, _ = scrub_gate_check_env(env)
            platform_keys = {"HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME"}
            if adapter == "codex-cli":
                platform_keys.update({"CODEX_HOME", "OPENAI_API_KEY", "CODEX_API_KEY"})
            essential.update((key, val) for key, val in env.items() if key.upper() in platform_keys)
            fingerprint["scrubbed_env_count"] += len(env) - len(essential)
            env = essential

        wall_limit = timeout_seconds
        if wall_limit is None:
            budget_wall = (profile.get("budget") or {}).get("wall_seconds")
            wall_limit = float(budget_wall) if budget_wall is not None else 300.0

        popen_kwargs: dict[str, Any] = {
            "shell": shell,
            "cwd": run_cwd,
            "env": env,
            "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        started = time.monotonic()
        try:
            proc = subprocess.Popen(argv, **popen_kwargs)
        except OSError as exc:
            return StructuredAdapterResult(
                adapter=adapter,
                role=role,
                exit_code=None,
                duration_seconds=round(time.monotonic() - started, 4),
                timed_out=False,
                data=None,
                parse_error=f"Failed to launch `{adapter}` ({role}): {exc}",
                blocked_reason=f"Adapter executable unavailable: {exc}",
                usage={},
                stdout_text="",
                stderr_text=str(exc),
                isolation_fingerprint=fingerprint,
                command_summary=argv,
            )

        if stdin_text is not None and proc.stdin is not None:
            def _feed(handle: Any, payload: bytes) -> None:
                try:
                    handle.write(payload)
                    handle.flush()
                except OSError:
                    pass
                finally:
                    try:
                        handle.close()
                    except OSError:
                        pass

            threading.Thread(target=_feed, args=(proc.stdin, stdin_text.encode("utf-8")), daemon=True).start()

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []

        def _drain_mem(stream: Any, bucket: list[bytes]) -> None:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                bucket.append(chunk)

        t_out = threading.Thread(target=_drain_mem, args=(proc.stdout, stdout_chunks), daemon=True)
        t_err = threading.Thread(target=_drain_mem, args=(proc.stderr, stderr_chunks), daemon=True)
        t_out.start()
        t_err.start()

        timed_out = False
        while proc.poll() is None:
            if wall_limit is not None and (time.monotonic() - started) >= wall_limit:
                timed_out = True
                _kill_process_tree(proc)
                break
            time.sleep(0.05)

        t_out.join(timeout=5.0)
        t_err.join(timeout=5.0)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream and not stream.closed:
                    stream.close()
            except OSError:
                pass

        duration = round(time.monotonic() - started, 4)
        exit_code = proc.poll()
        stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")

        if archive_dir is not None:
            archive_dir.mkdir(parents=True, exist_ok=True)
            (archive_dir / f"{archive_prefix}-stdout.log").write_text(stdout_text, encoding="utf-8", newline="\n")
            (archive_dir / f"{archive_prefix}-stderr.log").write_text(stderr_text, encoding="utf-8", newline="\n")

        if timed_out:
            return StructuredAdapterResult(
                adapter=adapter,
                role=role,
                exit_code=exit_code,
                duration_seconds=duration,
                timed_out=True,
                data=None,
                parse_error=f"Adapter `{adapter}` ({role}) timed out after {wall_limit}s",
                blocked_reason=None,
                usage={"wall_seconds": duration},
                stdout_text=stdout_text,
                stderr_text=stderr_text,
                isolation_fingerprint=fingerprint,
                command_summary=argv,
            )

        data: dict[str, Any] | None = None
        usage: dict[str, Any] = {}
        parse_err: str | None = None
        blocked_reason: str | None = None

        if adapter == "codex-cli":
            data, usage, parse_err = _parse_codex_structured(stdout_text, last_message_path=last_msg_file)
            if data is None:
                blocked_reason = codex_blocked_reason(stdout_text)
                failure = codex_failure_message(stdout_text)
                if failure and parse_err and blocked_reason is None:
                    parse_err = f"{parse_err}; Codex reported: {failure.strip()[:500]}"
        elif adapter == "claude-cli":
            data, usage, parse_err, blocked_reason = _parse_claude_structured(stdout_text, stderr_text, exit_code)
        else:
            if usage_file.is_file():
                try:
                    raw_usage = json.loads(usage_file.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(raw_usage, dict):
                        usage = raw_usage
                except ValueError:
                    pass
            if output_file.is_file():
                try:
                    loaded = json.loads(output_file.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(loaded, dict):
                        data = loaded
                    else:
                        parse_err = "Adapter output file must contain a JSON object"
                except ValueError as exc:
                    parse_err = f"Malformed JSON in adapter output file: {exc}"
            else:
                data = _extract_json_from_text(stdout_text)
                if data is None and require_json:
                    parse_err = f"Command adapter ({role}) did not emit a valid JSON object (exit_code={exit_code})"

        if not require_json:
            parse_err = None
        usage["wall_seconds"] = duration
        return StructuredAdapterResult(
            adapter=adapter,
            role=role,
            exit_code=exit_code,
            duration_seconds=duration,
            timed_out=False,
            data=data,
            parse_error=parse_err,
            blocked_reason=blocked_reason,
            usage=usage,
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            isolation_fingerprint=fingerprint,
            command_summary=argv,
        )
    finally:
        for path in cleanup_paths:
            if path.exists():
                _rmtree_force(path)
