"""Workspace providers (`local-copy`, `docker`, `command`) for isolated trial execution.

Every provider implements the five workspace operations:
- `create`: prepares an isolated workspace and records a read-only pristine snapshot via
  `harneloop.criteria.record_pristine_snapshot`;
- `exec`: executes commands directly or through a persistent shell, paired with direct
  `write_file` (never shell-quoting file payloads);
- `export`: exports declared artifacts from the workspace;
- `reset`: resets the workspace back to its pristine state;
- `restore_pristine`: restores from the verified pristine snapshot and checks integrity.
"""
from __future__ import annotations

import json
import os
import posixpath
import queue
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .criteria import (
    _copy_source_to_workspace,
    _hash_tree,
    _make_tree_writable,
    _reject_directory_symlinks,
    _resolve_unit_or_absolute_path,
    _rmtree_force,
    _validate_relative_target,
    _validate_safe_id,
    _verify_snapshot,
    record_pristine_snapshot,
)
from .environment import contract_path, read_environment_contract
from .errors import HarneloopError
from .versioning import ensure_unit, hash_file


WORKSPACE_PROVIDERS = ("local-copy", "docker", "command")
DOCKER_MOUNT_MODES = ("copy", "mount")
DEFAULT_DOCKER_WORKDIR = "/workspace"
DEFAULT_EXEC_TIMEOUT = 60.0


@dataclass
class ExecResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    duration_seconds: float
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "timed_out": self.timed_out,
            "duration_seconds": self.duration_seconds,
            "error": self.error,
        }


@dataclass
class ExportedArtifact:
    relative_path: str
    exported_path: Path
    sha256: str
    size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "exported_path": str(self.exported_path),
            "sha256": self.sha256,
            "size": self.size,
        }


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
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


class PersistentShell:
    """Keeps a single shell session alive across `exec` calls so cwd and env persist."""

    def __init__(self, argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, windows_cmd: bool = False) -> None:
        self._argv = list(argv)
        self._cwd = cwd
        self._env = env
        self._windows_cmd = windows_cmd
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._stderr_chunks: list[str] = []
        self._stderr_lock = threading.Lock()
        self._start()

    def _start(self) -> None:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
        }
        if self._cwd is not None:
            kwargs["cwd"] = self._cwd
        if self._env is not None:
            kwargs["env"] = self._env
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        self._proc = subprocess.Popen(self._argv, **kwargs)
        self._stdout_queue = queue.Queue()
        with self._stderr_lock:
            self._stderr_chunks = []

        def _pump_stdout(stream: Any, q: queue.Queue[str | None]) -> None:
            try:
                for raw_line in iter(stream.readline, b""):
                    q.put(raw_line.decode("utf-8", errors="replace"))
            finally:
                q.put(None)

        def _pump_stderr(stream: Any) -> None:
            for raw_line in iter(stream.readline, b""):
                with self._stderr_lock:
                    self._stderr_chunks.append(raw_line.decode("utf-8", errors="replace"))

        threading.Thread(target=_pump_stdout, args=(self._proc.stdout, self._stdout_queue), daemon=True).start()
        threading.Thread(target=_pump_stderr, args=(self._proc.stderr,), daemon=True).start()
        if self._windows_cmd and self._proc.stdin is not None:
            init_token = f"__HARNELOOP_INIT_{secrets.token_hex(6)}__"
            self._proc.stdin.write(f"@echo off\r\necho {init_token}\r\n".encode("utf-8"))
            self._proc.stdin.flush()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    line = self._stdout_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                if line is None or init_token in line:
                    break

    def run(self, command: str, *, timeout: float = DEFAULT_EXEC_TIMEOUT) -> ExecResult:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None or self._proc.stdin is None:
                self.close()
                self._start()
            assert self._proc is not None and self._proc.stdin is not None
            with self._stderr_lock:
                self._stderr_chunks.clear()
            marker = f"__HARNELOOP_MARKER_{secrets.token_hex(8)}__"
            started = time.monotonic()
            try:
                if self._windows_cmd:
                    payload = f"{command}\r\necho {marker}:%ERRORLEVEL%\r\n"
                else:
                    clean_cmd = command.replace("\r\n", "\n")
                    payload = f"{clean_cmd}\nprintf '\\n{marker}:%d\\n' \"$?\"\n"
                self._proc.stdin.write(payload.encode("utf-8"))
                self._proc.stdin.flush()
            except OSError as exc:
                self.close()
                return ExecResult(None, "", "", False, round(time.monotonic() - started, 4), str(exc))

            out_lines: list[str] = []
            exit_code: int | None = None
            deadline = started + timeout
            timed_out = False
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    line = self._stdout_queue.get(timeout=min(0.1, remaining))
                except queue.Empty:
                    continue
                if line is None:
                    break
                if marker in line:
                    before, _, after = line.partition(marker)
                    if before:
                        out_lines.append(before)
                    code_text = after.lstrip(":").strip()
                    try:
                        exit_code = int(code_text)
                    except ValueError:
                        exit_code = 1
                    break
                out_lines.append(line)

            duration = round(time.monotonic() - started, 4)
            with self._stderr_lock:
                stderr_text = "".join(self._stderr_chunks)
                self._stderr_chunks.clear()
            stdout_text = "".join(out_lines)
            if timed_out:
                self.close()
                return ExecResult(None, stdout_text, stderr_text, True, duration, f"timed out after {timeout}s")
            if exit_code is None:
                rc = self._proc.poll()
                self.close()
                return ExecResult(rc, stdout_text, stderr_text, False, duration, "persistent shell exited unexpectedly")
            return ExecResult(exit_code, stdout_text, stderr_text, False, duration, None)

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        _kill_process_tree(proc)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream and not stream.closed:
                    stream.close()
            except OSError:
                pass


