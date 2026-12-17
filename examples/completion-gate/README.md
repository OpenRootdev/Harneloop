# Reference Candidate: Completion Gate

This example is a ready-to-copy **target-harness candidate** that enables Harneloop's completion gate.

The completion gate and the verdict pipeline live on **two separate planes**:

- **Completion gate (target-harness plane, candidate-owned):** runs only on the `candidate` arm when the candidate declares an enabled `gate.yaml` in its target-facing material. It sees only the target's own declared check commands (`criteria[*].checks` in the stop record) and the public criteria statements (`id`, `kind`, `statement`). It never reads or reveals `criteria.yaml` commands, expected outputs, negative controls, or proofs.
- **Verdict pipeline (evaluation plane, framework-owned):** runs after the final gate round on the exported workspace, identically whether the gate was on or off. Gate results never become verdicts, and verdicts never feed back to the target.

## Files in This Example

```text
examples/completion-gate/
  README.md
  changes/
    agent-facing/
      gate.yaml             enables the completion gate for this candidate
      completion-gate.md    tells the target to declare discriminating checks per criterion
```

## Copy Into a Harness Unit Candidate

1. Create a target-harness candidate in your unit:

```bash
harneloop candidate create ./my-unit --summary "Add completion gate for target checks" --plane target_harness --validation-tier representative
```

2. Copy `changes/` into the new candidate's `changes/` folder (for example `candidates/cand-0001/changes/`):

```bash
cp -r examples/completion-gate/changes/* ./my-unit/candidates/cand-0001/changes/
```

3. Run paired baseline (no gate) and candidate (with gate) trials using the same target profile:

```bash
harneloop trial run ./my-unit --profile clean-target --arm baseline --task ./task.md --trials 1
harneloop trial run ./my-unit --profile clean-target --arm candidate --candidate-id cand-0001 --task ./task.md --trials 1
```

## Configuration Notes

- **`repair_turns`** comes from the target profile (`--repair-turns` on `harneloop profile add`, defaulting by capability tier: `small` = `3`, `mid` = `2`, `frontier` = `1`). Optional `max_repair_turns` in `gate.yaml` can cap it lower for a specific candidate.
- **Overall budget** (`wall_seconds`, `tool_calls`, `tokens`) covers the initial turn and all repair turns combined.
- **Adapter repair turns** reuse native resume when available (`codex exec resume` inside the trial's isolated temporary `CODEX_HOME`, `claude -p --resume` inside the trial's empty working directory) and fall back to a fresh invocation with the gate feedback in the same workspace otherwise (such as `command` targets).
- **Records:** every gate round (report, feedback sent, target's new stop record, budget used) is stored in `trials/trial-NNNN/gate.json`. `trials/trial-NNNN/trial.yaml` records whether the gate ran, how many rounds ran, and the final gate state. `harneloop brief` flags trials whose final stop still had uncovered or non-discriminating checks.
