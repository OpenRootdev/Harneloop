from __future__ import annotations

import argparse
import json
import sys
import warnings
from pathlib import Path

from .candidate import (
    CANDIDATE_PLANES,
    VALIDATION_TIERS,
    create_candidate,
    list_candidates,
    read_candidate,
    rebase_candidate,
    set_candidate_status,
)
from .criteria import (
    THRESHOLD_OPS,
    add_criterion,
    list_criteria,
    prove_criteria,
    record_pristine_snapshot,
)
from .diagnostics import run_doctor
from .environment import (
    ENVIRONMENT_MODES,
    INTERACTION_MODES,
    PROVIDER_KINDS,
    connect_environment,
    render_environment_status,
)
from .errors import HarneloopError
from .profiles import (
    CAPABILITY_TIERS,
    CLAUDE_PERMISSION_MODES,
    CODEX_SANDBOX_MODES,
    DECLARED_TARGET_ADAPTERS,
    EFFORT_LEVELS,
    ISOLATION_MODES,
    add_profile,
    list_profiles,
    test_profile,
)
from .providers import DOCKER_MOUNT_MODES, WORKSPACE_PROVIDERS
from .trials import TRIAL_ARMS, run_trials, stop_trial, trial_status
from .judging import (
    PROBE_REQUIRED_CATEGORIES,
    answer_spec_question,
    calibrate_judge,
    list_spec_questions,
    run_judge,
)
from .probes import (
    DEFAULT_PROBE_TIMEOUT_SECONDS,
    list_probes,
    run_probes,
)
from .evaluation import (
    CLAIMED_STATUSES,
    CRITERION_KINDS,
    STOP_REASONS,
    STOPPED_BY,
    VERDICT_RESULTS,
    VERDICT_SOURCES,
    add_verdict,
    list_verdicts,
    parse_stop_record,
    record_stop,
)
from .benchmarks import create_benchmark, read_benchmark, record_benchmark_result, compare_benchmark
from .refinement import compose_candidates, add_lesson, list_lessons
from .evidence import add_evidence
from .intake import (
    ACKNOWLEDGEMENT_BASES,
    FIELD_STATUSES,
    INTAKE_FIELDS,
    acknowledge_intake,
    read_intake,
    render_intake_markdown,
    resolve_intake_field,
)
from .adapters import SUPPORTED_ADAPTERS, export_unit
from .attempts import (
    VALID_CONCLUSION_DECISIONS,
    VALID_CONCLUSION_OUTCOMES,
    VALID_CONFIDENCE,
    add_attempt_observation,
    conclude_attempt,
    create_attempt_plan,
)
from .onboarding import render_onboarding_json, render_onboarding_markdown
from .packaging import package_unit
from .preferences import (
    list_registered_units,
    load_preferences,
    register_unit,
    remove_registered_unit,
    resolve_unit_reference,
    update_preference,
)
from .runs import add_artifact, finish_run, start_run
from .state import build_session_brief_data, mark_active, mark_stopped, mark_waiting, read_state
from .state import render_session_brief_markdown, render_state_markdown
from .target import set_target_brief
from .templates import list_templates
from .unit import init_unit, upgrade_unit_protocol
from .validation import validate_unit
from .versioning import promote_candidate, rollback_unit


