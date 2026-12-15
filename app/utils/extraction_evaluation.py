"""Evaluation harness for AI metadata extraction.

Two ways to use it:

* **Score** a dataset whose entries already carry an ``actual`` object (offline, no AI calls, CI-friendly).
* **Run** the production prompt against one or more models (``--model``), then score the answers. The models
  are called through the configured AI provider, so with DocuElevate pointed at a LiteLLM gateway every
  LiteLLM alias can be compared side by side.

See ``docs/ExtractionEvaluation.md`` for the dataset format and how to read the metrics.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import re
import statistics
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from app.utils.metadata_prompt import (
    AI_JSON_MAX_ATTEMPTS,
    AI_JSON_REPAIR_PROMPT,
    build_metadata_messages,
    date_supported_by_text,
    filename_date,
    has_placeholder_date,
    normalize_metadata,
    parse_metadata_json,
)

logger = logging.getLogger(__name__)

DEFAULT_DATASET = Path(__file__).resolve().parent.parent / "evaluation" / "extraction_cases.json"

# Values a model writes when it found nothing; they count as "empty" when the gold value is null.
_EMPTY_VALUES = {"", "unknown", "none", "null", "n/a", "na", "-", "unbekannt", "nicht angegeben"}

# Fields whose gold value may be a shorter or longer form of the extracted name ("Stadtwerke Musterstadt"
# vs. "Stadtwerke Musterstadt GmbH"). They match when one normalised value contains the other.
_PARTY_FIELDS = {"correspondent", "absender", "empfaenger"}

ChatFn = Callable[[list[dict[str, str]], str], str]


def _norm(value: Any) -> str:
    """Return a value as trimmed, case-folded text."""
    return str(value).strip().casefold()


def _alnum(value: Any) -> str:
    """Return only the letters and digits of a value, case-folded."""
    return re.sub(r"[\W_]+", "", _norm(value))


def _is_empty(value: Any) -> bool:
    """Return True for missing values and the placeholders models write for "not found"."""
    if value is None:
        return True
    if isinstance(value, (list, dict)):
        return not value
    return _norm(value) in _EMPTY_VALUES


def actual_field_value(field: str, actual: dict[str, Any]) -> Any:
    """Return the extracted value of a field, deriving ``date`` from the suggested filename."""
    if field == "date":
        explicit = actual.get("date")
        if explicit and not _is_empty(explicit):
            return filename_date(str(explicit)) or str(explicit)
        return filename_date(actual.get("filename"))
    return actual.get(field)


def field_matches(field: str, expected: Any, actual_value: Any) -> bool:
    """Return whether an extracted value matches the gold value for one field.

    * ``null`` gold: the extraction must be empty (``None``, ``""``, ``"Unknown"`` …).
    * A list of gold values: any one of them may match.
    * Party fields (correspondent, absender, empfaenger): one normalised value contains the other.
    * ``reference_number``: letters and digits must be equal, ignoring spaces and punctuation.
    * Everything else, including ``date``: trimmed, case-insensitive equality.
    """
    if expected is None:
        return _is_empty(actual_value)
    if isinstance(expected, list):
        return any(field_matches(field, option, actual_value) for option in expected)
    if _is_empty(actual_value):
        return False
    if field in _PARTY_FIELDS:
        want, got = _alnum(expected), _alnum(actual_value)
        return bool(want) and bool(got) and (want in got or got in want)
    if field == "reference_number":
        return _alnum(expected) == _alnum(actual_value)
    return _norm(expected) == _norm(actual_value)


def _confidence(actual: dict[str, Any]) -> float | None:
    """Return the model's ``confidence_score`` as a fraction between 0 and 1, if it gave one."""
    raw = actual.get("confidence_score")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value > 1:
        value /= 100
    return min(max(value, 0.0), 1.0)


