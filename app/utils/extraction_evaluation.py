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
import math
import os
import re
import statistics
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from app.models import MetadataCorrection
from app.utils import metadata_learning
from app.utils.ai_provider import estimate_message_tokens
from app.utils.deadline_rules import settle
from app.utils.document_facts import facts_allowed, parse_facts
from app.utils.i18n import translate
from app.utils.known_names import KnownNames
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
from app.utils.tax_items import parse_tax

logger = logging.getLogger(__name__)

DEFAULT_DATASET = Path(__file__).resolve().parent.parent / "evaluation" / "extraction_cases.json"
LEARNING_DATASET = DEFAULT_DATASET.with_name("learning_cases.json")
KNOWN_NAMES_DATASET = DEFAULT_DATASET.with_name("known_names_cases.json")

# Values a model writes when it found nothing; they count as "empty" when the gold value is null.
_EMPTY_VALUES = {"", "unknown", "none", "null", "n/a", "na", "-", "unbekannt", "nicht angegeben"}

# Fields whose gold value may be a shorter or longer form of the extracted name ("Stadtwerke Musterstadt"
# vs. "Stadtwerke Musterstadt GmbH"). They match when one normalised value contains the other.
_PARTY_FIELDS = {"correspondent", "absender", "empfaenger"}

# Gold field that is matched against the extracted ``title``: every listed keyword must occur in it.
TITLE_KEYWORDS_FIELD = "title_keywords"


@dataclass
class ChatReply:
    """One model answer with the usage data the gateway reported for it."""

    content: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None


ChatFn = Callable[[list[dict[str, str]], str], "str | ChatReply"]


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
    if field == TITLE_KEYWORDS_FIELD:
        return actual.get("title")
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


def title_matches(keywords: Any, title: Any) -> bool:
    """Return whether every gold keyword occurs in the extracted title.

    Keywords and title are compared by their letters and digits only, so "Kfz-Steuer" matches "KFZ Steuer".
    A keyword may itself be a list of alternatives ("Rechnung" or "Invoice").
    """
    if _is_empty(title):
        return False
    haystack = _alnum(title)
    for keyword in keywords if isinstance(keywords, list) else [keywords]:
        options = keyword if isinstance(keyword, list) else [keyword]
        if not any(_alnum(option) and _alnum(option) in haystack for option in options):
            return False
    return True


def _field_ok(field: str, expected: Any, actual: dict[str, Any]) -> bool:
    """Score one gold field of one case."""
    if field == TITLE_KEYWORDS_FIELD:
        return title_matches(expected, actual.get("title"))
    return field_matches(field, expected, actual_field_value(field, actual))


def _percentile(values: list[float], fraction: float) -> float:
    """Return the nearest-rank percentile of a non-empty list."""
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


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


def _fact_key(fact: dict[str, Any]) -> tuple[str, str | None, int | None]:
    due = fact.get("due_date")
    return (str(fact.get("kind")), due.isoformat() if hasattr(due, "isoformat") else due, fact.get("amount_cents"))