@dataclass
class WorkspaceHandle:
    provider: str
    unit_root: Path
    snapshot_id: str
    pristine_sha256: str
    workspace_path: Path | None = None
    source_path: Path | None = None
    container_id: str | None = None
    container_name: str | None = None
    container_workdir: str | None = None
    image: str | None = None
    mount_mode: str | None = None
    temp_root: Path | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    _shell: PersistentShell | None = field(default=None, repr=False, compare=False)
    image_id: str | None = None

    def to_metadata(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "snapshot_id": self.snapshot_id,
            "pristine_sha256": self.pristine_sha256,
            "workspace_path": str(self.workspace_path) if self.workspace_path else None,
            "source_path": str(self.source_path) if self.source_path else None,
            "container_id": self.container_id,
            "container_name": self.container_name,
            "container_workdir": self.container_workdir,
            "image": self.image,
            "image_id": self.image_id,
            "mount_mode": self.mount_mode,
            "temp_root": str(self.temp_root) if self.temp_root else None,
        }


def _reject_escaping_symlinks(root: Path) -> None:
    """Reject directory symlinks and file symlinks whose resolved target escapes `root`."""
    resolved_root = root.resolve()
    if root.is_symlink():
        if root.is_dir() or not root.resolve().is_relative_to(resolved_root):
            raise HarneloopError(f"Symlink escapes workspace source: {root}")
        return
    if not root.is_dir():
        return
    _reject_directory_symlinks(root)
    for current, _, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in files:
            candidate = current_path / name
            if candidate.is_symlink():
                try:
                    target = candidate.resolve()
                except OSError as exc:
                    raise HarneloopError(f"Unresolvable symlink in workspace source: {candidate}: {exc}") from None
                if not target.is_relative_to(resolved_root):
                    raise HarneloopError(f"File symlink escapes workspace source: {candidate}")


def _clear_directory_contents(directory: Path) -> None:
    """Remove all entries inside `directory` without deleting `directory` itself (safe for bind mounts)."""
    directory.mkdir(parents=True, exist_ok=True)
    _make_tree_writable(directory)
    for child in list(directory.iterdir()):
        if child.is_dir() and not child.is_symlink():
            _rmtree_force(child)
        else:
            try:
                child.unlink()
            except PermissionError:
                _make_tree_writable(child)
                child.unlink()