def add_unit_reference(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("unit", type=Path, help="Harness unit path, registered ID, or registered name")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="harneloop", description="Harneloop harness-unit lifecycle engine")
    subparsers = parser.add_subparsers(dest="command")
    mcp = subparsers.add_parser(
        "mcp", help="Serve this unit over MCP stdio for a trusted operator",
        description="Expose typed tools and unit resources over stdio. Detached trials outlive this client.",
    )
    mcp.add_argument("unit", nargs="?", type=Path, default=Path.cwd(), help="Unit path or registered ID (default: current unit directory)")

    benchmark = subparsers.add_parser(
        "benchmark", help="Freeze external benchmark conditions and compare artifact-backed results",
        description="External agents and graders produce results; Harneloop checks provenance and paired coverage. Scores are 0 to 1, higher is better.",
        epilog="Workflow and JSON format: https://github.com/OpenRootdev/Harneloop/tree/main/examples/benchmark-evidence",
    )
    benchmark_commands = benchmark.add_subparsers(dest="benchmark_command", required=True)
    for name, help_text in [
        ("create", "Freeze a new JSON manifest; refuses to overwrite"),
        ("show", "Show a verified frozen manifest"),
        ("bind", "Freeze the candidate identity and content before held-out results"),
        ("record", "Attach one JSON result to a finished run and stored artifacts"),
        ("compare", "Verify complete matched held-out trials and report paired outcomes"),
    ]:
        command = benchmark_commands.add_parser(name, help=help_text)
        add_unit_reference(command)
        command.add_argument("benchmark_id", help="Unit-local benchmark identifier")
        if name == "create":
            command.add_argument("--manifest", type=Path, required=True, help="JSON manifest with source/tasks/conditions/grader")
        elif name == "record":
            command.add_argument("--result", type=Path, required=True, help="JSON row including observed_conditions, arm, task_id, trial, run_id, score and artifact_ids")
        elif name in {"bind", "compare"}:
            command.add_argument("--candidate-id", required=True)

    refine = subparsers.add_parser("refine", help="Compose candidate overlays and retrieve evidence-linked lessons")
    refine_commands = refine.add_subparsers(dest="refine_command", required=True)
    compose = refine_commands.add_parser("compose", help="Combine compatible candidates; fresh validation is required")
    add_unit_reference(compose)
    compose.add_argument("--candidate-id", action="append", required=True)
    compose.add_argument("--summary", required=True)
    learn = refine_commands.add_parser("learn", help="Store an observation linked to a finished run artifact")
    add_unit_reference(learn)
    learn.add_argument("--cue", required=True)
    learn.add_argument("--lesson", required=True)
    learn.add_argument("--run-id", required=True)
    learn.add_argument("--artifact-id", required=True)
    lessons = refine_commands.add_parser("lessons", help="Retrieve lessons and recheck their source artifacts")
    add_unit_reference(lessons)
    lessons.add_argument("--query", default="")

    onboard_parser = subparsers.add_parser("onboard", help="Print the new-harness onboarding checklist")
    onboard_parser.add_argument("--format", choices=["markdown", "json"], default="markdown")

    setup_parser = subparsers.add_parser("setup", help="Open the guided interactive setup flow")
    setup_parser.add_argument("--home", type=Path)

    units_parser = subparsers.add_parser("units", help="List and manage registered harness units")
    units_subparsers = units_parser.add_subparsers(dest="units_command", required=True)
    units_list = units_subparsers.add_parser("list", help="List registered harness units")
    units_list.add_argument("--home", type=Path)
    units_register = units_subparsers.add_parser("register", help="Register an existing harness unit")
    units_register.add_argument("unit", type=Path, help="Path to an existing harness unit")
    units_register.add_argument("--home", type=Path)
    units_remove = units_subparsers.add_parser("remove", help="Remove a harness unit from the local registry")
    units_remove.add_argument("unit_id_or_path")
    units_remove.add_argument("--home", type=Path)

    settings_parser = subparsers.add_parser("settings", help="View and update Harneloop preferences")
    settings_subparsers = settings_parser.add_subparsers(dest="settings_command", required=True)
    settings_show = settings_subparsers.add_parser("show", help="Show current preferences")
    settings_show.add_argument("--home", type=Path)
    settings_set = settings_subparsers.add_parser("set", help="Set a preference value")
    settings_set.add_argument("key")
    settings_set.add_argument("value")
    settings_set.add_argument("--home", type=Path)

    init_parser = subparsers.add_parser("init-unit", help="Create a new harness unit")
    init_parser.add_argument("path", type=Path, help="Directory in which to create the harness unit")
    init_parser.add_argument("--id", required=True)
    init_parser.add_argument("--name", required=True)
    init_parser.add_argument("--template", default="blank", choices=list_templates())
    init_parser.add_argument("--home", type=Path, help="Override the Harneloop home used for registration")
    init_parser.add_argument("--no-register", action="store_true", help="Create the unit without registering it")

    upgrade_parser = subparsers.add_parser("upgrade-unit", help="Add missing current protocol files to an existing unit")
    add_unit_reference(upgrade_parser)

    intake_parser = subparsers.add_parser("intake", help="Review and resolve adaptive onboarding context")
    intake_subparsers = intake_parser.add_subparsers(dest="intake_command", required=True)
    intake_status = intake_subparsers.add_parser("status", help="Show confirmed, inferred, and unresolved context")
    add_unit_reference(intake_status)
    intake_status.add_argument("--format", choices=["markdown", "json"], default="markdown")
    intake_resolve = intake_subparsers.add_parser("resolve", help="Record one onboarding context field")
    add_unit_reference(intake_resolve)
    intake_resolve.add_argument("--field", required=True, choices=sorted(INTAKE_FIELDS))
    intake_resolve.add_argument("--value", required=True)
    intake_resolve.add_argument("--status", required=True, choices=sorted(FIELD_STATUSES - {"unknown"}))
    intake_resolve.add_argument("--source", required=True)
    intake_acknowledge = intake_subparsers.add_parser("acknowledge", help="Record user confirmation or delegation")
    add_unit_reference(intake_acknowledge)
    intake_acknowledge.add_argument("--basis", required=True, choices=sorted(ACKNOWLEDGEMENT_BASES))
    intake_acknowledge.add_argument("--note", required=True)

    template_parser = subparsers.add_parser("template", help="Inspect available unit templates")
    template_subparsers = template_parser.add_subparsers(dest="template_command", required=True)
    template_subparsers.add_parser("list", help="List available unit templates")

    target_parser = subparsers.add_parser("target", help="Describe the target task for a harness unit")
    target_subparsers = target_parser.add_subparsers(dest="target_command", required=True)
    target_set = target_subparsers.add_parser("set", help="Set the target task brief")
    add_unit_reference(target_set)
    target_set.add_argument("--task", required=True)
    target_set.add_argument("--success", required=True)
    target_set.add_argument("--artifact-kind", action="append", default=[])
    target_set.add_argument("--risk", action="append", default=[])

    environment_parser = subparsers.add_parser("environment", help="Connect a unit to a testing environment")
    environment_subparsers = environment_parser.add_subparsers(dest="environment_command", required=True)
    environment_connect = environment_subparsers.add_parser("connect", help="Create an environment contract")
    add_unit_reference(environment_connect)
    environment_connect.add_argument("--name", required=True)
    environment_connect.add_argument("--mode", choices=sorted(ENVIRONMENT_MODES), required=True)
    environment_connect.add_argument("--description", required=True)
    environment_connect.add_argument("--run-command")
    environment_connect.add_argument("--artifact-path")
    environment_connect.add_argument("--interaction-mode", choices=sorted(INTERACTION_MODES), default="command")
    environment_connect.add_argument("--tool", action="append", default=[])
    environment_connect.add_argument("--note", action="append", default=[])
    environment_connect.add_argument("--provider", choices=sorted(PROVIDER_KINDS), help="Workspace provider for trials")
    environment_connect.add_argument("--workspace-source", help="Source workspace path copied or mounted for trials")
    environment_connect.add_argument("--docker-image", help="Docker image for the `docker` workspace provider")
    environment_connect.add_argument("--docker-workdir", help="Container workdir for the `docker` workspace provider")
    environment_connect.add_argument("--docker-mount-mode", choices=DOCKER_MOUNT_MODES, help="Workspace transfer mode (`copy` or `mount`) for `docker`")
    environment_connect.add_argument("--export-path", action="append", default=[], help="Declared workspace artifact path to export after trials")
    environment_connect.add_argument(
        "--provider-cmd",
        action="append",
        default=[],
        metavar="OP=COMMAND",
        help="Command workspace provider script for OP in create, exec, export, reset, restore_pristine, cleanup",
    )
    environment_status = environment_subparsers.add_parser("status", help="Print the environment contract")
    add_unit_reference(environment_status)

    attempt_parser = subparsers.add_parser("attempt", help="Plan and observe agent attempts")
    attempt_subparsers = attempt_parser.add_subparsers(dest="attempt_command", required=True)
    attempt_plan = attempt_subparsers.add_parser("plan", help="Create an agent-authored attempt plan")
    add_unit_reference(attempt_plan)
    attempt_plan.add_argument("--goal", required=True)
    attempt_plan.add_argument("--method", required=True)
    attempt_plan.add_argument("--action", action="append", default=[])
    attempt_plan.add_argument("--expected-artifact", action="append", default=[])
    attempt_plan.add_argument("--success-check", action="append", default=[])
    attempt_plan.add_argument(
        "--criterion",
        action="append",
        default=[],
        metavar="ID=KIND:STATEMENT",
        help=(
            "Frozen criterion; KIND is computed, judged or visual. When omitted, criteria are frozen from "
            "criteria.yaml if present, else success checks become computed criteria check-1, check-2, ..."
        ),
    )
    attempt_plan.add_argument("--note", action="append", default=[])

    attempt_observe = attempt_subparsers.add_parser("observe", help="Add an observation to an attempt")
    add_unit_reference(attempt_observe)
    attempt_observe.add_argument("attempt_id")
    attempt_observe.add_argument("--summary", required=True)
    attempt_observe.add_argument("--outcome", default="unknown")
    attempt_observe.add_argument("--run-id")
    attempt_observe.add_argument("--finding", action="append", default=[])

    attempt_conclude = attempt_subparsers.add_parser(
        "conclude",
        help="Record the next lifecycle decision; the outcome is derived from recorded verdicts",
        description=(
            "Harneloop derives the outcome (pass, partial, fail or inconclusive) from the run's verdicts; you supply the "
            "decision and its reason. `accept` needs a passing verdict backed by a proved discriminating check "
            "(`harneloop criteria prove`) or an executed probe for every computed criterion; a calibrated judge or a "
            "person's review also decides judged and visual criteria."
        ),
    )
    add_unit_reference(attempt_conclude)
    attempt_conclude.add_argument("attempt_id")
    attempt_conclude.add_argument("--run-id", required=True)
    attempt_conclude.add_argument("--decision", required=True, choices=sorted(VALID_CONCLUSION_DECISIONS))
    attempt_conclude.add_argument("--summary", required=True, help="The reason for the decision")
    attempt_conclude.add_argument("--confidence", required=True, choices=sorted(VALID_CONFIDENCE))
    attempt_conclude.add_argument("--question", help="Required for request_input")
    attempt_conclude.add_argument(
        "--outcome",
        choices=sorted(VALID_CONCLUSION_OUTCOMES),
        help="Deprecated and ignored: the outcome is derived from verdicts. Kept only as claimed_outcome.",
    )

    candidate_parser = subparsers.add_parser("candidate", help="Manage candidates")
    candidate_subparsers = candidate_parser.add_subparsers(dest="candidate_command", required=True)
    candidate_create = candidate_subparsers.add_parser("create", help="Create a candidate patch workspace")
    add_unit_reference(candidate_create)
    candidate_create.add_argument("--summary", required=True)
    candidate_create.add_argument("--kind", default="mixed", help="Legacy candidate classification")
    candidate_create.add_argument("--plane", choices=sorted(CANDIDATE_PLANES))
    candidate_create.add_argument("--validation-tier", choices=VALIDATION_TIERS, default="targeted")
    candidate_list = candidate_subparsers.add_parser("list", help="List candidate change batches")
    add_unit_reference(candidate_list)
    candidate_list.add_argument("--format", choices=["table", "json"], default="table")
    candidate_list.add_argument("--include-closed", action="store_true")
    candidate_show = candidate_subparsers.add_parser("show", help="Show one candidate record")
    add_unit_reference(candidate_show)
    candidate_show.add_argument("candidate_id")
    candidate_stage = candidate_subparsers.add_parser("stage", help="Change a candidate lifecycle stage")
    add_unit_reference(candidate_stage)
    candidate_stage.add_argument("candidate_id")
    candidate_stage.add_argument("status", choices=["accumulating", "ready", "validating", "rejected"])
    candidate_rebase = candidate_subparsers.add_parser("rebase", help="Rebase a stale parallel candidate")
    add_unit_reference(candidate_rebase)
    candidate_rebase.add_argument("candidate_id")
    candidate_evidence = candidate_subparsers.add_parser("evidence", help="Manage candidate evidence")
    candidate_evidence_subparsers = candidate_evidence.add_subparsers(dest="evidence_command", required=True)
    candidate_evidence_add = candidate_evidence_subparsers.add_parser("add", help="Add evidence to a candidate")
    add_unit_reference(candidate_evidence_add)
    candidate_evidence_add.add_argument("candidate_id")
    candidate_evidence_add.add_argument("--kind", required=True)
    candidate_evidence_add.add_argument("--summary", required=True)
    candidate_evidence_add.add_argument("--outcome", default="supports")
    candidate_evidence_add.add_argument("--run-id")
    candidate_evidence_add.add_argument("--artifact-id")
    candidate_evidence_add.add_argument("--path", type=Path)
    candidate_evidence_add.add_argument("--validation-tier", choices=VALIDATION_TIERS)

    promote_parser = subparsers.add_parser("promote", help="Promote a candidate into a version snapshot")
    add_unit_reference(promote_parser)
    promote_parser.add_argument("candidate_id")
    promote_parser.add_argument("--version", required=True)
    promote_parser.add_argument("--summary")
    promote_parser.add_argument("--allow-missing-evidence", action="store_true")

    rollback_parser = subparsers.add_parser("rollback", help="Restore a promoted version snapshot")
    add_unit_reference(rollback_parser)
    rollback_parser.add_argument("--to", required=True, dest="version")

    package_parser = subparsers.add_parser("package", help="Create a portable package from a promoted version")
    add_unit_reference(package_parser)
    package_parser.add_argument("--output", type=Path, required=True)
    package_parser.add_argument("--profile", default="thin")
    package_parser.add_argument("--version")

    export_parser = subparsers.add_parser("export", help="Export a harness unit for a target agent")
    add_unit_reference(export_parser)
    export_parser.add_argument("--adapter", required=True, choices=sorted(SUPPORTED_ADAPTERS))
    export_parser.add_argument("--output", type=Path)

    validate_parser = subparsers.add_parser("validate", help="Validate a harness unit")
    add_unit_reference(validate_parser)

    status_parser = subparsers.add_parser("status", help="Print harness unit lifecycle state")
    add_unit_reference(status_parser)
    status_parser.add_argument("--format", choices=["json", "markdown"], default="json")

    brief_parser = subparsers.add_parser(
        "brief",
        help="Recover compact context and drift flags for one harness unit",
        description=(
            "Flags runs with no conclusion, candidates with no evidence after N days, false_completion stops, "
            "operator stops with budget left, trials whose final stop still had uncovered or non-discriminating "
            "completion-gate checks, unproven/non-discriminating/stale criteria, uncalibrated or stale judges, "
            "open probe escalations by kind, and open spec questions."
        ),
    )
    add_unit_reference(brief_parser)
    brief_parser.add_argument("--format", choices=["markdown", "json"], default="markdown")
    brief_parser.add_argument(
        "--stale-after-days",
        type=int,
        metavar="N",
        help="Flag open candidates with no evidence after N days (default: preference brief.stale_candidate_days, 7)",
    )

    doctor_parser = subparsers.add_parser("doctor", help="Check local Harneloop runtime prerequisites")
    doctor_parser.add_argument("--json", action="store_true", dest="json_output")
    doctor_parser.add_argument("--cwd", type=Path, default=Path.cwd())

    run_parser = subparsers.add_parser("run", help="Manage runtime run records")
    run_subparsers = run_parser.add_subparsers(dest="run_command", required=True)

    run_start = run_subparsers.add_parser("start", help="Start a run record")
    add_unit_reference(run_start)
    run_start.add_argument("--task", required=True)
    run_start.add_argument("--candidate-id")
    run_start.add_argument("--attempt-id")
    run_start.add_argument("--benchmark-id")
    run_start.add_argument("--benchmark-task-id")
    run_start.add_argument("--benchmark-trial", type=int)
    run_start.add_argument("--benchmark-arm", choices=["baseline", "candidate"])

    run_stop = run_subparsers.add_parser(
        "stop",
        help="Record why a run stopped (one stop record per run)",
        description=(
            "Every stop, by the target or the operator, gets one stop record. A criteria_met stop that a computed verdict "
            "contradicts is flagged false_completion; an operator_stop with budget left needs a note."
        ),
    )
    add_unit_reference(run_stop)
    run_stop.add_argument("run_id")
    run_stop.add_argument("--reason", choices=STOP_REASONS)
    run_stop.add_argument("--stopped-by", choices=STOPPED_BY, help="Default: operator for operator_stop, otherwise target")
    run_stop.add_argument(
        "--claim",
        action="append",
        default=[],
        metavar="ID=STATUS[:EVIDENCE_REF]",
        help=f"Claimed criterion status ({', '.join(CLAIMED_STATUSES)}) with an optional evidence reference",
    )
    run_stop.add_argument(
        "--check",
        action="append",
        default=[],
        metavar="ID=COMMAND",
        help="Target-declared check command for criterion ID (repeatable; used by candidate completion gates)",
    )
    run_stop.add_argument("--budget-used", action="append", default=[], metavar="NAME=NUMBER")
    run_stop.add_argument("--budget-remaining", action="append", default=[], metavar="NAME=NUMBER")
    run_stop.add_argument("--unverified", action="append", default=[], help="Something that was not checked")
    run_stop.add_argument("--note")
    run_stop.add_argument("--record", type=Path, help="JSON stop record, such as an adapter's structured output; replaces the other options")

    run_finish = run_subparsers.add_parser("finish", help="Finish a run record")
    add_unit_reference(run_finish)
    run_finish.add_argument("run_id")
    run_finish.add_argument(
        "--status",
        required=True,
        choices=["succeeded", "failed", "stopped"],
        help="`stopped` needs a stop record first (`harneloop run stop`)",
    )
    run_finish.add_argument("--summary")

    artifact_parser = subparsers.add_parser("artifact", help="Manage run artifacts")
    artifact_subparsers = artifact_parser.add_subparsers(dest="artifact_command", required=True)
    artifact_add = artifact_subparsers.add_parser("add", help="Attach an artifact to a run")
    add_unit_reference(artifact_add)
    artifact_add.add_argument("run_id")
    artifact_add.add_argument("source", type=Path)
    artifact_add.add_argument("--kind", required=True)
    artifact_add.add_argument("--description", default="")
    artifact_add.add_argument("--name")

    verdict_parser = subparsers.add_parser(
        "verdict",
        help="Record per-criterion verdicts for a finished run",
        description=(
            "Minimal verdict records; attempt outcomes are derived from them. Computed sources need evidence (a run artifact "
            "ID or an existing file). In units with criteria.yaml, computed check verdicts support accept only when their "
            "criterion has a current discriminating proof from `harneloop criteria prove`; without criteria.yaml, "
            "discriminating_check names its negative control. A failing check or a person's failing review counts against "
            "any criterion; judges decide judged and visual criteria without probe-required uncertainty categories once "
            "calibrated via `harneloop judge calibrate`."
        ),
    )
    verdict_subparsers = verdict_parser.add_subparsers(dest="verdict_command", required=True)
    verdict_add = verdict_subparsers.add_parser("add", help="Record one verdict on one criterion")
    add_unit_reference(verdict_add)
    verdict_add.add_argument("run_id")
    verdict_add.add_argument("--criterion", required=True)
    verdict_add.add_argument("--result", required=True, choices=VERDICT_RESULTS)
    verdict_add.add_argument("--source", required=True, choices=VERDICT_SOURCES)
    verdict_add.add_argument("--evidence-ref", help="Run artifact ID or file with the check or probe output")
    verdict_add.add_argument("--negative-control", help="Known-bad input the check rejected (discriminating_check; optional if proved in criteria.yaml)")
    verdict_add.add_argument("--judge-config", help="Judge model, policy and criteria-set identifier (judge)")
    verdict_add.add_argument("--reviewer", help="Person who reviewed the result (human)")
    verdict_add.add_argument("--note")
    verdict_list = verdict_subparsers.add_parser("list", help="List a run's verdicts as JSON")
    add_unit_reference(verdict_list)
    verdict_list.add_argument("run_id")

    criteria_parser = subparsers.add_parser(
        "criteria",
        help="Declare unit criteria in criteria.yaml and prove computed checks against controls",
        description=(
            "Declare computed, judged, and visual criteria in criteria.yaml before the first trial, record read-only "
            "pristine snapshots, and run `criteria prove` in temporary copies so non-discriminating or stale checks "
            "cannot support accept."
        ),
    )
    criteria_subparsers = criteria_parser.add_subparsers(dest="criteria_command", required=True)

    criteria_add = criteria_subparsers.add_parser("add", help="Add or replace one criterion in criteria.yaml")
    add_unit_reference(criteria_add)
    criteria_add.add_argument("--id", required=True, dest="criterion_id", help="Criterion identifier")
    criteria_add.add_argument("--statement", required=True, help="What must hold for the criterion to pass")
    criteria_add.add_argument("--source", required=True, help="Spec line or the user's words")
    criteria_add.add_argument("--kind", required=True, choices=CRITERION_KINDS)
    criteria_add.add_argument("--command", dest="check_command", help="Shell command string for a computed check")
    criteria_add.add_argument(
        "--command-arg",
        action="append",
        default=[],
        help="Executable and arguments for a computed check without shell quoting (repeatable; alternative to --command)",
    )
    criteria_add.add_argument("--expected-exit-code", help="Expected exit code integer (default: 0) or `any`")
    criteria_add.add_argument("--expected-contains", help="Substring expected in check stdout")
    criteria_add.add_argument("--expected-equals", help="Exact trimmed stdout expected from check")
    criteria_add.add_argument("--expected-regex", help="Regex expected to match check stdout")
    criteria_add.add_argument(
        "--threshold",
        metavar="OPVALUE",
        help=f"Numeric threshold against stdout, e.g. `>=0.9` or `<=0.05` (operators: {', '.join(THRESHOLD_OPS)})",
    )
    criteria_add.add_argument("--threshold-regex", help="Regex with capture group to extract the numeric threshold value")
    criteria_add.add_argument("--threshold-json-path", help="Dotted JSON key path to extract the numeric threshold value")
    criteria_add.add_argument("--timeout", type=float, help="Check timeout in seconds (default: 60)")
    criteria_add.add_argument("--check-file", action="append", default=[], help="Extra check script/data file to hash for staleness")
    criteria_add.add_argument("--rubric", help="Rubric text for judged or visual criteria")
    criteria_add.add_argument("--reference-image", action="append", default=[], help="Reference image path for visual criteria")
    criteria_add.add_argument(
        "--uncertainty-category",
        action="append",
        default=[],
        choices=PROBE_REQUIRED_CATEGORIES,
        help="Explicit probe-required uncertainty category (repeatable)",
    )
    criteria_add.add_argument("--pristine-path", action="append", default=[], metavar="[ID=]PATH", help="Pristine starting state path")
    criteria_add.add_argument("--pristine-snapshot", action="append", default=[], metavar="[ID=]NAME", help="Recorded read-only pristine snapshot name")
    criteria_add.add_argument("--mutation", action="append", default=[], metavar="[ID=]SCRIPT", help="Mutation script applied to a temporary workspace copy")
    criteria_add.add_argument("--mutation-workspace", help="Default base workspace path for --mutation controls")
    criteria_add.add_argument(
        "--artifact-control",
        action="append",
        default=[],
        metavar="[TARGET=]SOURCE",
        help="Degraded or substituted artifact file placed at TARGET in a temporary copy",
    )
    criteria_add.add_argument("--positive-path", action="append", default=[], metavar="[ID=]PATH", help="Known-good workspace path the check must pass")
    criteria_add.add_argument(
        "--positive-artifact",
        action="append",
        default=[],
        metavar="[TARGET=]SOURCE",
        help="Known-good artifact file the check must pass",
    )
    criteria_add.add_argument(
        "--negative-control",
        action="append",
        default=[],
        metavar="JSON_OR_@FILE",
        help="Full negative control JSON object or @path/to/control.json",
    )
    criteria_add.add_argument(
        "--positive-control",
        action="append",
        default=[],
        metavar="JSON_OR_@FILE",
        help="Full positive control JSON object or @path/to/control.json",
    )
    criteria_add.add_argument("--replace", action="store_true", help="Replace an existing criterion with the same ID")

    criteria_list = criteria_subparsers.add_parser("list", help="List declared criteria and their proof status")
    add_unit_reference(criteria_list)
    criteria_list.add_argument("--format", choices=["json", "table"], default="json")

    criteria_prove = criteria_subparsers.add_parser(
        "prove",
        help="Run computed checks against their controls in temporary copies and record discrimination proofs",
        description=(
            "Runs each computed criterion's check against its negative (and optional positive) controls in fresh "
            "temporary copies, never in the real workspace. Records discriminating: true|false, exit codes, output "
            "excerpts, and content hashes in .evolve/criteria/proof.yaml."
        ),
    )
    add_unit_reference(criteria_prove)
    criteria_prove.add_argument("--workspace", type=Path, help="Workspace directory copied for mutation or artifact controls")
    criteria_prove.add_argument("--criterion", action="append", default=[], help="Prove only the named computed criterion ID (repeatable)")
    criteria_prove.add_argument("--strict", action="store_true", help="Exit with code 1 if any proven computed criterion is non-discriminating")

    criteria_snapshot = criteria_subparsers.add_parser(
        "snapshot",
        help="Record a read-only pristine snapshot for use as a pristine negative control",
    )
    add_unit_reference(criteria_snapshot)
    criteria_snapshot.add_argument("source", type=Path, help="Starting workspace directory or file to snapshot")
    criteria_snapshot.add_argument("--name", default="default", help="Snapshot name (default: default)")
    criteria_snapshot.add_argument("--force", action="store_true", help="Replace an existing snapshot with the same name")

    profile_parser = subparsers.add_parser(
        "profile",
        help="Declare and test unit-local target profiles in profiles/<name>.yaml",
        description=(
            "Define reusable target profiles (adapter, model, effort, capability tier, isolation mode, "
            "budget, and context policy) and test adapter readiness without spending a model call."
        ),
    )
    profile_subparsers = profile_parser.add_subparsers(dest="profile_command", required=True)

    profile_add = profile_subparsers.add_parser("add", help="Add or replace a target profile in profiles/<name>.yaml")
    add_unit_reference(profile_add)
    profile_add.add_argument("--name", required=True, help="Profile name")
    profile_add.add_argument("--adapter", required=True, choices=DECLARED_TARGET_ADAPTERS, help="Target runtime adapter")
    profile_add.add_argument("--model", help="Model name or alias")
    profile_add.add_argument("--effort", choices=EFFORT_LEVELS, help="Reasoning effort level")
    profile_add.add_argument("--tier", dest="capability_tier", choices=CAPABILITY_TIERS, default="mid", help="Capability tier (small, mid, frontier)")
    profile_add.add_argument("--isolation", choices=ISOLATION_MODES, default="clean", help="Isolation mode (only `clean` is currently implemented)")
    profile_add.add_argument("--wall-seconds", type=float, help="Wall-time budget limit in seconds")
    profile_add.add_argument("--max-tool-calls", type=int, help="Tool-call budget limit")
    profile_add.add_argument("--max-tokens", type=int, help="Token budget limit")
    profile_add.add_argument("--compaction-threshold", type=float, help="Context compaction threshold in (0, 1]")
    profile_add.add_argument("--history-cap", type=int, help="Maximum history length for chat-api / context policy")
    profile_add.add_argument("--keep-recent-turns", type=int, help="Recent turns retained across compaction")
    profile_add.add_argument(
        "--repair-turns",
        type=int,
        help="Completion-gate repair turns override (default by tier: small=3, mid=2, frontier=1)",
    )
    profile_add.add_argument("--tool", action="append", default=None, help="Allowed built-in tool for claude-cli (repeatable)")
    profile_add.add_argument("--no-tools", action="store_true", help="Disable all built-in tools (`--tools \"\"`) for claude-cli")
    profile_add.add_argument("--permission-mode", choices=CLAUDE_PERMISSION_MODES, help="Permission mode for claude-cli")
    profile_add.add_argument("--sandbox", choices=CODEX_SANDBOX_MODES, help="Sandbox policy for codex-cli")
    profile_add.add_argument("--command", dest="target_command", help="Shell command string for the `command` adapter")
    profile_add.add_argument("--command-arg", action="append", default=[], help="Executable and arguments for the `command` adapter (repeatable)")
    profile_add.add_argument("--binary", help="Explicit executable path override for codex-cli or claude-cli")
    profile_add.add_argument("--extra-arg", action="append", default=[], help="Extra argument forwarded to the adapter CLI")
    profile_add.add_argument("--replace", action="store_true", help="Replace an existing profile with the same name")

    profile_list = profile_subparsers.add_parser("list", help="List unit target profiles")
    add_unit_reference(profile_list)
    profile_list.add_argument("--format", choices=["json", "table"], default="json")

    profile_test = profile_subparsers.add_parser(
        "test",
        help="Check whether a profile's adapter is installed and logged in without spending a model call",
    )
    add_unit_reference(profile_test)
    profile_test.add_argument("profile_name", help="Profile name under profiles/<name>.yaml")

    trial_parser = subparsers.add_parser(
        "trial",
        help="Run isolated baseline or candidate trials and manage trial lifecycle",
        description=(
            "Prepare an isolated workspace with a pristine snapshot, inject candidate target-facing material on the "
            "candidate arm, launch the target in clean isolation, run the candidate's completion gate when declared "
            "(bounded repair turns recorded in gate.json), collect the structured stop record, evaluate computed "
            "criteria against exported artifacts separately, and link records under trials/trial-NNNN/."
        ),
    )
    trial_subparsers = trial_parser.add_subparsers(dest="trial_command", required=True)

    trial_run_cmd = trial_subparsers.add_parser("run", help="Run one or more isolated trials")
    add_unit_reference(trial_run_cmd)
    trial_run_cmd.add_argument("--profile", required=True, help="Target profile name from profiles/<name>.yaml")
    trial_run_cmd.add_argument("--arm", required=True, choices=TRIAL_ARMS, help="Trial arm (`baseline` or `candidate`)")
    trial_run_cmd.add_argument("--candidate-id", help="Candidate ID (required for `--arm candidate`, forbidden for `baseline`)")
    trial_run_cmd.add_argument("--task", required=True, help="Task description or path to a task file")
    trial_run_cmd.add_argument("--trials", type=int, default=1, help="Sequential trials; N > 1 saves a resumable queue on usage limits")
    trial_run_cmd.add_argument("--attempt-id", help="Attempt ID to link (default: active/latest attempt if present)")
    trial_run_cmd.add_argument("--provider", choices=WORKSPACE_PROVIDERS, help="Docker runs target checks and probes in new networkless containers; other providers run them on the host")
    trial_run_cmd.add_argument("--workspace-source", type=Path, help="Public source only: no links, secrets or evaluation-only files")
    trial_run_cmd.add_argument("--docker-image", help="Docker image override for the `docker` workspace provider")
    trial_run_cmd.add_argument("--docker-workdir", help="Container workdir override for `docker` (default: /workspace)")
    trial_run_cmd.add_argument("--docker-mount-mode", choices=DOCKER_MOUNT_MODES, help="Docker workspace mode (`copy` or `mount`)")
    trial_run_cmd.add_argument("--export-path", action="append", default=None, help="Declared relative artifact path to export (repeatable)")
    trial_run_cmd.add_argument("--keep-workspace", action="store_true", help="Keep temporary workspace/container after trial completes")
    trial_run_cmd.add_argument("--judge-profile", help="Run the evaluation-plane judge/probe pipeline using this profile")
    trial_run_cmd.add_argument("--judge-config-id", help="Judge configuration identifier (defaults to <judge-profile>-<policy>)")
    trial_run_cmd.add_argument("--probe-writer-profile", help="Sandboxed probe-writer profile (defaults to --judge-profile)")
    trial_run_cmd.add_argument("--derive-profile", help="FAIL-check re-derivation profile (defaults to --judge-profile)")
    trial_run_cmd.add_argument("--judge-policy", type=Path, help="Override judge policy markdown file")
    trial_run_cmd.add_argument("--known-good", type=Path, help="Optional known-good submission path for probe screening")
    trial_run_cmd.add_argument("--judge-spec", type=Path, help="Optional specification file for verbatim quote checking")
    trial_run_cmd.add_argument("--probe-timeout", type=float, default=DEFAULT_PROBE_TIMEOUT_SECONDS, help="Per-probe timeout in seconds, including Docker setup")
    trial_run_cmd.add_argument("--no-fail-check", action="store_true", help="Skip the FAIL check (re-derivation + second writer)")
    trial_run_cmd.add_argument("--judge-include-self-report", action="store_true", help="Pass stop claims as an unverified checklist to the judge")
    trial_run_cmd.add_argument("--judge-no-cache", action="store_true", help="Bypass cached judge reviews")

    trial_status_cmd = trial_subparsers.add_parser("status", help="Inspect one trial or list all trials in a unit")
    add_unit_reference(trial_status_cmd)
    trial_status_cmd.add_argument("trial_id", nargs="?", help="Optional trial ID (e.g., trial-0001)")

    trial_status_cmd.add_argument("--queue", help="Inspect a resumable multi-trial queue by ID")
    trial_status_cmd.add_argument("--queues", action="store_true", help="List queue IDs and progress without task details")
    trial_resume_cmd = trial_subparsers.add_parser(
        "resume", help="Continue a saved queue after resolving a quota or environment block",
        description="Retry the unfinished slot only. Resume explicitly once the provider is available.",
    )
    add_unit_reference(trial_resume_cmd)
    trial_resume_cmd.add_argument("queue_id", help="Queue ID returned by trial run --trials N")

    trial_stop_cmd = trial_subparsers.add_parser(
        "stop",
        help="Stop a running or interrupted trial and write an `operator_stop` record",
    )
    add_unit_reference(trial_stop_cmd)
    trial_stop_cmd.add_argument("trial_id", help="Trial ID to stop (e.g., trial-0001)")
    trial_stop_cmd.add_argument("--note", help="Reason for stopping early (required when budget remains)")
    trial_stop_cmd.add_argument("--budget-remaining", action="append", default=[], metavar="NAME=NUMBER")
    trial_stop_cmd.add_argument("--wait-seconds", type=float, default=15.0, help="Seconds to wait for a live trial to finalize")

    judge_parser = subparsers.add_parser(
        "judge",
        help="Run clean acceptance judges, calibrate against near-miss negatives, and answer spec questions",
        description=(
            "Build clean judge packets (public criteria, grading policy, artifacts, and pristine diff; never producer "
            "transcripts, reasoning, self-reports by default, or cached spec answers), verify verbatim spec quotes, "
            "route by uncertainty category, calibrate judges in judges/<config-id>/calibration.json, and record owner "
            "answers to escalated spec questions applied as post-judging rules."
        ),
    )
    judge_subparsers = judge_parser.add_subparsers(dest="judge_command", required=True)

    judge_run_cmd = judge_subparsers.add_parser("run", help="Run a clean reading judge and cache its validated review")
    add_unit_reference(judge_run_cmd)
    judge_run_cmd.add_argument("--profile", required=True, help="Judge profile name from profiles/<name>.yaml")
    judge_run_cmd.add_argument("--config-id", help="Judge configuration identifier (defaults to <profile>-<policy>)")
    judge_run_cmd.add_argument("--trial", dest="trial_id", help="Trial ID to judge (reads exported/ and pristine snapshot)")
    judge_run_cmd.add_argument("--run-id", help="Run ID to judge")
    judge_run_cmd.add_argument("--submission", type=Path, help="Submitted workspace or file path")
    judge_run_cmd.add_argument("--artifact", action="append", default=[], type=Path, help="Extra artifact path to include (repeatable)")
    judge_run_cmd.add_argument("--pristine", type=Path, help="Pristine workspace path for diff generation")
    judge_run_cmd.add_argument("--pristine-snapshot", help="Recorded read-only pristine snapshot name for diff generation")
    judge_run_cmd.add_argument("--spec", type=Path, help="Specification file used for verbatim quote verification")
    judge_run_cmd.add_argument("--policy", type=Path, help="Override judge policy file (default: judges/policy.md or bundled v6)")
    judge_run_cmd.add_argument("--include-self-report", action="store_true", help="Include unverified stop-record claims checklist")
    judge_run_cmd.add_argument("--no-cache", action="store_true", help="Bypass review cache")

    judge_cal_cmd = judge_subparsers.add_parser(
        "calibrate",
        help="Calibrate a judge config on >=1 near-miss negative (must FAIL) and known-good (must PASS)",
    )
    add_unit_reference(judge_cal_cmd)
    judge_cal_cmd.add_argument("--config-id", required=True, help="Judge config ID stored at judges/<config-id>/calibration.json")
    judge_cal_cmd.add_argument("--profile", required=True, help="Judge profile name from profiles/<name>.yaml")
    judge_cal_cmd.add_argument(
        "--negative",
        action="append",
        required=True,
        metavar="[KIND:]PATH_OR_JSON",
        help="Near-miss negative (`graded_failure:PATH`, `mutation:PATH`, `degraded_artifact:PATH`, or JSON/@file; pristine alone is rejected)",
    )
    judge_cal_cmd.add_argument("--known-good", action="append", default=[], metavar="PATH", help="Known-good submission path that must PASS (repeatable)")
    judge_cal_cmd.add_argument("--pristine", type=Path, help="Pristine workspace path for diffing and pristine-rejection check")
    judge_cal_cmd.add_argument("--pristine-snapshot", help="Recorded pristine snapshot name for diffing and pristine-rejection check")
    judge_cal_cmd.add_argument("--spec", type=Path, help="Specification file")
    judge_cal_cmd.add_argument("--policy", type=Path, help="Override judge policy file")

    judge_questions_cmd = judge_subparsers.add_parser("questions", help="List grouped spec questions from escalations")
    add_unit_reference(judge_questions_cmd)
    judge_questions_cmd.add_argument("--status", choices=["open", "answered"], help="Filter by status")
    judge_questions_cmd.add_argument("--format", choices=["json", "table"], default="json")

    judge_answer_cmd = judge_subparsers.add_parser(
        "answer",
        help="Record a task owner's answer to a spec question (applied post-judging as a rule, never handed to judges)",
    )
    add_unit_reference(judge_answer_cmd)
    judge_answer_cmd.add_argument("question_id", help="Spec question ID (e.g., sq-0001)")
    judge_answer_cmd.add_argument("--open", dest="leave_open", action="store_true", help="Leave the behaviour open (either value is acceptable)")
    judge_answer_cmd.add_argument("--require-value", help="JSON literal value required by the owner for this question's fact(s)")
    judge_answer_cmd.add_argument("--option", help="Named option ID defined on the question")
    judge_answer_cmd.add_argument("--fact-value", action="append", default=[], metavar="KEY=JSON", help="Per-fact required JSON value (repeatable)")
    judge_answer_cmd.add_argument("--fact-open", action="append", default=[], metavar="KEY", help="Mark a specific fact open (repeatable)")
    judge_answer_cmd.add_argument("--answered-by", default="task_owner", help="Name or role of the person answering")
    judge_answer_cmd.add_argument("--note", help="Rationale for the answer")
    judge_answer_cmd.add_argument("--rescore-trial", help="Optional trial ID to rescore immediately using the updated rule cache")

    probe_parser = subparsers.add_parser(
        "probe",
        help="List and execute sandboxed judge probes across submission, original, and known-good subjects",
        description=(
            "Implement proposed probes via a sandboxed writer (with no access to the submission or known-good), run "
            "each probe in its own process with its own timeout, apply completion and known-good/regression screens, "
            "confirm FAILs with blind re-derivation and a second writer, apply cached spec answers as post-judging "
            "rules to every subject, and record executed_probe verdicts."
        ),
    )
    probe_subparsers = probe_parser.add_subparsers(dest="probe_command", required=True)

    probe_list_cmd = probe_subparsers.add_parser("list", help="List proposed and executed probes")
    add_unit_reference(probe_list_cmd)
    probe_list_cmd.add_argument("--trial", dest="trial_id", help="Trial ID")
    probe_list_cmd.add_argument("--run-id", help="Run ID")
    probe_list_cmd.add_argument("--review", type=Path, help="Explicit judge review JSON path")
    probe_list_cmd.add_argument("--format", choices=["json", "table"], default="json")

    probe_run_cmd = probe_subparsers.add_parser("run", help="Write and run probes in isolated processes and score outcomes")
    add_unit_reference(probe_run_cmd)
    probe_run_cmd.add_argument("--trial", dest="trial_id", help="Use this trial and its Docker image when present; unattached probes run on the host")
    probe_run_cmd.add_argument("--run-id", help="Run ID")
    probe_run_cmd.add_argument("--writer-profile", help="Sandboxed probe-writer profile (defaults to review's profile)")
    probe_run_cmd.add_argument("--derive-profile", help="FAIL-check re-derivation profile (defaults to review's profile)")
    probe_run_cmd.add_argument("--review", type=Path, help="Explicit judge review JSON path")
    probe_run_cmd.add_argument("--submission", type=Path, help="Submission workspace path")
    probe_run_cmd.add_argument("--pristine", type=Path, help="Pristine workspace path")
    probe_run_cmd.add_argument("--pristine-snapshot", help="Recorded pristine snapshot name")
    probe_run_cmd.add_argument("--known-good", type=Path, help="Optional known-good submission path")
    probe_run_cmd.add_argument("--spec", type=Path, help="Specification file")
    probe_run_cmd.add_argument("--probe-runner", help="Optional probe runner command template using {probe_dir}, {subject_dir}, {probe_id}")
    probe_run_cmd.add_argument("--probe-timeout", type=float, default=DEFAULT_PROBE_TIMEOUT_SECONDS, help="Per-probe timeout in seconds, including Docker setup")
    probe_run_cmd.add_argument("--no-fail-check", action="store_true", help="Skip the FAIL check (re-derivation + second writer)")
    probe_run_cmd.add_argument("--no-verdicts", action="store_true", help="Do not record executed_probe verdicts on the run")
    probe_run_cmd.add_argument("--rescore", action="store_true", help="Rescore existing recorded probe lines using current cached spec answers without rerunning probes")

    state_parser = subparsers.add_parser("state", help="Manage wait, stop, and resume states")
    state_subparsers = state_parser.add_subparsers(dest="state_command", required=True)

    wait_parser = state_subparsers.add_parser("wait", help="Mark a unit as waiting")
    add_unit_reference(wait_parser)
    wait_parser.add_argument("--reason", required=True)
    wait_parser.add_argument("--next-action", required=True)
    wait_parser.add_argument("--resume-after")
    wait_parser.add_argument("--resume-condition")

    stop_parser = state_subparsers.add_parser("stop", help="Mark a unit as stopped")
    add_unit_reference(stop_parser)
    stop_parser.add_argument("--reason", required=True)
    stop_parser.add_argument("--next-action")

    resume_parser = state_subparsers.add_parser("resume", help="Return a unit to active state")
    add_unit_reference(resume_parser)
    resume_parser.add_argument("--reason", default="manual_resume")
    resume_parser.add_argument("--next-action")

    return parser