def score_tax(examples: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Precision and recall of (category, year) per tax category over the examples that have a gold ``tax``.

    A document counts as found only when category and year both match.  A suggestion on a document that is not
    tax relevant, or with the wrong category or year, is a false positive for the suggested category.  The answer
    goes through the same validation as in production.  Returns ``None`` when no example carries a gold ``tax``.
    """
    counts: dict[str, list[int]] = {}
    scored = 0
    for example in examples:
        gold = (example.get("expected") or {}).get("tax")
        if gold is None:
            continue
        scored += 1
        actual = example.get("actual") or {}
        found = parse_tax(actual.get("tax"), actual)
        want = (gold.get("category"), gold.get("year")) if gold.get("relevant") else None
        got = (found["category"], found["tax_year"]) if found else None
        if want and got == want:
            counts.setdefault(want[0], [0, 0, 0])[0] += 1
            continue
        if got:
            counts.setdefault(got[0], [0, 0, 0])[1] += 1
        if want:
            counts.setdefault(want[0], [0, 0, 0])[2] += 1
    if not scored:
        return None

    def rates(tp: int, fp: int, fn: int) -> dict[str, Any]:
        return {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": tp / (tp + fp) if tp + fp else None,
            "recall": tp / (tp + fn) if tp + fn else None,
        }

    total = [sum(row[i] for row in counts.values()) for i in range(3)]
    return {
        "cases": scored,
        "overall": rates(*total),
        "per_category": {category: rates(*row) for category, row in sorted(counts.items())},
    }


def score_facts(examples: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Precision and recall of (kind, date, amount) per fact kind over the examples that have gold facts.

    The extracted facts go through the same validation as in production, and advertising or newsletters
    count as having no facts. Returns ``None`` when no example carries gold facts.
    """
    counts: dict[str, list[int]] = {}
    scored = 0
    for example in examples:
        gold = (example.get("expected") or {}).get("facts")
        if gold is None:
            continue
        scored += 1
        actual = example.get("actual") or {}
        found = parse_facts(actual.get("facts")) if facts_allowed(actual) else []
        remaining = [_fact_key(fact) for fact in found]
        gold_keys = [_fact_key(fact) for fact in gold]
        for key in gold_keys:
            hit = key in remaining
            row = counts.setdefault(key[0], [0, 0, 0])
            if hit:
                remaining.remove(key)
                row[0] += 1
            else:
                row[2] += 1
        for key in remaining:
            counts.setdefault(key[0], [0, 0, 0])[1] += 1
    if not scored:
        return None

    def rates(tp: int, fp: int, fn: int) -> dict[str, Any]:
        return {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": tp / (tp + fp) if tp + fp else None,
            "recall": tp / (tp + fn) if tp + fn else None,
        }

    total = [sum(row[i] for row in counts.values()) for i in range(3)]
    return {
        "cases": scored,
        "overall": rates(*total),
        "per_kind": {kind: rates(*row) for kind, row in sorted(counts.items())},
    }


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
        # Gold facts and tax are scored separately (score_facts, score_tax), not as plain fields.
        expected = {key: value for key, value in example.get("expected", {}).items() if key not in ("facts", "tax")}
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
        matches = {key: not failed and _field_ok(key, value, actual) for key, value in expected.items()}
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
            "median": statistics.median(latencies),
            "p95": _percentile(latencies, 0.95),
            "max": max(latencies),
        }
    facts = score_facts(examples)
    if facts:
        report["facts"] = facts
    tax = score_tax(examples)
    if tax:
        report["tax"] = tax
    usage = _usage_summary(examples)
    if usage:
        report["usage"] = usage
    return report


