from __future__ import annotations

from typing import Any


ONBOARDING_QUESTIONS: list[dict[str, str]] = [
    {
        "id": "harness_goal",
        "question": "What should this harness help an agent get better at?",
        "records": "target.task",
    },
    {
        "id": "usage_context",
        "question": "Where will the harness be used, such as a coding-agent workflow, an app agent, research, or internal automation?",
        "records": "target.context, environment.notes",
    },
    {
        "id": "success_strategy",
        "question": "How should success criteria be handled?",
        "records": "target.success",
        "suggested_answers": "let the agent propose criteria, provide exact success criteria, or decide after the first baseline attempt",
    },
    {
        "id": "validation_preference",
        "question": "How should results be validated?",
        "records": "target.artifact_kinds, preferences.validation.mode, runs.artifacts",
        "suggested_answers": "best validation quality, visual/artifact-first, balanced, resource-efficient, or let the agent decide",
    },
    {
        "id": "environment_status",
        "question": "Does a testing environment already exist, partly exist, need to be built, or is that not clear yet?",
        "records": "environment.mode, environment.interaction_mode",
    },
]


OPTIONAL_ONBOARDING_FOLLOW_UPS: list[dict[str, str]] = [
    {
        "id": "constraints_and_gates",
        "question": "Are there constraints, protected areas, human review points, or cost/time limits the harness must obey?",
        "records": "environment.notes, promotion.policy, unit constraints",
    },
]


CONTEXT_FIELDS: list[dict[str, str]] = [
    {
        "name": "Adaptive intake",
        "captures": "which important context is confirmed, delegated, inferred, unknown, or not applicable",
        "command": "harneloop intake status <harness-unit>; then resolve relevant fields and acknowledge confirmation or delegation",
    },
    {
        "name": "Operational map",
        "captures": "the current working understanding of workflow, artifacts, evidence, environment assumptions, reset paths, capability gaps, constraints, and open questions",
        "command": "update operational-map.md after inspecting the real workspace and whenever the unit workflow changes",
    },
    {
        "name": "Target brief",
        "captures": "task, success criteria, artifact kinds, and known risks",
        "command": "harneloop target set <harness-unit> --task ... --success ... --artifact-kind ... --risk ...",
    },
    {
        "name": "Environment contract",
        "captures": "existing, assisted, or managed setup plus command, MCP, manual, or custom interaction mode",
        "command": "harneloop environment connect <harness-unit> --mode existing --interaction-mode mcp --tool ...",
    },
    {
        "name": "Criteria and proofs",
        "captures": "computed, judged, and visual criteria in criteria.yaml with negative controls proved in temporary copies before trials",
        "command": "harneloop criteria add <harness-unit> --id ... --kind computed --statement ... --source ... --command ...; then harneloop criteria prove <harness-unit>",
    },
    {
        "name": "Target profiles and trials",
        "captures": "unit-local target profiles in profiles/<name>.yaml, optional candidate-owned completion gates (agent-facing/gate.yaml), and isolated baseline or candidate trials recorded under trials/trial-NNNN/",
        "command": "harneloop profile add <harness-unit> --name ... --adapter ...; then harneloop trial run <harness-unit> --profile ... --arm baseline --task ...",
    },
    {
        "name": "Judges, probes, and calibration",
        "captures": "clean judge reviews with verbatim spec-quote checks, uncertainty-category routing, sandboxed per-probe execution, FAIL checks, near-miss calibration under judges/<config-id>/calibration.json, and cached owner spec answers applied post-judging",
        "command": "harneloop judge calibrate <harness-unit> --config-id ... --profile ... --negative ...; then harneloop judge run / harneloop probe run / harneloop judge answer",
    },
    {
        "name": "Attempt plan",
        "captures": "the agent-authored workflow for producing and inspecting task-relevant artifacts, freezing criteria from criteria.yaml when present",
        "command": "harneloop attempt plan <harness-unit> --goal ... --method ... --expected-artifact ...",
    },
    {
        "name": "Run and artifact records",
        "captures": "what happened during an attempt and which concrete artifacts were inspected",
        "command": "harneloop run start <harness-unit> --task ...; then harneloop artifact add <harness-unit> <run-id> <path> --kind ...",
    },
    {
        "name": "Stop record",
        "captures": "why the run stopped, the claimed status of each criterion, budget used and remaining, and what was not checked",
        "command": "harneloop run stop <harness-unit> <run-id> --reason ... --claim <criterion>=met:<evidence-ref>",
    },
    {
        "name": "Verdicts",
        "captures": "one result per criterion and what backs it: a discriminating check, an executed probe, a check, a judge, or a person's review",
        "command": "harneloop verdict add <harness-unit> <run-id> --criterion ... --result ... --source ... --evidence-ref ...",
    },
    {
        "name": "Candidate batches and evidence",
        "captures": "which independent harness, evaluation, or infrastructure changes are open and what validation supports promotion",
        "command": "harneloop candidate list <harness-unit>; create classified candidates, mark coherent batches ready, and attach tier-appropriate evidence",
    },
    {
        "name": "Attempt conclusion",
        "captures": "the outcome derived from verdicts, expected-artifact coverage, confidence, and the next lifecycle decision with its reason",
        "command": "harneloop attempt conclude <harness-unit> <attempt-id> --run-id ... --decision ... --summary ... --confidence ...",
    },
]