def coerce_cli_value(value: str) -> object:
    lowered = value.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    return value


def split_pair(value: str, flag: str) -> tuple[str, str]:
    key, separator, rest = value.partition("=")
    if not separator or not key.strip():
        raise HarneloopError(f"{flag} must use NAME=VALUE: {value!r}")
    return key.strip(), rest.strip()


def parse_budget(values: list[str], flag: str) -> dict[str, int | float]:
    budget: dict[str, int | float] = {}
    for value in values:
        key, text = split_pair(value, flag)
        try:
            budget[key] = int(text)
        except ValueError:
            try:
                budget[key] = float(text)
            except ValueError:
                raise HarneloopError(f"{flag} needs a number: {value!r}") from None
    return budget


def parse_claims(values: list[str], check_values: list[str] | None = None) -> list[dict[str, object]]:
    claims: list[dict[str, object]] = []
    by_id: dict[str, dict[str, object]] = {}
    for value in values:
        criterion, rest = split_pair(value, "--claim")
        status, _, evidence_ref = rest.partition(":")
        entry: dict[str, object] = {
            "id": criterion,
            "claimed_status": status.strip(),
            "evidence_ref": evidence_ref.strip() or None,
        }
        claims.append(entry)
        by_id[criterion] = entry
    for raw_check in check_values or []:
        criterion, command = split_pair(raw_check, "--check")
        if not command:
            raise HarneloopError(f"--check needs a nonempty command after `{criterion}=`: {raw_check!r}")
        if criterion not in by_id:
            raise HarneloopError(f"--check references criterion `{criterion}` which was not listed in --claim")
        checks_list = by_id[criterion].setdefault("checks", [])
        assert isinstance(checks_list, list)
        checks_list.append(command)
    return claims


