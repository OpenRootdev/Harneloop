"""Operator-only stdio MCP transport over the unit's normal Python APIs."""
from __future__ import annotations

import json
import sys
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, BinaryIO, Callable

from . import __version__
from .attempts import VALID_CONCLUSION_DECISIONS, VALID_CONFIDENCE, conclude_attempt
from .candidate import CANDIDATE_PLANES, VALIDATION_TIERS, create_candidate
from .criteria import _validate_safe_id, list_criteria, prove_criteria
from .errors import HarneloopError
from .judging import load_judge_policy, run_judge
from .probes import run_probes
from .providers import WORKSPACE_PROVIDERS
from .state import build_session_brief_data, render_session_brief_markdown
from .trial_worker import launch_trial
from .trials import TRIAL_ARMS, _check_public_input, trial_status
from .versioning import ensure_unit, promote_candidate

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_LINE = 1024 * 1024
TEXT = {"type": "string", "minLength": 1}
ID = {**TEXT, "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"}
PATH = {**TEXT, "description": "Existing path relative to the selected unit."}
RESOURCES = {
    "harneloop://unit/brief": "Unit brief",
    "harneloop://unit/operational-map": "Operational map",
    "harneloop://unit/judge-policy": "Judge policy",
}


def _choice(values) -> dict[str, Any]:
    return {"type": "string", "enum": sorted(values)}


def _create(unit: Path, **args) -> dict[str, str]:
    return {"candidate_id": create_candidate(unit, **args).name}


def _promote(unit: Path, **args) -> dict[str, str]:
    promote_candidate(unit, **args)
    return {"version": args["version"], "candidate_id": args["candidate_id"]}


@dataclass(frozen=True)
class Tool:
    description: str
    run: Callable[..., Any]
    fields: dict[str, dict[str, Any]]
    required: tuple[str, ...] = ()

    def schema(self) -> dict[str, Any]:
        return {
            "type": "object", "properties": self.fields,
            "required": list(self.required), "additionalProperties": False,
        }

    def invoke(self, unit: Path, args: dict[str, Any]) -> dict[str, Any]:
        if set(args) - self.fields.keys() or not set(self.required).issubset(args):
            raise HarneloopError("Unexpected or missing tool arguments; check the input schema")
        values = {name: _validate(unit, name, value, self.fields[name]) for name, value in args.items()}
        return self.run(unit, **values)


TOOLS = {
    "brief": Tool("Read current state, drift, and next action.", build_session_brief_data, {
        "stale_after_days": {"type": "integer", "minimum": 0},
    }),
    "criteria_list": Tool("Inspect criteria and proof freshness.", lambda unit: {"criteria": list_criteria(unit)}, {}),
    "criteria_prove": Tool("Execute existing controls and record their discrimination.", prove_criteria, {
        "criterion_ids": {"type": "array", "items": ID, "minItems": 1}, "workspace": PATH,
    }),
    "trial_run": Tool("Start one detached trial; task is literal text, never a path. Poll with trial_status.",
                      launch_trial, {
                          "profile_name": ID, "arm": _choice(TRIAL_ARMS), "task": TEXT,
                          "candidate_id": ID, "attempt_id": ID, "provider_kind": _choice(WORKSPACE_PROVIDERS),
                          "workspace_source": PATH,
                      }, ("profile_name", "arm", "task")),
    "trial_status": Tool("Poll the existing trial and stop records.", trial_status, {
        "trial_id": ID,
    }, ("trial_id",)),
    "judge_run": Tool("Review an exported trial using a configured judge.", run_judge, {
        "trial_id": ID, "profile_name": ID, "config_id": ID, "spec_path": PATH,
    }, ("trial_id", "profile_name")),
    "probe_run": Tool("Execute the review's probes, or rescore recorded results.", run_probes, {
        "trial_id": ID, "writer_profile": ID, "derive_profile": ID,
        "known_good_path": PATH, "spec_path": PATH, "rescore_only": {"type": "boolean"},
    }, ("trial_id",)),
    "attempt_conclude": Tool("Conclude using verified evidence, not a supplied outcome.", conclude_attempt, {
        "attempt_id": ID, "run_id": ID, "decision": _choice(VALID_CONCLUSION_DECISIONS),
        "summary": TEXT, "confidence": _choice(VALID_CONFIDENCE), "question": TEXT,
    }, ("attempt_id", "run_id", "decision", "summary", "confidence")),
    "candidate_create": Tool("Create an isolated candidate at a declared validation tier.", _create, {
        "summary": TEXT, "plane": _choice(CANDIDATE_PLANES), "validation_tier": _choice(VALIDATION_TIERS),
    }, ("summary",)),
    "candidate_promote": Tool("Promote a ready candidate only after normal evidence checks.", _promote, {
        "candidate_id": ID, "version": ID, "summary": TEXT,
    }, ("candidate_id", "version")),
}


def _path(unit: Path, value: str, *, public_only: bool = False) -> Path:
    relative = PureWindowsPath(value)
    if relative.drive or relative.root or ".." in relative.parts or not relative.parts:
        raise HarneloopError("Use a relative path inside the selected unit")
    path = unit.joinpath(*relative.parts).resolve()
    if not path.is_relative_to(unit) or path == unit or not path.exists():
        raise HarneloopError("Path must exist inside the selected unit")
    if public_only:
        _check_public_input(unit, path)
    return path