def _usage_summary(examples: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return mean tokens and cost per case, when the chat function reported them."""
    inputs = [int(e["input_tokens"]) for e in examples if e.get("input_tokens") is not None]
    outputs = [int(e["output_tokens"]) for e in examples if e.get("output_tokens") is not None]
    costs = [float(e["cost_usd"]) for e in examples if e.get("cost_usd") is not None]
    if not (inputs or outputs or costs):
        return None
    summary: dict[str, Any] = {}
    if inputs:
        summary["input_tokens_mean"] = statistics.fmean(inputs)
    if outputs:
        summary["output_tokens_mean"] = statistics.fmean(outputs)
    if costs:
        summary["cost_usd_total"] = sum(costs)
        summary["cost_usd_per_1000_docs"] = statistics.fmean(costs) * 1000
    return summary


def load_dataset(path: Path) -> list[dict[str, Any]]:
    """Load a dataset from a JSON array file or a JSON Lines file."""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        # Split on "\n" only: str.splitlines() also breaks at characters such as U+2028 that JSON keeps
        # unescaped inside strings (OCR text contains them).
        return [json.loads(line) for line in text.split("\n") if line.strip()]
    data = json.loads(text)
    if isinstance(data, dict) and "cases" in data:
        data = data["cases"]
    if not isinstance(data, list):
        raise ValueError(f"{path}: expected a JSON array of cases")
    return data


def _add_usage(usage: dict[str, Any], reply: ChatReply) -> None:
    """Add one reply's token counts and cost to a running total."""
    for key in ("input_tokens", "output_tokens", "cost_usd"):
        value = getattr(reply, key)
        if value is not None:
            usage[key] = (usage.get(key) or 0) + value


def extract_for_case(
    chat: ChatFn,
    model: str,
    text: str,
    usage: dict[str, Any] | None = None,
    corrections: str = "",
    known_names_section: str = "",
    deadline_rules: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Ask one model for metadata with the production prompt.

    Returns the normalised metadata (or None when no valid JSON came back) and the filename exactly as the
    model wrote it, before placeholder dates were removed. When ``usage`` is given, the token counts and cost
    of every request (including a re-ask) are added to it.
    """
    messages = build_metadata_messages(
        text, corrections=corrections, known_names_section=known_names_section, deadline_rules=deadline_rules
    )
    metadata: dict[str, Any] | None = None
    for attempt in range(1, AI_JSON_MAX_ATTEMPTS + 1):
        answer = chat(messages, model)
        if isinstance(answer, ChatReply):
            if usage is not None:
                _add_usage(usage, answer)
            content = answer.content
        else:
            content = answer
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
    normalize_metadata(metadata, text)
    if deadline_rules:
        facts = settle(metadata.get("facts"), metadata, text)
        if isinstance(facts, list):  # the answers are saved as JSON, and only dates are scored
            facts = [{k: v for k, v in one.items() if k != "basis"} if isinstance(one, dict) else one for one in facts]
        metadata["facts"] = facts
    return metadata, raw_filename


#: Parameter of a model specification that is meant for the evaluation and never sent to the model.
_BY_RULE = "deadline_rules"


def _expected(case: dict[str, Any], by_rule: bool) -> dict[str, Any]:
    expected = dict(case.get("expected", {}))
    if by_rule and expected.get("facts"):
        expected["facts"] = [
            {**one, "due_date": one.get("due_date_by_rule", one["due_date"])} for one in expected["facts"]
        ]
    return expected


def run_model(
    chat: ChatFn, model: str, cases: Iterable[dict[str, Any]], corrections: str = "", known_names_section: str = ""
) -> list[dict[str, Any]]:
    """Run cases with optional prompt sections and return the answers, raw filenames and latency.

    ``deadline_rules=true`` in the model specification runs with ``DEADLINE_RULES_ENABLED`` (#1942): the gold date of a
    deadline is then its ``due_date_by_rule``, where a case has one.
    """
    results: list[dict[str, Any]] = []
    by_rule = f"{_BY_RULE}=true" in model.partition("?")[2].split("&")
    if by_rule:
        name, _, query = model.partition("?")
        model = "?".join(part for part in (name, "&".join(p for p in query.split("&") if _BY_RULE not in p)) if part)
    for case in cases:
        started = time.perf_counter()
        error: str | None = None
        usage: dict[str, Any] = {}
        try:
            actual, raw_filename = extract_for_case(
                chat,
                model,
                case["text"],
                usage,
                corrections=corrections,
                known_names_section=known_names_section,
                deadline_rules=by_rule,
            )
        except Exception as exc:  # noqa: BLE001 - one failing case must not stop the run
            logger.warning("Case %s failed for model %s: %s", case.get("id"), model, type(exc).__name__)
            actual, raw_filename, error = None, None, f"{type(exc).__name__}: {exc}"
        result = {
            "id": case.get("id"),
            "expected": _expected(case, by_rule),
            "actual": actual,
            "raw_filename": raw_filename,
            "text": case["text"],
            "latency_s": round(time.perf_counter() - started, 3),
        }
        result.update(usage)
        if error:
            result["error"] = error
        results.append(result)
    return results


def _compare(before: float, after: float) -> dict[str, float]:
    return {"without": before, "with": after, "difference": after - before}


def _evaluate_learning(chat: ChatFn, model: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare the same gold fields with and without each sender's synthetic history."""
    baseline = evaluate_examples(run_model(chat, model, cases))
    corrected = []
    for case in cases:
        # Transient instances give the production formatter its usual input without a session or feature flag.
        examples = [MetadataCorrection(**item) for item in case["corrections"]]
        section = metadata_learning.prompt_section(examples)
        corrected.extend(run_model(chat, model, [case], corrections=section))
    learned = evaluate_examples(corrected)

    return {
        "examples": len(cases),
        "field_exact_match": _compare(baseline["field_exact_match"], learned["field_exact_match"]),
        "field_accuracy": {
            field: _compare(accuracy, learned["field_accuracy"][field])
            for field, accuracy in baseline["field_accuracy"].items()
        },
    }


def _name_matches(case: dict[str, Any], actual: dict[str, Any]) -> dict[str, bool]:
    """Require the exact spelling here, including accents and case, unlike the main benchmark."""
    expected = case["expected"]
    tags = actual.get("tags")
    required = expected["tags"]
    unwanted = set(case["candidates"]["tags"]) - set(required)
    return {
        "correspondent": actual.get("correspondent") == expected["correspondent"],
        "document_type": actual.get("document_type") == expected["document_type"],
        "tags": isinstance(tags, list) and all(t in tags for t in required) and not any(t in tags for t in unwanted),
    }


def _evaluate_known_names(chat: ChatFn, model: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Measure production name suggestions and spelling corrections without reading any user data."""
    baseline = run_model(chat, model, cases)
    before: list[dict[str, bool]] = []
    after: list[dict[str, bool]] = []
    extra_tokens: list[int] = []
    estimated = 0
    for case, original in zip(cases, baseline, strict=True):
        names = KnownNames()
        for field, values in case["candidates"].items():
            for name in values:
                names.add(field, name)
        section = names.prompt_section(case["text"])
        result = run_model(chat, model, [case], known_names_section=section)[0]
        actual = result["actual"] or {}
        names.map_metadata(actual)
        before.append(_name_matches(case, original["actual"] or {}))
        after.append(_name_matches(case, actual))
        if original.get("input_tokens") is not None and result.get("input_tokens") is not None:
            extra_tokens.append(result["input_tokens"] - original["input_tokens"])
        else:
            extra_tokens.append(estimate_message_tokens([{"content": section}]) if section else 0)
            estimated += 1

    def accuracy(rows: list[dict[str, bool]], field: str | None = None) -> float:
        return statistics.fmean(hit for row in rows for key, hit in row.items() if field is None or key == field)

    return {
        "examples": len(cases),
        "field_exact_match": _compare(accuracy(before), accuracy(after)),
        "field_accuracy": {field: _compare(accuracy(before, field), accuracy(after, field)) for field in before[0]},
        "extra_prompt_tokens_per_document": statistics.fmean(extra_tokens),
        "token_source": "estimate" if estimated else "provider",
        "estimated_documents": estimated,
    }


def default_chat() -> ChatFn:
    """Return a chat function backed by the configured AI provider (``AI_PROVIDER``, ``OPENAI_BASE_URL`` …)."""
    from app.utils.ai_provider import get_ai_provider

    provider = get_ai_provider()

    def chat(messages: list[dict[str, str]], model: str) -> str:
        return provider.chat_completion(messages=messages, model=model, temperature=0)

    return chat


def split_model_spec(spec: str) -> tuple[str, dict[str, Any]]:
    """Split ``model?key=value&…`` into the model name and extra request parameters.

    Lets one run compare settings of the same model, e.g. ``openai/gpt-6-luna?reasoning_effort=low``.
    Numbers and ``true``/``false`` are converted; everything else stays text.
    """
    name, _, query = spec.partition("?")
    params: dict[str, Any] = {}
    for key, raw in parse_qsl(query, keep_blank_values=True):
        value: Any = raw
        if raw.lower() in {"true", "false"}:
            value = raw.lower() == "true"
        else:
            try:
                value = int(raw)
            except ValueError:
                try:
                    value = float(raw)
                except ValueError:
                    value = raw
        params[key] = value
    return name, params


def gateway_chat(base_url: str, api_key: str, timeout: float = 180.0) -> ChatFn:
    """Return a chat function that calls an OpenAI-compatible gateway directly and reports usage.

    Token counts come from the response's ``usage``; the cost comes from LiteLLM's
    ``x-litellm-response-cost`` header when the gateway sends it. ``temperature=0`` is sent first and dropped
    for models that reject it.
    """
    import openai

    client = openai.OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=2)
    no_temperature: set[str] = set()

    def chat(messages: list[dict[str, str]], model: str) -> ChatReply:
        name, params = split_model_spec(model)
        kwargs: dict[str, Any] = {"model": name, "messages": messages, **params}
        if model not in no_temperature and "temperature" not in params:
            kwargs["temperature"] = 0
        try:
            raw = client.chat.completions.with_raw_response.create(**kwargs)
        except openai.BadRequestError as exc:
            if "temperature" not in kwargs or "temperature" not in str(exc).lower():
                raise
            no_temperature.add(model)
            kwargs.pop("temperature")
            raw = client.chat.completions.with_raw_response.create(**kwargs)
        completion = raw.parse()
        usage = completion.usage
        cost_header = raw.headers.get("x-litellm-response-cost")
        try:
            cost = float(cost_header) if cost_header not in (None, "", "None") else None
        except ValueError:
            cost = None
        return ChatReply(
            content=completion.choices[0].message.content or "",
            input_tokens=getattr(usage, "prompt_tokens", None),
            output_tokens=getattr(usage, "completion_tokens", None),
            cost_usd=cost,
        )

    return chat


def render_markdown(
    reports: dict[str, dict[str, Any]],
    dataset: str,
    learning: dict[str, dict[str, Any]] | None = None,
    known_names: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Return a Markdown comparison table of one report per model."""
    models = list(reports)
    fields = sorted({field for report in reports.values() for field in report.get("field_accuracy", {})})

    def pct(value: float | None) -> str:
        return "–" if value is None else f"{value:.0%}"

    def secs(report: dict[str, Any], key: str = "mean") -> str:
        latency = report.get("latency_s")
        return f"{latency[key]:.1f} s" if latency and key in latency else "–"

    def usage(report: dict[str, Any], key: str, fmt: str) -> str:
        value = (report.get("usage") or {}).get(key)
        return "–" if value is None else fmt.format(value)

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
        "| Median latency | " + " | ".join(secs(r, "median") for r in reports.values()) + " |",
        "| p95 latency | " + " | ".join(secs(r, "p95") for r in reports.values()) + " |",
        "| Input tokens per case | "
        + " | ".join(usage(r, "input_tokens_mean", "{:,.0f}") for r in reports.values())
        + " |",
        "| Output tokens per case | "
        + " | ".join(usage(r, "output_tokens_mean", "{:,.0f}") for r in reports.values())
        + " |",
        "| Cost per 1,000 documents | "
        + " | ".join(usage(r, "cost_usd_per_1000_docs", "${:,.2f}") for r in reports.values())
        + " |",
    ]
    for field in fields:
        values = " | ".join(pct(r.get("field_accuracy", {}).get(field)) for r in reports.values())
        lines.append(f"| `{field}` | {values} |")
    fact_kinds = sorted({kind for r in reports.values() for kind in (r.get("facts") or {}).get("per_kind", {})})
    if fact_kinds:
        for label, getter in (
            ("all kinds", lambda r: (r.get("facts") or {}).get("overall")),
            *(
                (f"`{kind}`", lambda r, kind=kind: ((r.get("facts") or {}).get("per_kind") or {}).get(kind))
                for kind in fact_kinds
            ),
        ):
            cells = []
            for r in reports.values():
                stats = getter(r)
                cells.append("–" if not stats else f"P {pct(stats['precision'])} / R {pct(stats['recall'])}")
            lines.append(f"| Facts {label} (precision / recall) | " + " | ".join(cells) + " |")
    tax_categories = sorted({c for r in reports.values() for c in (r.get("tax") or {}).get("per_category", {})})
    if tax_categories:
        for label, getter in (
            ("all categories", lambda r: (r.get("tax") or {}).get("overall")),
            *(
                (f"`{c}`", lambda r, c=c: ((r.get("tax") or {}).get("per_category") or {}).get(c))
                for c in tax_categories
            ),
        ):
            cells = []
            for r in reports.values():
                stats = getter(r)
                cells.append("–" if not stats else f"P {pct(stats['precision'])} / R {pct(stats['recall'])}")
            lines.append(f"| Tax {label} (precision / recall) | " + " | ".join(cells) + " |")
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
    for comparisons, title, header in (
        (learning, "extraction_eval.learning", "extraction_eval.learning_header"),
        (known_names, "extraction_eval.known_names", "extraction_eval.known_names_header"),
    ):
        if not comparisons:
            continue
        lines += [
            f"## {translate(title)}",
            "",
            translate(header),
            "|---|---|---:|---:|---:|",
        ]
        for model, comparison in comparisons.items():
            rows = {translate("extraction_eval.all_fields"): comparison["field_exact_match"]}
            rows.update({f"`{field}`": scores for field, scores in comparison["field_accuracy"].items()})
            for field, scores in rows.items():
                lines.append(
                    f"| {model} | {field} | {scores['without']:.1%} | {scores['with']:.1%} | "
                    f"{scores['difference'] * 100:+.1f} |"
                )
        lines.append("")
    if known_names:
        lines += [translate("extraction_eval.tokens_header"), "|---|---:|---|"]
        for model, comparison in known_names.items():
            estimated = comparison["estimated_documents"]
            source = (
                translate("extraction_eval.estimated", count=estimated, total=comparison["examples"])
                if estimated
                else translate("extraction_eval.provider")
            )
            lines.append(f"| {model} | {comparison['extra_prompt_tokens_per_document']:.1f} | {source} |")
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
        default=None,
        help="JSON or JSONL dataset (default: the bundled synthetic cases)",
    )
    parser.add_argument(
        "--cases",
        type=Path,
        help="External case file (same as the positional dataset), e.g. a private set outside the repository",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=1,
        help="Run every model this many times; later runs are reported as 'model #2' … to show variance",
    )
    parser.add_argument(
        "--base-url",
        help="Call this OpenAI-compatible gateway directly (e.g. LiteLLM) instead of the configured provider; "
        "reports tokens and cost per case",
    )
    parser.add_argument(
        "--api-key-env",
        default="EVAL_AI_API_KEY",
        help="Environment variable that holds the key for --base-url (default: EVAL_AI_API_KEY)",
    )
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        help="Run the production prompt against this model (repeatable). Extra request parameters can follow "
        "a '?', e.g. 'openai/gpt-6-luna?reasoning_effort=low'. Without it, score stored 'actual' values.",
    )
    parser.add_argument("--no-learning", action="store_true", help=translate("extraction_eval.no_learning"))
    parser.add_argument("--no-known-names", action="store_true", help=translate("extraction_eval.no_known_names"))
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
    if args.cases and args.dataset:
        print("Give the dataset either as argument or with --cases, not both.", file=sys.stderr)
        return 2
    args.dataset = args.cases or args.dataset or DEFAULT_DATASET
    cases = load_dataset(args.dataset)
    reports: dict[str, dict[str, Any]] = {}
    learning: dict[str, dict[str, Any]] = {}
    known_names: dict[str, dict[str, Any]] = {}
    saved: dict[str, list[dict[str, Any]]] = {}
    if args.model:
        if chat is not None:
            chat_fn = chat
        elif args.base_url:
            api_key = os.environ.get(args.api_key_env, "")
            if not api_key:
                print("--base-url needs a gateway key in the variable named by --api-key-env.", file=sys.stderr)
                return 2
            chat_fn = gateway_chat(args.base_url, api_key)
        else:
            chat_fn = default_chat()
        for run in range(1, max(1, args.runs) + 1):
            for model in args.model:
                label = model if run == 1 else f"{model} #{run}"
                print(f"Running {len(cases)} cases against {label} …", file=sys.stderr)
                results = run_model(chat_fn, model, cases)
                saved[label] = results
                reports[label] = evaluate_examples(results)
        default_cases = args.cases is None and args.dataset.resolve() == DEFAULT_DATASET
        if default_cases and not args.no_learning:
            learning_cases = load_dataset(LEARNING_DATASET)
            # Keep the extra cost fixed per model specification even when --runs repeats the main benchmark.
            for model in dict.fromkeys(args.model):
                print(translate("extraction_eval.running", count=len(learning_cases), model=model), file=sys.stderr)
                learning[model] = _evaluate_learning(chat_fn, model, learning_cases)
        if default_cases and not args.no_known_names:
            name_cases = load_dataset(KNOWN_NAMES_DATASET)
            for model in dict.fromkeys(args.model):
                print(translate("extraction_eval.running_names", count=len(name_cases), model=model), file=sys.stderr)
                known_names[model] = _evaluate_known_names(chat_fn, model, name_cases)
    else:
        reports["stored"] = evaluate_examples(cases)

    if args.save_results and saved:
        args.save_results.write_text(json.dumps(saved, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    payload: dict[str, Any] = reports["stored"] if not args.model else {"dataset": str(args.dataset), "models": reports}
    if learning:
        payload["learning"] = learning
    if known_names:
        payload["known_names"] = known_names
    rendered = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    if args.markdown:
        args.markdown.write_text(
            render_markdown(reports, args.dataset.name, learning, known_names) + "\n", encoding="utf-8"
        )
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