FIRST_ACTIONS: list[str] = [
    "Run `harneloop doctor` to confirm the local runtime is usable.",
    "Create a harness unit with `harneloop init-unit <path> --id <id> --name <name> --template artifact-review` unless a blank harness unit is intentional.",
    "Inspect the available workspace, then run `harneloop intake status <harness-unit>` and surface only the questions that still matter.",
    "Resolve relevant intake fields and acknowledge explicit user confirmation or delegation before the first real run.",
    "Read `operational-map.md` and update it as the current orientation for this harness unit.",
    "Convert the user's answers into a target brief with `harneloop target set`.",
    "Connect or describe the execution environment with `harneloop environment connect`.",
    "Declare criteria in `criteria.yaml` with `harneloop criteria add` and prove computed checks against negative controls with `harneloop criteria prove`.",
    "Create the first baseline attempt with `harneloop attempt plan` before changing the harness.",
    "Record runs and artifacts, record why each run stopped with `harneloop run stop`, record a verdict per criterion with `harneloop verdict add`, then use `harneloop attempt conclude` before creating a candidate, accepting the current harness, rerunning, requesting input, or stopping.",
]


def render_onboarding_json() -> dict[str, Any]:
    return {
        "purpose": "Start a new Harneloop harness without relying on chat history.",
        "question_limit": len(ONBOARDING_QUESTIONS),
        "questions": ONBOARDING_QUESTIONS,
        "optional_follow_ups": OPTIONAL_ONBOARDING_FOLLOW_UPS,
        "context_fields": CONTEXT_FIELDS,
        "first_actions": FIRST_ACTIONS,
        "agent_rules": [
            "Ask only the minimal questions needed before the first baseline attempt.",
            "Scaffold and inspect first, then reconcile onboarding context; do not silently convert inferred or unknown context into confirmed unit truth.",
            "If missing reference inputs or user intent can materially change the test, initiate a concrete follow-up question or wait state instead of only mentioning the gap at the end.",
            "Treat success criteria and artifact choices as guided options; the user does not need to design validation up front.",
            "Use `operational-map.md` as context and navigation, not as a rigid procedure; update it when workflow, evidence needs, or environment assumptions change.",
            "Harneloop does not discover environment endpoints, tools, commands, or artifact paths by itself; the onboarding agent must inspect the workspace and record that mapping.",
            "If the environment is tool-driven, declare the tools instead of forcing a single run command.",
            "Operating-agent capabilities are what the current agent can actually use, such as terminal, filesystem, browser, MCPs, package managers, visual inspection, or database access.",
            "Unit/target-agent tools are tools designed into the harness unit or provided to the target agent; keep them separate from the operating agent's own capabilities.",
            "When a capability is missing, state what is missing, why it matters, what tool or dependency would help, and what risk, cost, auth, or security change it introduces.",
            "Capability additions should be justified by observed bottlenecks, failed attempts, missing artifacts, or clear expected improvement, not added speculatively.",
            "Optimize for the best verified result, not a from-scratch implementation; inspect and reuse suitable project-native or external tools, open-source libraries, agent skills, MCP servers, validators, datasets, examples, documentation, research, and prior harness work.",
            "Record the source, relevant version, purpose, license or attribution obligations, compatibility assumptions, and evidence of value for reused material; review executable third-party material before trusting it.",
            "Low-risk local capabilities can be installed, enabled, or built when the environment allows it; larger dependencies, auth, secrets, external access, paid services, or security-impacting changes should be proposed first.",
            "Aim to run repeated testing/improvement loops without requiring the user to restart apps, reinstall addons, reset services, or collect files; if automating the environment is reasonable, implement or document it.",
            "Ask the user before environment automation when the automation is risky, unclear, or too expensive/time-consuming.",
            "Do not promote harness changes without concrete evidence or an explicit override.",
            "Treat a candidate as a coherent change batch, not one candidate per file edit or commit; allow related work to accumulate until it is ready to validate.",
            "Keep multiple candidates open when they solve independent issues, and normally separate target-harness, evaluation, and infrastructure work so their evidence remains interpretable.",
            "Choose validation effort by impact: structural for metadata, targeted for isolated repairs, representative for behavior changes, and full for broad changes or meaningful checkpoints.",
            "When promotion makes a parallel candidate stale, rebase it onto the new harness version and collect fresh evidence before promotion.",
            "Execution success only means a run completed; inspect the result, record verdicts, and use `harneloop attempt conclude` to record artifact coverage, confidence, and the next decision. The outcome is derived from the verdicts; do not claim it.",
            "Every stop, by the target or by you, gets one stop record. A `criteria_met` stop that a computed verdict contradicts is flagged `false_completion`; an operator stop with budget left needs a note.",
            "`accept` needs a passing verdict backed by a proved discriminating check (`harneloop criteria prove`, failing on negative controls such as a pristine snapshot, mutation, or degraded artifact) or an executed probe for every computed criterion; a calibrated judge or a person's review also decides judged and visual criteria.",
            "Every finished attempt must end in accept, create_candidate, rerun, request_input, or stop; a good first result may be accepted with no candidate.",
            "Use `harneloop brief <harness-unit>` when entering a unit or recovering from context loss; apply that brief only to work involving the unit, and resolve the drift it flags.",
            "Use wait and stop states when artifacts, human feedback, or external systems are delayed.",
        ],
    }


