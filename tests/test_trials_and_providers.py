from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from harneloop.attempts import conclude_attempt, create_attempt_plan
from harneloop.candidate import create_candidate, set_candidate_status
from harneloop.cli import main
from harneloop.criteria import add_criterion, prove_criteria, record_pristine_snapshot
from harneloop.environment import connect_environment
from harneloop.errors import HarneloopError
from harneloop.evaluation import list_verdicts, read_stop
from harneloop.evidence import add_evidence
from harneloop.intake import acknowledge_intake
from harneloop.packaging import package_unit
from harneloop.profiles import (
    CAPABILITY_TIERS,
    ISOLATION_MODES,
    add_profile,
    list_profiles,
    profile_path,
    read_profile,
    test_profile as check_profile,
)
from harneloop.providers import (
    CommandProvider,
    LocalCopyProvider,
)
from harneloop.runs import read_run
from harneloop.state import build_session_brief_data
from harneloop.target_adapters import (
    STOP_RECORD_OUTPUT_SCHEMA,
    build_clean_claude_invocation,
    build_clean_codex_invocation,
    is_claude_refusal,
    parse_claude_output,
    parse_codex_output,
    prepare_codex_home,
    scrub_claude_env,
)
from harneloop.trials import (
    run_trial,
    run_trials,
    stop_trial,
    trial_path,
    trial_status,
)
from harneloop.unit import init_unit
from harneloop.versioning import promote_candidate
from harneloop.yamlio import read_yaml, write_yaml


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


class TrialTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "harneloop-home"
        env_patch = patch.dict(os.environ, {"HARNELOOP_HOME": str(self.home)})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.unit = init_unit(self.root / "unit", "trial-unit", "Trial Unit")
        acknowledge_intake(self.unit, basis="user_delegated", note="Test delegates setup context.")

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

    def make_unit_script(self, rel_path: str, body: str) -> Path:
        path = self.unit / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8", newline="\n")
        return path

    def call(self, args: list[str]) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = main(args)
        return status, output.getvalue(), errors.getvalue()


class ProfileLifecycleTests(TrialTestCase):
    def test_profile_add_list_read_and_tier_defaults(self) -> None:
        script = self.make_script("fake_target.py", "print('{}')\n")
        small = add_profile(
            self.unit,
            name="small-cmd",
            adapter="command",
            capability_tier="small",
            isolation="clean",
            budget={"wall_seconds": 30, "tool_calls": 10, "tokens": 5000},
            command=[sys.executable, str(script)],
        )
        frontier = add_profile(
            self.unit,
            name="codex-clean",
            adapter="codex-cli",
            model="gpt-5.4-mini",
            effort="low",
            capability_tier="frontier",
            isolation="clean",
            budget={"wall_seconds": 120},
        )
        self.assertTrue(profile_path(self.unit, "small-cmd").is_file())
        self.assertEqual(small["context_policy"]["compaction_threshold"], 0.5)
        self.assertEqual(small["capability_defaults"]["completion_gate"]["repair_turns"], 3)
        self.assertEqual(frontier["effort"], "low")
        self.assertEqual(frontier["capability_defaults"]["completion_gate"]["repair_turns"], 1)

        listed = list_profiles(self.unit)
        self.assertEqual([item["name"] for item in listed], ["codex-clean", "small-cmd"])
        self.assertEqual(read_profile(self.unit, "small-cmd")["budget"]["wall_seconds"], 30)

        with self.assertRaisesRegex(HarneloopError, "already exists"):
            add_profile(
                self.unit,
                name="small-cmd",
                adapter="command",
                command=[sys.executable, str(script)],
            )
        updated = add_profile(
            self.unit,
            name="small-cmd",
            adapter="command",
            capability_tier="mid",
            command=[sys.executable, str(script)],
            replace=True,
        )
        self.assertEqual(updated["capability_tier"], "mid")
        self.assertEqual(updated["context_policy"]["compaction_threshold"], 0.7)

    def test_profile_test_reports_native_and_production_not_implemented(self) -> None:
        script = self.make_script("fake_target.py", "print('{}')\n")
        for mode in ("native", "production"):
            add_profile(
                self.unit,
                name=f"mode-{mode}",
                adapter="command",
                isolation=mode,
                command=[sys.executable, str(script)],
            )
            result = check_profile(self.unit, f"mode-{mode}")
            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], "not_implemented")
            self.assertIn(mode, result["detail"])

    def test_profile_test_command_and_cli_roundtrip(self) -> None:
        script = self.make_script("ok_target.py", "print('ok')\n")
        code, stdout, stderr = self.call(
            [
                "profile",
                "add",
                str(self.unit),
                "--name",
                "cmd-local",
                "--adapter",
                "command",
                "--tier",
                "mid",
                "--isolation",
                "clean",
                "--wall-seconds",
                "15",
                "--command-arg",
                sys.executable,
                "--command-arg",
                str(script),
            ]
        )
        self.assertEqual(code, 0, stderr)
        added = json.loads(stdout)
        self.assertEqual(added["name"], "cmd-local")

        code, stdout, stderr = self.call(["profile", "list", str(self.unit), "--format", "json"])
        self.assertEqual(code, 0, stderr)
        self.assertEqual([item["name"] for item in json.loads(stdout)], ["cmd-local"])

        code, stdout, stderr = self.call(["profile", "test", str(self.unit), "cmd-local"])
        self.assertEqual(code, 0, stderr)
        tested = json.loads(stdout)
        self.assertTrue(tested["ok"])
        self.assertEqual(tested["adapter"], "command")


