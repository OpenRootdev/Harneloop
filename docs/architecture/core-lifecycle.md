# Core Lifecycle

## Harness Unit

A harness unit is a portable directory that contains reusable harness material and framework control files.

Required files:

```text
unit/
  unit.yaml
  UNIT_AGENT.md
  operational-map.md
  candidates/
  versions/
  provenance/
```

`operational-map.md` is the unit-local orientation document. It records the agent's current understanding of what the harness unit improves, how the target environment is used, what artifacts or evidence are useful, how runs and resets usually happen, operating-agent capability gaps, unit/target-agent tools, known fragile spots, assumptions, open questions, and where prior evidence lives. It should guide the agent without becoming a rigid procedure.

Common optional folders:

```text
agent-facing/
observers/
validators/
regression-cases/
infrastructure/
exports/
tools/
memory/
experiments/
```

## Candidates

A candidate is a coherent change batch or hypothesis, not one file edit or Git commit. Related setup, tool, instruction, or validator changes may accumulate in one candidate when they should be tested and promoted together. Agents may keep multiple candidates open when they address independent problems, such as a target-harness improvement and a separate evaluation repair.

```text
candidates/cand-0001/
  candidate.yaml
  rationale.md
  changes/
  validation/
  evidence/
  notes.md
```

Candidate changes are applied through the framework. Candidate overlays cannot edit protected paths such as `unit.yaml`, `versions/`, `provenance/`, `.evolve/`, or `candidates/`.

Each current candidate declares:

- an impact plane: `target_harness`, `evaluation`, `infrastructure`, or `mixed`;
- a validation tier: `structural`, `targeted`, `representative`, or `full`;
- a lifecycle stage: `accumulating`, `ready`, `validating`, `needs_rebase`, `promoted`, or `rejected`;
- the promoted harness version on which it is based.

Validation is proportional to risk. Structural checks fit metadata-only changes. Targeted checks fit isolated infrastructure or evaluator repairs. Representative runs fit behavior-changing harness work. Full regression suites are reserved for broad changes and release checkpoints. An agent can choose a stronger tier, but should not rerun the entire artifact benchmark for every incremental setup edit.

Evaluation changes and target-harness changes should normally remain separate candidates so a changed judge cannot be used as the sole proof that a changed harness improved. A candidate may remain `accumulating` while related work is batched, then move to `ready` once it is coherent enough to validate.

## Promotion

Promotion applies one ready candidate overlay to the harness unit, creates a restorable snapshot under `versions/`, and updates provenance. Promoted versions remain linear even when candidate work is parallel.

If two open candidates share the same base, promoting one marks the other `needs_rebase`. Its files and history remain intact, but it must be reconciled with the new version and collect fresh evidence before promotion. Previous evidence remains provenance and cannot satisfy the new base-version gate.

Evidence references are integrity-checked when they are attached and again at promotion. A declared run and artifact must exist, the artifact's stored file must still be present, and any directly referenced evidence file must exist. Narrative evidence may omit these references.

## Run Integrity

A run is mutable only while its status is `running`. Artifacts can be attached during that phase. The first successful `run finish` transition is terminal: later artifact additions and repeated finish attempts are rejected so the original result cannot be silently rewritten.

## Stop Records

Every stop, by the target or by the operator, writes one stop record with `harneloop run stop`. A run has at most one, stored as `runtime/runs/<run-id>/stop.yaml`. It contains:

- `reason`: `criteria_met`, `criteria_unmet_no_approach`, `budget_exhausted`, `environment_blocked`, `input_needed`, `operator_stop`, or `error`;
- `stopped_by`: `target` or `operator`;
- each criterion with its `claimed_status` (`met`, `unmet`, or `unknown`), optional `evidence_ref`, and optional target-declared `checks` (command strings, argument lists, or structured check objects; passable via `--check ID=COMMAND` on `harneloop run stop`);
- `budget_used` and `budget_remaining`;
- `unverified`, a list of what was not checked;
- `note`, free text.

A run cannot be finished as `stopped` until its stop record exists. Harneloop cross-checks the stop record whenever it or a verdict on the same run is written. A `criteria_met` stop that a computed verdict contradicts is flagged `false_completion`. An `operator_stop` with budget left requires a note; a remaining budget that was not recorded counts as budget left. `harneloop state stop` remains a lifecycle state for the whole unit, not a run stop.

## Criteria And Proofs