def _copy_tree_contents_into(source_dir: Path, destination_dir: Path) -> None:
    """Copy contents of `source_dir` into an existing `destination_dir` without removing `destination_dir`."""
    _reject_directory_symlinks(source_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    for item in sorted(source_dir.iterdir(), key=lambda p: p.name):
        target = destination_dir / item.name
        if item.is_dir() and not item.is_symlink():
            shutil.copytree(item, target, ignore_dangling_symlinks=True)
        elif item.is_file() or item.is_symlink():
            shutil.copy2(item, target)
    _make_tree_writable(destination_dir)


def _export_from_local_dir(workspace_dir: Path, paths: Sequence[str] | None, destination: Path) -> list[ExportedArtifact]:
    workspace_resolved = workspace_dir.resolve()
    destination = destination.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    exported: dict[str, ExportedArtifact] = {}

    def _copy_one(source_file: Path) -> None:
        if source_file.is_symlink() and source_file.is_dir():
            raise HarneloopError(f"Directory symlinks cannot be exported: {source_file}")
        resolved_file = source_file.resolve()
        if not resolved_file.is_relative_to(workspace_resolved):
            raise HarneloopError(f"Exported artifact escapes workspace: {source_file}")
        rel = source_file.relative_to(workspace_dir).as_posix()
        target = (destination / rel).resolve()
        if not target.is_relative_to(destination):
            raise HarneloopError(f"Export destination path escapes destination directory: {rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_file, target)
        exported[rel] = ExportedArtifact(
            relative_path=rel,
            exported_path=target,
            sha256=hash_file(target),
            size=target.stat().st_size,
        )

    if not paths:
        _reject_directory_symlinks(workspace_dir)
        for item in sorted(workspace_dir.rglob("*"), key=lambda p: p.relative_to(workspace_dir).as_posix()):
            if item.is_file():
                _copy_one(item)
        return [exported[key] for key in sorted(exported)]

    for raw in paths:
        rel_pattern = _validate_relative_target(raw)
        has_glob = any(ch in rel_pattern for ch in "*?[]")
        matches = sorted(workspace_dir.glob(rel_pattern)) if has_glob else [workspace_dir / rel_pattern]
        if not matches or (not has_glob and not matches[0].exists()):
            raise HarneloopError(f"Declared export artifact does not exist in workspace: {raw}")
        for match in matches:
            if not match.resolve().is_relative_to(workspace_resolved):
                raise HarneloopError(f"Export path escapes workspace: {raw}")
            if match.is_dir():
                _reject_directory_symlinks(match)
                for sub in sorted(match.rglob("*"), key=lambda p: p.relative_to(workspace_dir).as_posix()):
                    if sub.is_file():
                        _copy_one(sub)
            elif match.is_file():
                _copy_one(match)

    return [exported[key] for key in sorted(exported)]


def _run_direct_subprocess(
    command: str | list[str],
    *,
    cwd: Path | None,
    env: dict[str, str],
    timeout: float,
) -> ExecResult:
    shell = isinstance(command, str)
    started = time.monotonic()
    kwargs: dict[str, Any] = {
        "shell": shell,
        "env": env,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if cwd is not None:
        kwargs["cwd"] = cwd
    try:
        completed = subprocess.run(command, **kwargs)
        return ExecResult(
            completed.returncode,
            completed.stdout,
            completed.stderr,
            False,
            round(time.monotonic() - started, 4),
            None,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return ExecResult(None, stdout, stderr, True, round(time.monotonic() - started, 4), f"timed out after {timeout}s")
    except OSError as exc:
        return ExecResult(None, "", "", False, round(time.monotonic() - started, 4), str(exc))


class WorkspaceProvider:
    provider_kind: str = ""

    def create(
        self,
        unit_root: Path,
        *,
        snapshot_id: str,
        source_path: Path | None = None,
        force_snapshot: bool = False,
        **kwargs: Any,
    ) -> WorkspaceHandle:
        raise NotImplementedError

    def exec(
        self,
        handle: WorkspaceHandle,
        command: str | list[str],
        *,
        timeout: float = DEFAULT_EXEC_TIMEOUT,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        persistent: bool = False,
    ) -> ExecResult:
        raise NotImplementedError

    def write_file(self, handle: WorkspaceHandle, relative_path: str, content: str | bytes) -> Path | str:
        raise NotImplementedError

    def export(
        self,
        handle: WorkspaceHandle,
        paths: Sequence[str] | None,
        destination: Path,
    ) -> list[ExportedArtifact]:
        raise NotImplementedError

    def reset(self, handle: WorkspaceHandle) -> dict[str, Any]:
        raise NotImplementedError

    def restore_pristine(self, handle: WorkspaceHandle) -> dict[str, Any]:
        raise NotImplementedError

    def cleanup(self, handle: WorkspaceHandle) -> None:
        if handle._shell is not None:
            handle._shell.close()
            handle._shell = None
        if handle.temp_root is not None and handle.temp_root.exists():
            _rmtree_force(handle.temp_root)


class LocalCopyProvider(WorkspaceProvider):
    """Copies a source directory into an isolated temporary folder after snapshotting it."""

    provider_kind = "local-copy"

    def create(
        self,
        unit_root: Path,
        *,
        snapshot_id: str,
        source_path: Path | None = None,
        force_snapshot: bool = False,
        reuse_snapshot: bool = False,
        **kwargs: Any,
    ) -> WorkspaceHandle:
        unit_root = unit_root.resolve()
        ensure_unit(unit_root)
        safe_snap = _validate_safe_id(snapshot_id, "snapshot ID")
        resolved_source: Path | None = None
        if source_path is not None:
            resolved_source = _resolve_unit_or_absolute_path(unit_root, str(source_path))
            if not resolved_source.exists():
                raise HarneloopError(f"Workspace source path does not exist: {resolved_source}")
            _reject_escaping_symlinks(resolved_source)
            manifest = record_pristine_snapshot(unit_root, resolved_source, snapshot_id=safe_snap, force=force_snapshot)
            files_dir, manifest = _verify_snapshot(unit_root, safe_snap)
        elif reuse_snapshot:
            files_dir, manifest = _verify_snapshot(unit_root, safe_snap)
        else:
            raise HarneloopError("`local-copy` provider requires `source_path` (or `reuse_snapshot=True` with an existing snapshot)")

        temp_root = Path(tempfile.mkdtemp(prefix=f"harneloop-ws-{safe_snap}-"))
        workspace_dir = temp_root / "workspace"
        try:
            _copy_source_to_workspace(files_dir, workspace_dir)
        except Exception:
            _rmtree_force(temp_root)
            raise

        return WorkspaceHandle(
            provider=self.provider_kind,
            unit_root=unit_root,
            snapshot_id=safe_snap,
            pristine_sha256=str(manifest["tree_sha256"]),
            workspace_path=workspace_dir,
            source_path=resolved_source,
            temp_root=temp_root,
        )

    def _ensure_shell(self, handle: WorkspaceHandle) -> PersistentShell:
        assert handle.workspace_path is not None
        if handle._shell is None:
            env = {**os.environ, "HARNELOOP_UNIT": str(handle.unit_root), "HARNELOOP_WORKSPACE": str(handle.workspace_path)}
            if os.name == "nt":
                argv = [os.environ.get("COMSPEC", "cmd.exe"), "/Q", "/K"]
                handle._shell = PersistentShell(argv, cwd=handle.workspace_path, env=env, windows_cmd=True)
            else:
                handle._shell = PersistentShell(["/bin/sh"], cwd=handle.workspace_path, env=env, windows_cmd=False)
        return handle._shell

    def exec(
        self,
        handle: WorkspaceHandle,
        command: str | list[str],
        *,
        timeout: float = DEFAULT_EXEC_TIMEOUT,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        persistent: bool = False,
    ) -> ExecResult:
        if handle.workspace_path is None or not handle.workspace_path.is_dir():
            raise HarneloopError("Workspace directory does not exist")
        if persistent:
            if not isinstance(command, str):
                raise HarneloopError("Persistent shell `exec` expects a command string")
            shell = self._ensure_shell(handle)
            return shell.run(command, timeout=timeout)

        run_cwd = handle.workspace_path
        if cwd is not None:
            rel_cwd = _validate_relative_target(cwd)
            candidate = (handle.workspace_path / rel_cwd).resolve()
            if not candidate.is_relative_to(handle.workspace_path.resolve()) or not candidate.is_dir():
                raise HarneloopError(f"Execution cwd escapes or does not exist inside workspace: {cwd}")
            run_cwd = candidate
        run_env = {
            **os.environ,
            **(dict(env) if env else {}),
            "HARNELOOP_UNIT": str(handle.unit_root),
            "HARNELOOP_WORKSPACE": str(handle.workspace_path),
        }
        return _run_direct_subprocess(command, cwd=run_cwd, env=run_env, timeout=timeout)

    def write_file(self, handle: WorkspaceHandle, relative_path: str, content: str | bytes) -> Path:
        if handle.workspace_path is None or not handle.workspace_path.is_dir():
            raise HarneloopError("Workspace directory does not exist")
        rel = _validate_relative_target(relative_path)
        ws_root = handle.workspace_path.resolve()
        target = (ws_root / rel).resolve()
        if not target.is_relative_to(ws_root):
            raise HarneloopError(f"File path escapes workspace: {relative_path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8", newline="\n")
        return target

    def export(
        self,
        handle: WorkspaceHandle,
        paths: Sequence[str] | None,
        destination: Path,
    ) -> list[ExportedArtifact]:
        if handle.workspace_path is None or not handle.workspace_path.is_dir():
            raise HarneloopError("Workspace directory does not exist")
        return _export_from_local_dir(handle.workspace_path, paths, destination)

    def reset(self, handle: WorkspaceHandle) -> dict[str, Any]:
        return self.restore_pristine(handle)

    def restore_pristine(self, handle: WorkspaceHandle) -> dict[str, Any]:
        if handle.workspace_path is None:
            raise HarneloopError("Workspace directory does not exist")
        if handle._shell is not None:
            handle._shell.close()
            handle._shell = None
        files_dir, manifest = _verify_snapshot(handle.unit_root, handle.snapshot_id)
        _clear_directory_contents(handle.workspace_path)
        _copy_tree_contents_into(files_dir, handle.workspace_path)
        restored_sha, _ = _hash_tree(handle.workspace_path)
        if restored_sha != str(manifest["tree_sha256"]):
            raise HarneloopError("Restored workspace tree hash did not match pristine snapshot")
        return {
            "provider": self.provider_kind,
            "snapshot_id": handle.snapshot_id,
            "tree_sha256": restored_sha,
        }


def is_docker_available(timeout: float = 15.0) -> tuple[bool, str]:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False, "docker executable not found on PATH"
    try:
        completed = subprocess.run(
            [docker_bin, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "docker daemon unavailable").strip()
        return False, detail
    return True, f"Docker {completed.stdout.strip()}"


def docker_image_available(image: str, timeout: float = 15.0) -> bool:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False
    try:
        completed = subprocess.run(
            [docker_bin, "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return completed.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _validate_docker_workdir(workdir: str) -> str:
    cleaned = workdir.strip()
    if not cleaned.startswith("/") or cleaned == "/":
        raise HarneloopError(f"Docker workdir must be a non-root absolute POSIX path: {workdir!r}")
    normalized = posixpath.normpath(cleaned)
    if normalized == "/" or ".." in normalized.split("/"):
        raise HarneloopError(f"Unsafe Docker workdir: {workdir!r}")
    return normalized


class DockerProvider(WorkspaceProvider):
    """Runs an isolated container from a declared image with workspace copied or mounted in."""

    provider_kind = "docker"

    def __init__(self, *, image: str | None = None, workdir: str = DEFAULT_DOCKER_WORKDIR, mount_mode: str = "copy") -> None:
        self.default_image = image
        self.default_workdir = workdir
        self.default_mount_mode = mount_mode

    def _docker_bin(self) -> str:
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise HarneloopError("Docker CLI is not installed or not on PATH")
        return docker_bin

    def _run_docker(self, args: list[str], *, timeout: float = DEFAULT_EXEC_TIMEOUT) -> subprocess.CompletedProcess[str]:
        docker_bin = self._docker_bin()
        try:
            completed = subprocess.run(
                [docker_bin, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise HarneloopError(f"Docker command timed out after {timeout}s: {' '.join(args[:3])}") from None
        except OSError as exc:
            raise HarneloopError(f"Docker command failed: {exc}") from None
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or f"exit code {completed.returncode}").strip()
            raise HarneloopError(f"Docker `{args[0]}` failed: {detail}")
        return completed

    def create(
        self,
        unit_root: Path,
        *,
        snapshot_id: str,
        source_path: Path | None = None,
        force_snapshot: bool = False,
        image: str | None = None,
        workdir: str | None = None,
        mount_mode: str | None = None,
        **kwargs: Any,
    ) -> WorkspaceHandle:
        unit_root = unit_root.resolve()
        ensure_unit(unit_root)
        safe_snap = _validate_safe_id(snapshot_id, "snapshot ID")
        selected_image = (image or self.default_image or "").strip()
        if not selected_image:
            raise HarneloopError("`docker` provider requires a declared container `image`")
        selected_workdir = _validate_docker_workdir(workdir or self.default_workdir or DEFAULT_DOCKER_WORKDIR)
        selected_mount = (mount_mode or self.default_mount_mode or "copy").strip()
        if selected_mount not in DOCKER_MOUNT_MODES:
            raise HarneloopError(f"Invalid Docker mount_mode `{selected_mount}`. Expected one of: {', '.join(DOCKER_MOUNT_MODES)}")
        if selected_mount == "mount" and source_path is None:
            raise HarneloopError("Docker `mount` mode requires a host `source_path`")

        available, detail = is_docker_available()
        if not available:
            raise HarneloopError(f"Docker is not available: {detail}")

        temp_root = Path(tempfile.mkdtemp(prefix=f"harneloop-docker-{safe_snap}-"))
        container_name = f"harneloop-{safe_snap.lower()}-{secrets.token_hex(4)}"
        container_id: str | None = None
        workspace_host_path: Path | None = None
        resolved_source: Path | None = None

        try:
            manifest: dict[str, Any] | None = None
            files_dir: Path | None = None
            if source_path is not None:
                resolved_source = _resolve_unit_or_absolute_path(unit_root, str(source_path))
                if not resolved_source.exists():
                    raise HarneloopError(f"Workspace source path does not exist: {resolved_source}")
                _reject_escaping_symlinks(resolved_source)
                record_pristine_snapshot(unit_root, resolved_source, snapshot_id=safe_snap, force=force_snapshot)
                files_dir, manifest = _verify_snapshot(unit_root, safe_snap)

            run_args = [
                "run",
                "-d",
                "--name",
                container_name,
                "--label",
                "harneloop.managed=true",
                "--label",
                f"harneloop.snapshot={safe_snap}",
                "--workdir",
                selected_workdir,
            ]
            if selected_mount == "mount":
                assert files_dir is not None
                workspace_host_path = temp_root / "workspace"
                _copy_source_to_workspace(files_dir, workspace_host_path)
                run_args.extend(["-v", f"{workspace_host_path.resolve()}:{selected_workdir}"])

            run_args.extend([selected_image, "sh", "-c", "trap 'exit 0' TERM INT; while :; do sleep 60; done"])
            completed = self._run_docker(run_args, timeout=60.0)
            container_id = completed.stdout.strip()
            if not container_id:
                raise HarneloopError("Docker did not return a container ID")

            image_id = self._run_docker(
                ["inspect", "--format", "{{.Image}}", container_id], timeout=30.0
            ).stdout.strip()
            if not image_id.startswith("sha256:"):
                raise HarneloopError("Docker did not return the original image ID")
            self._run_docker(["exec", container_id, "mkdir", "-p", selected_workdir], timeout=30.0)

            if selected_mount == "copy":
                if files_dir is not None:
                    self._copy_host_dir_into_container(files_dir, container_id, selected_workdir)
                else:
                    staging = temp_root / "initial-from-image"
                    staging.mkdir(parents=True, exist_ok=True)
                    self._run_docker(["cp", f"{container_id}:{selected_workdir}/.", str(staging)], timeout=60.0)
                    record_pristine_snapshot(unit_root, staging, snapshot_id=safe_snap, force=force_snapshot)
                    _, manifest = _verify_snapshot(unit_root, safe_snap)

            assert manifest is not None
            return WorkspaceHandle(
                provider=self.provider_kind,
                unit_root=unit_root,
                snapshot_id=safe_snap,
                pristine_sha256=str(manifest["tree_sha256"]),
                workspace_path=workspace_host_path,
                source_path=resolved_source,
                container_id=container_id,
                container_name=container_name,
                container_workdir=selected_workdir,
                image=selected_image,
                image_id=image_id,
                mount_mode=selected_mount,
                temp_root=temp_root,
            )
        except Exception:
            if container_id:
                subprocess.run([self._docker_bin(), "rm", "-f", container_id], capture_output=True, check=False)
            elif container_name:
                subprocess.run([self._docker_bin(), "rm", "-f", container_name], capture_output=True, check=False)
            _rmtree_force(temp_root)
            raise

    def _copy_host_dir_into_container(self, host_dir: Path, container_id: str, workdir: str) -> None:
        # Stage a writable copy so copied files inside the container are writable by target agents.
        stage = Path(tempfile.mkdtemp(prefix="harneloop-docker-stage-"))
        try:
            payload = stage / "files"
            _copy_source_to_workspace(host_dir, payload)
            if any(payload.iterdir()):
                self._run_docker(["cp", f"{payload}/.", f"{container_id}:{workdir}/"], timeout=60.0)
        finally:
            _rmtree_force(stage)

    def _ensure_shell(self, handle: WorkspaceHandle) -> PersistentShell:
        assert handle.container_id and handle.container_workdir
        if handle._shell is None:
            docker_bin = self._docker_bin()
            argv = [docker_bin, "exec", "-i", "-w", handle.container_workdir, handle.container_id, "sh"]
            handle._shell = PersistentShell(argv, cwd=None, env=None, windows_cmd=False)
        return handle._shell

    def exec(
        self,
        handle: WorkspaceHandle,
        command: str | list[str],
        *,
        timeout: float = DEFAULT_EXEC_TIMEOUT,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        persistent: bool = False,
    ) -> ExecResult:
        if not handle.container_id or not handle.container_workdir:
            raise HarneloopError("Docker workspace handle has no active container")
        if persistent:
            if not isinstance(command, str):
                raise HarneloopError("Persistent Docker shell `exec` expects a command string")
            return self._ensure_shell(handle).run(command, timeout=timeout)

        exec_workdir = handle.container_workdir
        if cwd is not None:
            rel_cwd = _validate_relative_target(cwd)
            exec_workdir = posixpath.normpath(posixpath.join(handle.container_workdir, rel_cwd))
            if not (exec_workdir == handle.container_workdir or exec_workdir.startswith(handle.container_workdir + "/")):
                raise HarneloopError(f"Execution cwd escapes container workdir: {cwd}")

        argv = [self._docker_bin(), "exec", "-w", exec_workdir]
        for key, value in (env or {}).items():
            argv.extend(["-e", f"{key}={value}"])
        argv.append(handle.container_id)
        if isinstance(command, list):
            argv.extend(command)
        else:
            argv.extend(["sh", "-c", command])
        return _run_direct_subprocess(argv, cwd=None, env=dict(os.environ), timeout=timeout)

    def write_file(self, handle: WorkspaceHandle, relative_path: str, content: str | bytes) -> str:
        if not handle.container_id or not handle.container_workdir:
            raise HarneloopError("Docker workspace handle has no active container")
        rel = _validate_relative_target(relative_path)
        if handle.mount_mode == "mount" and handle.workspace_path is not None:
            ws_root = handle.workspace_path.resolve()
            target = (ws_root / rel).resolve()
            if not target.is_relative_to(ws_root):
                raise HarneloopError(f"File path escapes workspace: {relative_path}")
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8", newline="\n")
            return posixpath.join(handle.container_workdir, rel)

        target_posix = posixpath.normpath(posixpath.join(handle.container_workdir, rel))
        if not target_posix.startswith(handle.container_workdir + "/"):
            raise HarneloopError(f"File path escapes container workdir: {relative_path}")
        parent_posix = posixpath.dirname(target_posix)
        # Guard against in-container symlink traversal or writing over an existing directory.
        self._run_docker(
            [
                "exec",
                handle.container_id,
                "sh",
                "-c",
                (
                    'base="$1"; rel="$2"; cur="$base"; '
                    'IFS=/; for part in $rel; do '
                    '  [ -z "$part" ] && continue; '
                    '  cur="$cur/$part"; '
                    '  if [ -L "$cur" ]; then echo "symlink escape: $cur" >&2; exit 41; fi; '
                    'done; '
                    'if [ -d "$cur" ]; then echo "target is a directory: $cur" >&2; exit 42; fi; '
                    'mkdir -p "$(dirname "$cur")"'
                ),
                "_",
                handle.container_workdir,
                rel,
            ],
            timeout=30.0,
        )

        stage = Path(tempfile.mkdtemp(prefix="harneloop-docker-write-"))
        try:
            temp_file = stage / Path(rel).name
            if isinstance(content, bytes):
                temp_file.write_bytes(content)
            else:
                temp_file.write_text(content, encoding="utf-8", newline="\n")
            self._run_docker(["cp", str(temp_file), f"{handle.container_id}:{target_posix}"], timeout=30.0)
        finally:
            _rmtree_force(stage)
        return target_posix

    def export(
        self,
        handle: WorkspaceHandle,
        paths: Sequence[str] | None,
        destination: Path,
    ) -> list[ExportedArtifact]:
        if not handle.container_id or not handle.container_workdir:
            raise HarneloopError("Docker workspace handle has no active container")
        if handle.mount_mode == "mount" and handle.workspace_path is not None:
            return _export_from_local_dir(handle.workspace_path, paths, destination)

        stage = Path(tempfile.mkdtemp(prefix="harneloop-docker-export-"))
        try:
            staged_ws = stage / "workspace"
            staged_ws.mkdir(parents=True, exist_ok=True)
            self._run_docker(["cp", f"{handle.container_id}:{handle.container_workdir}/.", str(staged_ws)], timeout=60.0)
            return _export_from_local_dir(staged_ws, paths, destination)
        finally:
            _rmtree_force(stage)

    def reset(self, handle: WorkspaceHandle) -> dict[str, Any]:
        return self.restore_pristine(handle)

    def restore_pristine(self, handle: WorkspaceHandle) -> dict[str, Any]:
        if not handle.container_id or not handle.container_workdir:
            raise HarneloopError("Docker workspace handle has no active container")
        if handle._shell is not None:
            handle._shell.close()
            handle._shell = None
        files_dir, manifest = _verify_snapshot(handle.unit_root, handle.snapshot_id)

        if handle.mount_mode == "mount" and handle.workspace_path is not None:
            _clear_directory_contents(handle.workspace_path)
            _copy_tree_contents_into(files_dir, handle.workspace_path)
            restored_sha, _ = _hash_tree(handle.workspace_path)
            if restored_sha != str(manifest["tree_sha256"]):
                raise HarneloopError("Restored mounted Docker workspace did not match pristine snapshot")
            return {"provider": self.provider_kind, "snapshot_id": handle.snapshot_id, "tree_sha256": restored_sha}

        # Clear contents inside workdir without deleting workdir itself.
        self._run_docker(
            [
                "exec",
                handle.container_id,
                "sh",
                "-c",
                'find "$1" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +',
                "_",
                handle.container_workdir,
            ],
            timeout=60.0,
        )
        self._copy_host_dir_into_container(files_dir, handle.container_id, handle.container_workdir)

        verify_stage = Path(tempfile.mkdtemp(prefix="harneloop-docker-verify-"))
        try:
            staged = verify_stage / "files"
            staged.mkdir(parents=True, exist_ok=True)
            self._run_docker(["cp", f"{handle.container_id}:{handle.container_workdir}/.", str(staged)], timeout=60.0)
            restored_sha, _ = _hash_tree(staged)
            if restored_sha != str(manifest["tree_sha256"]):
                raise HarneloopError("Restored Docker workspace tree hash did not match pristine snapshot")
        finally:
            _rmtree_force(verify_stage)
        return {"provider": self.provider_kind, "snapshot_id": handle.snapshot_id, "tree_sha256": restored_sha}

    def cleanup(self, handle: WorkspaceHandle) -> None:
        if handle._shell is not None:
            handle._shell.close()
            handle._shell = None
        if handle.container_id:
            docker_bin = shutil.which("docker")
            if docker_bin:
                subprocess.run([docker_bin, "rm", "-f", handle.container_id], capture_output=True, timeout=30, check=False)
            handle.container_id = None
        if handle.temp_root is not None and handle.temp_root.exists():
            _rmtree_force(handle.temp_root)


class CommandProvider(WorkspaceProvider):
    """User-supplied workspace scripts mapped through `environment/contract.yaml`."""

    provider_kind = "command"

    def __init__(
        self,
        *,
        commands: Mapping[str, str | list[str]] | None = None,
        source_path: str | Path | None = None,
        default_export_paths: Sequence[str] | None = None,
    ) -> None:
        self.commands = dict(commands or {})
        self.default_source_path = str(source_path) if source_path is not None else None
        self.default_export_paths = list(default_export_paths or [])

    @classmethod
    def from_unit(cls, unit_root: Path) -> "CommandProvider":
        contract = read_environment_contract(unit_root)
        ws_cfg = contract.get("workspace_provider")
        if not isinstance(ws_cfg, Mapping):
            ws_cfg = {}
        commands = ws_cfg.get("commands")
        if commands is not None and not isinstance(commands, Mapping):
            raise HarneloopError("`environment/contract.yaml` `workspace_provider.commands` must be a mapping")
        export_paths = list(ws_cfg.get("export_paths") or [])
        if not export_paths and contract.get("artifact_path"):
            export_paths = [str(contract["artifact_path"])]
        return cls(
            commands=commands or {},
            source_path=ws_cfg.get("source_path"),
            default_export_paths=export_paths,
        )

    def _base_env(self, unit_root: Path, workspace_dir: Path, *, source_path: Path | None = None, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        env = {
            **os.environ,
            "HARNELOOP_UNIT": str(unit_root),
            "HARNELOOP_WORKSPACE": str(workspace_dir),
        }
        if source_path is not None:
            env["HARNELOOP_SOURCE"] = str(source_path)
        if extra:
            env.update(extra)
        return env

    def create(
        self,
        unit_root: Path,
        *,
        snapshot_id: str,
        source_path: Path | None = None,
        force_snapshot: bool = False,
        **kwargs: Any,
    ) -> WorkspaceHandle:
        unit_root = unit_root.resolve()
        ensure_unit(unit_root)
        safe_snap = _validate_safe_id(snapshot_id, "snapshot ID")
        raw_source = source_path if source_path is not None else self.default_source_path
        resolved_source = _resolve_unit_or_absolute_path(unit_root, str(raw_source)) if raw_source else None
        if resolved_source is not None and not resolved_source.exists():
            raise HarneloopError(f"Workspace source path does not exist: {resolved_source}")

        create_cmd = self.commands.get("create")
        if create_cmd is None and resolved_source is None:
            raise HarneloopError(
                "`command` provider needs either `workspace_provider.commands.create` in `environment/contract.yaml` "
                "or a `source_path`"
            )

        temp_root = Path(tempfile.mkdtemp(prefix=f"harneloop-cmdws-{safe_snap}-"))
        workspace_dir = temp_root / "workspace"
        workspace_dir.mkdir(parents=True, exist_ok=True)
        try:
            if create_cmd is not None:
                env = self._base_env(unit_root, workspace_dir, source_path=resolved_source, extra={"HARNELOOP_SNAPSHOT_ID": safe_snap})
                res = _run_direct_subprocess(create_cmd, cwd=workspace_dir, env=env, timeout=DEFAULT_EXEC_TIMEOUT)
                if res.timed_out or res.error or res.exit_code != 0:
                    detail = res.error or res.stderr.strip() or f"exit code {res.exit_code}"
                    raise HarneloopError(f"Command workspace provider `create` failed: {detail}")
                record_pristine_snapshot(unit_root, workspace_dir, snapshot_id=safe_snap, force=force_snapshot)
                _, manifest = _verify_snapshot(unit_root, safe_snap)
            else:
                assert resolved_source is not None
                record_pristine_snapshot(unit_root, resolved_source, snapshot_id=safe_snap, force=force_snapshot)
                files_dir, manifest = _verify_snapshot(unit_root, safe_snap)
                _copy_tree_contents_into(files_dir, workspace_dir)
        except Exception:
            _rmtree_force(temp_root)
            raise

        return WorkspaceHandle(
            provider=self.provider_kind,
            unit_root=unit_root,
            snapshot_id=safe_snap,
            pristine_sha256=str(manifest["tree_sha256"]),
            workspace_path=workspace_dir,
            source_path=resolved_source,
            temp_root=temp_root,
        )

    def exec(
        self,
        handle: WorkspaceHandle,
        command: str | list[str],
        *,
        timeout: float = DEFAULT_EXEC_TIMEOUT,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        persistent: bool = False,
    ) -> ExecResult:
        if handle.workspace_path is None or not handle.workspace_path.is_dir():
            raise HarneloopError("Workspace directory does not exist")
        exec_hook = self.commands.get("exec")
        if exec_hook is not None and not persistent:
            extra = {
                **(dict(env) if env else {}),
                "HARNELOOP_EXEC_COMMAND_JSON": json.dumps(command),
                "HARNELOOP_EXEC_COMMAND": command if isinstance(command, str) else " ".join(command),
            }
            if cwd is not None:
                extra["HARNELOOP_EXEC_CWD"] = _validate_relative_target(cwd)
            run_env = self._base_env(handle.unit_root, handle.workspace_path, source_path=handle.source_path, extra=extra)
            return _run_direct_subprocess(exec_hook, cwd=handle.workspace_path, env=run_env, timeout=timeout)

        # Delegate local execution cleanly to LocalCopyProvider logic.
        return LocalCopyProvider().exec(handle, command, timeout=timeout, env=env, cwd=cwd, persistent=persistent)

    def write_file(self, handle: WorkspaceHandle, relative_path: str, content: str | bytes) -> Path:
        return LocalCopyProvider().write_file(handle, relative_path, content)

    def export(
        self,
        handle: WorkspaceHandle,
        paths: Sequence[str] | None,
        destination: Path,
    ) -> list[ExportedArtifact]:
        if handle.workspace_path is None or not handle.workspace_path.is_dir():
            raise HarneloopError("Workspace directory does not exist")
        effective_paths = list(paths) if paths else list(self.default_export_paths)
        export_hook = self.commands.get("export")
        if export_hook is not None:
            destination = destination.resolve()
            destination.mkdir(parents=True, exist_ok=True)
            env = self._base_env(
                handle.unit_root,
                handle.workspace_path,
                source_path=handle.source_path,
                extra={
                    "HARNELOOP_EXPORT_DIR": str(destination),
                    "HARNELOOP_EXPORT_PATHS": json.dumps(effective_paths),
                },
            )
            res = _run_direct_subprocess(export_hook, cwd=handle.workspace_path, env=env, timeout=DEFAULT_EXEC_TIMEOUT)
            if res.timed_out or res.error or res.exit_code != 0:
                detail = res.error or res.stderr.strip() or f"exit code {res.exit_code}"
                raise HarneloopError(f"Command workspace provider `export` failed: {detail}")
            artifacts: list[ExportedArtifact] = []
            for item in sorted(destination.rglob("*"), key=lambda p: p.relative_to(destination).as_posix()):
                if item.is_file():
                    artifacts.append(
                        ExportedArtifact(
                            relative_path=item.relative_to(destination).as_posix(),
                            exported_path=item,
                            sha256=hash_file(item),
                            size=item.stat().st_size,
                        )
                    )
            return artifacts
        return _export_from_local_dir(handle.workspace_path, effective_paths or None, destination)

    def reset(self, handle: WorkspaceHandle) -> dict[str, Any]:
        if handle.workspace_path is None:
            raise HarneloopError("Workspace directory does not exist")
        if handle._shell is not None:
            handle._shell.close()
            handle._shell = None
        reset_hook = self.commands.get("reset")
        if reset_hook is not None:
            files_dir, manifest = _verify_snapshot(handle.unit_root, handle.snapshot_id)
            env = self._base_env(
                handle.unit_root,
                handle.workspace_path,
                source_path=handle.source_path,
                extra={"HARNELOOP_PRISTINE_DIR": str(files_dir)},
            )
            res = _run_direct_subprocess(reset_hook, cwd=handle.workspace_path, env=env, timeout=DEFAULT_EXEC_TIMEOUT)
            if res.timed_out or res.error or res.exit_code != 0:
                detail = res.error or res.stderr.strip() or f"exit code {res.exit_code}"
                raise HarneloopError(f"Command workspace provider `reset` failed: {detail}")
            _make_tree_writable(handle.workspace_path)
            sha, _ = _hash_tree(handle.workspace_path)
            if sha != str(manifest["tree_sha256"]):
                raise HarneloopError("Command workspace provider `reset` did not restore pristine snapshot state")
            return {"provider": self.provider_kind, "snapshot_id": handle.snapshot_id, "tree_sha256": sha}
        return self.restore_pristine(handle)

    def restore_pristine(self, handle: WorkspaceHandle) -> dict[str, Any]:
        if handle.workspace_path is None:
            raise HarneloopError("Workspace directory does not exist")
        if handle._shell is not None:
            handle._shell.close()
            handle._shell = None
        files_dir, manifest = _verify_snapshot(handle.unit_root, handle.snapshot_id)
        restore_hook = self.commands.get("restore_pristine")
        if restore_hook is not None:
            env = self._base_env(
                handle.unit_root,
                handle.workspace_path,
                source_path=handle.source_path,
                extra={"HARNELOOP_PRISTINE_DIR": str(files_dir)},
            )
            res = _run_direct_subprocess(restore_hook, cwd=handle.workspace_path, env=env, timeout=DEFAULT_EXEC_TIMEOUT)
            if res.timed_out or res.error or res.exit_code != 0:
                detail = res.error or res.stderr.strip() or f"exit code {res.exit_code}"
                raise HarneloopError(f"Command workspace provider `restore_pristine` failed: {detail}")
            _make_tree_writable(handle.workspace_path)
        else:
            _clear_directory_contents(handle.workspace_path)
            _copy_tree_contents_into(files_dir, handle.workspace_path)
        restored_sha, _ = _hash_tree(handle.workspace_path)
        if restored_sha != str(manifest["tree_sha256"]):
            raise HarneloopError("Restored command workspace tree hash did not match pristine snapshot")
        return {"provider": self.provider_kind, "snapshot_id": handle.snapshot_id, "tree_sha256": restored_sha}

    def cleanup(self, handle: WorkspaceHandle) -> None:
        cleanup_hook = self.commands.get("cleanup")
        if cleanup_hook is not None and handle.workspace_path is not None and handle.workspace_path.exists():
            env = self._base_env(handle.unit_root, handle.workspace_path, source_path=handle.source_path)
            _run_direct_subprocess(cleanup_hook, cwd=handle.workspace_path, env=env, timeout=DEFAULT_EXEC_TIMEOUT)
        super().cleanup(handle)


def build_provider(
    unit_root: Path,
    kind: str | None = None,
    *,
    config: Mapping[str, Any] | None = None,
) -> tuple[WorkspaceProvider, dict[str, Any]]:
    """Resolve provider instance and effective configuration from overrides and `environment/contract.yaml`."""
    unit_root = unit_root.resolve()
    env_ws: dict[str, Any] = {}
    env_artifact_path: str | None = None
    if contract_path(unit_root).is_file():
        contract = read_environment_contract(unit_root)
        raw_ws = contract.get("workspace_provider")
        if isinstance(raw_ws, Mapping):
            env_ws = dict(raw_ws)
        if contract.get("artifact_path"):
            env_artifact_path = str(contract["artifact_path"])

    merged = dict(env_ws)
    for key, value in (config or {}).items():
        if value is not None:
            merged[key] = value

    selected_kind = kind or str(merged.get("kind") or "local-copy")
    if selected_kind not in WORKSPACE_PROVIDERS:
        raise HarneloopError(
            f"Unknown workspace provider `{selected_kind}`. Expected one of: {', '.join(WORKSPACE_PROVIDERS)}"
        )

    export_paths = list(merged.get("export_paths") or [])
    if not export_paths and env_artifact_path:
        export_paths = [env_artifact_path]
    merged["kind"] = selected_kind
    merged["export_paths"] = export_paths

    if selected_kind == "local-copy":
        return LocalCopyProvider(), merged
    if selected_kind == "docker":
        return (
            DockerProvider(
                image=merged.get("image"),
                workdir=str(merged.get("workdir") or DEFAULT_DOCKER_WORKDIR),
                mount_mode=str(merged.get("mount_mode") or "copy"),
            ),
            merged,
        )
    return (
        CommandProvider(
            commands=merged.get("commands") if isinstance(merged.get("commands"), Mapping) else {},
            source_path=merged.get("source_path"),
            default_export_paths=export_paths,
        ),
        merged,
    )
