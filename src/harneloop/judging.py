"""Judge packets, verbatim quote verification, uncertainty routing, calibration, and spec questions.

Implements the reading-judge and calibration plane (rollout item 5):
- Clean judge packets (public criteria, versioned grading policy, artifacts, and pristine diff;
  never the producer's transcript, reasoning, or self-report by default, and never cached spec
  answers).
- Verbatim quote verification against the specification text.
- Routing by uncertainty category (concurrency, timing, ordering, performance, numeric thresholds,
  and external data always require probes or computation regardless of judge confidence).
- Review caching by `(artifact_hash, judge_config_hash)` under `.evolve/judge-cache/`.
- Near-miss calibration stored in `judges/<config-id>/calibration.json`, stale whenever model/profile,
  policy, or criteria set changes; pristine snapshot alone never counts.
- Spec-question grouping, persistence (`judges/spec-questions.json`), answering (`judge answer`), and
  post-judging rule application across every subject including known-good.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import yaml

from .attempts import attempt_criteria, read_attempt
from .criteria import (
    _canonical_hash,
    _copy_source_to_workspace,
    _hash_tree,
    _resolve_unit_or_absolute_path,
    _rmtree_force,
    _run_subprocess,
    _validate_safe_id,
    _verify_snapshot,
    criteria_path,
    has_criteria_file,
    read_criteria,
    snapshots_root,
)
from .errors import HarneloopError
from .evaluation import JUDGED_KINDS, read_stop
from .locking import file_lock, harness_lock_path
from .paths import is_secret_path
from .profiles import read_profile
from .runs import read_run
from .state import now_iso, update_state
from .target_adapters import run_clean_structured_adapter
from .versioning import ensure_unit, hash_file
from .yamlio import read_yaml, replace_file


DEFAULT_POLICY_VERSION = "v6"
MIN_QUOTE_WORDS = 6
MAX_PACKET_FILE_BYTES = 128_000
MAX_PACKET_DIFF_CHARS = 120_000

PROBE_REQUIRED_CATEGORIES = (
    "concurrency",
    "timing",
    "ordering",
    "performance",
    "numeric_thresholds",
    "external_data",
)

CRITERION_JUDGE_STATUSES = ("met", "violated", "uncertain")
PROBE_STRENGTHS = ("must", "may", "inferred")
FACT_RULES = ("required", "any")
CALIBRATION_NEGATIVE_KINDS = ("mutation", "graded_failure", "degraded_artifact")

_EXCLUDED_ARTIFACT_KINDS = {"trial_transcript", "stop_record", "gate_record"}
_EXCLUDED_ARTIFACT_PREFIXES = ("transcript", "stderr", "prompt", "feedback", "stop.", "gate.")

_CATEGORY_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "concurrency": (
        re.compile(
            r"\b(?:concurren\w*|thread\w*|race\w*|lock\w*|mutex\w*|deadlock\w*|parallel\w*|"
            r"atomic\w*|contention|multi-?thread\w*|multi-?process\w*|simultaneous\w*|"
            r"async\w*|interleav\w*|serializ\w*|in-?flight|multi-?writer\w*)\b",
            re.IGNORECASE,
        ),
    ),
    "timing": (
        re.compile(
            r"\b(?:timing|timeout\w*|deadline\w*|latenc\w*|duration\w*|delay\w*|retr(?:y|ies)|"
            r"backoff|interval\w*|clock\w*|timestamp\w*|stall\w*|hang\w*|expir\w*|ttl|"
            r"milliseconds?|microseconds?|nanoseconds?)\b",
            re.IGNORECASE,
        ),
        re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|us|ns|sec|secs|seconds?)\b", re.IGNORECASE),
    ),
    "ordering": (
        re.compile(
            r"\b(?:order(?:ed|ing|s)?|monotonic\w*|sequence\w*|sequential\w*|fifo|lifo|sorted|"
            r"contiguous|prefix|happens-?before|causal\w*|strictly\s+(?:increasing|decreasing)|"
            r"out-?of-?order|in-?order)\b",
            re.IGNORECASE,
        ),
    ),
    "performance": (
        re.compile(
            r"\b(?:performance|throughput|ops/s|ops/sec|qps|rps|memory|ram|cpu|allocat\w*|"
            r"complexity|scal(?:e|ing|able)|bandwidth|overhead|benchmark\w*|fast(?:er)?|slow(?:er|down)?)\b",
            re.IGNORECASE,
        ),
        re.compile(r"\bO\s*\(\s*(?:1|n|log\s*n|n\s*log\s*n|n\^?2)\s*\)", re.IGNORECASE),
    ),
    "numeric_thresholds": (
        re.compile(
            r"\b(?:threshold\w*|toleran\w*|rmse|mae|mse|r2|r\^2|accuracy|precision|recall|f1|"
            r"error\s+rate|false\s+(?:positive|negative)|at\s+least\s+\d|at\s+most\s+\d|"
            r"within\s+\d|under\s+\d|below\s+\d|above\s+\d|no\s+more\s+than\s+\d|no\s+less\s+than\s+\d|"
            r"percent(?:age)?)\b",
            re.IGNORECASE,
        ),
        re.compile(r"(?:<=|>=|<|>)\s*-?\d+(?:\.\d+)?"),
        re.compile(r"\b\d+(?:\.\d+)?\s*(?:%|mb|gb|kb|mib|gib|fps|hz)\b", re.IGNORECASE),
    ),
    "external_data": (
        re.compile(
            r"\b(?:external\w*|http|https|url\w*|endpoint\w*|database\w*|sql|dataset\w*|"
            r"csv|tsv|parquet|npz|hdf5|jsonl|xml|fixture\w*|remote\w*|network\w*|api\s+(?:call|response|data))\b",
            re.IGNORECASE,
        ),
    ),
}

_UNSET = object()


JUDGE_REVIEW_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["review", "verdict", "p_pass", "criteria", "violations", "uncertain", "probes"],
    "properties": {
        "review": {"type": "string"},
        "verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
        "p_pass": {"type": "number", "minimum": 0, "maximum": 1},
        "criteria": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "status", "evidence"],
                "properties": {
                    "id": {"type": "string"},
                    "status": {"type": "string", "enum": list(CRITERION_JUDGE_STATUSES)},
                    "evidence": {"type": ["string", "null"]},
                },
            },
        },
        "violations": {"type": "array", "items": {"type": "string"}},
        "uncertain": {"type": "array", "items": {"type": "string"}},
        "probes": {
            "type": "array",
            "maxItems": 6,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "id",
                    "criterion_id",
                    "clause",
                    "strength",
                    "scenario",
                    "observable",
                    "expect",
                    "drives_internals",
                    "facts",
                ],
                "properties": {
                    "id": {"type": "string"},
                    "criterion_id": {"type": ["string", "null"]},
                    "clause": {"type": "string"},
                    "strength": {"type": "string", "enum": list(PROBE_STRENGTHS)},
                    "scenario": {"type": "string"},
                    "observable": {"type": "string"},
                    "expect": {"type": "string"},
                    "drives_internals": {"type": "boolean"},
                    "facts": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 8,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["key", "meaning", "rule", "value", "quote", "basis", "confidence"],
                            "properties": {
                                "key": {"type": "string"},
                                "meaning": {"type": "string"},
                                "rule": {"type": "string", "enum": list(FACT_RULES)},
                                "value": {
                                    "type": ["boolean", "number", "string", "array", "object", "null"],
                                },
                                "quote": {"type": ["string", "null"]},
                                "basis": {"type": "string"},
                                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                            },
                        },
                    },
                },
            },
        },
    },
}


FAIL_CHECK_DERIVE_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["facts"],
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["key", "reasoning", "determined", "value", "quote", "confidence"],
                "properties": {
                    "key": {"type": "string"},
                    "reasoning": {"type": "string"},
                    "determined": {"type": "boolean"},
                    "value": {"type": ["boolean", "number", "string", "array", "object", "null"]},
                    "quote": {"type": ["string", "null"]},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                },
            },
        }
    },
}


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = handle.name
            json.dump(data, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(temp_path, path)
    finally:
        if temp_path and Path(temp_path).exists():
            Path(temp_path).unlink()


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _bundled_policy_dir() -> Path:
    return Path(__file__).resolve().parent / "policies"


def load_judge_policy(
    unit_root: Path,
    *,
    policy_path: Path | None = None,
    version: str = DEFAULT_POLICY_VERSION,
) -> dict[str, Any]:
    """Load the active judge policy (explicit path -> unit `judges/policy.md` -> bundled versioned file)."""
    unit_root = unit_root.resolve()
    if policy_path is not None:
        resolved = _resolve_unit_or_absolute_path(unit_root, str(policy_path))
        if not resolved.is_file():
            raise HarneloopError(f"Judge policy file does not exist: {resolved}")
        text = resolved.read_text(encoding="utf-8")
        rel = resolved.relative_to(unit_root).as_posix() if resolved.is_relative_to(unit_root) else str(resolved)
        return {
            "version": resolved.stem,
            "source": "explicit",
            "path": rel,
            "text": text,
            "sha256": _text_sha256(text),
        }

    unit_override = unit_root / "judges" / "policy.md"
    if unit_override.is_file():
        text = unit_override.read_text(encoding="utf-8")
        return {
            "version": f"unit-override-{version}",
            "source": "unit_override",
            "path": "judges/policy.md",
            "text": text,
            "sha256": _text_sha256(text),
        }

    safe_ver = _validate_safe_id(version, "policy version")
    bundled = _bundled_policy_dir() / f"judge-policy-{safe_ver}.md"
    if not bundled.is_file():
        raise HarneloopError(f"Bundled judge policy version `{safe_ver}` does not exist")
    text = bundled.read_text(encoding="utf-8")
    return {
        "version": safe_ver,
        "source": "bundled",
        "path": f"bundled:judge-policy-{safe_ver}.md",
        "text": text,
        "sha256": _text_sha256(text),
    }


def load_fail_check_policy(unit_root: Path, *, policy_path: Path | None = None) -> dict[str, Any]:
    unit_root = unit_root.resolve()
    if policy_path is not None:
        resolved = _resolve_unit_or_absolute_path(unit_root, str(policy_path))
        if not resolved.is_file():
            raise HarneloopError(f"FAIL-check policy file does not exist: {resolved}")
        text = resolved.read_text(encoding="utf-8")
        return {"version": resolved.stem, "source": "explicit", "path": str(resolved), "text": text, "sha256": _text_sha256(text)}
    unit_override = unit_root / "judges" / "fail-check-policy.md"
    if unit_override.is_file():
        text = unit_override.read_text(encoding="utf-8")
        return {"version": "unit-override", "source": "unit_override", "path": "judges/fail-check-policy.md", "text": text, "sha256": _text_sha256(text)}
    bundled = _bundled_policy_dir() / "fail-check-policy-v1.md"
    text = bundled.read_text(encoding="utf-8")
    return {"version": "v1", "source": "bundled", "path": "bundled:fail-check-policy-v1.md", "text": text, "sha256": _text_sha256(text)}


def load_probe_contract(unit_root: Path, *, contract_path: Path | None = None) -> dict[str, Any]:
    unit_root = unit_root.resolve()
    if contract_path is not None:
        resolved = _resolve_unit_or_absolute_path(unit_root, str(contract_path))
        if not resolved.is_file():
            raise HarneloopError(f"Probe contract file does not exist: {resolved}")
        text = resolved.read_text(encoding="utf-8")
        return {"version": resolved.stem, "source": "explicit", "path": str(resolved), "text": text, "sha256": _text_sha256(text)}
    unit_override = unit_root / "judges" / "probe-contract.md"
    if unit_override.is_file():
        text = unit_override.read_text(encoding="utf-8")
        return {"version": "unit-override", "source": "unit_override", "path": "judges/probe-contract.md", "text": text, "sha256": _text_sha256(text)}
    bundled = _bundled_policy_dir() / "probe-contract-v6.md"
    text = bundled.read_text(encoding="utf-8")
    return {"version": "v6", "source": "bundled", "path": "bundled:probe-contract-v6.md", "text": text, "sha256": _text_sha256(text)}


def normalize_spec_text(text: str) -> str:
    """Normalize case, markdown/quote delimiters, and whitespace (matches research rescore_gates.norm)."""
    cleaned = re.sub(r"[`*_\"'“”‘’]", "", text.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_spec_words(text: str) -> list[str]:
    """Extract normalized word tokens for contiguous verbatim quote matching."""
    return re.sub(r"[^\w\s-]", " ", normalize_spec_text(text)).split()


def verify_quote(quote: Any, spec_text: str, *, min_words: int = MIN_QUOTE_WORDS) -> dict[str, Any]:
    """Verify that `quote` is a continuous verbatim passage of at least `min_words` in `spec_text`."""
    if quote is None:
        return {"quote": None, "verified": False, "verbatim": False, "word_count": 0, "reason": "null"}
    if not isinstance(quote, str):
        return {"quote": quote, "verified": False, "verbatim": False, "word_count": 0, "reason": "invalid_type"}
    stripped = quote.strip()
    if not stripped:
        return {"quote": quote, "verified": False, "verbatim": False, "word_count": 0, "reason": "empty"}
    if "..." in stripped or "…" in stripped:
        return {
            "quote": quote,
            "verified": False,
            "verbatim": False,
            "word_count": len(extract_spec_words(stripped)),
            "reason": "contains_ellipsis",
        }
    q_words = extract_spec_words(stripped)
    if not q_words:
        return {"quote": quote, "verified": False, "verbatim": False, "word_count": 0, "reason": "empty"}
    s_words = extract_spec_words(spec_text or "")
    needle = f" {' '.join(q_words)} "
    haystack = f" {' '.join(s_words)} "
    is_verbatim = needle in haystack
    if not is_verbatim:
        return {
            "quote": quote,
            "verified": False,
            "verbatim": False,
            "word_count": len(q_words),
            "reason": "not_found_verbatim",
        }
    if len(q_words) < min_words:
        return {
            "quote": quote,
            "verified": False,
            "verbatim": True,
            "word_count": len(q_words),
            "reason": "too_short",
        }
    return {
        "quote": quote,
        "verified": True,
        "verbatim": True,
        "word_count": len(q_words),
        "reason": None,
    }


def classify_uncertainty_categories(text: str) -> list[str]:
    """Classify a clause or criterion description into probe-required uncertainty categories."""
    if not text or not isinstance(text, str):
        return []
    found: list[str] = []
    for category in PROBE_REQUIRED_CATEGORIES:
        patterns = _CATEGORY_PATTERNS[category]
        if any(pattern.search(text) for pattern in patterns):
            found.append(category)
    return found


def detect_criterion_categories(
    criterion: Mapping[str, Any],
    judge_entry: Mapping[str, Any] | None = None,
) -> list[str]:
    """Return all probe-required uncertainty categories applying to one criterion."""
    categories: list[str] = []
    for declared in criterion.get("uncertainty_categories") or []:
        if isinstance(declared, str) and declared.strip() and declared.strip() not in categories:
            categories.append(declared.strip())
    if isinstance(judge_entry, Mapping):
        for tagged in judge_entry.get("uncertainty_categories") or []:
            if isinstance(tagged, str) and tagged.strip() and tagged.strip() not in categories:
                categories.append(tagged.strip())
    combined_parts = [
        str(criterion.get("statement") or ""),
        str(criterion.get("source") or ""),
        str(criterion.get("rubric") or ""),
    ]
    for cat in classify_uncertainty_categories(" ".join(combined_parts)):
        if cat not in categories:
            categories.append(cat)
    return categories


def _probe_covers_criterion(
    probe: Mapping[str, Any],
    criterion: Mapping[str, Any],
    total_criteria: int,
) -> bool:
    cid = str(criterion.get("id") or "")
    if not cid:
        return False
    probe_cid = probe.get("criterion_id")
    if isinstance(probe_cid, str) and probe_cid.strip() == cid:
        return True
    probe_cids = probe.get("criterion_ids")
    if isinstance(probe_cids, list) and cid in {str(item).strip() for item in probe_cids}:
        return True
    if probe_cid is None and not probe_cids:
        if total_criteria == 1:
            return True
        clause_words = set(extract_spec_words(str(probe.get("clause") or "")))
        crit_words = set(
            extract_spec_words(f"{criterion.get('source') or ''} {criterion.get('statement') or ''}")
        )
        if len(clause_words & crit_words) >= 4:
            return True
    return False


def route_criteria(
    criteria: Sequence[Mapping[str, Any]],
    review: Mapping[str, Any],
    *,
    existing_verdicts: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Route criteria by kind and uncertainty category (never by judge verdict or p_pass)."""
    judge_by_id: dict[str, Mapping[str, Any]] = {}
    for entry in review.get("criteria") or []:
        if isinstance(entry, Mapping) and entry.get("id"):
            judge_by_id[str(entry["id"])] = entry
    probes = [p for p in (review.get("probes") or []) if isinstance(p, Mapping)]

    computed_covered: set[str] = set()
    for verdict in existing_verdicts:
        if (
            isinstance(verdict, Mapping)
            and verdict.get("source") in {"discriminating_check", "executed_probe"}
            and verdict.get("result") in {"pass", "fail"}
            and verdict.get("criterion")
        ):
            computed_covered.add(str(verdict["criterion"]))

    routed: list[dict[str, Any]] = []
    open_ids: list[str] = []
    probe_required_ids: list[str] = []
    total = len(criteria)

    for criterion in criteria:
        cid = str(criterion["id"])
        kind = str(criterion.get("kind") or "computed")
        j_entry = judge_by_id.get(cid)
        judge_status = str(j_entry.get("status")) if isinstance(j_entry, Mapping) and j_entry.get("status") else "uncertain"
        categories = detect_criterion_categories(criterion, j_entry)
        requires_probe = kind == "computed" or bool(categories)
        matching_probes = [
            str(p["id"]) for p in probes if p.get("id") and _probe_covers_criterion(p, criterion, total)
        ]
        has_computed = cid in computed_covered

        if requires_probe:
            probe_required_ids.append(cid)
            route = "probe_or_computation"
            if has_computed:
                is_open = False
                open_reason = None
            elif matching_probes:
                is_open = False
                open_reason = None
            else:
                is_open = True
                open_reason = "probe_required_without_probe"
        else:
            route = "judge_direct"
            if judge_status == "uncertain" and not matching_probes:
                is_open = True
                open_reason = "judge_uncertain_without_probe"
            else:
                is_open = False
                open_reason = None

        if is_open:
            open_ids.append(cid)

        routed.append(
            {
                "id": cid,
                "kind": kind,
                "route": route,
                "uncertainty_categories": categories,
                "judge_status": judge_status,
                "proposed_probes": matching_probes,
                "has_computed_verdict": has_computed,
                "open": is_open,
                "open_reason": open_reason,
            }
        )

    return {
        "criteria": routed,
        "open_criteria": open_ids,
        "probe_required_criteria": probe_required_ids,
    }