def stop_record_arguments(args: argparse.Namespace) -> dict:
    flags = [
        args.reason,
        args.stopped_by,
        args.note,
        *args.claim,
        *args.check,
        *args.budget_used,
        *args.budget_remaining,
        *args.unverified,
    ]
    if args.record is not None:
        if any(value is not None for value in flags):
            raise HarneloopError("--record replaces the other stop options; pass one or the other")
        return parse_stop_record(read_json_object(args.record))
    if args.reason is None:
        raise HarneloopError("Give --reason, or a JSON stop record with --record")
    return {
        "reason": args.reason,
        "stopped_by": args.stopped_by,
        "criteria": parse_claims(args.claim, args.check),
        "budget_used": parse_budget(args.budget_used, "--budget-used"),
        "budget_remaining": parse_budget(args.budget_remaining, "--budget-remaining"),
        "unverified": args.unverified,
        "note": args.note,
    }


def read_json_object(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise HarneloopError(f"Cannot read JSON input: {error}") from error
    if not isinstance(data, dict):
        raise HarneloopError("JSON input must be an object")
    return data


def _parse_json_spec(raw: str, flag: str) -> dict:
    text = raw.strip()
    if text.startswith("@"):
        return read_json_object(Path(text[1:]))
    try:
        data = json.loads(text)
    except ValueError as error:
        raise HarneloopError(f"{flag} must be a JSON object or @path/to/file.json: {error}") from error
    if not isinstance(data, dict):
        raise HarneloopError(f"{flag} must decode to a JSON object")
    return data


def _split_optional_id(raw: str, prefix: str, index: int) -> tuple[str, str]:
    if "=" in raw:
        candidate_id, value = raw.split("=", 1)
        if candidate_id.strip() and all(ch.isalnum() or ch in "._-" for ch in candidate_id.strip()):
            return candidate_id.strip(), value.strip()
    return (prefix if index == 1 else f"{prefix}-{index}"), raw.strip()


def _parse_threshold(expr: str) -> tuple[str, float]:
    text = expr.strip()
    for op in (">=", "<=", "==", "!=", ">", "<"):
        if text.startswith(op):
            number_text = text[len(op) :].strip()
            try:
                value = float(number_text)
            except ValueError:
                raise HarneloopError(f"--threshold needs a number after `{op}`: {expr!r}") from None
            return op, value
    raise HarneloopError(f"--threshold must start with one of {', '.join(THRESHOLD_OPS)}: {expr!r}")


def _build_criteria_add_kwargs(args: argparse.Namespace) -> dict:
    if args.check_command and args.command_arg:
        raise HarneloopError("Use either --command or --command-arg, not both")
    command: str | list[str] | None = None
    if args.command_arg:
        command = list(args.command_arg)
    elif args.check_command is not None:
        command = args.check_command

    expected: dict | None = None
    has_expected_flags = any(
        value is not None
        for value in (
            args.expected_exit_code,
            args.expected_contains,
            args.expected_equals,
            args.expected_regex,
            args.threshold,
            args.threshold_regex,
            args.threshold_json_path,
        )
    )
    if has_expected_flags:
        expected = {}
        if args.expected_exit_code is not None:
            raw_code = args.expected_exit_code.strip().lower()
            if raw_code in {"any", "null", "none"}:
                expected["exit_code"] = None
            else:
                try:
                    expected["exit_code"] = int(raw_code)
                except ValueError:
                    raise HarneloopError(f"--expected-exit-code must be an integer or `any`: {args.expected_exit_code!r}") from None
        if args.expected_contains is not None:
            expected["stdout_contains"] = args.expected_contains
        if args.expected_equals is not None:
            expected["stdout_equals"] = args.expected_equals
        if args.expected_regex is not None:
            expected["stdout_regex"] = args.expected_regex
        if args.threshold is not None:
            op, value = _parse_threshold(args.threshold)
            threshold: dict = {"op": op, "value": value}
            if args.threshold_regex is not None:
                threshold["regex"] = args.threshold_regex
            if args.threshold_json_path is not None:
                threshold["json_path"] = args.threshold_json_path
            expected["threshold"] = threshold
        elif args.threshold_regex is not None or args.threshold_json_path is not None:
            raise HarneloopError("--threshold-regex and --threshold-json-path require --threshold")

    negative_controls: list[dict] = []
    for idx, item in enumerate(args.pristine_path, start=1):
        cid, path_value = _split_optional_id(item, "pristine", idx)
        negative_controls.append({"id": cid, "kind": "pristine", "path": path_value})
    for idx, item in enumerate(args.pristine_snapshot, start=1):
        cid, snap_value = _split_optional_id(item, "pristine-snapshot" if args.pristine_path else "pristine", idx)
        negative_controls.append({"id": cid, "kind": "pristine", "snapshot": snap_value})
    for idx, item in enumerate(args.mutation, start=1):
        cid, script_value = _split_optional_id(item, "mutation", idx)
        control: dict = {"id": cid, "kind": "mutation", "script": script_value}
        if args.mutation_workspace:
            control["workspace"] = args.mutation_workspace
        negative_controls.append(control)
    for idx, item in enumerate(args.artifact_control, start=1):
        cid = "artifact" if idx == 1 else f"artifact-{idx}"
        if "=" in item:
            target_val, source_val = item.split("=", 1)
            negative_controls.append({"id": cid, "kind": "artifact", "source": source_val.strip(), "target": target_val.strip()})
        else:
            negative_controls.append({"id": cid, "kind": "artifact", "source": item.strip()})
    for item in args.negative_control:
        negative_controls.append(_parse_json_spec(item, "--negative-control"))

    positive_controls: list[dict] = []
    for idx, item in enumerate(args.positive_path, start=1):
        cid, path_value = _split_optional_id(item, "positive", idx)
        positive_controls.append({"id": cid, "kind": "workspace", "path": path_value})
    for idx, item in enumerate(args.positive_artifact, start=1):
        cid = "positive-artifact" if idx == 1 else f"positive-artifact-{idx}"
        if "=" in item:
            target_val, source_val = item.split("=", 1)
            positive_controls.append({"id": cid, "kind": "artifact", "source": source_val.strip(), "target": target_val.strip()})
        else:
            positive_controls.append({"id": cid, "kind": "artifact", "source": item.strip()})
    for item in args.positive_control:
        positive_controls.append(_parse_json_spec(item, "--positive-control"))

    return {
        "criterion_id": args.criterion_id,
        "statement": args.statement,
        "source": args.source,
        "kind": args.kind,
        "command": command,
        "expected": expected,
        "timeout_seconds": args.timeout,
        "check_files": args.check_file or None,
        "rubric": args.rubric,
        "reference_images": args.reference_image or None,
        "uncertainty_categories": args.uncertainty_category or None,
        "negative_controls": negative_controls,
        "positive_controls": positive_controls or None,
        "replace": args.replace,
    }


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command is None:
            if not sys.stdin.isatty():
                parser.print_help()
                return 2
            from .interactive import run_interactive_menu

            return run_interactive_menu()

        if hasattr(args, "unit") and args.command != "units":
            args.unit = resolve_unit_reference(args.unit)

        if args.command == "mcp":
            from .mcp import serve

            return serve(args.unit)

        if args.command == "benchmark":
            if args.benchmark_command == "create":
                data = create_benchmark(args.unit, args.benchmark_id, read_json_object(args.manifest))
            elif args.benchmark_command == "show":
                data = read_benchmark(args.unit, args.benchmark_id)
            elif args.benchmark_command == "bind":
                from .benchmarks import bind_benchmark_candidate
                data = bind_benchmark_candidate(args.unit, args.benchmark_id, args.candidate_id)
            elif args.benchmark_command == "compare":
                data = compare_benchmark(args.unit, args.benchmark_id, candidate_id=args.candidate_id)
            else:
                row = read_json_object(args.result)
                required = {"observed_conditions", "arm", "task_id", "trial", "run_id", "score", "artifact_ids"}
                allowed = required | {"status", "reason", "metrics"}
                if set(row) - allowed or required - set(row):
                    raise HarneloopError("Benchmark result has unknown fields or is missing required fields")
                data = record_benchmark_result(args.unit, args.benchmark_id, **row)
            print(json.dumps(data, indent=2))
            return 0

        if args.command == "refine":
            if args.refine_command == "compose":
                candidate = compose_candidates(args.unit, args.candidate_id, args.summary)
                data = read_candidate(args.unit, candidate.name)
            elif args.refine_command == "learn":
                data = add_lesson(args.unit, args.cue, args.lesson, args.run_id, args.artifact_id)
            else:
                data = list_lessons(args.unit, args.query)
            print(json.dumps(data, indent=2))
            return 0

        if args.command == "onboard":
            if args.format == "json":
                print(json.dumps(render_onboarding_json(), indent=2))
            else:
                print(render_onboarding_markdown(), end="")
            return 0

        if args.command == "intake":
            if args.intake_command == "status":
                data = read_intake(args.unit)
                print(json.dumps(data, indent=2) if args.format == "json" else render_intake_markdown(data), end="" if args.format == "markdown" else "\n")
                return 0
            if args.intake_command == "resolve":
                data = resolve_intake_field(
                    args.unit,
                    args.field,
                    value=args.value,
                    status=args.status,
                    source=args.source,
                )
                print(json.dumps(data["fields"][args.field], indent=2))
                return 0
            if args.intake_command == "acknowledge":
                data = acknowledge_intake(args.unit, basis=args.basis, note=args.note)
                print(json.dumps(data["acknowledgement"], indent=2))
                return 0

        if args.command == "setup":
            if not sys.stdin.isatty():
                print("error: `harneloop setup` requires an interactive terminal", file=sys.stderr)
                return 2
            from .interactive import run_interactive_setup

            return run_interactive_setup(args.home)

        if args.command == "settings":
            if args.settings_command == "show":
                print(json.dumps(load_preferences(args.home), indent=2))
                return 0
            if args.settings_command == "set":
                updated = update_preference(args.home, args.key, coerce_cli_value(args.value))
                print(json.dumps(updated, indent=2))
                return 0

        if args.command == "units":
            if args.units_command == "list":
                units = list_registered_units(args.home)
                if not units:
                    print("No registered harness units.")
                    return 0
                for unit in units:
                    print(f"{unit.get('id')}\t{unit.get('name')}\t{unit.get('path')}")
                return 0
            if args.units_command == "register":
                if not (args.unit / "unit.yaml").exists():
                    raise HarneloopError(f"Not a Harneloop harness unit: {args.unit}")
                record = register_unit(args.home, args.unit)
                print(f"Registered harness unit: {record['name']} ({record['id']})")
                return 0
            if args.units_command == "remove":
                removed = remove_registered_unit(args.home, args.unit_id_or_path)
                print("Removed harness unit registry entry." if removed else "No matching harness unit found.")
                return 0

        if args.command == "init-unit":
            path = init_unit(args.path, args.id, args.name, args.template)
            print(f"Created harness unit: {path}")
            if not args.no_register:
                record = register_unit(args.home, path)
                print(f"Registered harness unit: {record['name']} ({record['id']})")
            return 0

        if args.command == "upgrade-unit":
            created = upgrade_unit_protocol(args.unit)
            if created:
                print("Added protocol files:")
                for path in created:
                    print(f"- {path}")
            else:
                print("Harness unit already uses the current protocol.")
            return 0

        if args.command == "template" and args.template_command == "list":
            for template in list_templates():
                print(template)
            return 0

        if args.command == "target" and args.target_command == "set":
            brief = set_target_brief(
                args.unit,
                task=args.task,
                success=args.success,
                artifact_kind=args.artifact_kind,
                risk=args.risk,
            )
            print(json.dumps(brief, indent=2))
            return 0

        if args.command == "environment":
            if args.environment_command == "connect":
                provider_commands: dict[str, str] | None = None
                if args.provider_cmd:
                    provider_commands = {}
                    for item in args.provider_cmd:
                        op, cmd = split_pair(item, "--provider-cmd")
                        provider_commands[op] = cmd
                contract = connect_environment(
                    args.unit,
                    name=args.name,
                    mode=args.mode,
                    description=args.description,
                    run_command=args.run_command,
                    artifact_path=args.artifact_path,
                    interaction_mode=args.interaction_mode,
                    tool=args.tool,
                    notes=args.note,
                    provider=args.provider,
                    workspace_source=args.workspace_source,
                    docker_image=args.docker_image,
                    docker_workdir=args.docker_workdir,
                    docker_mount_mode=args.docker_mount_mode,
                    export_path=args.export_path or None,
                    provider_commands=provider_commands,
                )
                print(json.dumps(contract, indent=2))
                return 0
            if args.environment_command == "status":
                print(render_environment_status(args.unit), end="")
                return 0

        if args.command == "candidate":
            if args.candidate_command == "create":
                path = create_candidate(
                    args.unit,
                    args.summary,
                    args.kind,
                    plane=args.plane,
                    validation_tier=args.validation_tier,
                )
                print(f"Created candidate: {path.name}")
                return 0
            if args.candidate_command == "list":
                records = list_candidates(args.unit, include_closed=args.include_closed)
                if args.format == "json":
                    print(json.dumps(records, indent=2))
                elif not records:
                    print("No matching candidates.")
                else:
                    for record in records:
                        print(
                            f"{record.get('id')}\t{record.get('status')}\t{record.get('plane', record.get('kind'))}\t"
                            f"{record.get('validation_tier', 'legacy')}\t{record.get('summary')}"
                        )
                return 0
            if args.candidate_command == "show":
                print(json.dumps(read_candidate(args.unit, args.candidate_id), indent=2))
                return 0
            if args.candidate_command == "stage":
                record = set_candidate_status(args.unit, args.candidate_id, args.status)
                print(json.dumps(record, indent=2))
                return 0
            if args.candidate_command == "rebase":
                record = rebase_candidate(args.unit, args.candidate_id)
                print(json.dumps(record, indent=2))
                return 0

        if args.command == "attempt":
            if args.attempt_command == "plan":
                attempt = create_attempt_plan(
                    args.unit,
                    goal=args.goal,
                    method=args.method,
                    action=args.action,
                    expected_artifact=args.expected_artifact,
                    success_check=args.success_check,
                    note=args.note,
                    criterion=args.criterion,
                )
                print(json.dumps(attempt, indent=2))
                return 0
            if args.attempt_command == "observe":
                observation = add_attempt_observation(
                    args.unit,
                    args.attempt_id,
                    summary=args.summary,
                    outcome=args.outcome,
                    run_id=args.run_id,
                    finding=args.finding,
                )
                print(json.dumps(observation, indent=2))
                return 0
            if args.attempt_command == "conclude":
                deprecation = "warning: --outcome is deprecated and ignored; the outcome is derived from recorded verdicts"
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", DeprecationWarning)
                        conclusion = conclude_attempt(
                            args.unit,
                            args.attempt_id,
                            run_id=args.run_id,
                            outcome=args.outcome,
                            decision=args.decision,
                            summary=args.summary,
                            confidence=args.confidence,
                            question=args.question,
                        )
                except HarneloopError:
                    if args.outcome is not None:
                        print(f"{deprecation}.", file=sys.stderr)
                    raise
                if args.outcome is not None:
                    print(f"{deprecation} (derived `{conclusion['outcome']}`, claimed `{args.outcome}`).", file=sys.stderr)
                print(json.dumps(conclusion, indent=2))
                return 0

        if args.command == "candidate" and args.candidate_command == "evidence":
            if args.evidence_command == "add":
                record = add_evidence(
                    args.unit,
                    args.candidate_id,
                    kind=args.kind,
                    summary=args.summary,
                    outcome=args.outcome,
                    run_id=args.run_id,
                    artifact_id=args.artifact_id,
                    path=args.path,
                    validation_tier=args.validation_tier,
                )
                print(json.dumps(record, indent=2))
                return 0

        if args.command == "promote":
            path = promote_candidate(
                args.unit,
                args.candidate_id,
                args.version,
                args.summary,
                require_evidence=not args.allow_missing_evidence,
            )
            print(f"Promoted {args.candidate_id} to {path.name}")
            return 0

        if args.command == "rollback":
            path = rollback_unit(args.unit, args.version)
            print(f"Rolled back to {path.name}")
            return 0

        if args.command == "package":
            output = package_unit(args.unit, args.output, args.profile, args.version)
            print(f"Created package: {output}")
            return 0

        if args.command == "export":
            output = export_unit(args.unit, args.adapter, args.output)
            print(f"Created {args.adapter} export: {output}")
            return 0

        if args.command == "validate":
            issues = validate_unit(args.unit)
            if issues:
                for issue in issues:
                    print(f"{issue.path}: {issue.message}", file=sys.stderr)
                return 1
            print("Unit is valid")
            return 0

        if args.command == "status":
            state = read_state(args.unit)
            if args.format == "markdown":
                print(render_state_markdown(state), end="")
            else:
                print(json.dumps(state, indent=2))
            return 0

        if args.command == "brief":
            data = build_session_brief_data(args.unit, stale_after_days=args.stale_after_days)
            if args.format == "json":
                print(json.dumps(data, indent=2))
            else:
                print(render_session_brief_markdown(data), end="")
            return 0

        if args.command == "doctor":
            checks = run_doctor(args.cwd)
            if args.json_output:
                print(json.dumps([check.to_dict() for check in checks], indent=2))
            else:
                for check in checks:
                    label = "OK" if check.ok else "FAIL"
                    print(f"{label} {check.name}: {check.detail}")
            return 0 if all(check.ok for check in checks) else 1

        if args.command == "run":
            if args.run_command == "start":
                benchmark_fields = {}
                if any(value is not None for value in [args.benchmark_id, args.benchmark_task_id, args.benchmark_trial, args.benchmark_arm]):
                    benchmark_fields = {"benchmark_id": args.benchmark_id, "benchmark_task_id": args.benchmark_task_id,
                                        "benchmark_trial": args.benchmark_trial, "benchmark_arm": args.benchmark_arm}
                path = start_run(args.unit, args.task, args.candidate_id, args.attempt_id, **benchmark_fields)
                print(f"Started run: {path.name}")
                return 0
            if args.run_command == "stop":
                record = record_stop(args.unit, args.run_id, **stop_record_arguments(args))
                print(json.dumps(record, indent=2))
                return 0
            if args.run_command == "finish":
                record = finish_run(args.unit, args.run_id, args.status, args.summary)
                print(json.dumps(record, indent=2))
                return 0

        if args.command == "verdict":
            if args.verdict_command == "add":
                data = add_verdict(
                    args.unit,
                    args.run_id,
                    criterion=args.criterion,
                    result=args.result,
                    source=args.source,
                    evidence_ref=args.evidence_ref,
                    negative_control=args.negative_control,
                    judge_config=args.judge_config,
                    reviewer=args.reviewer,
                    note=args.note,
                )
            else:
                data = list_verdicts(args.unit, args.run_id)
            print(json.dumps(data, indent=2))
            return 0

        if args.command == "criteria":
            if args.criteria_command == "add":
                data = add_criterion(args.unit, **_build_criteria_add_kwargs(args))
                print(json.dumps(data, indent=2))
                return 0
            if args.criteria_command == "list":
                rows = list_criteria(args.unit)
                if args.format == "json":
                    print(json.dumps(rows, indent=2))
                elif not rows:
                    print("No criteria declared.")
                else:
                    for row in rows:
                        print(f"{row['id']}\t{row['kind']}\t{row['proof_status']}\t{row['statement']}")
                return 0
            if args.criteria_command == "prove":
                report = prove_criteria(
                    args.unit,
                    workspace=args.workspace,
                    criterion_ids=args.criterion or None,
                )
                print(json.dumps(report, indent=2))
                if args.strict and not report["all_discriminating"]:
                    return 1
                return 0
            if args.criteria_command == "snapshot":
                manifest = record_pristine_snapshot(args.unit, args.source, snapshot_id=args.name, force=args.force)
                print(json.dumps(manifest, indent=2))
                return 0

        if args.command == "profile":
            if args.profile_command == "add":
                if args.target_command and args.command_arg:
                    raise HarneloopError("Use either --command or --command-arg, not both")
                target_cmd = list(args.command_arg) if args.command_arg else args.target_command
                budget: dict[str, int | float] = {}
                if args.wall_seconds is not None:
                    budget["wall_seconds"] = args.wall_seconds
                if args.max_tool_calls is not None:
                    budget["tool_calls"] = args.max_tool_calls
                if args.max_tokens is not None:
                    budget["tokens"] = args.max_tokens
                context_policy: dict[str, int | float | None] = {}
                if args.compaction_threshold is not None:
                    context_policy["compaction_threshold"] = args.compaction_threshold
                if args.history_cap is not None:
                    context_policy["history_cap"] = args.history_cap
                if args.keep_recent_turns is not None:
                    context_policy["keep_recent_turns"] = args.keep_recent_turns
                tools_arg = [] if args.no_tools else args.tool
                data = add_profile(
                    args.unit,
                    name=args.name,
                    adapter=args.adapter,
                    model=args.model,
                    effort=args.effort,
                    capability_tier=args.capability_tier,
                    isolation=args.isolation,
                    budget=budget,
                    context_policy=context_policy or None,
                    repair_turns=args.repair_turns,
                    tools=tools_arg,
                    permission_mode=args.permission_mode,
                    sandbox=args.sandbox,
                    command=target_cmd,
                    binary=args.binary,
                    extra_args=args.extra_arg or None,
                    replace=args.replace,
                )
                print(json.dumps(data, indent=2))
                return 0
            if args.profile_command == "list":
                rows = list_profiles(args.unit)
                if args.format == "json":
                    print(json.dumps(rows, indent=2))
                elif not rows:
                    print("No profiles declared.")
                else:
                    for row in rows:
                        print(
                            f"{row['name']}\t{row['adapter']}\t{row.get('model') or '-'}\t"
                            f"{row.get('effort') or '-'}\t{row['capability_tier']}\t{row['isolation']}"
                        )
                return 0
            if args.profile_command == "test":
                report = test_profile(args.unit, args.profile_name)
                print(json.dumps(report, indent=2))
                return 0 if report.get("ok") else 1

        if args.command == "trial":
            if args.trial_command == "run":
                report = run_trials(
                    args.unit,
                    trials=args.trials,
                    persistent=True,
                    profile_name=args.profile,
                    arm=args.arm,
                    task=args.task,
                    candidate_id=args.candidate_id,
                    attempt_id=args.attempt_id,
                    provider_kind=args.provider,
                    workspace_source=args.workspace_source,
                    docker_image=args.docker_image,
                    docker_workdir=args.docker_workdir,
                    docker_mount_mode=args.docker_mount_mode,
                    export_paths=args.export_path,
                    keep_workspace=args.keep_workspace,
                    judge_profile=args.judge_profile,
                    judge_config_id=args.judge_config_id,
                    probe_writer_profile=args.probe_writer_profile,
                    derive_profile=args.derive_profile,
                    judge_policy=args.judge_policy,
                    known_good_path=args.known_good,
                    judge_spec_path=args.judge_spec,
                    probe_timeout_seconds=args.probe_timeout,
                    run_fail_check=not args.no_fail_check,
                    judge_include_self_report=args.judge_include_self_report,
                    judge_use_cache=not args.judge_no_cache,
                )
                print(json.dumps(report, indent=2))
                return 0
            if args.trial_command == "resume":
                from .trial_queue import resume_queue

                print(json.dumps(resume_queue(args.unit, args.queue_id), indent=2))
                return 0
            if args.trial_command == "status":
                if sum(bool(item) for item in (args.queue, args.queues, args.trial_id)) > 1:
                    raise HarneloopError("Choose one trial ID, --queue or --queues")
                if args.queues:
                    from .trial_queue import list_queues

                    data = list_queues(args.unit)
                elif args.queue:
                    from .trial_queue import queue_status

                    data = queue_status(args.unit, args.queue)
                else:
                    data = trial_status(args.unit, args.trial_id)
                print(json.dumps(data, indent=2))
                return 0
            if args.trial_command == "stop":
                rem = parse_budget(args.budget_remaining, "--budget-remaining") if args.budget_remaining else None
                data = stop_trial(
                    args.unit,
                    args.trial_id,
                    note=args.note,
                    budget_remaining=rem,
                    wait_seconds=args.wait_seconds,
                )
                print(json.dumps(data, indent=2))
                return 0

        if args.command == "judge":
            if args.judge_command == "run":
                data = run_judge(
                    args.unit,
                    profile_name=args.profile,
                    config_id=args.config_id,
                    trial_id=args.trial_id,
                    run_id=args.run_id,
                    submission_path=args.submission,
                    artifact_paths=args.artifact,
                    pristine_path=args.pristine,
                    pristine_snapshot=args.pristine_snapshot,
                    spec_path=args.spec,
                    policy_path=args.policy,
                    include_self_report=args.include_self_report,
                    use_cache=not args.no_cache,
                )
                print(json.dumps(data, indent=2))
                return 0
            if args.judge_command == "calibrate":
                negatives: list[dict] = []
                for idx, raw_neg in enumerate(args.negative, start=1):
                    text = raw_neg.strip()
                    if text.startswith("{") or text.startswith("@"):
                        parsed_neg = _parse_json_spec(text, "--negative")
                        parsed_neg.setdefault("id", f"neg-{idx}")
                        negatives.append(parsed_neg)
                    else:
                        kind_prefix, sep, rest = text.partition(":")
                        if sep and kind_prefix in {"mutation", "graded_failure", "degraded_artifact", "pristine"}:
                            negatives.append({"id": f"neg-{idx}", "kind": kind_prefix, "path": rest.strip()})
                        else:
                            negatives.append({"id": f"neg-{idx}", "kind": "graded_failure", "path": text})
                known_goods = [{"id": f"known-good-{idx}", "path": item} for idx, item in enumerate(args.known_good, start=1)]
                data = calibrate_judge(
                    args.unit,
                    config_id=args.config_id,
                    profile_name=args.profile,
                    negatives=negatives,
                    known_goods=known_goods,
                    pristine_path=args.pristine,
                    pristine_snapshot=args.pristine_snapshot,
                    spec_path=args.spec,
                    policy_path=args.policy,
                )
                print(json.dumps(data, indent=2))
                return 0 if data.get("calibrated") else 1
            if args.judge_command == "questions":
                rows = list_spec_questions(args.unit, status=args.status)
                if args.format == "json":
                    print(json.dumps(rows, indent=2))
                elif not rows:
                    print("No spec questions.")
                else:
                    for row in rows:
                        print(f"{row.get('id')}\t{row.get('status')}\t{row.get('escalation_kind')}\t{row.get('question')}")
                return 0
            if args.judge_command == "answer":
                fact_rules: dict[str, dict] | None = None
                if args.fact_value or args.fact_open:
                    fact_rules = {}
                    for pair in args.fact_value:
                        fkey, raw_val = split_pair(pair, "--fact-value")
                        try:
                            parsed_val = json.loads(raw_val)
                        except ValueError as exc:
                            raise HarneloopError(f"--fact-value `{fkey}` must be valid JSON: {exc}") from None
                        fact_rules[fkey] = {"open": False, "value": parsed_val}
                    for fkey in args.fact_open:
                        fact_rules[fkey.strip()] = {"open": True, "value": None}
                kwargs: dict = {
                    "option": args.option,
                    "leave_open": args.leave_open,
                    "fact_rules": fact_rules,
                    "answered_by": args.answered_by,
                    "note": args.note,
                }
                if args.require_value is not None:
                    try:
                        kwargs["required_value"] = json.loads(args.require_value)
                    except ValueError as exc:
                        raise HarneloopError(f"--require-value must be valid JSON: {exc}") from None
                data = answer_spec_question(args.unit, args.question_id, **kwargs)
                if args.rescore_trial:
                    rescored = run_probes(args.unit, trial_id=args.rescore_trial, rescore_only=True)
                    data = {"question": data, "rescored_evaluation": rescored.get("evaluation")}
                print(json.dumps(data, indent=2))
                return 0

        if args.command == "probe":
            if args.probe_command == "list":
                rows = list_probes(args.unit, trial_id=args.trial_id, run_id=args.run_id, review_path=args.review)
                if args.format == "json":
                    print(json.dumps(rows, indent=2))
                elif not rows:
                    print("No probes found.")
                else:
                    for row in rows:
                        print(
                            f"{row['id']}\t{row.get('strength') or '-'}\t{row.get('submission_status') or 'pending'}\t"
                            f"{row.get('fact_count', 0)} facts\t{row.get('clause') or ''}"
                        )
                return 0
            if args.probe_command == "run":
                data = run_probes(
                    args.unit,
                    writer_profile=args.writer_profile,
                    derive_profile=args.derive_profile,
                    trial_id=args.trial_id,
                    run_id=args.run_id,
                    review_path=args.review,
                    submission_path=args.submission,
                    pristine_path=args.pristine,
                    pristine_snapshot=args.pristine_snapshot,
                    known_good_path=args.known_good,
                    spec_path=args.spec,
                    probe_runner=args.probe_runner,
                    probe_timeout_seconds=args.probe_timeout,
                    run_fail_check_flag=not args.no_fail_check,
                    record_verdicts=not args.no_verdicts,
                    rescore_only=args.rescore,
                )
                print(json.dumps(data, indent=2))
                return 0

        if args.command == "artifact" and args.artifact_command == "add":
            record = add_artifact(
                args.unit,
                args.run_id,
                args.source,
                kind=args.kind,
                description=args.description,
                name=args.name,
            )
            print(json.dumps(record, indent=2))
            return 0

        if args.command == "state":
            if args.state_command == "wait":
                state = mark_waiting(
                    args.unit,
                    args.reason,
                    args.next_action,
                    resume_after=args.resume_after,
                    resume_condition=args.resume_condition,
                )
            elif args.state_command == "stop":
                state = mark_stopped(args.unit, args.reason, args.next_action)
            elif args.state_command == "resume":
                state = mark_active(args.unit, args.reason, args.next_action)
            else:
                parser.error("Unknown state command")
            print(json.dumps(state, indent=2))
            return 0

    except HarneloopError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    parser.error("Unhandled command")
    return 2
