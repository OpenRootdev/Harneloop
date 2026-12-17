---
name: evolving-harnesses-with-harneloop
description: Operate a Harneloop unit and decide from verified evidence.
---

# Harneloop operator protocol

For a new unit, run `harneloop onboard`. Otherwise:

1. Call `brief` first and after context loss. Read the unit rules and operational map. Reconcile unresolved intake and drift before acting.
2. Call `criteria_list`. Use `criteria_prove` when checks or controls changed. Require current discrimination against a negative control and any positive controls. Try a near-miss, a shuffle or a constant fit for new outputs.
3. Call `trial_run` with a configured profile, literal task and arm. Poll its ID with `trial_status`; reconnect instead of launching a duplicate. Stop explicitly through `harneloop trial stop`. Expose only public inputs to targets. For CLI batches, inspect a paused queue and resume its unfinished slot only after quota returns. Trust host commands and writers explicitly.
4. Use `judge_run` on the exported artifact, then `probe_run` for executable uncertainties. Consult the judge policy. Escalate unresolved facts, disputed failures, ambiguous requirements and missing evidence. Do not send hidden grading or owner answers back to targets.
5. Call `attempt_conclude` with a linked run, decision and rationale. Only verified artifacts, current discriminating checks, qualified reviews and executed observations count. A stop claim or a gate pass is not a verdict.
6. Call `candidate_create` for a coherent improvement at a justified tier. Test its exact contents and attach matching evidence. Call `candidate_promote` only when ready and authorized. Rebase stale candidates and collect fresh evidence.

Keep this operator connection separate from the target. For command details and recovery, use the unit resources and CLI help.