def evaluate_examples(examples: list[dict[str, Any]]) -> dict[str, Any]:
    """Score extraction results against gold values.

    Each example has an ``id``, an ``expected`` object of gold fields and an ``actual`` object with the
    extractor's output. ``actual`` may be ``None`` when the model returned no valid JSON; all of that
    example's fields then count as wrong.
    """
    expected_fields = 0
    matching_fields = 0
    complete_examples = 0
    json_failures = 0
    placeholder_dates = 0
    invented_dates = 0
    per_field: dict[str, list[int]] = {}
    calibration_gaps: list[float] = []
    rows: list[dict[str, Any]] = []
    for example in examples:
        expected = example.get("expected", {})
        actual = example.get("actual")
        failed = actual is None
        if failed:
            json_failures += 1
            actual = {}
        raw_filename = example.get("raw_filename", actual.get("filename"))
        if has_placeholder_date(raw_filename):
            placeholder_dates += 1
        raw_date = filename_date(raw_filename)
        if raw_date and example.get("text") and not date_supported_by_text(raw_date, example["text"]):
            invented_dates += 1
        matches = {
            key: not failed and field_matches(key, value, actual_field_value(key, actual))
            for key, value in expected.items()
        }
        for key, ok in matches.items():
            hits = per_field.setdefault(key, [0, 0])
            hits[0] += int(ok)
            hits[1] += 1
        expected_fields += len(matches)
        matching_fields += sum(matches.values())
        complete = bool(matches) and all(matches.values())
        complete_examples += int(complete)
        accuracy = sum(matches.values()) / len(matches) if matches else 0.0
        confidence = _confidence(actual)
        if confidence is not None and matches:
            calibration_gaps.append(abs(confidence - accuracy))
        row: dict[str, Any] = {"id": example.get("id"), "matches": matches, "complete": complete}
        mismatches = {
            key: {"expected": expected[key], "actual": actual_field_value(key, actual)}
            for key, ok in matches.items()
            if not ok
        }
        if mismatches:
            row["mismatches"] = mismatches
        if "latency_s" in example:
            row["latency_s"] = example["latency_s"]
        rows.append(row)
    count = len(examples)
    latencies = [float(example["latency_s"]) for example in examples if "latency_s" in example]
    report: dict[str, Any] = {
        "examples": count,
        "field_exact_match": matching_fields / expected_fields if expected_fields else 0.0,
        "complete_example_rate": complete_examples / count if count else 0.0,
        "field_accuracy": {key: hits / total for key, (hits, total) in sorted(per_field.items())},
        "json_failure_rate": json_failures / count if count else 0.0,
        "placeholder_date_count": placeholder_dates,
        "invented_date_count": invented_dates,
        "confidence_calibration_error": statistics.fmean(calibration_gaps) if calibration_gaps else None,
        "details": rows,
    }
    if latencies:
        report["latency_s"] = {
            "mean": statistics.fmean(latencies),
            "max": max(latencies),
        }
    return report


def load_dataset(path: Path) -> list[dict[str, Any]]:
    """Load a dataset from a JSON array file or a JSON Lines file."""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    data = json.loads(text)
    if isinstance(data, dict) and "cases" in data:
        data = data["cases"]
    if not isinstance(data, list):
        raise ValueError(f"{path}: expected a JSON array of cases")
    return data


def extract_for_case(chat: ChatFn, model: str, text: str) -> tuple[dict[str, Any] | None, str | None]:
    """Ask one model for metadata with the production prompt.

    Returns the normalised metadata (or None when no valid JSON came back) and the filename exactly as the
    model wrote it, before placeholder dates were removed.
    """
    messages = build_metadata_messages(text)
    metadata: dict[str, Any] | None = None
    for attempt in range(1, AI_JSON_MAX_ATTEMPTS + 1):
        content = chat(messages, model)
        metadata = parse_metadata_json(content)
        if metadata is not None or attempt == AI_JSON_MAX_ATTEMPTS:
            break
        messages = messages + [
            {"role": "assistant", "content": content},
            {"role": "user", "content": AI_JSON_REPAIR_PROMPT},
        ]
    if metadata is None:
        return None, None
    raw_filename = metadata.get("filename") if isinstance(metadata.get("filename"), str) else None
    return normalize_metadata(metadata, text), raw_filename


