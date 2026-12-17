from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harneloop.criteria import add_criterion
from harneloop.errors import HarneloopError
from harneloop.intake import acknowledge_intake
from harneloop.profiles import add_profile
from harneloop.providers import DockerProvider, WorkspaceHandle, docker_image_available, is_docker_available
from harneloop.trials import run_trial, trial_path
from harneloop.unit import init_unit
from harneloop.yamlio import read_yaml


_UNPATCHED_IS_DOCKER_AVAILABLE = is_docker_available


def _is_docker_available_long_timeout() -> tuple[bool, str]:
    return _UNPATCHED_IS_DOCKER_AVAILABLE(timeout=15.0)


def _tree_fingerprint(root: Path) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entries.append((rel, f"file:{digest}"))
        elif path.is_dir():
            entries.append((rel, "dir"))
    return entries


def _docker_inspect_returncode(container_id: str) -> int:
    docker_bin = shutil.which("docker") or "docker"
    completed = subprocess.run(
        [docker_bin, "inspect", container_id],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    return completed.returncode


_IMAGE_CANDIDATES = ("busybox:latest", "debian:bookworm-slim", "alpine:latest")
_LOCAL_TEST_IMAGE: str | None = None


def _require_or_skip(reason: str) -> None:
    if os.environ.get("HARNELOOP_REQUIRE_DOCKER") == "1":
        raise AssertionError(f"HARNELOOP_REQUIRE_DOCKER=1: {reason}")
    raise unittest.SkipTest(reason)


class DockerProviderTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "harneloop-home"
        env_patch = patch.dict(os.environ, {"HARNELOOP_HOME": str(self.home)})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.unit = init_unit(self.root / "unit", "docker-test-unit", "Docker Test Unit")
        acknowledge_intake(self.unit, basis="user_delegated", note="Docker provider test setup.")

    def make_workspace(self, name: str, files: dict[str, str]) -> Path:
        workspace = self.root / name
        workspace.mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            target = workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        return workspace

    def make_script(self, rel_path: str, body: str) -> Path:
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8", newline="\n")
        return path


class DockerAvailabilityOfflineTests(DockerProviderTestCase):
    def test_is_docker_available_returns_false_without_docker_binary(self) -> None:
        with patch("harneloop.providers.shutil.which", return_value=None):
            available, detail = is_docker_available()
        self.assertFalse(available)
        self.assertIn("not found", detail)

    def test_is_docker_available_returns_false_when_docker_info_fails(self) -> None:
        completed = subprocess.CompletedProcess(
            ["docker", "info"],
            1,
            stdout="",
            stderr="daemon unavailable",
        )
        with (
            patch("harneloop.providers.shutil.which", return_value="docker"),
            patch("harneloop.providers.subprocess.run", return_value=completed),
        ):
            available, detail = is_docker_available()
        self.assertFalse(available)
        self.assertIn("daemon unavailable", detail)

    def test_is_docker_available_returns_false_when_docker_info_raises(self) -> None:
        with (
            patch("harneloop.providers.shutil.which", return_value="docker"),
            patch("harneloop.providers.subprocess.run", side_effect=OSError("cannot execute")),
        ):
            available, detail = is_docker_available()
        self.assertFalse(available)
        self.assertIn("cannot execute", detail)

    def test_docker_provider_rejects_invalid_configuration_before_contacting_docker(self) -> None:
        with self.assertRaisesRegex(HarneloopError, "image"):
            DockerProvider().create(self.unit, snapshot_id="missing-image")

        for bad_workdir in ("/", "workspace"):
            with self.subTest(workdir=bad_workdir):
                provider = DockerProvider(image="busybox:latest", workdir=bad_workdir)
                with self.assertRaisesRegex(HarneloopError, "non-root absolute"):
                    provider.create(self.unit, snapshot_id=f"bad-workdir-{bad_workdir.strip('/').replace('/', '-') or 'root'}")

        provider = DockerProvider(image="busybox:latest", mount_mode="sideways")
        with self.assertRaisesRegex(HarneloopError, "Invalid Docker mount_mode"):
            provider.create(self.unit, snapshot_id="bad-mount-mode")

        provider = DockerProvider(image="busybox:latest", mount_mode="mount")
        with self.assertRaisesRegex(HarneloopError, "requires a host `source_path`"):
            provider.create(self.unit, snapshot_id="mount-without-source")

    def test_docker_provider_create_raises_cleanly_when_docker_is_unavailable(self) -> None:
        provider = DockerProvider(image="busybox:latest")
        with patch("harneloop.providers.is_docker_available", return_value=(False, "daemon unavailable")):
            with self.assertRaisesRegex(HarneloopError, "Docker is not available: daemon unavailable"):
                provider.create(self.unit, snapshot_id="docker-unavailable")


    def test_opt_in_turns_skipped_live_suite_into_failure(self) -> None:
        with patch.dict(os.environ, {"HARNELOOP_REQUIRE_DOCKER": "0"}):
            with self.assertRaises(unittest.SkipTest):
                _require_or_skip("no image")
        with patch.dict(os.environ, {"HARNELOOP_REQUIRE_DOCKER": "1"}):
            with self.assertRaisesRegex(AssertionError, "no image"):
                _require_or_skip("no image")


class LiveDockerProviderTests(DockerProviderTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        global _LOCAL_TEST_IMAGE
        available, detail = is_docker_available(timeout=20.0)
        if not available:
            available, detail = is_docker_available(timeout=20.0)
        if not available:
            _require_or_skip(f"Docker unavailable: {detail}")
        _LOCAL_TEST_IMAGE = next(
            (image for image in _IMAGE_CANDIDATES if docker_image_available(image, timeout=15.0)), None
        )
        if _LOCAL_TEST_IMAGE is None:
            _require_or_skip(f"No local image available from {_IMAGE_CANDIDATES}")

    def create_handle(
        self,
        *,
        snapshot_id: str,
        source_path: Path | None,
        mount_mode: str = "copy",
        workdir: str = "/workspace",
    ) -> tuple[DockerProvider, WorkspaceHandle]:
        provider = DockerProvider(image=_LOCAL_TEST_IMAGE, workdir=workdir, mount_mode=mount_mode)
        with patch("harneloop.providers.is_docker_available", _is_docker_available_long_timeout):
            handle = provider.create(
                self.unit,
                snapshot_id=snapshot_id,
                source_path=source_path,
                force_snapshot=True,
            )
        self.addCleanup(provider.cleanup, handle)
        return provider, handle

    def test_disposable_gate_runs_both_controls_in_the_declared_image(self) -> None:
        from harneloop.criteria import record_pristine_snapshot
        from harneloop.gate import evaluate_target_check_plan

        original = self.make_workspace("original", {"value.txt": "no\n"})
        submission = self.make_workspace("submission", {"value.txt": "yes\n"})
        record_pristine_snapshot(self.unit, original, "pristine")
        handle = WorkspaceHandle("docker", self.unit, "pristine", "test",
                                 workspace_path=submission, image=_LOCAL_TEST_IMAGE)
        report, interrupted = evaluate_target_check_plan(
            unit_root=self.unit, provider=DockerProvider(image=_LOCAL_TEST_IMAGE), workspace=handle,
            stop_record={"criteria": [{"id": "match", "claimed_status": "met",
                                       "checks": ["test -f /.dockerenv && grep -qx yes value.txt"]}]},
            public_criteria=[{"id": "match", "kind": "computed", "statement": "Match"}],
            gate_config={}, candidate_dir=None, base_env=None, wall_deadline=None,
            stop_request_path=self.root / "stop",
        )
        self.assertIsNone(interrupted)
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["execution_mode"], "docker")
        self.assertEqual(report["checks"][0]["pristine"]["execution_mode"], "docker")
        self.assertEqual(report["checks"][0]["submission"]["execution_mode"], "docker")

    def test_disposable_probe_receives_only_copies_and_is_networkless(self) -> None:
        from harneloop.probes import execute_probe_process

        subject = self.make_workspace("subject", {"value.txt": "yes\n"})
        runner = self.make_workspace("writer", {
            "observe sample.sh": (
                'test -f /.dockerenv && test ! -e /sys/class/net/eth0 || exit 2\n'
                'test -f "$1/value.txt" && echo changed > "$1/value.txt" || exit 3\n'
                'echo \'{"id":"one","status":"pass","observed":{"isolated":true}}\'\n'
            )
        })
        result = execute_probe_process(
            runner, subject, "one", docker_image=_LOCAL_TEST_IMAGE,
            probe_runner=["sh", "{probe_dir}/observe sample.sh", "{subject_dir}"],
        )
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(result["execution_mode"], "docker")
        self.assertTrue(result["observed"]["isolated"])
        self.assertEqual((subject / "value.txt").read_text(encoding="utf-8"), "yes\n")

    def test_copy_create_records_readonly_snapshot_and_leaves_source_untouched(self) -> None:
        source = self.make_workspace(
            "copy-create-source",
            {"app.txt": "alpha\n", "sub/data.txt": "original\n"},
        )
        before = _tree_fingerprint(source)
        provider, handle = self.create_handle(snapshot_id="copy-create", source_path=source, mount_mode="copy")

        self.assertEqual(handle.image, _LOCAL_TEST_IMAGE)
        self.assertTrue(handle.to_metadata()["image_id"].startswith("sha256:"))
        self.assertEqual(handle.mount_mode, "copy")
        self.assertIsNone(handle.workspace_path)
        self.assertIsNotNone(handle.container_id)

        snapshot_dir = self.unit / "runtime" / "criteria" / "snapshots" / "copy-create"
        manifest_file = snapshot_dir / "manifest.yaml"
        snapshot_file = snapshot_dir / "files" / "app.txt"
        self.assertTrue(manifest_file.is_file())
        self.assertTrue(snapshot_file.is_file())
        self.assertEqual(snapshot_file.read_text(encoding="utf-8"), "alpha\n")
        self.assertEqual(snapshot_file.stat().st_mode & 0o222, 0)
        self.assertEqual(manifest_file.stat().st_mode & 0o222, 0)

        result = provider.exec(handle, ["cat", "sub/data.txt"])
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(result.stdout, "original\n")
        self.assertEqual(_tree_fingerprint(source), before)

    def test_copy_write_file_exec_argv_and_persistent_shell(self) -> None:
        source = self.make_workspace("copy-exec-source", {"seed.txt": "seed\n"})
        provider, handle = self.create_handle(snapshot_id="copy-exec", source_path=source, mount_mode="copy")

        tricky = "quotes ' \" $HOME `backticks` and spaces\n"
        container_path = provider.write_file(handle, "nested/weird file.txt", tricky)
        self.assertEqual(container_path, "/workspace/nested/weird file.txt")

        result = provider.exec(handle, ["cat", "nested/weird file.txt"])
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(result.stdout, tricky)

        first = provider.exec(handle, "cd nested && export HL_PERSIST='kept value' && pwd", persistent=True)
        self.assertEqual(first.exit_code, 0, first.stderr)
        self.assertIn("/workspace/nested", first.stdout)
        second = provider.exec(handle, "printf '%s|%s' \"$PWD\" \"$HL_PERSIST\"", persistent=True)
        self.assertEqual(second.exit_code, 0, second.stderr)
        self.assertIn("/workspace/nested|kept value", second.stdout)

    def test_copy_export_returns_accurate_sha256_and_sizes(self) -> None:
        source = self.make_workspace("copy-export-source", {"seed.txt": "seed\n"})
        provider, handle = self.create_handle(snapshot_id="copy-export", source_path=source, mount_mode="copy")

        payload = "artifact contents with spaces and 'quotes'\n"
        provider.write_file(handle, "nested/out.txt", payload)
        export_dir = self.root / "copy-exported"
        exported = provider.export(handle, ["nested/out.txt"], export_dir)

        self.assertEqual(len(exported), 1)
        artifact = exported[0]
        expected_bytes = payload.encode("utf-8")
        expected_sha = hashlib.sha256(expected_bytes).hexdigest()
        exported_file = export_dir / "nested" / "out.txt"
        self.assertEqual(artifact.relative_path, "nested/out.txt")
        self.assertEqual(artifact.exported_path, exported_file.resolve())
        self.assertEqual(artifact.sha256, expected_sha)
        self.assertEqual(artifact.size, len(expected_bytes))
        self.assertEqual(hashlib.sha256(exported_file.read_bytes()).hexdigest(), expected_sha)
        self.assertEqual(exported_file.stat().st_size, len(expected_bytes))
        self.assertEqual(exported_file.read_text(encoding="utf-8"), payload)

    def test_copy_reset_and_restore_pristine_restore_files_and_leave_source_untouched(self) -> None:
        source = self.make_workspace(
            "copy-reset-source",
            {"app.txt": "alpha\n", "sub/data.txt": "original\n"},
        )
        before = _tree_fingerprint(source)
        provider, handle = self.create_handle(snapshot_id="copy-reset", source_path=source, mount_mode="copy")

        provider.write_file(handle, "app.txt", "modified\n")
        provider.write_file(handle, "extra/junk.txt", "junk\n")
        removed = provider.exec(handle, ["rm", "sub/data.txt"])
        self.assertEqual(removed.exit_code, 0, removed.stderr)

        reset_info = provider.reset(handle)
        self.assertEqual(reset_info["tree_sha256"], handle.pristine_sha256)
        self.assertEqual(provider.exec(handle, ["cat", "app.txt"]).stdout, "alpha\n")
        self.assertEqual(provider.exec(handle, ["cat", "sub/data.txt"]).stdout, "original\n")
        absent = provider.exec(handle, ["test", "!", "-e", "extra/junk.txt"])
        self.assertEqual(absent.exit_code, 0, absent.stderr)

        provider.write_file(handle, "app.txt", "dirty again\n")
        provider.write_file(handle, "junk.tmp", "trash\n")
        removed = provider.exec(handle, ["rm", "sub/data.txt"])
        self.assertEqual(removed.exit_code, 0, removed.stderr)

        restored_info = provider.restore_pristine(handle)
        self.assertEqual(restored_info["tree_sha256"], handle.pristine_sha256)
        self.assertEqual(provider.exec(handle, ["cat", "app.txt"]).stdout, "alpha\n")
        self.assertEqual(provider.exec(handle, ["cat", "sub/data.txt"]).stdout, "original\n")
        absent = provider.exec(handle, ["test", "!", "-e", "junk.tmp"])
        self.assertEqual(absent.exit_code, 0, absent.stderr)
        self.assertEqual(_tree_fingerprint(source), before)

    def test_copy_path_traversal_is_rejected(self) -> None:
        source = self.make_workspace("copy-traversal-source", {"seed.txt": "seed\n"})
        provider, handle = self.create_handle(snapshot_id="copy-traversal", source_path=source, mount_mode="copy")
        export_dir = self.root / "traversal-export"

        with self.assertRaisesRegex(HarneloopError, "escape"):
            provider.write_file(handle, "../outside.txt", "nope")
        with self.assertRaisesRegex(HarneloopError, "escape"):
            provider.export(handle, ["../outside.txt"], export_dir)
        with self.assertRaisesRegex(HarneloopError, "escape"):
            provider.exec(handle, ["pwd"], cwd="../")

    def test_copy_cleanup_removes_container_and_temp_root(self) -> None:
        source = self.make_workspace("copy-cleanup-source", {"seed.txt": "seed\n"})
        provider, handle = self.create_handle(snapshot_id="copy-cleanup", source_path=source, mount_mode="copy")
        container_id = handle.container_id
        temp_root = handle.temp_root
        self.assertIsNotNone(container_id)
        self.assertIsNotNone(temp_root)
        self.assertEqual(_docker_inspect_returncode(container_id), 0)

        provider.cleanup(handle)

        self.assertNotEqual(_docker_inspect_returncode(container_id), 0)
        self.assertFalse(temp_root.exists())

    def test_mount_mode_uses_temporary_bind_mount_and_restore_preserves_it(self) -> None:
        source = self.make_workspace(
            "mount-source",
            {"app.txt": "alpha\n", "sub/data.txt": "original\n"},
        )
        before = _tree_fingerprint(source)
        provider, handle = self.create_handle(snapshot_id="mount-mode", source_path=source, mount_mode="mount")

        self.assertIsNotNone(handle.workspace_path)
        mounted_host = handle.workspace_path
        self.assertTrue(mounted_host.is_dir())
        self.assertNotEqual(mounted_host.resolve(), source.resolve())
        self.assertEqual((mounted_host / "app.txt").read_text(encoding="utf-8"), "alpha\n")
        self.assertNotEqual((mounted_host / "app.txt").resolve(), (source / "app.txt").resolve())

        mutate = provider.exec(
            handle,
            "printf 'changed in container\\n' > app.txt && printf 'made inside\\n' > inside.txt",
        )
        self.assertEqual(mutate.exit_code, 0, mutate.stderr)
        self.assertEqual((mounted_host / "app.txt").read_text(encoding="utf-8"), "changed in container\n")
        self.assertEqual((mounted_host / "inside.txt").read_text(encoding="utf-8"), "made inside\n")

        export_dir = self.root / "mount-exported"
        exported = provider.export(handle, ["app.txt", "inside.txt"], export_dir)
        self.assertEqual(sorted(item.relative_path for item in exported), ["app.txt", "inside.txt"])
        self.assertEqual((export_dir / "app.txt").read_text(encoding="utf-8"), "changed in container\n")
        self.assertEqual((export_dir / "inside.txt").read_text(encoding="utf-8"), "made inside\n")

        removed = provider.exec(handle, ["rm", "-rf", "sub"])
        self.assertEqual(removed.exit_code, 0, removed.stderr)
        restored = provider.restore_pristine(handle)
        self.assertEqual(restored["tree_sha256"], handle.pristine_sha256)
        self.assertEqual((mounted_host / "app.txt").read_text(encoding="utf-8"), "alpha\n")
        self.assertEqual((mounted_host / "sub" / "data.txt").read_text(encoding="utf-8"), "original\n")
        self.assertFalse((mounted_host / "inside.txt").exists())

        in_container = provider.exec(handle, ["cat", "sub/data.txt"])
        self.assertEqual(in_container.exit_code, 0, in_container.stderr)
        self.assertEqual(in_container.stdout, "original\n")
        post_restore = provider.exec(handle, "printf 'after restore\\n' > post-restore.txt")
        self.assertEqual(post_restore.exit_code, 0, post_restore.stderr)
        self.assertEqual((mounted_host / "post-restore.txt").read_text(encoding="utf-8"), "after restore\n")
        self.assertEqual(_tree_fingerprint(source), before)

    def test_image_only_copy_mode_records_and_restores_initial_empty_state(self) -> None:
        provider, handle = self.create_handle(snapshot_id="image-only", source_path=None, mount_mode="copy")

        snapshot_dir = self.unit / "runtime" / "criteria" / "snapshots" / "image-only"
        manifest = read_yaml(snapshot_dir / "manifest.yaml")
        self.assertEqual(manifest["kind"], "directory")
        self.assertEqual(manifest["file_count"], 0)
        initial_listing = provider.exec(handle, ["ls", "-A"])
        self.assertEqual(initial_listing.exit_code, 0, initial_listing.stderr)
        self.assertEqual(initial_listing.stdout.strip(), "")

        mutate = provider.exec(handle, "printf 'dirty\\n' > dirty.txt && mkdir extra")
        self.assertEqual(mutate.exit_code, 0, mutate.stderr)
        dirty_listing = provider.exec(handle, ["ls", "-A"])
        self.assertIn("dirty.txt", dirty_listing.stdout)
        self.assertIn("extra", dirty_listing.stdout)

        restored = provider.restore_pristine(handle)
        self.assertEqual(restored["tree_sha256"], handle.pristine_sha256)
        final_listing = provider.exec(handle, ["ls", "-A"])
        self.assertEqual(final_listing.exit_code, 0, final_listing.stderr)
        self.assertEqual(final_listing.stdout.strip(), "")

    def test_trial_integration_with_docker_mount_and_computed_criterion(self) -> None:
        source = self.make_workspace("trial-docker-source", {"seed.txt": "seed\n"})
        before = _tree_fingerprint(source)
        check_script = self.make_script(
            "check_docker_result.py",
            "from pathlib import Path\n"
            "text = Path('result.txt').read_text(encoding='utf-8')\n"
            "assert text == 'docker mount works\\n', repr(text)\n"
            "print('PASS')\n",
        )
        add_criterion(
            self.unit,
            criterion_id="docker-output",
            statement="result.txt contains the Docker mount output",
            source="test_docker_provider.py",
            kind="computed",
            command=[sys.executable, str(check_script)],
            expected={"exit_code": 0, "stdout_contains": "PASS"},
        )
        target_script = self.make_script(
            "docker_trial_target.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "(ws / 'result.txt').write_text('docker mount works\\n', encoding='utf-8')\n"
            "stop = {'reason': 'criteria_met', 'criteria': [{'id': 'docker-output', 'claimed_status': 'met', 'evidence_ref': None}], 'budget_used': {'wall_seconds': 1.0, 'tool_calls': 1, 'tokens': 1}, 'budget_remaining': {'wall_seconds': 59.0, 'tool_calls': 9, 'tokens': 999}, 'unverified': [], 'note': 'done'}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(
            self.unit,
            name="docker-command-target",
            adapter="command",
            isolation="clean",
            budget={"wall_seconds": 60},
            command=[sys.executable, str(target_script)],
        )

        with patch("harneloop.providers.is_docker_available", _is_docker_available_long_timeout):
            trial = run_trial(
                self.unit,
                profile_name="docker-command-target",
                arm="baseline",
                task="Write result.txt in the Docker-mounted workspace",
                provider_kind="docker",
                workspace_source=source,
                docker_image=_LOCAL_TEST_IMAGE,
                docker_workdir="/workspace",
                docker_mount_mode="mount",
                export_paths=["result.txt"],
            )

        self.assertEqual(trial["provider"], "docker")
        self.assertEqual(trial["status"], "completed")
        self.assertEqual(trial["stop_reason"], "criteria_met")
        self.assertEqual(trial["verdict_summary"]["pass"], 1)
        tdir = trial_path(self.unit, trial["id"])
        self.assertEqual((tdir / "exported" / "result.txt").read_text(encoding="utf-8"), "docker mount works\n")
        verdicts_doc = json.loads((tdir / "verdicts.json").read_text(encoding="utf-8"))
        self.assertEqual(verdicts_doc["verdicts"][0]["criterion"], "docker-output")
        self.assertEqual(verdicts_doc["verdicts"][0]["result"], "pass")

        container_id = trial["workspace"]["container_id"]
        self.assertIsNotNone(container_id)
        self.assertNotEqual(_docker_inspect_returncode(container_id), 0)
        workspace_path = trial["workspace"]["workspace_path"]
        self.assertIsNotNone(workspace_path)
        self.assertFalse(Path(workspace_path).exists())
        self.assertEqual(_tree_fingerprint(source), before)

    def test_copy_write_file_rejects_in_container_symlink_escape_and_directory_target(self) -> None:
        source = self.make_workspace("copy-sym-source", {"seed.txt": "seed\n"})
        provider, handle = self.create_handle(snapshot_id="copy-sym", source_path=source, mount_mode="copy")

        created = provider.exec(handle, "ln -s /tmp escape_link && mkdir existing_dir")
        self.assertEqual(created.exit_code, 0, created.stderr)

        with self.assertRaisesRegex(HarneloopError, "symlink escape"):
            provider.write_file(handle, "escape_link/pwned.txt", "nope\n")
        with self.assertRaisesRegex(HarneloopError, "directory"):
            provider.write_file(handle, "existing_dir", "nope\n")

    def test_trial_integration_with_docker_copy_mode_exposes_container_env(self) -> None:
        source = self.make_workspace("trial-docker-copy-source", {"seed.txt": "seed\n"})
        before = _tree_fingerprint(source)
        check_script = self.make_script(
            "check_copy_result.py",
            "from pathlib import Path\n"
            "assert Path('result.txt').read_text(encoding='utf-8').strip() == 'docker copy works'\n"
            "print('PASS')\n",
        )
        add_criterion(
            self.unit,
            criterion_id="docker-copy-output",
            statement="result.txt contains the Docker copy-mode output",
            source="test_docker_provider.py",
            kind="computed",
            command=[sys.executable, str(check_script)],
            expected={"exit_code": 0, "stdout_contains": "PASS"},
        )
        target_script = self.make_script(
            "docker_copy_target.py",
            "import json, os, shutil, subprocess\n"
            "from pathlib import Path\n"
            "cid = os.environ['HARNELOOP_DOCKER_CONTAINER_ID']\n"
            "workdir = os.environ['HARNELOOP_DOCKER_WORKDIR']\n"
            "subprocess.run([shutil.which('docker') or 'docker', 'exec', '-w', workdir, cid, 'sh', '-c', \"printf 'docker copy works\\\\n' > result.txt\"], check=True)\n"
            "stop = {'reason': 'criteria_met', 'criteria': [{'id': 'docker-copy-output', 'claimed_status': 'met', 'evidence_ref': None}], 'unverified': [], 'note': 'done in container'}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(
            self.unit,
            name="docker-copy-cmd",
            adapter="command",
            isolation="clean",
            budget={"wall_seconds": 60},
            command=[sys.executable, str(target_script)],
        )

        trial = run_trial(
            self.unit,
            profile_name="docker-copy-cmd",
            arm="baseline",
            task="Write result.txt inside the Docker container",
            provider_kind="docker",
            workspace_source=source,
            docker_image=_LOCAL_TEST_IMAGE,
            docker_workdir="/workspace",
            docker_mount_mode="copy",
            export_paths=["result.txt"],
        )
        self.assertEqual(trial["status"], "completed")
        self.assertEqual(trial["stop_reason"], "criteria_met")
        self.assertEqual(trial["verdict_summary"]["pass"], 1)
        self.assertNotEqual(_docker_inspect_returncode(trial["workspace"]["container_id"]), 0)
        self.assertEqual(_tree_fingerprint(source), before)


if __name__ == "__main__":
    unittest.main()
