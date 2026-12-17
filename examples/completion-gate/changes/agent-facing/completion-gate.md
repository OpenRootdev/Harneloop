# Completion Gate Checklist

Before stopping with `reason: "criteria_met"`, verify your own work with reproducible, discriminating checks:

1. Write or select at least one command check for **every** declared public criterion.
2. Make sure each check:
   - **passes** on your modified workspace; and
   - **fails** on the unmodified starting state (pristine snapshot), so it actually distinguishes a real fix from untouched starting code.
3. List each criterion's check commands in your JSON stop record under `criteria[*].checks` (an array of command strings).
4. If the completion gate reports failing checks, non-discriminating checks (that also pass on the pristine snapshot), or uncovered public criteria, fix the workspace and/or strengthen your checks and emit an updated stop record.