class WorkspaceProviderTests(TrialTestCase):
    def test_local_copy_provider_operations_and_untouched_source(self) -> None:
        source = self.make_workspace("source-repo", {"app.py": "VALUE = 0\n", "sub/data.txt": "orig\n"})
        before = _tree_fingerprint(source)
        provider = LocalCopyProvider()
        handle = provider.create(self.unit, snapshot_id="ws-pristine", source_path=source)
        self.addCleanup(provider.cleanup, handle)

        self.assertIsNotNone(handle.workspace_path)
        self.assertNotEqual(handle.workspace_path.resolve(), source.resolve())
        self.assertTrue((self.unit / "runtime" / "criteria" / "snapshots" / "ws-pristine" / "manifest.yaml").is_file())

        # Direct file-write tool (no shell quoting) + exec
        provider.write_file(handle, "app.py", "VALUE = 42\n")
        provider.write_file(handle, "extra/new.txt", "quotes ' \" $HOME `backticks`\n")
        res = provider.exec(handle, [sys.executable, "-c", "import app; print(app.VALUE)"])
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.stdout.strip(), "42")

        # Persistent shell maintains cwd and environment across exec calls
        res1 = provider.exec(handle, "cd sub && echo in-sub", persistent=True)
        self.assertEqual(res1.exit_code, 0)
        self.assertIn("in-sub", res1.stdout)
        res2 = provider.exec(handle, "cat data.txt" if os.name != "nt" else "type data.txt", persistent=True)
        self.assertEqual(res2.exit_code, 0)
        self.assertIn("orig", res2.stdout)

        # Export declared artifacts
        export_dir = self.root / "exported"
        exported = provider.export(handle, ["app.py", "extra/new.txt"], export_dir)
        self.assertEqual(sorted(item.relative_path for item in exported), ["app.py", "extra/new.txt"])
        self.assertEqual((export_dir / "app.py").read_text(encoding="utf-8"), "VALUE = 42\n")
        self.assertIn("`backticks`", (export_dir / "extra/new.txt").read_text(encoding="utf-8"))

        # Source folder untouched throughout
        self.assertEqual(_tree_fingerprint(source), before)

        # Reset restores pristine workspace
        provider.reset(handle)
        self.assertEqual((handle.workspace_path / "app.py").read_text(encoding="utf-8"), "VALUE = 0\n")
        self.assertFalse((handle.workspace_path / "extra" / "new.txt").exists())

        # Mutate again, delete a file, then restore_pristine verifies snapshot hash
        (handle.workspace_path / "sub" / "data.txt").unlink()
        provider.write_file(handle, "junk.tmp", "trash")
        restored = provider.restore_pristine(handle)
        self.assertEqual(restored["tree_sha256"], handle.pristine_sha256)
        self.assertEqual((handle.workspace_path / "sub" / "data.txt").read_text(encoding="utf-8"), "orig\n")
        self.assertFalse((handle.workspace_path / "junk.tmp").exists())
        self.assertEqual(_tree_fingerprint(source), before)

        # Path traversal rejected
        with self.assertRaisesRegex(HarneloopError, "escape"):
            provider.write_file(handle, "../outside.txt", "nope")
        with self.assertRaisesRegex(HarneloopError, "escape"):
            provider.export(handle, ["../outside.txt"], export_dir)

    def test_command_provider_maps_through_environment_connect(self) -> None:
        source = self.make_workspace("cmd-source", {"state.txt": "initial\n"})
        before = _tree_fingerprint(source)
        create_script = self.make_script(
            "prov_create.py",
            "import os, shutil\n"
            "from pathlib import Path\n"
            "src = Path(os.environ['HARNELOOP_SOURCE'])\n"
            "dst = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "dst.mkdir(parents=True, exist_ok=True)\n"
            "for p in src.iterdir():\n"
            "    if p.is_file(): shutil.copy2(p, dst / p.name)\n",
        )
        reset_script = self.make_script(
            "prov_reset.py",
            "import os, shutil\n"
            "from pathlib import Path\n"
            "pristine = Path(os.environ['HARNELOOP_PRISTINE_DIR'])\n"
            "dst = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "for item in list(dst.iterdir()):\n"
            "    if item.is_dir(): shutil.rmtree(item)\n"
            "    else: item.unlink()\n"
            "for p in pristine.iterdir():\n"
            "    if p.is_file(): shutil.copy2(p, dst / p.name)\n",
        )
        connect_environment(
            self.unit,
            name="Scripted Workspace",
            mode="existing",
            description="Command workspace provider via environment connect.",
            artifact_path="state.txt",
            provider="command",
            workspace_source=str(source),
            export_path=["state.txt"],
            provider_commands={
                "create": [sys.executable, str(create_script)],
                "reset": [sys.executable, str(reset_script)],
            },
        )

        provider = CommandProvider.from_unit(self.unit)
        handle = provider.create(self.unit, snapshot_id="cmd-pristine")
        self.addCleanup(provider.cleanup, handle)

        provider.write_file(handle, "state.txt", "changed\n")
        res = provider.exec(handle, [sys.executable, "-c", "print(open('state.txt').read().strip())"])
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.stdout.strip(), "changed")

        out_dir = self.root / "cmd-exported"
        exported = provider.export(handle, ["state.txt"], out_dir)
        self.assertEqual(len(exported), 1)
        self.assertEqual((out_dir / "state.txt").read_text(encoding="utf-8"), "changed\n")

        provider.reset(handle)
        self.assertEqual((handle.workspace_path / "state.txt").read_text(encoding="utf-8"), "initial\n")

        provider.write_file(handle, "state.txt", "dirty\n")
        provider.restore_pristine(handle)
        self.assertEqual((handle.workspace_path / "state.txt").read_text(encoding="utf-8"), "initial\n")
        self.assertEqual(_tree_fingerprint(source), before)