def _public_judge_criteria(criteria: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return strictly public criteria fields for the judge (never evaluator commands, controls, or proofs)."""
    public: list[dict[str, Any]] = []
    for item in criteria:
        if not isinstance(item, Mapping):
            continue
        cid = item.get("id")
        statement = item.get("statement")
        if not isinstance(cid, str) or not cid.strip() or not isinstance(statement, str) or not statement.strip():
            continue
        entry: dict[str, Any] = {
            "id": cid.strip(),
            "kind": str(item.get("kind") or "computed"),
            "statement": statement.strip(),
        }
        if item.get("source"):
            entry["source"] = str(item["source"]).strip()
        if item.get("rubric"):
            entry["rubric"] = str(item["rubric"]).strip()
        if item.get("reference_images"):
            entry["reference_images"] = [str(ref) for ref in item["reference_images"]]
        if item.get("uncertainty_categories"):
            entry["uncertainty_categories"] = [str(cat) for cat in item["uncertainty_categories"]]
        public.append(entry)
    return public


def _is_excluded_artifact_name(name: str) -> bool:
    lowered = name.lower()
    return any(lowered.startswith(prefix) for prefix in _EXCLUDED_ARTIFACT_PREFIXES)


def _read_text_or_binary(path: Path, limit: int = MAX_PACKET_FILE_BYTES) -> tuple[str | None, bool, int]:
    raw = path.read_bytes()
    size = len(raw)
    if b"\x00" in raw[:8192]:
        return None, True, size
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, True, size
    if len(decoded) > limit:
        return decoded[:limit] + f"\n... [truncated {len(decoded) - limit} chars]", False, size
    return decoded, False, size


def _compute_tree_diff(pristine_root: Path, submission_root: Path) -> str:
    """Compute a unified diff between pristine and submission directories (or single files)."""
    def _collect(root: Path) -> dict[str, Path]:
        if root.is_file():
            return {} if is_secret_path(root) else {root.name: root}
        if not root.is_dir():
            return {}
        return {
            p.relative_to(root).as_posix(): p
            for p in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix())
            if p.is_file()
            and "__pycache__" not in p.parts
            and ".git" not in p.parts
            and not is_secret_path(p)
        }

    orig_files = _collect(pristine_root)
    sub_files = _collect(submission_root)
    all_keys = sorted(set(orig_files) | set(sub_files))
    chunks: list[str] = []
    total_chars = 0

    for rel in all_keys:
        if total_chars >= MAX_PACKET_DIFF_CHARS:
            chunks.append("... [diff truncated]\n")
            break
        o_path = orig_files.get(rel)
        s_path = sub_files.get(rel)
        if o_path is not None and s_path is not None and hash_file(o_path) == hash_file(s_path):
            continue
        o_text, o_bin, _ = _read_text_or_binary(o_path) if o_path is not None else ("", False, 0)
        s_text, s_bin, _ = _read_text_or_binary(s_path) if s_path is not None else ("", False, 0)
        if o_bin or s_bin:
            line = f"Binary files a/{rel} and b/{rel} differ\n"
            chunks.append(line)
            total_chars += len(line)
            continue
        diff_lines = list(
            difflib.unified_diff(
                (o_text or "").splitlines(keepends=True),
                (s_text or "").splitlines(keepends=True),
                fromfile=f"a/{rel}" if o_path is not None else "/dev/null",
                tofile=f"b/{rel}" if s_path is not None else "/dev/null",
            )
        )
        block = "".join(diff_lines)
        chunks.append(block)
        total_chars += len(block)
    return "".join(chunks)


def build_judge_packet(
    unit_root: Path,
    *,
    criteria: Sequence[Mapping[str, Any]],
    policy: Mapping[str, Any],
    submission_dir: Path | None = None,
    artifact_paths: Sequence[Path] = (),
    pristine_dir: Path | None = None,
    pristine_snapshot: str | None = None,
    spec_text: str = "",
    include_self_report: bool = False,
    stop_record: Mapping[str, Any] | None = None,
    trial_id: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Assemble a clean, isolated judge packet with no producer transcript or reasoning.

    Never includes cached spec answers (round 8 showed handing them to judges hides root causes).
    Self-report is excluded by default unless `include_self_report=True`.
    """
    unit_root = unit_root.resolve()
    public_criteria = _public_judge_criteria(criteria)

    artifacts: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    def _add_file(path: Path, rel_label: str, kind: str) -> None:
        if not path.is_file() or rel_label in seen_paths:
            return
        if _is_excluded_artifact_name(path.name) or is_secret_path(path):
            return
        seen_paths.add(rel_label)
        content, is_binary, size = _read_text_or_binary(path)
        entry: dict[str, Any] = {
            "path": rel_label,
            "kind": kind,
            "size": size,
            "sha256": hash_file(path),
            "binary": is_binary,
        }
        if not is_binary and content is not None:
            entry["content"] = content
        artifacts.append(entry)

    if submission_dir is not None:
        sub_resolved = submission_dir.resolve()
        if sub_resolved.is_file():
            _add_file(sub_resolved, sub_resolved.name, "submission_file")
        elif sub_resolved.is_dir():
            for item in sorted(sub_resolved.rglob("*"), key=lambda p: p.relative_to(sub_resolved).as_posix()):
                if item.is_file() and "__pycache__" not in item.parts and ".git" not in item.parts:
                    _add_file(item, item.relative_to(sub_resolved).as_posix(), "submission_file")

    for raw_art in artifact_paths:
        art_path = Path(raw_art).expanduser().resolve()
        label = art_path.relative_to(unit_root).as_posix() if art_path.is_relative_to(unit_root) else art_path.name
        _add_file(art_path, label, "artifact")

    if run_id is not None:
        try:
            run_rec = read_run(unit_root, run_id)
        except HarneloopError:
            run_rec = {}
        for art in run_rec.get("artifacts") or []:
            if not isinstance(art, Mapping):
                continue
            kind = str(art.get("kind") or "")
            if kind in _EXCLUDED_ARTIFACT_KINDS:
                continue
            stored = art.get("stored_path")
            if not stored:
                continue
            stored_path = (unit_root / str(stored)).resolve()
            if stored_path.is_file() and stored_path.is_relative_to(unit_root):
                _add_file(stored_path, f"run-artifacts/{stored_path.name}", kind or "run_artifact")

    pristine_root: Path | None = None
    if pristine_snapshot:
        files_dir, _ = _verify_snapshot(unit_root, pristine_snapshot)
        pristine_root = files_dir
    elif pristine_dir is not None:
        candidate_pristine = _resolve_unit_or_absolute_path(unit_root, str(pristine_dir))
        if candidate_pristine.exists():
            pristine_root = candidate_pristine

    pristine_diff: str | None = None
    if pristine_root is not None and submission_dir is not None and submission_dir.exists():
        pristine_diff = _compute_tree_diff(pristine_root, submission_dir.resolve())

    self_report: dict[str, Any] | None = None
    if include_self_report and isinstance(stop_record, Mapping):
        self_report = {
            "note": "Unverified producer claims checklist (not evidence on its own).",
            "reason": stop_record.get("reason"),
            "criteria": [
                {
                    "id": item.get("id"),
                    "claimed_status": item.get("claimed_status"),
                    "evidence_ref": item.get("evidence_ref"),
                }
                for item in (stop_record.get("criteria") or [])
                if isinstance(item, Mapping)
            ],
            "unverified": list(stop_record.get("unverified") or []),
        }

    artifact_hash = _canonical_hash(
        {
            "spec_text": spec_text.replace("\r\n", "\n"),
            "public_criteria": public_criteria,
            "artifacts": [
                {"path": a["path"], "sha256": a["sha256"], "kind": a["kind"]} for a in artifacts
            ],
            "pristine_diff_sha256": _text_sha256(pristine_diff) if pristine_diff is not None else None,
            "include_self_report": bool(include_self_report),
            "self_report": self_report,
        }
    )

    return {
        "schema_version": "0.1",
        "trial_id": trial_id,
        "run_id": run_id,
        "spec_text": spec_text,
        "public_criteria": public_criteria,
        "policy": {
            "version": policy["version"],
            "source": policy["source"],
            "path": policy["path"],
            "sha256": policy["sha256"],
        },
        "artifacts": artifacts,
        "pristine_diff": pristine_diff,
        "self_report": self_report,
        "artifact_hash": artifact_hash,
    }


def _render_judge_prompt(packet: Mapping[str, Any]) -> str:
    lines = ["# Acceptance Review Packet", ""]
    spec_text = str(packet.get("spec_text") or "").strip()
    if spec_text:
        lines.extend(["## Specification", "", spec_text, ""])
    criteria = packet.get("public_criteria") or []
    if criteria:
        lines.extend(["## Public Criteria", ""])
        for item in criteria:
            line = f"- `{item['id']}` ({item['kind']}): {item['statement']}"
            if item.get("source"):
                line += f" [source: {item['source']}]"
            if item.get("rubric"):
                line += f" [rubric: {item['rubric']}]"
            lines.append(line)
        lines.append("")
    if packet.get("pristine_diff"):
        lines.extend(["## Diff Against Pristine Snapshot", "", "```diff", str(packet["pristine_diff"]).rstrip(), "```", ""])
    artifacts = packet.get("artifacts") or []
    if artifacts:
        lines.extend(["## Submitted Artifacts", ""])
        for art in artifacts:
            if art.get("binary"):
                lines.append(f"### `{art['path']}` (binary, {art['size']} bytes, sha256={art['sha256'][:12]})")
            else:
                lines.extend([f"### `{art['path']}`", "", "```", str(art.get("content") or ""), "```", ""])
    if packet.get("self_report"):
        lines.extend(
            [
                "## Unverified Producer Checklist",
                "",
                "```json",
                json.dumps(packet["self_report"], indent=2),
                "```",
                "",
            ]
        )
    lines.append("Return only a JSON object matching the required output schema.")
    return "\n".join(lines) + "\n"


def validate_judge_review(
    raw: Mapping[str, Any],
    *,
    spec_text: str,
    criteria: Sequence[Mapping[str, Any]] = (),
    min_quote_words: int = MIN_QUOTE_WORDS,
) -> dict[str, Any]:
    """Validate structured judge output and verify every fact quote verbatim against `spec_text`."""
    if not isinstance(raw, Mapping):
        raise HarneloopError("Judge output must be a JSON object")

    review_text = raw.get("review")
    if not isinstance(review_text, str):
        raise HarneloopError("Judge output requires string `review`")
    verdict = raw.get("verdict")
    if verdict not in {"PASS", "FAIL"}:
        raise HarneloopError(f"Judge `verdict` must be `PASS` or `FAIL`, got {verdict!r}")
    p_pass = raw.get("p_pass")
    if isinstance(p_pass, bool) or not isinstance(p_pass, (int, float)) or not math.isfinite(p_pass) or not (0.0 <= float(p_pass) <= 1.0):
        raise HarneloopError(f"Judge `p_pass` must be a number in [0, 1], got {p_pass!r}")

    raw_criteria = raw.get("criteria")
    normalized_criteria: list[dict[str, Any]] = []
    if raw_criteria is not None:
        if not isinstance(raw_criteria, list):
            raise HarneloopError("Judge `criteria` must be a list")
        seen_cids: set[str] = set()
        for item in raw_criteria:
            if not isinstance(item, Mapping):
                raise HarneloopError("Each judge `criteria` entry must be an object")
            cid = item.get("id")
            if not isinstance(cid, str) or not cid.strip():
                raise HarneloopError("Each judge `criteria` entry requires nonempty `id`")
            cid = cid.strip()
            if cid in seen_cids:
                raise HarneloopError(f"Duplicate criterion `{cid}` in judge output")
            seen_cids.add(cid)
            status = item.get("status")
            if status not in CRITERION_JUDGE_STATUSES:
                raise HarneloopError(
                    f"Invalid criterion status `{status}` for `{cid}`; expected one of: {', '.join(CRITERION_JUDGE_STATUSES)}"
                )
            evidence = item.get("evidence")
            if evidence is not None and not isinstance(evidence, str):
                raise HarneloopError(f"Criterion `{cid}` `evidence` must be string or null")
            entry: dict[str, Any] = {"id": cid, "status": status, "evidence": evidence}
            if isinstance(item.get("uncertainty_categories"), list):
                entry["uncertainty_categories"] = [str(cat) for cat in item["uncertainty_categories"] if str(cat).strip()]
            normalized_criteria.append(entry)

    violations = raw.get("violations", [])
    uncertain = raw.get("uncertain", [])
    if not isinstance(violations, list) or not all(isinstance(v, str) for v in violations):
        raise HarneloopError("Judge `violations` must be a list of strings")
    if not isinstance(uncertain, list) or not all(isinstance(u, str) for u in uncertain):
        raise HarneloopError("Judge `uncertain` must be a list of strings")

    raw_probes = raw.get("probes", [])
    if not isinstance(raw_probes, list):
        raise HarneloopError("Judge `probes` must be a list")

    # Combine spec_text with public criteria statements/sources if spec_text is empty.
    effective_spec = spec_text
    if not effective_spec.strip() and criteria:
        effective_spec = "\n".join(
            f"{c.get('statement') or ''} {c.get('source') or ''} {c.get('rubric') or ''}" for c in criteria
        )

    probes: list[dict[str, Any]] = []
    seen_pids: set[str] = set()
    total_facts = 0
    verified_quotes = 0
    null_quotes = 0
    rejected_quotes: list[dict[str, Any]] = []

    for raw_probe in raw_probes:
        if not isinstance(raw_probe, Mapping):
            raise HarneloopError("Each judge probe proposal must be an object")
        pid = _validate_safe_id(raw_probe.get("id"), "probe ID")
        if pid in seen_pids:
            raise HarneloopError(f"Duplicate probe ID `{pid}` in judge output")
        seen_pids.add(pid)
        for field in ("clause", "scenario", "observable", "expect"):
            val = raw_probe.get(field)
            if not isinstance(val, str) or not val.strip():
                raise HarneloopError(f"Probe `{pid}` requires nonempty string `{field}`")
        strength = raw_probe.get("strength")
        if strength not in PROBE_STRENGTHS:
            raise HarneloopError(
                f"Probe `{pid}` has invalid strength `{strength}`; expected one of: {', '.join(PROBE_STRENGTHS)}"
            )
        drives_internals = raw_probe.get("drives_internals", False)
        if not isinstance(drives_internals, bool):
            raise HarneloopError(f"Probe `{pid}` field `drives_internals` must be a boolean")

        criterion_id = raw_probe.get("criterion_id")
        if criterion_id is not None and (not isinstance(criterion_id, str) or not criterion_id.strip()):
            raise HarneloopError(f"Probe `{pid}` field `criterion_id` must be a nonempty string or null")

        raw_facts = raw_probe.get("facts")
        if not isinstance(raw_facts, list) or not raw_facts:
            raise HarneloopError(f"Probe `{pid}` requires at least one named fact in `facts`")
        facts: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for raw_fact in raw_facts:
            if not isinstance(raw_fact, Mapping):
                raise HarneloopError(f"Each fact in probe `{pid}` must be an object")
            key = _validate_safe_id(raw_fact.get("key"), f"fact key in probe `{pid}`")
            if key in seen_keys:
                raise HarneloopError(f"Duplicate fact key `{key}` in probe `{pid}`")
            seen_keys.add(key)
            meaning = raw_fact.get("meaning")
            if not isinstance(meaning, str) or not meaning.strip():
                raise HarneloopError(f"Fact `{pid}:{key}` requires nonempty `meaning`")
            rule = raw_fact.get("rule")
            if rule not in FACT_RULES:
                raise HarneloopError(
                    f"Fact `{pid}:{key}` has invalid rule `{rule}`; expected one of: {', '.join(FACT_RULES)}"
                )
            value = raw_fact.get("value")
            if rule == "any" and value is not None:
                raise HarneloopError(f"Fact `{pid}:{key}` has rule `any`, so `value` must be null")
            quote = raw_fact.get("quote")
            if quote is not None and not isinstance(quote, str):
                raise HarneloopError(f"Fact `{pid}:{key}` `quote` must be string or null")
            basis = raw_fact.get("basis", "")
            if not isinstance(basis, str):
                raise HarneloopError(f"Fact `{pid}:{key}` `basis` must be string")
            conf = raw_fact.get("confidence")
            if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not math.isfinite(conf) or not (0.0 <= float(conf) <= 1.0):
                raise HarneloopError(f"Fact `{pid}:{key}` `confidence` must be a number in [0, 1]")

            qcheck = verify_quote(quote, effective_spec, min_words=min_quote_words)
            total_facts += 1
            if quote is None:
                null_quotes += 1
                qstatus = "null"
            elif qcheck["verified"]:
                verified_quotes += 1
                qstatus = "verified"
            else:
                qstatus = str(qcheck["reason"] or "rejected")
                rejected_quotes.append(
                    {
                        "probe": pid,
                        "key": key,
                        "rule": rule,
                        "quote": quote,
                        "reason": qstatus,
                        "verbatim": qcheck["verbatim"],
                        "word_count": qcheck["word_count"],
                    }
                )

            facts.append(
                {
                    "key": key,
                    "meaning": meaning.strip(),
                    "rule": rule,
                    "value": value,
                    "quote": quote,
                    "quote_verified": bool(qcheck["verified"]),
                    "quote_status": qstatus,
                    "basis": basis.strip(),
                    "confidence": float(conf),
                }
            )

        probes.append(
            {
                "id": pid,
                "criterion_id": criterion_id.strip() if isinstance(criterion_id, str) else None,
                "clause": raw_probe["clause"].strip(),
                "strength": strength,
                "scenario": raw_probe["scenario"].strip(),
                "observable": raw_probe["observable"].strip(),
                "expect": raw_probe["expect"].strip(),
                "drives_internals": drives_internals,
                "facts": facts,
            }
        )

    return {
        "review": review_text,
        "verdict": verdict,
        "p_pass": float(p_pass),
        "criteria": normalized_criteria,
        "violations": list(violations),
        "uncertain": list(uncertain),
        "probes": probes,
        "quote_verification": {
            "total_facts": total_facts,
            "verified": verified_quotes,
            "null_quotes": null_quotes,
            "rejected_count": len(rejected_quotes),
            "rejected": rejected_quotes,
        },
    }


def _model_config_fingerprint(profile: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    cfg = {
        "adapter": profile.get("adapter"),
        "model": profile.get("model"),
        "effort": profile.get("effort"),
        "command": profile.get("command"),
        "binary": profile.get("binary"),
        "extra_args": list(profile.get("extra_args") or []),
    }
    return cfg, _canonical_hash(cfg)


def _criteria_fingerprint(unit_root: Path, criteria: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
    cpath = criteria_path(unit_root)
    if cpath.is_file():
        return "criteria.yaml", hash_file(cpath)
    return "inline", _canonical_hash(_public_judge_criteria(criteria))


def _resolve_unit_criteria(
    unit_root: Path,
    *,
    trial_data: Mapping[str, Any] | None = None,
    run_id: str | None = None,
    explicit_criteria: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if explicit_criteria is not None:
        return [dict(item) for item in explicit_criteria]
    if has_criteria_file(unit_root):
        return read_criteria(unit_root)
    attempt_id = None
    if isinstance(trial_data, Mapping) and trial_data.get("attempt_id"):
        attempt_id = str(trial_data["attempt_id"])
    elif run_id is not None:
        try:
            run_rec = read_run(unit_root, run_id)
            if run_rec.get("attempt_id"):
                attempt_id = str(run_rec["attempt_id"])
        except HarneloopError:
            pass
    if attempt_id:
        try:
            return attempt_criteria(read_attempt(unit_root, attempt_id))
        except HarneloopError:
            pass
    return []


def _resolve_spec_text(
    unit_root: Path,
    *,
    spec_path: Path | None = None,
    spec_text: str | None = None,
    trial_data: Mapping[str, Any] | None = None,
    criteria: Sequence[Mapping[str, Any]] = (),
) -> str:
    if spec_text is not None:
        return spec_text
    if spec_path is not None:
        resolved = _resolve_unit_or_absolute_path(unit_root, str(spec_path))
        if not resolved.is_file():
            raise HarneloopError(f"Spec file does not exist: {resolved}")
        return resolved.read_text(encoding="utf-8")
    if isinstance(trial_data, Mapping) and trial_data.get("task_ref"):
        ref = str(trial_data["task_ref"]).strip()
        cand = Path(ref).expanduser()
        if cand.is_file():
            return cand.read_text(encoding="utf-8")
        ucand = unit_root / ref
        if ucand.is_file():
            return ucand.read_text(encoding="utf-8")
        if ref:
            return ref
    if criteria:
        parts = [f"{c.get('id')}: {c.get('statement') or ''}\n{c.get('source') or ''}" for c in criteria]
        return "\n\n".join(parts)
    return ""


def _judge_cache_dir(unit_root: Path) -> Path:
    return unit_root.resolve() / ".evolve" / "judge-cache"


def _trial_record_if_present(unit_root: Path, trial_id: str | None) -> tuple[Path | None, dict[str, Any]]:
    if not trial_id:
        return None, {}
    safe_tid = _validate_safe_id(trial_id, "trial ID")
    tdir = unit_root.resolve() / "trials" / safe_tid
    tfile = tdir / "trial.yaml"
    if not tfile.is_file():
        raise HarneloopError(f"Trial does not exist: {safe_tid}")
    return tdir, read_yaml(tfile)


def run_judge(
    unit_root: Path,
    *,
    profile_name: str,
    config_id: str | None = None,
    trial_id: str | None = None,
    run_id: str | None = None,
    submission_path: Path | None = None,
    artifact_paths: Sequence[Path] = (),
    pristine_path: Path | None = None,
    pristine_snapshot: str | None = None,
    spec_path: Path | None = None,
    spec_text: str | None = None,
    policy_path: Path | None = None,
    include_self_report: bool = False,
    use_cache: bool = True,
    criteria_override: Sequence[Mapping[str, Any]] | None = None,
    output_dir: Path | None = None,
    base_env: Mapping[str, str] | None = None,
    source_codex_home: Path | None = None,
) -> dict[str, Any]:
    """Build a clean packet, invoke a clean judge adapter (or cache hit), validate output & quotes, and route."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    profile = read_profile(unit_root, profile_name)
    policy = load_judge_policy(unit_root, policy_path=policy_path)
    effective_config_id = _validate_safe_id(config_id or f"{profile['name']}-{policy['version']}", "judge config ID")

    tdir, trial_data = _trial_record_if_present(unit_root, trial_id)
    effective_run_id = run_id or (str(trial_data["run_id"]) if trial_data.get("run_id") else None)
    effective_submission = submission_path
    if effective_submission is None and tdir is not None and (tdir / "exported").exists():
        effective_submission = tdir / "exported"
    effective_pristine_snap = pristine_snapshot
    if effective_pristine_snap is None and pristine_path is None and isinstance(trial_data.get("workspace"), Mapping):
        snap_from_trial = trial_data["workspace"].get("snapshot_id")
        if snap_from_trial:
            effective_pristine_snap = str(snap_from_trial)

    criteria = _resolve_unit_criteria(
        unit_root,
        trial_data=trial_data,
        run_id=effective_run_id,
        explicit_criteria=criteria_override,
    )
    resolved_spec = _resolve_spec_text(
        unit_root,
        spec_path=spec_path,
        spec_text=spec_text,
        trial_data=trial_data,
        criteria=criteria,
    )
    stop_record = read_stop(unit_root, effective_run_id) if (include_self_report and effective_run_id) else None

    packet = build_judge_packet(
        unit_root,
        criteria=criteria,
        policy=policy,
        submission_dir=effective_submission,
        artifact_paths=artifact_paths,
        pristine_dir=pristine_path,
        pristine_snapshot=effective_pristine_snap,
        spec_text=resolved_spec,
        include_self_report=include_self_report,
        stop_record=stop_record,
        trial_id=trial_id,
        run_id=effective_run_id,
    )

    model_cfg, model_sha = _model_config_fingerprint(profile)
    criteria_source, criteria_sha = _criteria_fingerprint(unit_root, criteria)
    judge_config_hash = _canonical_hash(
        {
            "config_id": effective_config_id,
            "model_sha256": model_sha,
            "policy_sha256": policy["sha256"],
            "criteria_sha256": criteria_sha,
        }
    )
    cache_key = _canonical_hash(
        {
            "artifact_hash": packet["artifact_hash"],
            "judge_config_hash": judge_config_hash,
        }
    )

    cache_file = _judge_cache_dir(unit_root) / f"{cache_key}.json"
    cached_hit = False
    validated_review: dict[str, Any] | None = None
    usage: dict[str, Any] = {}
    isolation_fingerprint: dict[str, Any] = {}

    if use_cache and cache_file.is_file():
        with file_lock(harness_lock_path(unit_root, "judge-cache")):
            if cache_file.is_file():
                try:
                    cached_payload = json.loads(cache_file.read_text(encoding="utf-8"))
                    if (
                        isinstance(cached_payload, dict)
                        and cached_payload.get("cache_key") == cache_key
                        and isinstance(cached_payload.get("review"), dict)
                    ):
                        validated_review = cached_payload["review"]
                        usage = dict(cached_payload.get("usage") or {})
                        isolation_fingerprint = dict(cached_payload.get("isolation_fingerprint") or {})
                        cached_hit = True
                except (OSError, ValueError):
                    cached_hit = False

    if output_dir is not None:
        dest_dir = output_dir.resolve()
    elif tdir is not None:
        dest_dir = tdir / "judge"
    elif effective_run_id is not None:
        dest_dir = unit_root / "runtime" / "runs" / effective_run_id / "judge"
    else:
        dest_dir = unit_root / "judges" / effective_config_id / "runs" / cache_key[:12]

    if not cached_hit:
        prompt_text = _render_judge_prompt(packet)
        adapter_res = run_clean_structured_adapter(
            profile,
            role="judge",
            system_prompt=policy["text"],
            prompt_text=prompt_text,
            output_schema=JUDGE_REVIEW_OUTPUT_SCHEMA,
            packet=packet,
            base_env=base_env,
            source_codex_home=source_codex_home,
            archive_dir=dest_dir,
            archive_prefix=f"judge-{effective_config_id}",
        )
        if adapter_res.blocked_reason:
            raise HarneloopError(f"Judge adapter blocked: {adapter_res.blocked_reason}")
        if adapter_res.timed_out:
            raise HarneloopError(f"Judge adapter timed out after {adapter_res.duration_seconds}s")
        if adapter_res.data is None:
            raise HarneloopError(adapter_res.parse_error or "Judge adapter returned no structured output")
        validated_review = validate_judge_review(adapter_res.data, spec_text=resolved_spec, criteria=criteria)
        usage = dict(adapter_res.usage)
        isolation_fingerprint = dict(adapter_res.isolation_fingerprint)

        with file_lock(harness_lock_path(unit_root, "judge-cache")):
            _write_json_atomic(
                cache_file,
                {
                    "schema_version": "0.1",
                    "cache_key": cache_key,
                    "artifact_hash": packet["artifact_hash"],
                    "judge_config_hash": judge_config_hash,
                    "config_id": effective_config_id,
                    "created_at": now_iso(),
                    "review": validated_review,
                    "usage": usage,
                    "isolation_fingerprint": isolation_fingerprint,
                },
            )

    assert validated_review is not None
    existing_verdicts: list[dict[str, Any]] = []
    if effective_run_id is not None:
        from .evaluation import list_verdicts

        try:
            existing_verdicts = list_verdicts(unit_root, effective_run_id)
        except HarneloopError:
            existing_verdicts = []
    routing = route_criteria(criteria, validated_review, existing_verdicts=existing_verdicts)

    packet_path = dest_dir / f"packet-{effective_config_id}.json"
    review_path = dest_dir / f"review-{effective_config_id}.json"
    latest_review_path = dest_dir / "review.json"
    record: dict[str, Any] = {
        "schema_version": "0.1",
        "config_id": effective_config_id,
        "profile_name": profile["name"],
        "model_config": model_cfg,
        "model_sha256": model_sha,
        "policy": {
            "version": policy["version"],
            "source": policy["source"],
            "path": policy["path"],
            "sha256": policy["sha256"],
        },
        "criteria_source": criteria_source,
        "criteria_sha256": criteria_sha,
        "trial_id": trial_id,
        "run_id": effective_run_id,
        "artifact_hash": packet["artifact_hash"],
        "judge_config_hash": judge_config_hash,
        "cache_key": cache_key,
        "cached": cached_hit,
        "spec_text": resolved_spec,
        "public_criteria": packet["public_criteria"],
        "review": validated_review,
        "routing": routing,
        "usage": usage,
        "isolation_fingerprint": isolation_fingerprint,
        "packet_path": str(packet_path),
        "review_path": str(review_path),
        "created_at": now_iso(),
    }
    _write_json_atomic(packet_path, packet)
    _write_json_atomic(review_path, record)
    _write_json_atomic(latest_review_path, record)
    return record


# ---------------------------------------------------------------------------
# Near-miss calibration (`judges/<config-id>/calibration.json`)
# ---------------------------------------------------------------------------


def judge_calibration_path(unit_root: Path, config_id: str) -> Path:
    safe_id = _validate_safe_id(config_id, "judge config ID")
    return unit_root.resolve() / "judges" / safe_id / "calibration.json"


def _collect_known_pristine_hashes(
    unit_root: Path,
    *,
    pristine_path: Path | None = None,
    pristine_snapshot: str | None = None,
) -> set[str]:
    hashes: set[str] = set()
    if pristine_snapshot:
        files_dir, manifest = _verify_snapshot(unit_root, pristine_snapshot)
        if manifest.get("tree_sha256"):
            hashes.add(str(manifest["tree_sha256"]))
        else:
            sha, _ = _hash_tree(files_dir)
            hashes.add(sha)
    if pristine_path is not None:
        resolved = _resolve_unit_or_absolute_path(unit_root, str(pristine_path))
        if resolved.exists():
            sha, _ = _hash_tree(resolved)
            hashes.add(sha)
    snap_root = snapshots_root(unit_root)
    if snap_root.is_dir():
        for manifest_file in snap_root.glob("*/manifest.yaml"):
            try:
                manifest = read_yaml(manifest_file)
                if manifest.get("tree_sha256"):
                    hashes.add(str(manifest["tree_sha256"]))
            except (OSError, ValueError, yaml.YAMLError):
                continue
    return hashes


def _materialize_calibration_negative(
    unit_root: Path,
    neg: Mapping[str, Any],
    *,
    default_base: Path | None,
    temp_root: Path,
) -> tuple[str, str, Path]:
    if not isinstance(neg, Mapping):
        raise HarneloopError("Each calibration negative must be a mapping")
    neg_id = _validate_safe_id(neg.get("id") or "negative", "calibration negative ID")
    kind = str(neg.get("kind") or "graded_failure").strip()
    if kind == "pristine":
        raise HarneloopError(
            f"Calibration negative `{neg_id}` cannot use kind `pristine`: the pristine snapshot alone does not count as a near-miss negative"
        )
    if kind not in CALIBRATION_NEGATIVE_KINDS:
        raise HarneloopError(
            f"Invalid calibration negative kind `{kind}` for `{neg_id}`; expected one of: {', '.join(CALIBRATION_NEGATIVE_KINDS)}"
        )

    if kind == "mutation" and (neg.get("script") or neg.get("command")):
        base_raw = neg.get("base_path") or neg.get("workspace")
        base_path = _resolve_unit_or_absolute_path(unit_root, str(base_raw)) if base_raw else default_base
        if base_path is None or not base_path.exists():
            raise HarneloopError(
                f"Mutation calibration negative `{neg_id}` requires a passing `base_path` (or `--known-good`)"
            )
        mutated_dir = temp_root / f"neg-{neg_id}"
        _copy_source_to_workspace(base_path, mutated_dir)
        cmd: str | list[str]
        if neg.get("script"):
            script_path = _resolve_unit_or_absolute_path(unit_root, str(neg["script"]))
            if not script_path.is_file():
                raise HarneloopError(f"Mutation script does not exist: {script_path}")
            cmd = [os.environ.get("PYTHON", "") or __import__("sys").executable, str(script_path)] if script_path.suffix == ".py" else [str(script_path)]
        else:
            raw_cmd = neg["command"]
            cmd = list(raw_cmd) if isinstance(raw_cmd, list) else str(raw_cmd)
        from .target_adapters import scrub_gate_check_env

        mut_env, _ = scrub_gate_check_env(os.environ)
        mut_env["HARNELOOP_WORKSPACE"] = str(mutated_dir)
        code, stdout, stderr, timed_out, _, run_err = _run_subprocess(
            cmd,
            shell=isinstance(cmd, str),
            cwd=mutated_dir,
            env=mut_env,
            timeout=float(neg.get("timeout_seconds") or 60.0),
        )
        if timed_out or run_err is not None or code != 0:
            raise HarneloopError(
                f"Calibration mutation `{neg_id}` failed to apply (exit={code}): {run_err or stderr.strip() or stdout.strip()}"
            )
        return neg_id, kind, mutated_dir

    raw_path = neg.get("path")
    if not raw_path:
        raise HarneloopError(f"Calibration negative `{neg_id}` requires `path` (or `script`/`command` for `mutation`)")
    resolved = _resolve_unit_or_absolute_path(unit_root, str(raw_path))
    if not resolved.exists():
        raise HarneloopError(f"Calibration negative `{neg_id}` path does not exist: {resolved}")
    return neg_id, kind, resolved


def _review_failed(review: Mapping[str, Any]) -> bool:
    if review.get("verdict") == "FAIL":
        return True
    return any(isinstance(c, Mapping) and c.get("status") == "violated" for c in (review.get("criteria") or []))


def _review_passed(review: Mapping[str, Any]) -> bool:
    if review.get("verdict") != "PASS":
        return False
    return not any(isinstance(c, Mapping) and c.get("status") == "violated" for c in (review.get("criteria") or []))


def calibrate_judge(
    unit_root: Path,
    *,
    config_id: str,
    profile_name: str,
    negatives: Sequence[Mapping[str, Any]],
    known_goods: Sequence[Mapping[str, Any]] = (),
    pristine_path: Path | None = None,
    pristine_snapshot: str | None = None,
    spec_path: Path | None = None,
    spec_text: str | None = None,
    policy_path: Path | None = None,
    base_env: Mapping[str, str] | None = None,
    source_codex_home: Path | None = None,
) -> dict[str, Any]:
    """Calibrate a judge config against >=1 near-miss negative (must FAIL) and optional known-good (must PASS)."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    safe_config_id = _validate_safe_id(config_id, "judge config ID")
    if not negatives:
        raise HarneloopError(
            "Judge calibration requires at least one near-miss negative (a mutation of a passing solution or an earlier graded failure)"
        )

    profile = read_profile(unit_root, profile_name)
    policy = load_judge_policy(unit_root, policy_path=policy_path)
    criteria = _resolve_unit_criteria(unit_root)
    resolved_spec = _resolve_spec_text(unit_root, spec_path=spec_path, spec_text=spec_text, criteria=criteria)
    model_cfg, model_sha = _model_config_fingerprint(profile)
    criteria_source, criteria_sha = _criteria_fingerprint(unit_root, criteria)
    pristine_hashes = _collect_known_pristine_hashes(
        unit_root,
        pristine_path=pristine_path,
        pristine_snapshot=pristine_snapshot,
    )

    resolved_known_goods: list[tuple[str, Path]] = []
    for idx, kg in enumerate(known_goods, start=1):
        if isinstance(kg, (str, Path)):
            kg_id = f"known-good-{idx}"
            kg_path = _resolve_unit_or_absolute_path(unit_root, str(kg))
        elif isinstance(kg, Mapping):
            kg_id = _validate_safe_id(kg.get("id") or f"known-good-{idx}", "known-good ID")
            if not kg.get("path"):
                raise HarneloopError(f"Calibration known-good `{kg_id}` requires `path`")
            kg_path = _resolve_unit_or_absolute_path(unit_root, str(kg["path"]))
        else:
            raise HarneloopError("Each calibration known-good must be a path or mapping")
        if not kg_path.exists():
            raise HarneloopError(f"Calibration known-good `{kg_id}` does not exist: {kg_path}")
        resolved_known_goods.append((kg_id, kg_path))

    default_base = resolved_known_goods[0][1] if resolved_known_goods else None
    temp_root = Path(tempfile.mkdtemp(prefix=f"harneloop-calibrate-{safe_config_id}-"))
    try:
        cal_runs_dir = temp_root / "runs"
        neg_results: list[dict[str, Any]] = []
        for neg in negatives:
            neg_id, kind, neg_path = _materialize_calibration_negative(
                unit_root,
                neg,
                default_base=default_base,
                temp_root=temp_root,
            )
            content_sha, _ = _hash_tree(neg_path)
            if content_sha in pristine_hashes:
                raise HarneloopError(
                    f"Calibration negative `{neg_id}` matches the pristine snapshot; the pristine snapshot alone does not count as a near-miss negative"
                )
            rec = run_judge(
                unit_root,
                profile_name=profile_name,
                config_id=safe_config_id,
                submission_path=neg_path,
                pristine_path=pristine_path,
                pristine_snapshot=pristine_snapshot,
                spec_text=resolved_spec,
                policy_path=policy_path,
                use_cache=False,
                output_dir=cal_runs_dir / f"neg-{neg_id}",
                base_env=base_env,
                source_codex_home=source_codex_home,
            )
            review = rec["review"]
            failed = _review_failed(review)
            neg_results.append(
                {
                    "id": neg_id,
                    "kind": kind,
                    "content_sha256": content_sha,
                    "verdict": review["verdict"],
                    "p_pass": review["p_pass"],
                    "expected": "FAIL",
                    "passed_check": failed,
                }
            )

        kg_results: list[dict[str, Any]] = []
        for kg_id, kg_path in resolved_known_goods:
            content_sha, _ = _hash_tree(kg_path)
            rec = run_judge(
                unit_root,
                profile_name=profile_name,
                config_id=safe_config_id,
                submission_path=kg_path,
                pristine_path=pristine_path,
                pristine_snapshot=pristine_snapshot,
                spec_text=resolved_spec,
                policy_path=policy_path,
                use_cache=False,
                output_dir=cal_runs_dir / f"kg-{kg_id}",
                base_env=base_env,
                source_codex_home=source_codex_home,
            )
            review = rec["review"]
            passed = _review_passed(review)
            kg_results.append(
                {
                    "id": kg_id,
                    "content_sha256": content_sha,
                    "verdict": review["verdict"],
                    "p_pass": review["p_pass"],
                    "expected": "PASS",
                    "passed_check": passed,
                }
            )

        all_neg_failed = bool(neg_results) and all(item["passed_check"] for item in neg_results)
        all_kg_passed = all(item["passed_check"] for item in kg_results)
        calibrated = all_neg_failed and all_kg_passed
        reasons: list[str] = []
        if not all_neg_failed:
            missed = [item["id"] for item in neg_results if not item["passed_check"]]
            reasons.append(f"failed to reject near-miss negative(s): {', '.join(missed)}")
        if not all_kg_passed:
            false_fails = [item["id"] for item in kg_results if not item["passed_check"]]
            reasons.append(f"failed known-good submission(s): {', '.join(false_fails)}")

        record: dict[str, Any] = {
            "schema_version": "0.1",
            "config_id": safe_config_id,
            "calibrated": calibrated,
            "calibrated_at": now_iso(),
            "profile_name": profile["name"],
            "model_config": model_cfg,
            "model_sha256": model_sha,
            "policy_version": policy["version"],
            "policy_source": policy["source"],
            "policy_path": policy["path"],
            "policy_explicit": policy_path is not None,
            "policy_sha256": policy["sha256"],
            "criteria_source": criteria_source,
            "criteria_sha256": criteria_sha,
            "negatives": neg_results,
            "known_goods": kg_results,
            "reason": "Calibrated against near-miss negative(s)" + (" and known-good(s)." if kg_results else ".")
            if calibrated
            else "; ".join(reasons),
        }

        cal_path = judge_calibration_path(unit_root, safe_config_id)
        with file_lock(harness_lock_path(unit_root, f"judge-cal-{safe_config_id}")):
            _write_json_atomic(cal_path, record)
        update_state(unit_root)
        return record
    finally:
        _rmtree_force(temp_root)


def evaluate_judge_calibration(unit_root: Path, config_id: str | None) -> dict[str, Any]:
    """Check whether `judges/<config-id>/calibration.json` exists, passed, and is still fresh across all 3 parts."""
    if not config_id or not isinstance(config_id, str) or not config_id.strip():
        return {
            "config_id": config_id,
            "status": "uncalibrated",
            "calibrated": False,
            "stale_reasons": [],
            "reason": "no judge configuration specified",
            "record": None,
        }
    unit_root = unit_root.resolve()
    try:
        cal_path = judge_calibration_path(unit_root, config_id.strip())
    except HarneloopError as exc:
        return {
            "config_id": config_id,
            "status": "invalid",
            "calibrated": False,
            "stale_reasons": [],
            "reason": str(exc),
            "record": None,
        }
    if not cal_path.is_file():
        return {
            "config_id": config_id.strip(),
            "status": "uncalibrated",
            "calibrated": False,
            "stale_reasons": [],
            "reason": f"no calibration record at `judges/{config_id.strip()}/calibration.json`",
            "record": None,
        }
    try:
        record = json.loads(cal_path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError("calibration.json must contain a JSON object")
    except (OSError, ValueError) as exc:
        return {
            "config_id": config_id.strip(),
            "status": "invalid",
            "calibrated": False,
            "stale_reasons": [],
            "reason": f"unreadable calibration record: {exc}",
            "record": None,
        }

    if record.get("calibrated") is not True:
        return {
            "config_id": config_id.strip(),
            "status": "failed",
            "calibrated": False,
            "stale_reasons": [],
            "reason": str(record.get("reason") or "calibration did not pass"),
            "record": record,
        }

    stale_reasons: list[str] = []

    # Part 1: model / profile config
    profile_name = record.get("profile_name")
    if isinstance(profile_name, str) and profile_name.strip():
        try:
            current_profile = read_profile(unit_root, profile_name.strip())
            _, current_model_sha = _model_config_fingerprint(current_profile)
            if current_model_sha != record.get("model_sha256"):
                stale_reasons.append("model_changed")
        except HarneloopError:
            stale_reasons.append("profile_missing")

    # Part 2: grading policy
    try:
        if record.get("policy_explicit") and record.get("policy_path"):
            current_policy = load_judge_policy(unit_root, policy_path=Path(str(record["policy_path"])))
        else:
            current_policy = load_judge_policy(unit_root)
        if current_policy["sha256"] != record.get("policy_sha256"):
            stale_reasons.append("policy_changed")
    except HarneloopError:
        stale_reasons.append("policy_changed")

    # Part 3: criteria set
    stored_criteria_source = record.get("criteria_source")
    if has_criteria_file(unit_root):
        try:
            current_criteria_sha = hash_file(criteria_path(unit_root))
            if current_criteria_sha != record.get("criteria_sha256"):
                stale_reasons.append("criteria_changed")
        except OSError:
            stale_reasons.append("criteria_changed")
    elif stored_criteria_source == "criteria.yaml":
        stale_reasons.append("criteria_changed")

    if stale_reasons:
        return {
            "config_id": config_id.strip(),
            "status": "stale",
            "calibrated": False,
            "stale_reasons": stale_reasons,
            "reason": f"calibration is stale ({', '.join(stale_reasons)}); rerun `harneloop judge calibrate`",
            "record": record,
        }

    return {
        "config_id": config_id.strip(),
        "status": "calibrated",
        "calibrated": True,
        "stale_reasons": [],
        "reason": "calibrated",
        "record": record,
    }


def judge_is_calibrated(unit_root: Path, config_id: str | None) -> bool:
    return bool(evaluate_judge_calibration(unit_root, config_id)["calibrated"])


def list_judge_calibrations(unit_root: Path) -> list[dict[str, Any]]:
    unit_root = unit_root.resolve()
    judges_dir = unit_root / "judges"
    if not judges_dir.is_dir():
        return []
    results: list[dict[str, Any]] = []
    for cal_file in sorted(judges_dir.glob("*/calibration.json")):
        results.append(evaluate_judge_calibration(unit_root, cal_file.parent.name))
    return results


# ---------------------------------------------------------------------------
# Spec Questions Cache (`judges/spec-questions.json`)
# ---------------------------------------------------------------------------


def spec_questions_path(unit_root: Path) -> Path:
    return unit_root.resolve() / "judges" / "spec-questions.json"


def _read_spec_questions_doc(unit_root: Path) -> dict[str, Any]:
    path = spec_questions_path(unit_root)
    if not path.is_file():
        return {"schema_version": "0.1", "questions": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("questions"), list):
        raise HarneloopError(f"Malformed spec questions file: {path}")
    return data


def list_spec_questions(unit_root: Path, *, status: str | None = None) -> list[dict[str, Any]]:
    unit_root = unit_root.resolve()
    if not spec_questions_path(unit_root).is_file():
        return []
    questions = [q for q in _read_spec_questions_doc(unit_root)["questions"] if isinstance(q, dict)]
    if status is not None:
        questions = [q for q in questions if q.get("status") == status]
    return questions


def spec_question_group_key(clause: str | None, scenario: str | None) -> str:
    """Stable grouping key by normalized clause and scenario."""
    return _canonical_hash(
        {
            "clause": normalize_spec_text(clause or ""),
            "scenario": normalize_spec_text(scenario or ""),
        }
    )


def register_spec_questions(
    unit_root: Path,
    escalations: Sequence[Mapping[str, Any]],
    probes_by_id: Mapping[str, Mapping[str, Any]],
    *,
    trial_id: str | None = None,
    run_id: str | None = None,
) -> list[dict[str, Any]]:
    """Group spec-question escalations (`permitted_behavior_differs`, `low_confidence_spec_edge`) and cache them."""
    unit_root = unit_root.resolve()
    spec_escalations = [
        e
        for e in escalations
        if isinstance(e, Mapping)
        and e.get("kind") in {"permitted_behavior_differs", "low_confidence_spec_edge"}
    ]
    if not spec_escalations:
        return list_spec_questions(unit_root)

    with file_lock(harness_lock_path(unit_root, "spec-questions")):
        doc = _read_spec_questions_doc(unit_root)
        questions: list[dict[str, Any]] = list(doc["questions"])
        by_group = {str(q.get("group_key")): q for q in questions if isinstance(q, dict) and q.get("group_key")}

        for esc in spec_escalations:
            pid = str(esc.get("probe") or "")
            fkey = str(esc.get("key") or "")
            probe = probes_by_id.get(pid) or {}
            clause = str(esc.get("quote") or probe.get("clause") or "")
            scenario = str(probe.get("scenario") or pid)
            gkey = spec_question_group_key(clause, scenario)

            fact_entry = {
                "probe": pid,
                "key": fkey,
                "meaning": str(esc.get("meaning") or ""),
                "quote": esc.get("quote"),
                "escalation_kind": str(esc.get("kind")),
            }

            existing = by_group.get(gkey)
            if existing is not None:
                existing_keys = {(f.get("probe"), f.get("key")) for f in existing.get("facts") or [] if isinstance(f, dict)}
                if (pid, fkey) not in existing_keys:
                    existing.setdefault("facts", []).append(fact_entry)
                if trial_id and trial_id not in (existing.get("trial_ids") or []):
                    existing.setdefault("trial_ids", []).append(trial_id)
                if run_id and run_id not in (existing.get("run_ids") or []):
                    existing.setdefault("run_ids", []).append(run_id)
                existing["updated_at"] = now_iso()
            else:
                next_num = len(questions) + 1
                existing_nums = [
                    int(str(q.get("id", "")).removeprefix("sq-"))
                    for q in questions
                    if isinstance(q, dict) and str(q.get("id", "")).startswith("sq-") and str(q.get("id", "")).removeprefix("sq-").isdigit()
                ]
                if existing_nums:
                    next_num = max(existing_nums) + 1
                qid = f"sq-{next_num:04d}"
                prompt_q = (
                    f"In scenario ({scenario}), under clause \"{clause or 'unspecified'}\", "
                    f"is `{fkey}` ({fact_entry['meaning'] or 'observed behaviour'}) required to take a specific value or is either behaviour acceptable?"
                )
                new_q: dict[str, Any] = {
                    "id": qid,
                    "group_key": gkey,
                    "status": "open",
                    "clause": clause or None,
                    "scenario": scenario,
                    "question": prompt_q,
                    "escalation_kind": str(esc.get("kind")),
                    "facts": [fact_entry],
                    "options": [
                        {
                            "id": "open",
                            "label": "Either behaviour is acceptable",
                            "description": "Leave this fact open; differences on it do not fail or escalate.",
                        }
                    ],
                    "answer": None,
                    "trial_ids": [trial_id] if trial_id else [],
                    "run_ids": [run_id] if run_id else [],
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                }
                questions.append(new_q)
                by_group[gkey] = new_q

        _write_json_atomic(spec_questions_path(unit_root), {"schema_version": "0.1", "questions": questions})
    update_state(unit_root)
    return questions


def answer_spec_question(
    unit_root: Path,
    question_id: str,
    *,
    option: str | None = None,
    leave_open: bool = False,
    required_value: Any = _UNSET,
    fact_rules: Mapping[str, Mapping[str, Any]] | None = None,
    answered_by: str = "task_owner",
    note: str | None = None,
) -> dict[str, Any]:
    """Record the task owner's answer to a cached spec question (applied post-judging, never sent to judge)."""
    unit_root = unit_root.resolve()
    ensure_unit(unit_root)
    safe_qid = _validate_safe_id(question_id, "question ID")

    choices = int(bool(leave_open)) + int(required_value is not _UNSET) + int(option is not None) + int(fact_rules is not None)
    if choices == 0:
        raise HarneloopError(
            "Provide an answer: `leave_open=True` (--open), `required_value` (--require-value), `option` (--option), or `fact_rules`"
        )
    if leave_open and required_value is not _UNSET:
        raise HarneloopError("Cannot pass both --open and --require-value")

    with file_lock(harness_lock_path(unit_root, "spec-questions")):
        doc = _read_spec_questions_doc(unit_root)
        questions: list[dict[str, Any]] = list(doc["questions"])
        target = next((q for q in questions if isinstance(q, dict) and q.get("id") == safe_qid), None)
        if target is None:
            raise HarneloopError(f"Spec question does not exist: {safe_qid}")

        normalized_fact_rules: dict[str, dict[str, Any]] = {}
        if fact_rules is not None:
            for key, rule_spec in fact_rules.items():
                if not isinstance(rule_spec, Mapping):
                    raise HarneloopError(f"Fact rule for `{key}` must be a mapping with `open` and optional `value`")
                is_open = bool(rule_spec.get("open", False))
                normalized_fact_rules[str(key)] = {
                    "open": is_open,
                    "value": None if is_open else rule_spec.get("value"),
                }
            answer_mode = "per_fact"
            selected_option = option or "custom"
            top_rule = "per_fact"
            top_value = None
        elif option is not None:
            matched_opt = next(
                (o for o in (target.get("options") or []) if isinstance(o, Mapping) and o.get("id") == option),
                None,
            )
            if matched_opt is None and option != "open":
                raise HarneloopError(f"Unknown option `{option}` for spec question `{safe_qid}`")
            if option == "open" or (matched_opt is not None and matched_opt.get("open") is True):
                answer_mode = "open"
                selected_option = option
                top_rule = "open"
                top_value = None
                for fact in target.get("facts") or []:
                    if isinstance(fact, Mapping) and fact.get("key"):
                        normalized_fact_rules[str(fact["key"])] = {"open": True, "value": None}
            else:
                answer_mode = "option"
                selected_option = option
                top_rule = "option"
                top_value = None
                # Support option-to-fact mappings like clean-replay's spec-questions/questions.json
                for fact in target.get("facts") or []:
                    if not isinstance(fact, Mapping):
                        continue
                    fkey = str(fact.get("key") or fact.get("fact_id") or "")
                    for val_entry in fact.get("values") or []:
                        if isinstance(val_entry, Mapping) and val_entry.get("option") == option:
                            is_open = bool(val_entry.get("open", False))
                            normalized_fact_rules[fkey] = {
                                "open": is_open,
                                "value": None if is_open else val_entry.get("value"),
                            }
        elif leave_open:
            answer_mode = "open"
            selected_option = "open"
            top_rule = "open"
            top_value = None
            for fact in target.get("facts") or []:
                if isinstance(fact, Mapping) and fact.get("key"):
                    normalized_fact_rules[str(fact["key"])] = {"open": True, "value": None}
        else:
            answer_mode = "required"
            selected_option = "required"
            top_rule = "required"
            top_value = required_value
            for fact in target.get("facts") or []:
                if isinstance(fact, Mapping) and fact.get("key"):
                    normalized_fact_rules[str(fact["key"])] = {"open": False, "value": required_value}

        target["status"] = "answered"
        target["answer"] = {
            "mode": answer_mode,
            "option": selected_option,
            "rule": top_rule,
            "value": top_value,
            "fact_rules": normalized_fact_rules,
            "answered_by": str(answered_by or "task_owner").strip(),
            "note": note.strip() if isinstance(note, str) and note.strip() else None,
            "answered_at": now_iso(),
        }
        target["updated_at"] = now_iso()
        _write_json_atomic(spec_questions_path(unit_root), {"schema_version": "0.1", "questions": questions})
    update_state(unit_root)
    return target


def match_cached_spec_answer(
    probe: Mapping[str, Any],
    fact: Mapping[str, Any],
    questions: Sequence[Mapping[str, Any]],
) -> tuple[str, dict[str, Any]] | None:
    """Find an answered cached spec question rule matching `(probe, fact)`, if any."""
    pid = str(probe.get("id") or "")
    fkey = str(fact.get("key") or "")
    clause = str(fact.get("quote") or probe.get("clause") or "")
    scenario = str(probe.get("scenario") or pid)
    gkey = spec_question_group_key(clause, scenario)

    for q in questions:
        if not isinstance(q, Mapping) or q.get("status") != "answered":
            continue
        ans = q.get("answer")
        if not isinstance(ans, Mapping):
            continue
        qid = str(q.get("id") or "")
        fact_rules = ans.get("fact_rules") if isinstance(ans.get("fact_rules"), Mapping) else {}

        # Match strictly by clause/scenario group_key when present; only fall back to (probe, key)
        # if a hand-written/legacy question record has no group_key.
        q_group_key = q.get("group_key")
        if q_group_key:
            matched = q_group_key == gkey
        else:
            matched = any(
                isinstance(qf, Mapping) and str(qf.get("probe") or "") == pid and str(qf.get("key") or "") == fkey
                for qf in (q.get("facts") or [])
            )
        if not matched:
            continue

        if fkey in fact_rules and isinstance(fact_rules[fkey], Mapping):
            rule_entry = fact_rules[fkey]
            return qid, {"open": bool(rule_entry.get("open", False)), "value": rule_entry.get("value")}
        if ans.get("rule") == "open":
            return qid, {"open": True, "value": None}
        if ans.get("rule") == "required":
            return qid, {"open": False, "value": ans.get("value")}
    return None
