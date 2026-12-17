from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from harneloop.attempts import create_attempt_plan
from harneloop.candidate import set_candidate_status
from harneloop.criteria import add_criterion
from harneloop.evidence import add_evidence
from harneloop.intake import acknowledge_intake
from harneloop.mcp import Server, serve
from harneloop.profiles import add_profile
from harneloop.runs import add_artifact, finish_run, start_run
from harneloop.trials import stop_trial, trial_status
from harneloop.unit import init_unit


def request(method, params=None, number=1):
    return {"jsonrpc": "2.0", "id": number, "method": method, "params": params or {}}


def call(name, **arguments):
    return request("tools/call", {"name": name, "arguments": arguments})


INIT = request("initialize", {
    "protocolVersion": "2025-11-25", "capabilities": {},
    "clientInfo": {"name": "scripted", "version": "1"},
})
READY = {"jsonrpc": "2.0", "method": "notifications/initialized"}


class MCPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"HARNELOOP_HOME": str(self.root / "private-home")})
        env.start()
        self.addCleanup(env.stop)
        self.unit = init_unit(self.root / "unit with spaces", "stdio-test", "Test unit")
        acknowledge_intake(self.unit, basis="user_delegated", note="Scripted test")
        self.server = Server(self.unit)
        self.assertEqual(self.server.handle(INIT)["result"]["protocolVersion"], "2025-11-25")
        self.assertIsNone(self.server.handle(READY))
        self.source = self.unit / "work spaces" / "pristine ü"
        self.source.mkdir(parents=True)
        (self.source / "value.txt").write_text("no", encoding="utf-8")
        self.relative = self.source.relative_to(self.unit).as_posix()

    def tool(self, name, **kwargs):
        response = self.server.handle(call(name, **kwargs))
        self.assertIn("result", response, response)
        result = response["result"]
        self.assertFalse(result.get("isError"), result)
        data = json.loads(result["content"][0]["text"])
        self.assertEqual(data, result["structuredContent"])
        return data

    def test_negotiation_tools_resources_and_notifications(self):
        server = Server(self.unit)
        self.assertIn("error", server.handle(request("tools/list")))
        notice = {**INIT, "params": {**INIT["params"], "protocolVersion": "unknown"}}
        self.assertEqual(server.handle(notice)["result"]["protocolVersion"], "2025-11-25")
        self.assertIsNone(server.handle(READY))
        self.assertEqual(server.handle(request("ping"))["result"], {})
        tools = server.handle(request("tools/list"))["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {
            "brief", "criteria_list", "criteria_prove", "trial_run", "trial_status",
            "judge_run", "probe_run", "attempt_conclude", "candidate_create", "candidate_promote",
        })
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
        resources = server.handle(request("resources/list"))["result"]["resources"]
        self.assertEqual({r["uri"] for r in resources}, {
            "harneloop://unit/brief", "harneloop://unit/operational-map", "harneloop://unit/judge-policy",
        })
        for resource in resources:
            content = server.handle(request("resources/read", {"uri": resource["uri"]}))["result"]["contents"][0]
            self.assertEqual(content["uri"], resource["uri"])
            self.assertTrue(content["text"].strip())
        self.assertEqual(self.tool("brief")["unit_id"], "stdio-test")

    def test_malformed_input_and_paths_cannot_trigger_mutations(self):
        blob = b"{broken\n" + b"\n".join(json.dumps(message).encode() for message in (
            INIT, READY, request("unknown"), request("ping", number="end"),
        )) + b"\n"
        dst = io.BytesIO()
        serve(self.unit, stdin=io.BytesIO(blob), stdout=dst)
        replies = [json.loads(line) for line in dst.getvalue().splitlines()]
        self.assertEqual(len(replies), 4)
        self.assertEqual(replies[0]["error"]["code"], -32700)
        self.assertEqual(replies[2]["error"]["code"], -32601)
        self.assertEqual(replies[-1]["id"], "end")
        self.assertIn("error", self.server.handle(request("resources/read", {"uri": "file:///tmp/other"})))
        self.assertIn("error", self.server.handle(call("missing_tool")))
        for invalid in (
            call("trial_status", trial_id="../bad"),
            call("criteria_prove", workspace="../outside"),
            call("trial_run", profile_name="target", arm="baseline", task="x", workspace_source=str(self.source)),
            call("trial_run", profile_name="target", arm="bad", task="x"),
            call("brief", stale_after_days=True),
            call("candidate_promote", candidate_id="cand-001", version="v1", require_evidence=False),
            call("candidate_create", summary="missing", plane="bad"),
            call("candidate_create", summary=""),
            call("candidate_create"),
            call("probe_run", trial_id="trial-0001", rescore_only="false"),
        ):
            with self.subTest(message=invalid):
                r = self.server.handle(invalid)
                self.assertTrue("error" in r or r["result"].get("isError"), r)
        notice = call("candidate_create", summary="No notification writes")
        del notice["id"]
        self.assertIsNone(self.server.handle(notice))
        self.assertFalse(list((self.unit / "candidates").glob("candidate-*")))

    def test_criteria_and_candidate_keep_the_existing_evidence_rules(self):
        add_criterion(
            self.unit, criterion_id="ready", kind="computed", statement="Write yes.", source="Fixture",
            command=[sys.executable, "-c", "from pathlib import Path; raise SystemExit(Path('value.txt').read_text()!='yes')"],
            negative_controls=[{"id": "neg", "kind": "pristine", "path": self.relative}],
        )
        self.assertEqual(self.tool("criteria_list")["criteria"][0]["id"], "ready")
        self.tool("criteria_prove", criterion_ids=["ready"], workspace=self.relative)
        self.assertTrue(self.tool("criteria_list")["criteria"][0]["discriminating"])
        cid = self.tool("candidate_create", summary="Example policy", plane="target_harness")["candidate_id"]
        blocked = self.server.handle(call("candidate_promote", candidate_id=cid, version="v1"))
        self.assertTrue(blocked["result"]["isError"])
        policy = self.unit / "candidates" / cid / "changes" / "agent-facing" / "policy.md"
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text("Tested policy", encoding="utf-8")
        run = start_run(self.unit, "Measure", candidate_id=cid)
        result = self.root / "result.txt"
        result.write_text("Measured", encoding="utf-8")
        item = add_artifact(self.unit, run.name, result, "test-result")
        finish_run(self.unit, run.name, "succeeded", "Observed")
        add_evidence(self.unit, cid, "test", "Observed", run_id=run.name, artifact_id=item["id"])
        set_candidate_status(self.unit, cid, "ready")
        self.assertEqual(self.tool("candidate_promote", candidate_id=cid, version="v1")["version"], "v1")
        self.assertEqual((self.unit / "agent-facing/policy.md").read_text(encoding="utf-8"), "Tested policy")

    def register_target(self):
        target = self.root / "fake target.py"
        self.release = self.root / "release"
        self.entered = self.root / "entered"
        target.write_text(
            "import json, os, time\nfrom pathlib import Path\n"
            f"Path({str(self.entered)!r}).touch()\n"
            "deadline = time.monotonic() + 90\n"
            f"while not Path({str(self.release)!r}).exists():\n"
            "    if time.monotonic() > deadline: raise SystemExit(2)\n"
            "    time.sleep(0.05)\n"
            "Path('value.txt').write_text('yes', encoding='utf-8')\n"
            "Path(os.environ['HARNELOOP_STOP_RECORD_PATH']).write_text("
            "json.dumps({'reason':'criteria_met','criteria':[]}), encoding='utf-8')\n",
            encoding="utf-8",
        )
        self.addCleanup(self.release.touch)
        add_profile(self.unit, name="target", adapter="command", command=[sys.executable, str(target)])
        return dict(profile_name="target", arm="baseline", task="Set the value",
                    workspace_source=self.relative, provider_kind="local-copy")

    def wait_for(self, condition, seconds=90):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.1)
        self.fail("Timed out waiting for a scripted trial")

    def test_stdio_disconnect_then_poll_judge_probe_and_conclude(self):
        args = self.register_target()
        attempt = create_attempt_plan(self.unit, "Measure", "Scripted trial")
        args["attempt_id"] = attempt["id"]
        # The target waits for a signal only sent after the client disconnects.
        # This verifies asynchronous return and independence without a speed threshold.
        messages = [INIT, READY, call("trial_run", **args)]
        process = subprocess.run(
            [sys.executable, "-m", "harneloop", "mcp", str(self.unit)],
            input=b"".join(json.dumps(message).encode() + b"\n" for message in messages),
            capture_output=True, timeout=60, check=False,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        replies = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual(len(replies), 2)
        result = replies[-1]["result"]
        self.assertFalse(result.get("isError"), result)
        tid = result["structuredContent"]["trial_id"]
        self.wait_for(self.entered.exists)
        self.assertEqual(self.tool("trial_status", trial_id=tid)["state"], "running")
        self.release.touch()
        self.wait_for(lambda: trial_status(self.unit, tid)["status"] != "running")
        final = self.tool("trial_status", trial_id=tid)
        self.assertEqual(final["status"], "completed", final)
        self.assertEqual(final["stop_reason"], "criteria_met")
        self.assertFalse((self.unit / "trials" / tid / ".launch.json").exists())
        self.assertEqual((self.source / "value.txt").read_text(encoding="utf-8"), "no")

        judge = self.root / "judge.py"
        judge.write_text(
            "import json, os, pathlib\n"
            "out = {'review':'Fixture','verdict':'PASS','p_pass':0.8,'criteria':[],"
            "'violations':[],'uncertain':[],'probes':[]}\n"
            "pathlib.Path(os.environ['HARNELOOP_OUTPUT_PATH']).write_text(json.dumps(out), encoding='utf-8')\n",
            encoding="utf-8",
        )
        add_profile(self.unit, name="judge", adapter="command", command=[sys.executable, str(judge)])
        (self.unit / "spec with spaces.md").write_text("Set the value to yes.", encoding="utf-8")
        judged = self.tool("judge_run", trial_id=tid, profile_name="judge", spec_path="spec with spaces.md")
        self.assertEqual(judged["review"]["verdict"], "PASS")
        probed = self.tool("probe_run", trial_id=tid)
        self.assertIn("evaluation", probed)
        concluded = self.tool(
            "attempt_conclude", attempt_id=attempt["id"], run_id=final["run_id"],
            decision="stop", summary="Fixture only", confidence="high",
        )
        self.assertEqual(concluded["decision"], "stop")
        self.assertNotEqual(concluded.get("outcome"), "pass")

    def test_async_stop_reuses_the_existing_stop_record(self):
        args = self.register_target()
        with patch("harneloop.trial_worker.now_iso", return_value="2000-01-01T00:00:00+00:00"):
            tid = self.tool("trial_run", **args)["trial_id"]
        self.wait_for(self.entered.exists)
        stopped = stop_trial(self.unit, tid, note="Scripted stop", wait_seconds=30)
        self.assertEqual(stopped["stop_reason"], "operator_stop")
        self.assertEqual(stopped["created_at"], "2000-01-01T00:00:00+00:00")
        self.assertEqual(self.tool("trial_status", trial_id=tid)["status"], "stopped")
        self.assertTrue((self.unit / "trials" / tid / "stop.json").is_file())

    def test_failed_launch_records_terminal_state_and_removes_request(self):
        args = self.register_target()
        with patch("harneloop.trial_worker.subprocess.Popen", side_effect=OSError("test launch failure")):
            reply = self.server.handle(call("trial_run", **args))
        self.assertTrue(reply["result"]["isError"])
        records = trial_status(self.unit)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "failed")
        self.assertFalse(list((self.unit / "trials").rglob(".launch.json")))

    def test_worker_exiting_before_claiming_cleans_reservation_without_erasing_stop(self):
        args = self.register_target()
        for stop in (False, True):
            with self.subTest(stop=stop):
                with patch("harneloop.trial_worker.subprocess.Popen") as popen, patch(
                    "harneloop.trial_worker.threading.Thread"
                ) as make:
                    popen.return_value.pid = 0  # not alive
                    popen.return_value.wait.return_value = 1
                    tid = self.tool("trial_run", **args)["trial_id"]
                if stop:
                    stop_trial(self.unit, tid, note="Stopped while dispatching")
                options = make.call_args.kwargs
                options["target"](*options.get("args", ()))
                record = self.tool("trial_status", trial_id=tid)
                self.assertEqual(record["status"], "stopped" if stop else "failed")
                self.assertEqual(record["stop_reason"], "operator_stop" if stop else "error")
                self.assertNotIn("launching", record)
                self.assertFalse((self.unit / "trials" / tid / ".launch.json").exists())