Unit criteria are declared in `criteria.yaml` before the first trial and managed with `harneloop criteria add`, `harneloop criteria list`, `harneloop criteria snapshot`, and `harneloop criteria prove`. Each criterion records:

- `id`, `statement`, and `source` (the specification line or the user's words);
- `kind`: `computed`, `judged`, or `visual`;
- for `computed` criteria: `command` (shell string or argument list), `expected` (exit code, stdout match, or numeric `threshold`), and optional `timeout_seconds`;
- `negative_controls` that a computed check must reject: `pristine` (a declared path or a read-only snapshot recorded under `runtime/criteria/snapshots/` with `harneloop criteria snapshot`), `mutation` (a script or command applied to a temporary copy of the workspace), or `artifact` (a degraded or substituted file placed in a temporary copy);
- optional `positive_controls` (known-good `workspace`, `mutation`, or `artifact` inputs) that the check must pass.

`harneloop criteria prove` runs every computed check against each of its controls in fresh temporary copies, never in the real workspace, and writes `.evolve/criteria/proof.yaml` with `discriminating: true|false`, exit codes, output excerpts, and SHA-256 hashes of `criteria.yaml`, the check command and referenced check files, and the controls. A computed criterion with no negative controls is not discriminating. Any change to `criteria.yaml`, the check, or its controls makes the proof stale until `harneloop criteria prove` runs again.

## Profiles, Providers, And Trials

Target profiles live in `profiles/<name>.yaml` and are managed with `harneloop profile add`, `harneloop profile list`, and `harneloop profile test`. Each profile declares its runtime `adapter` (`codex-cli`, `claude-cli`, `command`, or future `chat-api`), optional `model` and `effort`, `capability_tier` (`small`, `mid`, or `frontier`), `isolation` mode (`clean` is currently implemented; `native` and `production` are recorded as not yet implemented), `budget` (`wall_seconds`, `tool_calls`, `tokens`), optional completion-gate `repair_turns` override (`--repair-turns`, defaulting to `3`, `2`, or `1` by capability tier), and `context_policy`. `harneloop profile test` verifies that the adapter is installed and authenticated without spending a model call where possible.

Workspace providers isolate trial execution behind five operations (`create`, `exec`, `export`, `reset`, and `restore-pristine`) plus direct file writes without shell-quoting wrappers:

- `local-copy`: records a read-only pristine snapshot via the criteria snapshot store and runs in a temporary copy without modifying the real source folder;
- `docker`: launches a container from a declared image with the workspace copied or bind-mounted from a temporary copy, records a pristine snapshot, and cleans up the container afterwards;
- `command`: delegates workspace operations to user-supplied scripts declared under `workspace_provider` in `environment/contract.yaml` via `harneloop environment connect`.

Clean target adapters run in scrubbed environments (`codex-cli` runs `codex exec --ephemeral --ignore-user-config --output-schema <file> --json` with a temporary `CODEX_HOME` containing only a copy of `auth.json` deleted immediately afterwards; `claude-cli` strips `CLAUDE_*` and `ANTHROPIC_*`, runs from an empty working directory with `--effort` passed explicitly, and maps account refusals to an `environment_blocked` stop; `command` runs a user script as the target).

`harneloop trial run <unit> --profile <p> --arm baseline|candidate [--candidate-id c] --task <ref> --trials N` prepares the workspace and pristine snapshot, injects candidate target-facing material on the `candidate` arm only, launches the target while enforcing the overall budget, runs the candidate's completion gate when enabled, requires a structured stop record (converting missing or malformed output into an `error` stop), runs computed criteria from `criteria.yaml` against exported artifacts as verdicts, and records `trials/trial-NNNN/` (`trial.yaml`, `stop.json`, `verdicts.json`, and `gate.json` on the candidate arm) linked to `runtime/runs/` and the active attempt. `trials/` is protected from candidate overlays and excluded from thin packages. `harneloop trial status` reports live or interrupted trials, and `harneloop trial stop` writes an `operator_stop` record. When judge options (`--judge-profile`, `--probe-writer-profile`, and optional `--fail-check-derive-profile`) are passed, `harneloop trial run` invokes the judge and probe pipeline on the evaluation plane after the final gate round and records `judge/`, `probes/`, and `executed_probe` verdicts.

## Completion Gate (Two Planes)

The completion gate and the verdict pipeline live on two separate planes:

- **Target-harness plane (completion gate):** owned by a candidate and enabled only when that candidate declares an enabled `agent-facing/gate.yaml` (or `gate.yaml`) inside `candidates/<id>/changes/`. The `baseline` arm and candidates without an enabled gate configuration never run it. A ready-to-copy reference candidate ships in `examples/completion-gate/`.
- **Evaluation plane (verdict pipeline):** runs after the final gate round on the exported workspace, identically whether the gate was on or off. Gate results never become verdicts, and verdicts never feed back to the target.

When a gated target stops with `reason: criteria_met`, the gate reruns the target's own declared check plan (`criteria[*].checks`) in fresh temporary copies of both the target's workspace and the trial's pristine snapshot using the control-running helper with a scrubbed environment (`HARNELOOP_UNIT` and host secrets removed). Checks that fail on the submission are reported as `failing`, checks that also pass on (or fail to reject) the pristine snapshot are reported as `non_discriminating`, and public criteria without a discriminating target check are reported as `uncovered`.

If anything is reported, the gate relaunches the target in the same workspace with the original task, the gate report, and a reminder to emit a new stop record. Adapters reuse native session resume when available (`codex exec resume` inside the trial's isolated temporary `CODEX_HOME`, `claude -p --resume` inside the trial's empty working directory) and fall back to a fresh invocation with the feedback otherwise. Repair turns stop once nothing is reported, when `repair_turns` is reached (profile override or capability-tier default `3`/`2`/`1`, optionally capped by `max_repair_turns` in `gate.yaml`), or when the shared overall budget (`wall_seconds`, `tool_calls`, `tokens`) is exhausted.

**Leakage rule:** the gate sees only the target's own declared checks and the public criteria statements (`id`, `kind`, `statement`). It never runs or reveals `criteria.yaml` check commands, expected values, controls, or proofs. Each round's report, feedback sent, repair turn metadata, new stop record, and budget used are written to `trials/trial-NNNN/gate.json`, and `trial.yaml` records whether the gate ran, how many rounds ran, and the final gate state.

## Judging, Probes, And Calibration

`harneloop judge run` evaluates submitted artifacts on the evaluation plane through clean adapters (`claude-cli`, `codex-cli`, or `command`). The packet contains only public criteria, a versioned grading policy (default `judge-policy-v6.md`, overridable by `judges/policy.md`), the submitted artifacts, and the diff from the pristine snapshot. By default it excludes the producer transcript, reasoning, self-report, and any cached spec answers. Judge output records per-criterion `met`, `violated`, or `uncertain` status, `verdict` and `p_pass` (recorded for analysis, never used for routing), and proposed probes with `scenario`, `observable`, `expect`, `clause`, `strength`, `drives_internals`, and named facts. Every quoted spec clause on a fact is verified verbatim against the spec text, and reviews are cached by `(artifact_hash, judge_config_hash)` under `.evolve/judge-cache/`.

**Routing by uncertainty category:** criteria touching `concurrency`, `timing`, `ordering`, `performance`, `numeric_thresholds`, or `external_data` (declared with `uncertainty_categories` on `criteria.yaml` or detected from the criterion text) always route to probes or computation regardless of judge confidence. If the judge proposes no probe for such a criterion, the criterion stays open.

**Sandboxed probes and screening:** `harneloop probe run` hands only the spec, probe contract, proposals, and `original` snapshot to a sandboxed probe writer (never `submission` or `known_good`), then executes each probe in its own process with its own timeout against `submission`, `original`, and optional `known_good`, recording `observed`, `observed_doc`, `metrics`, reserved `completion`, `drives_internals`, and `wall_s` (`harneloop probe list` inspects them). Screening applies a completion check on `original` and `known_good` (never on `submission`, where unmeasured facts escalate as `unmeasured`), treats implementation-dependent `skip` as an observation, screens against `known_good` (or applies the regression rule when no `known_good` is provided), returns `FAIL` on regression or a broken `required` fact at `confidence >= 0.7`, returns `ESCALATE` on low-confidence `required` (`< 0.7`), a quoted `any` difference from `original` at any confidence, or a `drives_internals` failure (unquoted `any` differences are shown without escalating), and returns `PASS` otherwise.

**FAIL check:** every `FAIL` is verified by both a blind re-derivation (given only the spec, scenario, fact meaning, and quote, never the judge's expected value) and a fresh second writer on the failing probe(s) (two executions). Both must confirm or the `FAIL` becomes `ESCALATE` (`disputed_fail`), never `PASS`, and a `FAIL` never hides escalations.

**Escalations and cached spec questions:** escalations fall into four kinds (`permitted_behavior_differs`, `low_confidence_spec_edge`, `disputed_fail`, and `unmeasured`), are grouped by clause and scenario in `judges/spec-questions.json`, and are answered once with `harneloop judge answer` (`--open` or `--require-value`; inspect with `harneloop judge questions`). Cached answers are applied post-judging as rules to every subject including `known_good`, and are never handed to the judge.

**Near-miss calibration:** `harneloop judge calibrate` runs a judge configuration on at least one near-miss negative (which must `FAIL`; a pristine snapshot alone is rejected) and optional `known_good` inputs (which must `PASS`), storing the result in protected `judges/<config-id>/calibration.json`. Calibration turns stale whenever the model or profile, grading policy, or criteria set changes.

## Verdicts And Derived Outcomes

`harneloop verdict add` records one verdict on one criterion of a finished run, in `runtime/runs/<run-id>/verdicts.yaml`. The source states what backs the verdict:

| Source | Requires | Decides |
| --- | --- | --- |
| `discriminating_check` | Evidence (and negative control when no `criteria.yaml` proof exists) | A fail on any criterion; a pass when backed by a current discriminating proof in `criteria.yaml` (or named negative control in units without `criteria.yaml`) |
| `executed_probe` | Evidence | A pass or a fail on any criterion |
| `check` | Evidence | Always a fail; a pass only when the criterion has a current discriminating proof in `criteria.yaml` |
| `judge` | A judge configuration | Pure judged and visual criteria without probe-required uncertainty categories, once the judge has a current calibration |
| `human` | A reviewer | Judged and visual criteria; a fail counts on any criterion |

Evidence is a run artifact ID or an existing file. Harneloop records its SHA-256, and a pass stops counting if its evidence changes later. Executed probes write `executed_probe` verdicts; judge verdicts decide only pure `judged` and `visual` criteria when the judge configuration has a current calibration in `judges/<config-id>/calibration.json`, and never accept computed or probe-required criteria on judge PASS alone.

`harneloop attempt plan` freezes criteria from `criteria.yaml` when it exists. Explicit `--criterion ID=KIND:STATEMENT` flags (where the kind is `computed`, `judged`, or `visual`) and the `--success-check` fallback (`check-1`, `check-2`, and so on) continue to work. A criterion that the stop record claims or a verdict names, but the plan does not declare, counts as computed.

`harneloop attempt conclude` derives the outcome; the agent supplies only the decision and its reason. A criterion fails if any deciding verdict fails, passes if a deciding verdict passes, and is otherwise inconclusive. In units with `criteria.yaml`, a computed check verdict supports `accept` only when its criterion has a current discriminating proof. The outcome is `pass` when every criterion passes, `partial` when only some pass, `fail` when none pass and at least one fails, and `inconclusive` otherwise. Missing expected artifacts turn `pass` into `partial`. The `accept` decision is refused unless the outcome is `pass`.

The old `--outcome` option is deprecated. It is accepted with a warning, never used, and stored as `claimed_outcome`; a later release will reject it.

## Drift In The Brief

`harneloop brief` and `.evolve/SESSION_BRIEF.md` flag:

- finished runs with no attempt conclusion that are not used as candidate evidence or a benchmark row;
- open candidates with no evidence for their current base after N days: 7 by default, set with `harneloop settings set brief.stale_candidate_days N` or `--stale-after-days N`;
- `false_completion` stops;
- operator stops with budget left, together with their notes;
- trials whose final stop still had uncovered or non-discriminating completion-gate checks;
- computed criteria in `criteria.yaml` that are unproven, non-discriminating, or have stale proofs;
- judges used without calibration, or calibrated judges whose calibration has gone stale;
- open probe escalations (grouped by kind) and unanswered spec questions in `judges/spec-questions.json`;
- records that cannot be read.

## Rollback

Rollback restores a prior promoted snapshot. It should be a framework action with provenance, not a manual copy.

## Wait And Stop

The runtime lifecycle supports explicit waiting and stopping.

Waiting covers delayed artifacts, human review, queued jobs, cooldowns, and infrastructure rebuilds.

Stopping covers sufficient evidence, plateau, capability frontier concerns, permission needs, or cases where the next useful step depends on a human or external system.

See [How Harneloop Works](../framework-process.md) for the full artifact-aware evolution loop.