def _validate(unit: Path, key: str, value: Any, schema: dict[str, Any]) -> Any:
    kind = schema["type"]
    if kind == "string" and isinstance(value, str) and value.strip() and "\x00" not in value:
        if "enum" in schema and value not in schema["enum"]:
            raise HarneloopError(f"Unknown value for {key}")
        if schema is ID:
            return _validate_safe_id(value, key)
        if schema is PATH:
            return _path(unit, value, public_only=key == "workspace_source")
        return value
    if kind == "array" and isinstance(value, list) and value:
        return [_validate(unit, key, item, schema["items"]) for item in value]
    if kind == "integer" and type(value) is int and value >= schema["minimum"]:
        return value
    if kind == "boolean" and type(value) is bool:
        return value
    raise HarneloopError(f"Invalid value for {key}: expected {kind}")


def _error(number: str | int | None, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": number, "error": {"code": code, "message": message}}


def _tool_error(message: str) -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": message}]}


class Server:
    """One trusted operator connection pinned to one unit; no global unit switching."""

    def __init__(self, unit: Path):
        self.unit = unit.resolve()
        ensure_unit(self.unit)
        self.protocol: str | None = None
        self.ready = False

    def _resource(self, uri: str) -> str:
        if uri == "harneloop://unit/brief":
            return render_session_brief_markdown(build_session_brief_data(self.unit))
        if uri == "harneloop://unit/operational-map":
            return _path(self.unit, "operational-map.md").read_text(encoding="utf-8")
        return load_judge_policy(self.unit)["text"]

    def handle(self, request: Any) -> dict[str, Any] | None:
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            return _error(None, -32600, "Invalid Request")
        method = request["method"]
        if "id" not in request:
            # A notification never performs a tool action and never gets a reply.
            if method == "notifications/initialized" and self.protocol:
                self.ready = True
            return None
        number = request["id"]
        if type(number) not in (int, str):
            return _error(None, -32600, "Invalid request ID")
        params = request.get("params", {})
        if not isinstance(params, dict):
            return _error(number, -32602, "Expected an object for params")

        result: dict[str, Any]
        if method == "ping":
            result = {}
        elif method == "initialize":
            version = params.get("protocolVersion")
            if self.protocol or not isinstance(version, str) or not version:
                return _error(number, -32602, "Invalid or repeated initialization")
            self.protocol = version if version in PROTOCOLS else PROTOCOLS[0]
            result = {
                "protocolVersion": self.protocol,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "harneloop", "version": __version__},
                "instructions": "For trusted operators only. One unit per server. Start with brief.",
            }
        elif not self.ready:
            return _error(number, -32000, "Initialize this connection first")
        elif method == "tools/list":
            result = {"tools": [
                {"name": name, "description": tool.description, "inputSchema": tool.schema()}
                for name, tool in TOOLS.items()
            ]}
        elif method == "tools/call":
            name, args = params.get("name"), params.get("arguments", {})
            if not isinstance(name, str) or name not in TOOLS or not isinstance(args, dict):
                return _error(number, -32602, "Unknown tool or invalid arguments")
            try:
                payload = TOOLS[name].invoke(self.unit, args)
                text = json.dumps(payload, ensure_ascii=False, default=str, allow_nan=False)
                result = {"content": [{"type": "text", "text": text}], "isError": False}
                if self.protocol in PROTOCOLS[:2]:
                    result["structuredContent"] = json.loads(text)
            except HarneloopError as exc:
                result = _tool_error(str(exc))
            except (OSError, ValueError, TypeError):
                result = _tool_error("Invalid unit data or inaccessible file; check the unit and arguments")
        elif method == "resources/list":
            result = {"resources": [
                {"uri": uri, "name": label, "mimeType": "text/markdown"}
                for uri, label in RESOURCES.items()
            ]}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or uri not in RESOURCES:
                return _error(number, -32002, "Unknown unit resource")
            try:
                text = self._resource(uri)
            except (HarneloopError, OSError, ValueError):
                return _error(number, -32002, "Unit resource unavailable")
            result = {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": text}]}
        else:
            return _error(number, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": number, "result": result}


def serve(unit: Path, *, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
    """Serve newline-delimited UTF-8 JSON. Only protocol frames go to stdout."""
    reader = stdin if stdin is not None else sys.stdin.buffer
    writer = stdout if stdout is not None else sys.stdout.buffer
    server = Server(unit)
    while raw := reader.readline(MAX_LINE + 1):
        if len(raw) > MAX_LINE:
            while raw and not raw.endswith(b"\n"):
                raw = reader.readline(MAX_LINE + 1)
            reply = _error(None, -32600, "Request exceeds one MiB")
        else:
            try:
                request = json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError):
                reply = _error(None, -32700, "Parse error")
            else:
                try:
                    with redirect_stdout(sys.stderr):
                        reply = server.handle(request)
                except Exception:
                    # Do not expose tracebacks or corrupt subsequent frames.
                    if isinstance(request, dict) and "id" not in request:
                        continue
                    number = request.get("id") if isinstance(request, dict) else None
                    reply = _error(number, -32603, "Internal error")
        if reply is not None:
            try:
                writer.write(json.dumps(reply, ensure_ascii=True).encode("utf-8") + b"\n")
                writer.flush()
            except BrokenPipeError:
                break
    return 0
