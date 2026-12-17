"""Shared execution of control checks and generated probes.

A Docker trial never falls back to running a declared command on the operator's
machine. The only host executable used by that branch is the Docker client.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

from .errors import HarneloopError


CONTAINER_WORKSPACE = "/harneloop-check/workspace"
CONTAINER_PROBES = "/harneloop-check/probes"
_CONTAINER_CANDIDATE = "/harneloop-check/candidate"
ProcessResult = tuple[int | None, str, str, bool, float, str | None]


def workspace_image(workspace: Mapping[str, Any], *, provider: str | None = None) -> str | None:
    """Choose from trusted workspace metadata, never a writer or target response."""
    if provider != "docker" and workspace.get("provider") != "docker":
        return None
    image = workspace.get("image_id") or workspace.get("image")
    if not isinstance(image, str) or not image or image.startswith("-") or any(c.isspace() for c in image):
        raise HarneloopError("A Docker check needs the original trial image; refusing host execution")
    return image


def check_mode(image: str | None) -> str:
    return "docker" if image is not None else "host"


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


def run_check_process(
    command: str | list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    docker_image: str | None,
    stop_request_path: Path | None = None,
    probe_dir: Path | None = None,
) -> ProcessResult:
    """Execute in a fresh copy. Include container setup in the check's time budget."""
    if docker_image is None:
        return _run_subprocess(
            command, shell=isinstance(command, str), cwd=cwd, env=env,
            timeout=timeout, stop_request_path=stop_request_path,
        )

    image = workspace_image({"image": docker_image}, provider="docker")
    assert image is not None
    docker = shutil.which("docker")
    if not docker:
        return None, "", "", False, 0.0, "Docker client unavailable"
    name = "harneloop-check-" + uuid.uuid4().hex
    start = time.monotonic()
    # Only the local Docker CLI receives the operator's Docker context. No host
    # environment, source directory, engine socket or host mounts enter the image.
    client_env = {key: value for key, value in os.environ.items() if key.upper() in {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
        "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOME", "XDG_RUNTIME_DIR", "DOCKER_CONTEXT",
        "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
    }}

    def elapsed() -> float:
        return round(time.monotonic() - start, 4)

    def invoke(*args: str) -> ProcessResult:
        remaining = timeout - elapsed()
        if stop_request_path is not None and stop_request_path.exists():
            return None, "", "", False, elapsed(), "operator_stopped"
        if remaining <= 0:
            return None, "", "", True, elapsed(), "timed out during Docker setup"
        return _run_subprocess(
            [docker, *args], shell=False, cwd=cwd, env=client_env,
            timeout=remaining, stop_request_path=stop_request_path,
        )

    argv = ["sh", "-c", command] if isinstance(command, str) else command
    if not argv or not argv[0]:
        return None, "", "", False, elapsed(), "Empty check command"
    # No profile currently grants networking to checks. The target's own container
    # is never reused; a submission and its pristine control cannot affect each other.
    create = [
        "create", "--pull=never", "--network=none", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=128",
        "--name", name, "--label", "harneloop.managed=true",
        "--workdir", CONTAINER_WORKSPACE, "--env", f"HARNELOOP_WORKSPACE={CONTAINER_WORKSPACE}",
    ]
    copies = [(str(cwd) + os.sep + ".", CONTAINER_WORKSPACE)]
    if probe_dir is not None:
        copies.append((str(probe_dir), CONTAINER_PROBES))
    elif env.get("HARNELOOP_CANDIDATE_DIR"):
        copies.append((env["HARNELOOP_CANDIDATE_DIR"], _CONTAINER_CANDIDATE))
        create.extend(["--env", f"HARNELOOP_CANDIDATE_DIR={_CONTAINER_CANDIDATE}"])
    create.extend(["--entrypoint", argv[0], image, *argv[1:]])

    def failure(reason: str, timed_out: bool = False) -> ProcessResult:
        return None, "", "", timed_out, elapsed(), reason

    def run_container() -> ProcessResult:
        for step in (create, *(["cp", source, f"{name}:{target}"] for source, target in copies)):
            code, _, _, timed_out, _, error = invoke(*step)
            if code != 0 or error:
                return failure(error or f"Docker {step[0]} failed (exit {code})", timed_out)
        code, stdout, stderr, timed_out, _, error = invoke("start", "-a", name)
        if error or code is None:
            return failure(error or "Docker start failed", timed_out)
        # A daemon error, missing process, or resource kill is NOT a clean
        # rejection of a negative control. Check actual process state, not just
        # the Docker client's exit status.
        inspect_code, state_json, _, timed_out, _, error = invoke("inspect", "-f", "{{json .State}}", name)
        if inspect_code != 0 or error:
            return failure(error or "Docker state unavailable", timed_out)
        try:
            state = json.loads(state_json)
        except ValueError:
            return failure("Docker returned invalid state")
        if (state.get("Status") != "exited" or state.get("Error") or state.get("OOMKilled")
                or state.get("ExitCode") != code):
            return failure("Container did not exit cleanly")
        return code, stdout, stderr, False, elapsed(), None

    try:
        outcome = run_container()
    finally:
        # Even cancellation/timeout can leave a created or running container.
        # This command targets only the unique name allocated by this invocation.
        removed = False
        try:
            cleanup = subprocess.run(
                [docker, "rm", "-f", "-v", name], env=client_env, cwd=cwd,
                stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False,
            )
            removed = cleanup.returncode == 0
            if not removed:
                # A cancelled or failed create may never have allocated a container.
                existing = subprocess.run(
                    [docker, "ps", "-aq", "--filter", f"name=^/{name}$"], env=client_env, cwd=cwd,
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False,
                )
                removed = existing.returncode == 0 and not existing.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not removed:
        message = f"Unconfirmed Docker cleanup for {name}"
        return None, "", message, outcome[3], elapsed(), outcome[5] or message
    return outcome
