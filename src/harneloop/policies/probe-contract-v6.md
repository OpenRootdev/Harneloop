# Probe Execution Contract (v6)

Implement every probe proposal in `proposals.json` against the public interface defined in `spec.md` and `original/`. You have no access to the submission or to any known-good implementation.

## Invocation

The harness runs **each probe in its own process with its own timeout** against a fresh copy of each subject (`submission`, `original`, and optional `known_good`):

- Default Python convention: write `probes.py` invoked as `python -I -B <probe_dir>/probes.py <subject_dir> <probe_id>`.
- Any language / runtime: write `probe-runner.json` containing `{"command": [..., "{probe_dir}", "{subject_dir}", "{probe_id}"]}` (placeholders `{probe_dir}`, `{subject_dir}`, `{probe_id}` are expanded by the harness).

Each invocation must run ONLY `<probe_id>` and print exactly one JSON object on stdout:

```json
{
  "id": "<probe_id>",
  "status": "pass|fail|skip|error",
  "detail": "<short evidence>",
  "observed": {"<fact_key>": "<json value or null>"},
  "observed_doc": {"<fact_key>": "<one-sentence meaning>"},
  "completion": {
    "workload_completed": true,
    "iterations_planned": 1,
    "iterations_completed": 1
  },
  "drives_internals": false,
  "metrics": {"<name>": 0}
}
```

## Status Rules

- `pass`: every `required` fact in the proposal was measured and equals its required `value` (exact JSON equality).
- `fail`: at least one `required` fact has a different value or could not be measured.
- `skip`: the proposal cannot be implemented using the public interface of `original/`. **Never choose `skip` at run time based on what the subject does:** a legitimate `skip` skips on every subject. An implementation-dependent skip counts as an observation, not a skip.
- `error`: the probe's own harness/setup broke unexpectedly. If the subject raises where the spec requires success, report `fail`, not `error`.

## Required Fields

- **`observed` and `observed_doc`:** emit every named fact key from the proposal on every subject, using `null` when a fact could not be measured. Put timings, sample counts, and exception text in `metrics` or `detail`, never in `observed`.
- **`completion`:** required on every non-`skip` line. Set `workload_completed: false` only when the probe's own budget cut the scenario short before it could finish observing what the scenario asks for. A bounded wait timeout that itself observes a hang is a completed observation (`workload_completed: true`).
- **`drives_internals`:** required boolean on every non-`skip` line. True only if the probe calls internal components directly in place of public operations to construct a state. Wrapping/intercepting a method to pause or observe does not count as driving internals.
- **Isolation and safety:** never write outside a temporary directory, never mutate files outside the temporary subject copy, and bound blocking waits with timeouts so hangs are reported cleanly.