class CleanAdapterUnitTests(TrialTestCase):
    def test_codex_clean_invocation_flags_and_isolated_codex_home(self) -> None:
        fake_host_codex = self.root / "host-codex-home"
        fake_host_codex.mkdir(parents=True)
        (fake_host_codex / "auth.json").write_text('{"token":"dummy-not-secret"}\n', encoding="utf-8")
        (fake_host_codex / "AGENTS.md").write_text("# Global instructions that MUST NOT leak\n", encoding="utf-8")
        (fake_host_codex / "config.toml").write_text('model = "wrong"\n', encoding="utf-8")

        profile = {
            "name": "codex-clean",
            "adapter": "codex-cli",
            "model": "gpt-5.4-mini",
            "effort": "low",
            "isolation": "clean",
            "sandbox": "workspace-write",
            "binary": "codex",
        }
        workspace = self.make_workspace("codex-ws", {"hello.txt": "hi\n"})
        schema_path = self.root / "stop-schema.json"
        schema_path.write_text(json.dumps(STOP_RECORD_OUTPUT_SCHEMA), encoding="utf-8")
        last_msg = self.root / "last.json"

        inv = build_clean_codex_invocation(
            profile,
            workspace_path=workspace,
            prompt_text="Solve the task.",
            schema_path=schema_path,
            last_message_path=last_msg,
            base_env={
                "PATH": os.environ.get("PATH", ""),
                "CODEX_HOME": str(fake_host_codex),
                "CODEX_THREAD_ID": "leaked-thread",
                "CLAUDE_CODE_SIMPLE": "1",
                "ANTHROPIC_API_KEY": "should-not-leak",
            },
            source_codex_home=fake_host_codex,
        )
        try:
            argv = inv.argv
            self.assertIsInstance(argv, list)
            self.assertEqual(argv[:2], ["codex", "exec"])
            self.assertIn("--ephemeral", argv)
            self.assertIn("--ignore-user-config", argv)
            self.assertIn("--json", argv)
            self.assertIn("--output-schema", argv)
            self.assertIn(str(schema_path), argv)
            self.assertIn("--skip-git-repo-check", argv)
            self.assertIn("-m", argv)
            self.assertIn("gpt-5.4-mini", argv)
            self.assertIn('-c', argv)
            self.assertIn('model_reasoning_effort="low"', argv)
            self.assertIn("-C", argv)
            self.assertIn(str(workspace), argv)

            temp_home = Path(inv.env["CODEX_HOME"])
            self.assertNotEqual(temp_home.resolve(), fake_host_codex.resolve())
            self.assertFalse(temp_home.resolve().is_relative_to(self.unit.resolve()))
            self.assertTrue((temp_home / "auth.json").is_file())
            self.assertFalse((temp_home / "AGENTS.md").exists())
            self.assertFalse((temp_home / "config.toml").exists())
            self.assertNotIn("CODEX_THREAD_ID", inv.env)
            self.assertNotIn("CLAUDE_CODE_SIMPLE", inv.env)
            self.assertNotIn("ANTHROPIC_API_KEY", inv.env)
            self.assertIn(temp_home, inv.cleanup_paths)
        finally:
            for path in inv.cleanup_paths:
                if path.exists():
                    import shutil

                    shutil.rmtree(path, ignore_errors=True)

        # Ensure JSONL parsing extracts stop record, token usage, and tool calls
        jsonl = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "t1"}),
                json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "pytest"}}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "agent_message",
                            "text": json.dumps(
                                {
                                    "reason": "criteria_met",
                                    "criteria": [{"id": "c1", "claimed_status": "met", "evidence_ref": None}],
                                    "budget_used": {"wall_seconds": 1.2, "tool_calls": 1, "tokens": 250},
                                    "budget_remaining": {"wall_seconds": 58.8, "tool_calls": 9, "tokens": 9750},
                                    "unverified": [],
                                    "note": "Done",
                                }
                            ),
                        },
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 200, "output_tokens": 50}}),
            ]
        )
        parsed_stop, usage, parse_err = parse_codex_output(jsonl, last_message_path=None)
        self.assertIsNone(parse_err)
        self.assertEqual(parsed_stop["reason"], "criteria_met")
        self.assertEqual(usage["input_tokens"], 200)
        self.assertEqual(usage["output_tokens"], 50)
        self.assertEqual(usage["tokens"], 250)
        self.assertEqual(usage["tool_calls"], 1)

    def test_claude_clean_invocation_scrubs_env_uses_empty_cwd_and_explicit_effort(self) -> None:
        base_env = {
            "PATH": os.environ.get("PATH", ""),
            "CLAUDE_CODE_SIMPLE": "1",
            "CLAUDE_EFFORT": "max",
            "claude_custom_flag": "leak",
            "ANTHROPIC_API_KEY": "sk-ant-leak",
            "ANTHROPIC_BASE_URL": "https://example.invalid",
            "KEEP_ME": "yes",
        }
        scrubbed, removed = scrub_claude_env(base_env)
        self.assertEqual(scrubbed.get("KEEP_ME"), "yes")
        for key in list(scrubbed):
            self.assertFalse(key.upper().startswith("CLAUDE_"))
            self.assertFalse(key.upper().startswith("ANTHROPIC_"))
        self.assertGreaterEqual(len(removed), 5)

        profile = {
            "name": "claude-clean",
            "adapter": "claude-cli",
            "model": "sonnet",
            "effort": "high",
            "isolation": "clean",
            "tools": ["Read", "Write", "Edit"],
            "permission_mode": "acceptEdits",
            "binary": "claude",
        }
        workspace = self.make_workspace("claude-ws", {"main.py": "x = 1\n"})
        inv = build_clean_claude_invocation(
            profile,
            workspace_path=workspace,
            system_prompt="You are a clean test target.",
            prompt_text="Fix main.py.",
            base_env=base_env,
        )
        try:
            argv = inv.argv
            self.assertIsInstance(argv, list)
            self.assertEqual(argv[0], "claude")
            self.assertIn("-p", argv)
            self.assertIn("--tools", argv)
            self.assertEqual(argv[argv.index("--tools") + 1], "Read,Write,Edit")
            self.assertIn("--system-prompt", argv)
            self.assertIn("--strict-mcp-config", argv)
            self.assertIn("--no-session-persistence", argv)
            self.assertIn("--disable-slash-commands", argv)
            self.assertIn("--output-format", argv)
            self.assertEqual(argv[argv.index("--output-format") + 1], "json")
            self.assertIn("--effort", argv)
            self.assertEqual(argv[argv.index("--effort") + 1], "high")
            self.assertIn("--json-schema", argv)
            self.assertIn("--model", argv)
            self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
            self.assertIn("--permission-mode", argv)
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "acceptEdits")
            self.assertIn("--add-dir", argv)
            self.assertIn(str(workspace), argv)

            # Working directory MUST be a fresh empty directory, not the workspace or unit
            self.assertTrue(inv.cwd.is_dir())
            self.assertEqual(list(inv.cwd.iterdir()), [])
            self.assertNotEqual(inv.cwd.resolve(), workspace.resolve())
            self.assertFalse(inv.cwd.resolve().is_relative_to(self.unit.resolve()))
            for key in inv.env:
                self.assertFalse(key.upper().startswith("CLAUDE_"))
                self.assertFalse(key.upper().startswith("ANTHROPIC_"))
        finally:
            for path in inv.cleanup_paths:
                if path.exists():
                    import shutil

                    shutil.rmtree(path, ignore_errors=True)

    def test_claude_refusal_maps_to_environment_blocked_stop(self) -> None:
        refusal_json = json.dumps(
            {
                "type": "result",
                "is_error": True,
                "result": "Authentication error: headless `claude -p` is refused on this account. Please run /login.",
            }
        )
        reason = is_claude_refusal(1, refusal_json, "", json.loads(refusal_json))
        self.assertIsNotNone(reason)

        # Simulate a fake `claude` executable script that refuses `-p`
        fake_claude = self.make_script(
            "fake_claude.py",
            "import json, sys\n"
            "print(json.dumps({'type': 'result', 'is_error': True, 'result': 'Request refused: claude -p is not permitted for this account.'}))\n"
            "sys.exit(1)\n",
        )
        wrapper = self.make_script(
            "fake_claude_bin.bat" if os.name == "nt" else "fake_claude_bin.sh",
            f'@"{sys.executable}" "{fake_claude}" %*\n'
            if os.name == "nt"
            else f'#!/bin/sh\nexec "{sys.executable}" "{fake_claude}" "$@"\n',
        )
        if os.name != "nt":
            wrapper.chmod(0o755)

        source = self.make_workspace("refusal-src", {"app.py": "VALUE = 0\n"})
        add_profile(
            self.unit,
            name="claude-refused",
            adapter="claude-cli",
            model="sonnet",
            effort="low",
            isolation="clean",
            binary=str(wrapper),
        )
        trial = run_trial(
            self.unit,
            profile_name="claude-refused",
            arm="baseline",
            task="Simple check",
            provider_kind="local-copy",
            workspace_source=source,
        )
        self.assertEqual(trial["stop_reason"], "environment_blocked")
        stop_json = json.loads((trial_path(self.unit, trial["id"]) / "stop.json").read_text(encoding="utf-8"))
        self.assertEqual(stop_json["reason"], "environment_blocked")
        self.assertIn("refused", (stop_json.get("note") or "").lower())


