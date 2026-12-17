---
name: evolving-harnesses-with-harneloop
description: Operates Harneloop harness units through adaptive intake, environment mapping, artifact-aware attempts, explicit evaluation decisions, candidates, and evidence-gated promotion. Use when creating, continuing, evaluating, or recovering context for a Harneloop harness unit.
---

# Evolving Harnesses With Harneloop

Apply this protocol only to work involving the active harness unit. Do not treat unrelated work in the same conversation as Harneloop work.

## Enter Or Resume A Unit

1. Run `harneloop brief <unit>`.
2. Read `<unit>/AGENTS.md`, `<unit>/UNIT_AGENT.md`, and `<unit>/operational-map.md`.
3. Follow the recorded next action unless current evidence invalidates it.

## Reconcile Intake

Scaffold and inspect before asking generic questions. Run `harneloop intake status <unit>` and distinguish user-confirmed facts, delegated decisions, inferences, and unknowns.

Ask only unresolved questions that can materially change the target, environment, evidence, permissions, or success judgment. Do not silently turn an inference into confirmed unit context. Before the first run, resolve relevant fields and record user confirmation or delegation with `harneloop intake acknowledge`.

## Close Every Attempt

1. Declare criteria in `criteria.yaml` with `harneloop criteria add` (including negative controls such as a pristine snapshot, mutation script, or degraded artifact), and prove computed checks in temporary copies with `harneloop criteria prove`.
2. Plan the attempt and its expected artifacts with `harneloop attempt plan`. Criteria freeze automatically from `criteria.yaml` when present (`--criterion ID=KIND:STATEMENT` and `--success-check` also work).
3. For automated isolated trials, declare a target profile with `harneloop profile add` (check readiness with `harneloop profile test`) and run `harneloop trial run` (`trial status` and `trial stop` manage long or interrupted trials). Candidates may optionally enable a target-harness completion gate via `agent-facing/gate.yaml` (reference candidate in `examples/completion-gate/`); gate rounds are recorded in `gate.json` separately from verdicts. Pass `--judge-profile` and `--probe-writer-profile` (or run `harneloop judge run` and `harneloop probe run` afterwards) to evaluate submissions on the evaluation plane; calibrate judges on near-miss negatives first with `harneloop judge calibrate`, and answer escalated spec questions with `harneloop judge answer`. Otherwise start a run manually, perform the real task, and attach useful artifacts.
4. Record why the run stopped with `harneloop run stop`: the reason, each criterion's claimed status, budget used and remaining, and what was not checked. Every stop gets one, including yours; an operator stop with budget left needs a note.
5. Finish the run. Execution success means the task ran; it does not prove result quality.
6. Inspect the artifacts and record one verdict per criterion with `harneloop verdict add`. In units with `criteria.yaml`, a computed check verdict supports `accept` only when its criterion has a current discriminating proof from `harneloop criteria prove`; an executed probe also decides computed criteria, and a calibrated judge or a person's review (`human`) decides judged and visual criteria.
7. Run `harneloop attempt conclude` with one decision and its reason. Harneloop derives the outcome from the verdicts; do not pass `--outcome`.
   - `accept`: every criterion passes and no candidate is justified.
   - `create_candidate`: a harness change should be tested.
   - `rerun`: the attempt or evidence plan needs correction first.
   - `request_input`: missing user or external input blocks a sound judgment.
   - `stop`: further work is not currently justified.

Never stop immediately after task execution. Record the evaluation and decision even when the first result is already good enough.

## Develop Changes

Treat a candidate as a coherent change batch, not a wrapper around every file edit. Classify it as `target_harness`, `evaluation`, `infrastructure`, or `mixed`, and choose the least expensive validation tier that can credibly detect its risks: `structural`, `targeted`, `representative`, or `full`.

Several independent candidates may remain open. For example, continue accumulating a tool change while a separate evaluation candidate repairs artifact inspection. Keep evaluator and target-harness changes separate when possible, and do not use a modified evaluator as the only proof for the harness it was developed beside.

Reuse suitable existing tools and prior work. Move a coherent candidate to `ready`, test it at its declared tier, attach evidence, and promote only when improvement is supported. If another promotion marks it `needs_rebase`, reconcile it with the new base and collect fresh evidence rather than discarding its history.

## Recover From Context Loss

Run `harneloop brief <unit>` again. The framework-managed brief is the compact source for the active target, intake state, latest evaluation decision, drift, and next action. Resolve drift before new work: runs with no conclusion, candidates without evidence, `false_completion` stops, operator stops with budget left, trials whose final stop still had uncovered or non-discriminating completion-gate checks, unproven/non-discriminating/stale criteria, uncalibrated or stale judges, and open probe escalations or spec questions.