def run_model(chat: ChatFn, model: str, cases: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Run every case through one model and return the cases with ``actual``, ``raw_filename`` and latency."""
    results: list[dict[str, Any]] = []
    for case in cases:
        started = time.perf_counter()
        error: str | None = None
        try:
            actual, raw_filename = extract_for_case(chat, model, case["text"])
        except Exception as exc:  # noqa: BLE001 - one failing case must not stop the run
            logger.warning("Case %s failed for model %s: %s", case.get("id"), model, type(exc).__name__)
            actual, raw_filename, error = None, None, f"{type(exc).__name__}: {exc}"
        result = {
            "id": case.get("id"),
            "expected": case.get("expected", {}),
            "actual": actual,
            "raw_filename": raw_filename,
            "text": case["text"],
            "latency_s": round(time.perf_counter() - started, 3),
        }
        if error:
            result["error"] = error
        results.append(result)
    return results


def default_chat() -> ChatFn:
    """Return a chat function backed by the configured AI provider (``AI_PROVIDER``, ``OPENAI_BASE_URL`` …)."""
    from app.utils.ai_provider import get_ai_provider

    provider = get_ai_provider()

    def chat(messages: list[dict[str, str]], model: str) -> str:
        return provider.chat_completion(messages=messages, model=model, temperature=0)

    return chat


def render_markdown(reports: dict[str, dict[str, Any]], dataset: str) -> str:
    """Return a Markdown comparison table of one report per model."""
    models = list(reports)
    fields = sorted({field for report in reports.values() for field in report.get("field_accuracy", {})})

    def pct(value: float | None) -> str:
        return "–" if value is None else f"{value:.0%}"

    def secs(report: dict[str, Any]) -> str:
        latency = report.get("latency_s")
        return f"{latency['mean']:.1f} s" if latency else "–"

    lines = [
        f"# Extraction evaluation ({dataset})",
        "",
        f"Generated {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}, "
        f"{reports[models[0]]['examples'] if models else 0} cases.",
        "",
        "| Metric | " + " | ".join(models) + " |",
        "|---|" + "---|" * len(models),
        "| Field accuracy (all fields) | " + " | ".join(pct(r["field_exact_match"]) for r in reports.values()) + " |",
        "| Cases fully correct | " + " | ".join(pct(r["complete_example_rate"]) for r in reports.values()) + " |",
        "| No valid JSON | " + " | ".join(pct(r["json_failure_rate"]) for r in reports.values()) + " |",
        "| Placeholder dates (e.g. 0000-00-00) | "
        + " | ".join(str(r["placeholder_date_count"]) for r in reports.values())
        + " |",
        "| Invented dates (year not in text) | "
        + " | ".join(str(r.get("invented_date_count", 0)) for r in reports.values())
        + " |",
        "| Confidence calibration error | "
        + " | ".join(pct(r["confidence_calibration_error"]) for r in reports.values())
        + " |",
        "| Mean latency | " + " | ".join(secs(r) for r in reports.values()) + " |",
    ]
    for field in fields:
        values = " | ".join(pct(r.get("field_accuracy", {}).get(field)) for r in reports.values())
        lines.append(f"| `{field}` | {values} |")
    lines.append("")
    for model, report in reports.items():
        misses = [row for row in report["details"] if row.get("mismatches")]
        if not misses:
            continue
        lines += [f"## Mismatches: {model}", ""]
        for row in misses:
            parts = [
                f"`{field}` expected {json.dumps(diff['expected'], ensure_ascii=False)}, "
                f"got {json.dumps(diff['actual'], ensure_ascii=False)}"
                for field, diff in row["mismatches"].items()
            ]
            lines.append(f"- **{row['id']}**: " + "; ".join(parts))
        lines.append("")
    return "\n".join(lines)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluate DocuElevate metadata extraction against a gold dataset.",
    )
    parser.add_argument(
        "dataset",
        type=Path,
        nargs="?",
        default=DEFAULT_DATASET,
        help="JSON or JSONL dataset (default: the bundled synthetic cases)",
    )
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        help="Run the production prompt against this model (repeatable). Without it, score stored 'actual' values.",
    )
    parser.add_argument("--output", type=Path, help="Write the JSON report here")
    parser.add_argument("--markdown", type=Path, help="Write a Markdown comparison table here")
    parser.add_argument("--save-results", type=Path, help="Write the model answers here (re-score later offline)")
    parser.add_argument(
        "--fail-under",
        type=float,
        help="Exit with status 1 when any model's overall field accuracy is below this fraction (e.g. 0.8)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, chat: ChatFn | None = None) -> int:
    """Command-line entry point: ``python -m app.utils.extraction_evaluation [dataset] [--model M ...]``."""
    args = _parse_args(argv)
    cases = load_dataset(args.dataset)
    reports: dict[str, dict[str, Any]] = {}
    saved: dict[str, list[dict[str, Any]]] = {}
    if args.model:
        chat_fn = chat or default_chat()
        for model in args.model:
            print(f"Running {len(cases)} cases against {model} …", file=sys.stderr)
            results = run_model(chat_fn, model, cases)
            saved[model] = results
            reports[model] = evaluate_examples(results)
    else:
        reports["stored"] = evaluate_examples(cases)

    if args.save_results and saved:
        args.save_results.write_text(json.dumps(saved, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    payload: dict[str, Any] = reports["stored"] if not args.model else {"dataset": str(args.dataset), "models": reports}
    rendered = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    if args.markdown:
        args.markdown.write_text(render_markdown(reports, args.dataset.name) + "\n", encoding="utf-8")
    if not args.output and not args.markdown:
        print(rendered)

    if args.fail_under is not None:
        failing = [name for name, report in reports.items() if report["field_exact_match"] < args.fail_under]
        if failing:
            print(f"Field accuracy below {args.fail_under:.0%} for: {', '.join(failing)}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