def render_onboarding_markdown() -> str:
    data = render_onboarding_json()
    lines = [
        "# Harneloop Agent Onboarding",
        "",
        "Use this checklist when starting a new harness unit. Ask only what is needed to create the first baseline attempt; collect more detail after real artifacts exist.",
        "",
        "## Minimal User Questions",
        "",
    ]

    for index, item in enumerate(data["questions"], start=1):
        lines.append(f"{index}. {item['question']}")
        lines.append(f"   Records: `{item['records']}`")
        if item.get("suggested_answers"):
            lines.append(f"   Suggested answers: {item['suggested_answers']}")

    lines.extend(["", "## Optional Follow-Ups", ""])
    for item in data["optional_follow_ups"]:
        lines.append(f"- {item['question']}")
        lines.append(f"  Records: `{item['records']}`")

    lines.extend(["", "## Context Being Collected", ""])
    for item in data["context_fields"]:
        lines.append(f"- {item['name']}: {item['captures']}.")
        lines.append(f"  Command: `{item['command']}`")

    lines.extend(["", "## First Actions", ""])
    for index, action in enumerate(data["first_actions"], start=1):
        lines.append(f"{index}. {action}")

    lines.extend(["", "## Agent Rules", ""])
    for rule in data["agent_rules"]:
        lines.append(f"- {rule}")

    return "\n".join(lines) + "\n"