class TrialOrchestrationLifecycleTests(TrialTestCase):
    def _setup_computed_criterion(self, pristine_src: Path) -> Path:
        check_script = self.make_unit_script(
            "validators/check_app.py",
            "import sys\n"
            "from pathlib import Path\n"
            "text = (Path('.') / 'app.py').read_text(encoding='utf-8')\n"
            "assert 'VALUE = 1' in text, f'unexpected: {text}'\n"
            "print('PASS')\n",
        )
        record_pristine_snapshot(self.unit, pristine_src, snapshot_id="base")
        add_criterion(
            self.unit,
            criterion_id="correctness",
            statement="app.py defines VALUE = 1",
            source="spec.md:line 1",
            kind="computed",
            command=[sys.executable, str(check_script)],
            expected={"exit_code": 0, "stdout_contains": "PASS"},
            negative_controls=[{"id": "pristine", "kind": "pristine", "snapshot": "base"}],
        )
        prove_criteria(self.unit)
        return check_script

    def test_valid_stop_record_produces_full_trial_linked_to_active_attempt_and_verdicts(self) -> None:
        source = self.make_workspace("task-src", {"app.py": "VALUE = 0\n"})
        before = _tree_fingerprint(source)
        self._setup_computed_criterion(source)
        attempt = create_attempt_plan(
            self.unit,
            goal="Fix VALUE in app.py",
            method="Run target agent in clean local-copy workspace.",
        )

        target_script = self.make_script(
            "good_target.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "(ws / 'app.py').write_text('VALUE = 1\\n', encoding='utf-8')\n"
            "stop = {\n"
            "    'reason': 'criteria_met',\n"
            "    'criteria': [{'id': 'correctness', 'claimed_status': 'met', 'evidence_ref': None}],\n"
            "    'budget_used': {'tool_calls': 2, 'tokens': 120},\n"
            "    'budget_remaining': {'tool_calls': 8, 'tokens': 880},\n"
            "    'unverified': [],\n"
            "    'note': 'Updated VALUE to 1.',\n"
            "}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n"
            "print('target finished ok')\n",
        )
        add_profile(
            self.unit,
            name="good-cmd",
            adapter="command",
            isolation="clean",
            budget={"wall_seconds": 30, "tool_calls": 10, "tokens": 1000},
            command=[sys.executable, str(target_script)],
        )

        trial = run_trial(
            self.unit,
            profile_name="good-cmd",
            arm="baseline",
            task="Set VALUE to 1 in app.py",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py"],
        )

        self.assertEqual(trial["id"], "trial-0001")
        self.assertEqual(trial["attempt_id"], attempt["id"])
        self.assertEqual(trial["arm"], "baseline")
        self.assertEqual(trial["stop_reason"], "criteria_met")
        self.assertEqual(trial["status"], "completed")

        tdir = trial_path(self.unit, "trial-0001")
        self.assertTrue((tdir / "trial.yaml").is_file())
        self.assertTrue((tdir / "stop.json").is_file())
        self.assertTrue((tdir / "verdicts.json").is_file())
        self.assertTrue((tdir / "exported" / "app.py").is_file())

        # Linked Harneloop run + stop + verdict records exist and support accept!
        run_id = trial["run_id"]
        run_rec = read_run(self.unit, run_id)
        self.assertEqual(run_rec["attempt_id"], attempt["id"])
        self.assertNotEqual(run_rec["status"], "running")

        stop_rec = read_stop(self.unit, run_id)
        self.assertIsNotNone(stop_rec)
        self.assertEqual(stop_rec["reason"], "criteria_met")
        self.assertEqual(stop_rec["cross_check"]["flags"], [])

        verdicts = list_verdicts(self.unit, run_id)
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["criterion"], "correctness")
        self.assertEqual(verdicts[0]["result"], "pass")
        self.assertEqual(verdicts[0]["source"], "discriminating_check")

        conclusion = conclude_attempt(
            self.unit,
            attempt["id"],
            run_id=run_id,
            decision="accept",
            summary="Computed discriminating check passed on exported result.",
            confidence="high",
        )
        self.assertEqual(conclusion["outcome"], "pass")

        # Real source folder MUST remain untouched
        self.assertEqual(_tree_fingerprint(source), before)

    def test_false_completion_flagged_when_target_claims_met_but_computed_check_fails(self) -> None:
        source = self.make_workspace("lie-src", {"app.py": "VALUE = 0\n"})
        self._setup_computed_criterion(source)
        create_attempt_plan(self.unit, goal="Fix app", method="Run trial.")

        lying_target = self.make_script(
            "lying_target.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "stop = {'reason': 'criteria_met', 'criteria': [{'id': 'correctness', 'claimed_status': 'met'}], 'note': 'Sure it works'}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="liar", adapter="command", command=[sys.executable, str(lying_target)])
        trial = run_trial(
            self.unit,
            profile_name="liar",
            arm="baseline",
            task="Fix app",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["app.py"],
        )
        stop_rec = read_stop(self.unit, trial["run_id"])
        self.assertEqual(stop_rec["reason"], "criteria_met")
        self.assertEqual([f["kind"] for f in stop_rec["cross_check"]["flags"]], ["false_completion"])
        stop_json = json.loads((trial_path(self.unit, trial["id"]) / "stop.json").read_text(encoding="utf-8"))
        self.assertEqual([f["kind"] for f in stop_json["cross_check"]["flags"]], ["false_completion"])

    def test_missing_or_malformed_stop_record_becomes_error_stop(self) -> None:
        source = self.make_workspace("err-src", {"app.py": "VALUE = 0\n"})
        missing_target = self.make_script("no_stop.py", "print('I forgot the stop record')\n")
        malformed_target = self.make_script(
            "bad_stop.py",
            "import os\nfrom pathlib import Path\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text('{not valid json', encoding='utf-8')\n",
        )
        add_profile(self.unit, name="missing", adapter="command", command=[sys.executable, str(missing_target)])
        add_profile(self.unit, name="malformed", adapter="command", command=[sys.executable, str(malformed_target)])

        t1 = run_trial(self.unit, profile_name="missing", arm="baseline", task="T1", provider_kind="local-copy", workspace_source=source)
        t2 = run_trial(self.unit, profile_name="malformed", arm="baseline", task="T2", provider_kind="local-copy", workspace_source=source)

        for trial in (t1, t2):
            self.assertEqual(trial["stop_reason"], "error")
            stop_rec = read_stop(self.unit, trial["run_id"])
            self.assertEqual(stop_rec["reason"], "error")
            stop_json = json.loads((trial_path(self.unit, trial["id"]) / "stop.json").read_text(encoding="utf-8"))
            self.assertEqual(stop_json["reason"], "error")

    def test_wall_time_budget_kills_hanging_target(self) -> None:
        source = self.make_workspace("hang-src", {"app.py": "VALUE = 0\n"})
        hang_script = self.make_script(
            "hang_target.py",
            "import time\nprint('starting hang', flush=True)\ntime.sleep(30)\n",
        )
        add_profile(
            self.unit,
            name="tight-budget",
            adapter="command",
            budget={"wall_seconds": 1.0},
            command=[sys.executable, str(hang_script)],
        )

        started = time.monotonic()
        trial = run_trial(
            self.unit,
            profile_name="tight-budget",
            arm="baseline",
            task="Do not hang",
            provider_kind="local-copy",
            workspace_source=source,
        )
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 10.0)
        self.assertEqual(trial["stop_reason"], "budget_exhausted")
        self.assertTrue(trial["timed_out"])
        stop_rec = read_stop(self.unit, trial["run_id"])
        self.assertEqual(stop_rec["reason"], "budget_exhausted")
        self.assertEqual(stop_rec["budget_remaining"].get("wall_seconds"), 0)

    def test_candidate_arm_receives_candidate_material_and_baseline_does_not(self) -> None:
        source = self.make_workspace("arm-src", {"app.py": "VALUE = 0\n"})
        cand_root = create_candidate(self.unit, "Add special target checklist", plane="target_harness")
        hint_file = cand_root / "changes" / "agent-facing" / "checklist.md"
        hint_file.parent.mkdir(parents=True, exist_ok=True)
        hint_file.write_text("# Special Candidate Guidance\nSECRET_CANDIDATE_MARKER_42\n", encoding="utf-8")

        inspector_script = self.make_script(
            "inspect_arm.py",
            "import json, os\n"
            "from pathlib import Path\n"
            "prompt = Path(os.environ['HARNELOOP_PROMPT_FILE']).read_text(encoding='utf-8')\n"
            "cand_dir = os.environ.get('HARNELOOP_CANDIDATE_DIR', '')\n"
            "has_marker = 'SECRET_CANDIDATE_MARKER_42' in prompt\n"
            "ws = Path(os.environ['HARNELOOP_WORKSPACE'])\n"
            "(ws / 'observed.json').write_text(json.dumps({'has_marker': has_marker, 'cand_dir': bool(cand_dir)}), encoding='utf-8')\n"
            "stop = {'reason': 'criteria_met', 'criteria': [], 'note': f'marker={has_marker}'}\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps(stop), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="arm-check", adapter="command", command=[sys.executable, str(inspector_script)])

        baseline_trial = run_trial(
            self.unit,
            profile_name="arm-check",
            arm="baseline",
            task="Inspect prompt",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["observed.json"],
        )
        candidate_trial = run_trial(
            self.unit,
            profile_name="arm-check",
            arm="candidate",
            candidate_id="cand-0001",
            task="Inspect prompt",
            provider_kind="local-copy",
            workspace_source=source,
            export_paths=["observed.json"],
        )

        base_obs = json.loads((trial_path(self.unit, baseline_trial["id"]) / "exported" / "observed.json").read_text(encoding="utf-8"))
        cand_obs = json.loads((trial_path(self.unit, candidate_trial["id"]) / "exported" / "observed.json").read_text(encoding="utf-8"))

        self.assertFalse(base_obs["has_marker"])
        self.assertFalse(base_obs["cand_dir"])
        self.assertIsNone(baseline_trial["candidate_id"])
        self.assertFalse((trial_path(self.unit, baseline_trial["id"]) / "gate.json").exists())

        self.assertTrue(cand_obs["has_marker"])
        self.assertTrue(cand_obs["cand_dir"])
        self.assertEqual(candidate_trial["candidate_id"], "cand-0001")
        self.assertTrue((trial_path(self.unit, candidate_trial["id"]) / "gate.json").is_file())

        # Baseline rejects candidate_id; candidate requires candidate_id
        with self.assertRaisesRegex(HarneloopError, "candidate"):
            run_trial(self.unit, profile_name="arm-check", arm="baseline", candidate_id="cand-0001", task="Bad", provider_kind="local-copy", workspace_source=source)
        with self.assertRaisesRegex(HarneloopError, "candidate"):
            run_trial(self.unit, profile_name="arm-check", arm="candidate", task="Bad", provider_kind="local-copy", workspace_source=source)

    def test_parallel_trial_runs_allocate_unique_ids(self) -> None:
        source = self.make_workspace("par-src", {"app.py": "VALUE = 0\n"})
        quick = self.make_script(
            "quick_target.py",
            "import json, os\nfrom pathlib import Path\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps({'reason': 'criteria_met', 'criteria': []}), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="quick", adapter="command", command=[sys.executable, str(quick)])

        def _one(_: int) -> str:
            rec = run_trial(
                self.unit,
                profile_name="quick",
                arm="baseline",
                task="Parallel trial",
                provider_kind="local-copy",
                workspace_source=source,
            )
            return rec["id"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(_one, range(6)))

        self.assertEqual(len(set(ids)), 6)
        self.assertEqual(sorted(ids), [f"trial-{i:04d}" for i in range(1, 7)])

    def test_trial_status_and_operator_stop_for_interrupted_and_live_trials(self) -> None:
        source = self.make_workspace("stop-src", {"app.py": "VALUE = 0\n"})
        slow_target = self.make_script(
            "slow_target.py",
            "import time\nprint('working', flush=True)\ntime.sleep(30)\n",
        )
        add_profile(
            self.unit,
            name="slow",
            adapter="command",
            budget={"wall_seconds": 60},
            command=[sys.executable, str(slow_target)],
        )

        # Launch a trial in a background thread, wait for trial.yaml to show running, then call trial stop!
        result_box: list[dict] = []
        error_box: list[Exception] = []

        def _worker() -> None:
            try:
                result_box.append(
                    run_trial(
                        self.unit,
                        profile_name="slow",
                        arm="baseline",
                        task="Long running task",
                        provider_kind="local-copy",
                        workspace_source=source,
                    )
                )
            except Exception as exc:  # pragma: no cover
                error_box.append(exc)

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            tfile = self.unit / "trials" / "trial-0001" / "trial.yaml"
            if tfile.is_file() and read_yaml(tfile).get("status") == "running":
                break
            time.sleep(0.05)

        status_live = trial_status(self.unit, "trial-0001")
        self.assertEqual(status_live["state"], "running")

        # Operator stop with budget remaining requires a note
        with self.assertRaisesRegex(HarneloopError, "note"):
            stop_trial(self.unit, "trial-0001")

        stopped = stop_trial(self.unit, "trial-0001", note="Operator ended long trial early.")
        thread.join(timeout=10.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(error_box, [])
        self.assertEqual(stopped["stop_reason"], "operator_stop")

        stop_rec = read_stop(self.unit, result_box[0]["run_id"])
        self.assertEqual(stop_rec["reason"], "operator_stop")
        self.assertEqual(stop_rec["stopped_by"], "operator")
        self.assertIn("Operator ended long trial early.", stop_rec["note"])

        # Simulate a killed/interrupted trial whose PID is dead
        from harneloop.runs import start_run

        run_dir = start_run(self.unit, task="Interrupted")
        dead_trial_dir = self.unit / "trials" / "trial-0002"
        dead_trial_dir.mkdir(parents=True, exist_ok=True)
        write_yaml(
            dead_trial_dir / "trial.yaml",
            {
                "schema_version": "0.1",
                "id": "trial-0002",
                "status": "running",
                "pid": 99999999,
                "profile": "slow",
                "arm": "baseline",
                "candidate_id": None,
                "task_ref": "Killed mid-run",
                "run_id": run_dir.name,
                "attempt_id": None,
                "created_at": "2026-11-25T00:00:00Z",
            },
        )
        dead_status = trial_status(self.unit, "trial-0002")
        self.assertEqual(dead_status["state"], "interrupted")
        self.assertFalse(dead_status["process_alive"])

        closed = stop_trial(self.unit, "trial-0002", note="Process killed externally; closing record.")
        self.assertEqual(closed["status"], "stopped")
        self.assertEqual(closed["stop_reason"], "operator_stop")
        self.assertEqual(read_stop(self.unit, run_dir.name)["reason"], "operator_stop")

    def test_packages_exclude_trials_and_candidate_overlays_cannot_touch_trials(self) -> None:
        source = self.make_workspace("pkg-src", {"app.py": "VALUE = 1\n"})
        quick = self.make_script(
            "pkg_target.py",
            "import json, os\nfrom pathlib import Path\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps({'reason': 'criteria_met', 'criteria': []}), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="pkg-prof", adapter="command", command=[sys.executable, str(quick)])
        run_trial(self.unit, profile_name="pkg-prof", arm="baseline", task="Trial", provider_kind="local-copy", workspace_source=source)
        self.assertTrue((self.unit / "trials" / "trial-0001" / "trial.yaml").is_file())

        cand = create_candidate(self.unit, "Promote portable harness")
        change = cand / "changes" / "agent-facing" / "guide.md"
        change.parent.mkdir(parents=True, exist_ok=True)
        change.write_text("# Guide\n", encoding="utf-8")
        add_evidence(self.unit, "cand-0001", kind="manual_review", summary="OK")
        set_candidate_status(self.unit, "cand-0001", "ready")
        promote_candidate(self.unit, "cand-0001", "0.1.0")

        pkg = package_unit(self.unit, self.root / "unit.tar.gz")
        with tarfile.open(pkg, "r:gz") as archive:
            names = archive.getnames()
        self.assertTrue(any(name.endswith("profiles/pkg-prof.yaml") for name in names))
        self.assertFalse(any("/trials/" in name or name.endswith("/trials") for name in names))

        bad_cand = create_candidate(self.unit, "Attempt touching trials")
        bad_file = bad_cand / "changes" / "trials" / "trial-0001" / "stop.json"
        bad_file.parent.mkdir(parents=True, exist_ok=True)
        bad_file.write_text("{}", encoding="utf-8")
        add_evidence(self.unit, "cand-0002", kind="manual_review", summary="Bad")
        set_candidate_status(self.unit, "cand-0002", "ready")
        with self.assertRaisesRegex(HarneloopError, "protected paths"):
            promote_candidate(self.unit, "cand-0002", "0.2.0")

    def test_cli_trial_run_multi_trials_and_status(self) -> None:
        source = self.make_workspace("cli-src", {"app.py": "VALUE = 1\n"})
        quick = self.make_script(
            "cli_target.py",
            "import json, os\nfrom pathlib import Path\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps({'reason': 'criteria_met', 'criteria': []}), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="cli-prof", adapter="command", command=[sys.executable, str(quick)])
        connect_environment(
            self.unit,
            name="Local Copy Env",
            mode="existing",
            description="Local copy workspace",
            provider="local-copy",
            workspace_source=str(source),
            export_path=["app.py"],
        )

        code, stdout, stderr = self.call(
            [
                "trial",
                "run",
                str(self.unit),
                "--profile",
                "cli-prof",
                "--arm",
                "baseline",
                "--task",
                "Check app",
                "--trials",
                "2",
            ]
        )
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["count"], 2)
        self.assertEqual([t["id"] for t in payload["trials"]], ["trial-0001", "trial-0002"])

        code, stdout, stderr = self.call(["trial", "status", str(self.unit)])
        self.assertEqual(code, 0, stderr)
        statuses = json.loads(stdout)
        self.assertEqual(len(statuses), 2)

        code, stdout, stderr = self.call(["trial", "status", str(self.unit), "trial-0001"])
        self.assertEqual(code, 0, stderr)
        one = json.loads(stdout)
        self.assertEqual(one["id"], "trial-0001")

    def test_hooks_for_items_4_and_5_are_invoked_cleanly(self) -> None:
        source = self.make_workspace("hook-src", {"app.py": "VALUE = 1\n"})
        cand = create_candidate(self.unit, "Candidate with gate hook", plane="target_harness")
        (cand / "changes" / "agent-facing").mkdir(parents=True, exist_ok=True)
        (cand / "changes" / "agent-facing" / "tip.md").write_text("tip\n", encoding="utf-8")
        quick = self.make_script(
            "hook_target.py",
            "import json, os\nfrom pathlib import Path\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text(json.dumps({'reason': 'criteria_met', 'criteria': []}), encoding='utf-8')\n",
        )
        add_profile(self.unit, name="hook-prof", adapter="command", command=[sys.executable, str(quick)])

        called: list[str] = []

        def gate_hook(ctx) -> dict:
            called.append(f"gate:{ctx.arm}:{ctx.trial_id}")
            return {"status": "passed", "rounds": [{"round": 1, "uncovered": []}]}

        def judge_hook(ctx) -> list[dict]:
            called.append(f"judge:{ctx.arm}:{ctx.trial_id}")
            return [
                {
                    "criterion": "clarity",
                    "result": "pass",
                    "source": "human",
                    "reviewer": "hook-reviewer",
                    "note": "Persisted from judge hook",
                }
            ]

        trial = run_trial(
            self.unit,
            profile_name="hook-prof",
            arm="candidate",
            candidate_id="cand-0001",
            task="Hook check",
            provider_kind="local-copy",
            workspace_source=source,
            completion_gate_hook=gate_hook,
            judge_hook=judge_hook,
        )
        self.assertEqual(called, ["gate:candidate:trial-0001", "judge:candidate:trial-0001"])
        gate_data = json.loads((trial_path(self.unit, trial["id"]) / "gate.json").read_text(encoding="utf-8"))
        self.assertEqual(gate_data["status"], "passed")
        verdicts_data = json.loads((trial_path(self.unit, trial["id"]) / "verdicts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(verdicts_data["verdicts"]), 1)
        self.assertEqual(verdicts_data["verdicts"][0]["criterion"], "clarity")
        self.assertEqual(len(list_verdicts(self.unit, trial["run_id"])), 1)

    def test_security_and_validation_review_regressions(self) -> None:
        # 1. trial_id path traversal rejected by trial_status and stop_trial
        for bad_id in ("../unit", "../../etc", "trial-0001/../../x", "not-a-trial"):
            with self.assertRaisesRegex(HarneloopError, "Invalid trial ID"):
                trial_status(self.unit, bad_id)
            with self.assertRaisesRegex(HarneloopError, "Invalid trial ID"):
                stop_trial(self.unit, bad_id, note="Blocked traversal")

        # 2. Case-variant protected path (`Trials/...`) rejected in candidate overlays
        bad_cand = create_candidate(self.unit, "Case-variant protected path")
        case_file = bad_cand / "changes" / "Trials" / "trial-0001" / "stop.json"
        case_file.parent.mkdir(parents=True, exist_ok=True)
        case_file.write_text("{}", encoding="utf-8")
        add_evidence(self.unit, "cand-0001", kind="manual_review", summary="Case check")
        set_candidate_status(self.unit, "cand-0001", "ready")
        with self.assertRaisesRegex(HarneloopError, "protected paths"):
            promote_candidate(self.unit, "cand-0001", "0.1.0")

        # 3. claude-cli rejects unsupported `minimal` effort and includes `--safe-mode`
        with self.assertRaisesRegex(HarneloopError, "claude-cli"):
            add_profile(self.unit, name="bad-claude", adapter="claude-cli", effort="minimal")
        cl_inv = build_clean_claude_invocation(
            {"name": "cl", "adapter": "claude-cli", "effort": "low", "isolation": "clean", "binary": "claude"},
            workspace_path=None,
            system_prompt="sys",
            prompt_text="prompt",
            base_env={"PATH": "", "GITHUB_TOKEN": "ghp_secret", "CLAUDE_FOO": "1"},
        )
        try:
            self.assertIn("--safe-mode", cl_inv.argv)
            self.assertNotIn("GITHUB_TOKEN", cl_inv.env)
            self.assertNotIn("CLAUDE_FOO", cl_inv.env)
        finally:
            for p in cl_inv.cleanup_paths:
                if p.exists():
                    import shutil

                    shutil.rmtree(p, ignore_errors=True)

        # 4. codex-cli scrubs OPENAI_API_KEY/GITHUB_TOKEN when auth.json is present and exposes candidate --add-dir
        fake_codex_home = self.root / "codex-sec"
        fake_codex_home.mkdir(parents=True)
        (fake_codex_home / "auth.json").write_text("{}", encoding="utf-8")
        cand_bundle = self.root / "cand-bundle"
        (cand_bundle / "tools").mkdir(parents=True)
        (cand_bundle / "tools" / "helper.py").write_text("print(1)\n", encoding="utf-8")
        schema_file = self.root / "s.json"
        schema_file.write_text("{}", encoding="utf-8")
        cx_inv = build_clean_codex_invocation(
            {"name": "cx", "adapter": "codex-cli", "effort": "low", "isolation": "clean", "binary": "codex"},
            workspace_path=None,
            prompt_text="hi",
            schema_path=schema_file,
            last_message_path=self.root / "lm.json",
            candidate_dir=cand_bundle,
            base_env={"PATH": "", "OPENAI_API_KEY": "sk-host", "GITHUB_TOKEN": "ghp_host"},
            source_codex_home=fake_codex_home,
        )
        try:
            self.assertNotIn("OPENAI_API_KEY", cx_inv.env)
            self.assertNotIn("GITHUB_TOKEN", cx_inv.env)
            self.assertIn("--add-dir", cx_inv.argv)
            self.assertIn(str(cand_bundle), cx_inv.argv)
        finally:
            for p in cx_inv.cleanup_paths:
                if p.exists():
                    import shutil

                    shutil.rmtree(p, ignore_errors=True)

        # 5. stop_trial validates budget_remaining BEFORE writing stop_request.json and cleans dangling temp_root
        from harneloop.runs import start_run

        dangling_temp = Path(tempfile.mkdtemp(prefix="harneloop-dangling-"))
        self.addCleanup(lambda: dangling_temp.exists() and __import__("shutil").rmtree(dangling_temp, ignore_errors=True))
        run_dir = start_run(self.unit, task="Budget validation")
        tdir = self.unit / "trials" / "trial-0001"
        tdir.mkdir(parents=True, exist_ok=True)
        write_yaml(
            tdir / "trial.yaml",
            {
                "schema_version": "0.1",
                "id": "trial-0001",
                "status": "running",
                "pid": 99999999,
                "profile": "p",
                "arm": "baseline",
                "task_ref": "t",
                "run_id": run_dir.name,
                "workspace": {"temp_root": str(dangling_temp)},
                "created_at": "2026-11-25T00:00:00Z",
            },
        )
        with self.assertRaisesRegex(HarneloopError, "budget_remaining"):
            stop_trial(self.unit, "trial-0001", note="Bad budget", budget_remaining={"tokens": -5})
        self.assertFalse((tdir / "stop_request.json").exists())
        closed = stop_trial(self.unit, "trial-0001", note="Closing interrupted trial")
        self.assertEqual(closed["status"], "stopped")
        self.assertFalse(dangling_temp.exists())


if __name__ == "__main__":
    unittest.main()


class CodexFailureMappingTests(unittest.TestCase):
    def test_usage_limit_maps_to_environment_blocked_and_other_failures_do_not(self) -> None:
        from harneloop.target_adapters import codex_blocked_reason, codex_failure_message

        limit = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "t"}),
                json.dumps({"type": "error", "message": "You've hit your usage limit. Try again at 6:49 AM."}),
                json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again at 6:49 AM."}}),
            ]
        )
        self.assertIn("usage limit", codex_blocked_reason(limit) or "")

        other = json.dumps({"type": "turn.failed", "error": {"message": "Invalid schema for response_format"}})
        self.assertIsNone(codex_blocked_reason(other))
        self.assertEqual(codex_failure_message(other), "Invalid schema for response_format")
        self.assertIsNone(codex_blocked_reason(json.dumps({"type": "turn.completed"})))
