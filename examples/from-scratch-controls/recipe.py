"""Runnable example: discriminate from-scratch results without a buggy original.

Use a tiny public calibration set, not private grading data. Replace the three
transformations with realistic near-misses for your own artifact format.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path


REFERENCE = {"a": 1.0, "b": 4.0, "c": 2.0, "d": 5.0}


def check() -> bool:
    """Example public acceptance check. Invalid or missing output must not pass."""
    try:
        submitted = json.loads(Path("result.json").read_text(encoding="utf-8"))
        return (
            isinstance(submitted, dict) and submitted.keys() == REFERENCE.keys()
            and all(type(submitted[key]) in (int, float) and abs(submitted[key] - expected) <= 0.1
                    for key, expected in REFERENCE.items())
        )
    except (OSError, ValueError, OverflowError):
        return False


def install(unit: Path) -> None:
    from harneloop.criteria import add_criterion

    controls = unit / "controls" / "calibration"
    controls.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(__file__, controls / "recipe.py")
    mean = sum(REFERENCE.values()) / len(REFERENCE)
    examples = {
        "degraded": {**REFERENCE, "d": REFERENCE["d"] + 0.2},
        "shuffled": dict(zip(REFERENCE, reversed(list(REFERENCE.values())))),
        "trivial-fit": {key: mean for key in REFERENCE},
        "positive": {key: value + 0.01 for key, value in REFERENCE.items()},
    }

    def control(name: str) -> dict[str, str]:
        source = controls / f"{name}.json"
        source.write_text(json.dumps(examples[name]) + "\n", encoding="utf-8")
        return {"id": name, "kind": "artifact", "source": source.relative_to(unit).as_posix(), "target": "result.json"}

    add_criterion(
        unit, criterion_id="calibration", kind="computed",
        statement="Return all four public sample IDs with values within 0.1 of the public measurements.",
        source="Public example calibration set",
        command=[sys.executable, "-I", "-B", str(controls / "recipe.py"), "--check"],
        check_files=["controls/calibration/recipe.py"],
        negative_controls=[control(name) for name in ("degraded", "shuffled", "trivial-fit")],
        positive_controls=[control("positive")],
    )


def demo() -> bool:
    from harneloop.criteria import prove_criteria
    from harneloop.intake import acknowledge_intake
    from harneloop.unit import init_unit

    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        os.environ["HARNELOOP_HOME"] = str(root / "registry")
        unit = init_unit(root / "unit", "controls-demo", "Control examples")
        acknowledge_intake(unit, basis="user_delegated", note="Disposable synthetic calibration example")
        install(unit)
        proof = prove_criteria(unit)
        print(json.dumps(proof, indent=2))
        return proof["all_discriminating"]


if __name__ == "__main__":
    raise SystemExit(0 if (check() if sys.argv[1:] == ["--check"] else demo()) else 1)
