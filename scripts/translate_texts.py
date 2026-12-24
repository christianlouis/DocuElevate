#!/usr/bin/env python3
"""Translate new user interface texts into the languages that are not written by hand.

``frontend/translations/en.json`` is written by hand, and so is ``de.json``. Every other language
is filled by this script. A person or an agent starts it before a release; nothing runs by itself.

Usage::

    python scripts/translate_texts.py                              # report and cost estimate, no AI call
    python scripts/translate_texts.py --check                      # exit 1 while texts are missing
    python scripts/translate_texts.py --languages fr,nl --prefix front. --apply   # a slice
    python scripts/translate_texts.py --apply                      # every language
    python scripts/translate_texts.py --mobile --apply             # the texts of the iPhone app

``--apply`` needs ``TRANSLATION_API_KEY`` and works with every OpenAI-compatible endpoint
(``TRANSLATION_BASE_URL``, default ``https://api.openai.com/v1``). Only texts from ``en.json`` and
their existing translations are sent.

The script adds missing texts and never rewords an existing one. Two options go further: ``--changed``
renews texts whose English original changed since they were translated, and ``--copies`` translates texts
that somebody filled in with the English original. An answer that loses a
placeholder or a fixed name, that is damaged or in the wrong language, is asked for once more and then
left out, so the page keeps showing English. Finished batches are saved at once, so an interrupted run
continues where it stopped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.utils.i18n import DAMAGED_TEXT, SUPPORTED_LANGUAGES  # noqa: E402 - needs the path above

TRANSLATIONS = ROOT / "frontend" / "translations"
MOBILE_TRANSLATIONS = ROOT / "mobile" / "src" / "i18n"
STATE_FILE = "translation_state.json"

# Written by hand (en: source, de: Christian's decision of 2026-12-24). The script never touches them.
HANDWRITTEN = {"en", "de"}

DEFAULT_MODEL = "openai/gpt-6-luna"
DEFAULT_PRICE = (0.10, 0.50)  # USD per million input and output tokens
DEFAULT_BASE_URL = "https://api.openai.com/v1"

# Texts per request: first round, then the second round for answers that were rejected.
BATCH_SIZES = (40, 10)
EXAMPLES_PER_BATCH = 12

# A batch is thrown away when its words fit another language better than the wanted one by this share.
# Once in about 1,400 requests a model answers in the wrong language; close relatives stay below it.
WRONG_LANGUAGE_MARGIN = 0.15
MIN_WORDS_FOR_LANGUAGE = 12

# Names that stay as they are in every language.
FIXED_NAMES = ("DocuElevate", "Tribe")

# {name} is filled by translate(), __NAME__ by the scripts on the page.
PLACEHOLDER = re.compile(r"\{[^{}]*\}|__[A-Z_]+__")

INSTRUCTIONS = """\
You translate the user interface of DocuElevate, a web app that receives, reads and files documents \
(letters, invoices, contracts), from English into {language} ({native}).

Rules:
- Write short, natural {language} as a native speaker would in a well-made app. Do not translate word by word.
- Keep everything in curly braces, and names like __COUNT__, exactly as they are, for example {{count}}. You may move it within the sentence.
- Keep these names unchanged: DocuElevate, Tribe, and the names of products, companies, file formats and \
settings. A "Tribe" is the group of people who share documents. Never replace it with a word for family, \
team, group or household.
- Keep file paths, addresses, code, line breaks and the characters | and % as they are.
- Use one form of address throughout: the one the examples use, otherwise the one usual in apps in {language}.
- Use the same words for the same things as the examples do.
- "key" tells you where the text appears, and "de" is the German text written by hand. Use both to understand \
what is meant. Translate from the English text.
- A text that names an action (a button, a menu entry) stays an action. "Copy" there means: copy this.
- A sentence with a number must be correct for every number. Rephrase it when the grammar depends on the number, \
for example as "Documents waiting: {{count}}".

Words in this app:
- storage, storage place: where files are kept, for example Dropbox or a network drive. Not computer memory.
- key: an access key for a service. checked: somebody looked at it and it is fine, not ticked.
- to upload: to send a file to DocuElevate. Never use a word that people read as "download".
- plan: the paid package somebody subscribes to (German "Tarif"), not an intention.
- post, letters: documents that arrive, on paper or as files. mail, mails: e-mail.
- to file, filed: to put a document in its folder. receipt: proof of an expense for the tax return.

Answer with one JSON object that maps each number to its translation, and nothing else."""


@dataclass
class Usage:
    """Tokens and cost of a run."""

    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0

    def add(self, other: Usage) -> None:
        """Add the usage of one request."""
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cost += other.cost


@dataclass
class Result:
    """What a run did in one language."""

    written: int = 0
    rejected: dict[str, str] = field(default_factory=dict)


Ask = Callable[[str, str], tuple[str, Usage]]


def load(path: Path) -> dict:
    """Read a JSON object; a missing file counts as empty."""
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def load_texts(path: Path) -> dict[str, str]:
    """Read a translation file as "section.key" to text; the iPhone app keeps one object per section."""
    texts: dict[str, str] = {}
    for key, value in load(path).items():
        if isinstance(value, dict):
            texts |= {f"{key}.{name}": text for name, text in value.items()}
        else:
            texts[key] = value
    return texts


def save_texts(path: Path, texts: dict[str, str]) -> None:
    """Write a translation file, with one object per section when en.json next to it has them."""
    if not any(isinstance(value, dict) for value in load(path.parent / "en.json").values()):
        save(path, texts)
        return
    sections: dict[str, dict[str, str]] = {}
    for key, text in texts.items():
        section, name = key.split(".", 1)
        sections.setdefault(section, {})[name] = text
    save(path, sections)


def save(path: Path, data: dict) -> None:
    """Write a JSON object in the format of the translation files, replacing the file in one step."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def fingerprint(text: str) -> str:
    """Return the value that translation_state.json keeps for an English text."""
    return hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()


def open_keys(
    english: dict[str, str],
    translated: dict[str, str],
    state: dict[str, str],
    german: dict[str, str] | None = None,
    *,
    changed: bool = False,
    copies: bool = False,
) -> list[str]:
    """Return the keys to translate, in the order of en.json.

    These are the missing ones and, with *changed*, those whose English text changed. With *copies* they
    are also those that still hold the English text although the *german* one differs.
    """

    def is_open(key: str, text: str) -> bool:
        if key not in translated:
            return True
        if changed and key in state and state[key] != fingerprint(text):
            return True
        return copies and translated[key] == text and (german or {}).get(key, text) != text

    return [key for key, text in english.items() if text.strip() and is_open(key, text)]


def find_problem(source: str, translation: object) -> str | None:
    """Return why *translation* cannot be used for *source*, or None when it can."""
    if not isinstance(translation, str) or not translation.strip():
        return "no translation in the answer"
    if DAMAGED_TEXT.search(translation) or "\ufffd" in translation:
        return "contains damaged characters"
    if Counter(PLACEHOLDER.findall(source)) != Counter(PLACEHOLDER.findall(translation)):
        return "placeholders differ"
    for sign in "{}|<>\n":
        if source.count(sign) != translation.count(sign):
            return f"different number of {sign!r}"
    for name in FIXED_NAMES:
        if name in source and name not in translation:
            return f"{name!r} is missing"
    if len(translation) > 4 * len(source) + 40:
        return "far longer than the English text"
    return None


def words(text: str) -> set[str]:
    """Return the words of *text* in lower case, without placeholders, fixed names and numbers."""
    return {word for word in re.findall(r"[^\W\d_]+", PLACEHOLDER.sub(" ", text).lower()) if len(word) > 1}


def load_vocabulary(directory: Path) -> dict[str, set[str]]:
    """Return the words of every language's file, to recognise the language of an answer."""
    codes = [language["code"] for language in SUPPORTED_LANGUAGES]
    return {code: words(" ".join(load_texts(directory / f"{code}.json").values())) for code in codes}


def wrong_language(code: str, texts: list[str], vocabulary: dict[str, set[str]]) -> str | None:
    """Return the language *texts* are written in when it is clearly not *code*."""
    found = words(" ".join(texts))
    if len(found) < MIN_WORDS_FOR_LANGUAGE or not vocabulary.get(code):
        return None
    share = {other: len(found & known) / len(found) for other, known in vocabulary.items()}
    best = max(share, key=lambda other: share[other])
    return best if share[best] > share[code] + WRONG_LANGUAGE_MARGIN else None


def keep_outer_spaces(source: str, translation: str) -> str:
    """Give *translation* the leading and trailing white space of *source*; sentences are joined with it."""
    start = source[: len(source) - len(source.lstrip())]
    end = source[len(source.rstrip()) :]
    return f"{start}{translation.strip()}{end}"


def pick_examples(keys: list[str], english: dict[str, str], translated: dict[str, str]) -> list[tuple[str, str]]:
    """Return existing translations, from the same pages first, so that wording and address stay the same."""
    sections = {key.split(".")[0] for key in keys}
    candidates = [
        key
        for key, text in translated.items()
        if key in english and key not in keys and text != english[key] and not find_problem(english[key], text)
    ]
    # Same page first, then longer texts: only sentences show the form of address.
    candidates.sort(key=lambda key: (key.split(".")[0] not in sections, abs(len(english[key]) - 60)))
    return [(english[key], translated[key]) for key in candidates[:EXAMPLES_PER_BATCH]]


def build_prompt(
    language: dict[str, str],
    keys: list[str],
    english: dict[str, str],
    german: dict[str, str],
    translated: dict[str, str],
) -> tuple[str, str]:
    """Return the instructions and the request for one batch; the German text makes short labels clear."""
    request = {
        "examples": [
            {"en": source, language["code"]: text} for source, text in pick_examples(keys, english, translated)
        ],
        "translate": {
            str(number): {"key": key, "en": english[key]} | ({"de": german[key]} if key in german else {})
            for number, key in enumerate(keys, 1)
        },
    }
    system = INSTRUCTIONS.format(language=language["name"], native=language["native"])
    return system, json.dumps(request, ensure_ascii=False)


def drop_wrong_language(
    code: str,
    good: dict[str, str],
    english: dict[str, str],
    german: dict[str, str],
    vocabulary: dict[str, set[str]],
) -> dict[str, str]:
    """Remove texts in another language from *good* and return why. *german* is what the request contained."""
    other = wrong_language(code, [text for key, text in good.items() if text != english[key]], vocabulary)
    if other:
        rejected = dict.fromkeys(good, f"the answer looks like {other!r}")
    else:
        pair = {name: vocabulary[name] for name in (code, "de") if name in vocabulary}
        rejected = {
            key: "the answer is German"
            for key, text in good.items()
            if (text == german.get(key) and text != english[key]) or wrong_language(code, [text], pair)
        }
    for key in rejected:
        del good[key]
    return rejected


def read_answer(answer: str, keys: list[str], english: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """Return the usable translations of one answer and the reason for each one that is not."""
    try:
        data = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", answer.strip()))
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        return {}, dict.fromkeys(keys, "the answer is not a JSON object")
    good: dict[str, str] = {}
    rejected: dict[str, str] = {}
    for number, key in enumerate(keys, 1):
        text = data.get(str(number))
        problem = find_problem(english[key], text)
        if problem:
            rejected[key] = problem
        else:
            good[key] = keep_outer_spaces(english[key], text)
    return good, rejected


def make_ask(base_url: str, api_key: str, model: str, effort: str, price: tuple[float, float]) -> Ask:
    """Return a function that sends one request to an OpenAI-compatible endpoint."""
    if not base_url.startswith(("https://", "http://")):
        raise SystemExit("TRANSLATION_BASE_URL must start with https:// or http://")

    def ask(system: str, user: str) -> tuple[str, Usage]:
        body: dict[str, object] = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
        }
        if effort:
            body["reasoning_effort"] = effort
        request = urllib.request.Request(  # noqa: S310 - scheme checked above
            f"{base_url.rstrip('/')}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "docuelevate-translate",
            },
        )
        for attempt in range(4):
            try:
                with urllib.request.urlopen(request, timeout=300) as response:  # noqa: S310  # nosec B310
                    answer = json.load(response)
                break
            except urllib.error.HTTPError as error:
                if attempt == 3 or (error.code != 429 and error.code < 500):
                    raise
            except (urllib.error.URLError, TimeoutError):
                if attempt == 3:
                    raise
            time.sleep(5 * 2**attempt)
        used = answer.get("usage") or {}
        usage = Usage(used.get("prompt_tokens", 0), used.get("completion_tokens", 0))
        usage.cost = (usage.input_tokens * price[0] + usage.output_tokens * price[1]) / 1_000_000
        return answer["choices"][0]["message"]["content"] or "", usage

    return ask


def batches(keys: list[str], size: int) -> Iterator[list[str]]:
    """Split *keys* into lists of at most *size*."""
    for start in range(0, len(keys), size):
        yield keys[start : start + size]


def store(directory: Path, english: dict[str, str], finished: dict[str, dict[str, str]]) -> None:
    """Add *finished* (language code to new texts) in the order of en.json, and remember their English texts."""
    state = load(directory / STATE_FILE)
    for code, texts in finished.items():
        path = directory / f"{code}.json"
        translated = load_texts(path) | texts
        ordered = {key: translated[key] for key in english if key in translated}
        save_texts(path, ordered | translated)
        state[code] = state.get(code, {}) | {key: fingerprint(english[key]) for key in texts}
    save(directory / STATE_FILE, state)


def translate_all(
    directory: Path,
    languages: list[dict[str, str]],
    todo: dict[str, list[str]],
    ask: Ask,
    *,
    max_cost: float,
    workers: int = 4,
) -> tuple[dict[str, Result], Usage, bool]:
    """Translate *todo* (language code to keys) and save every finished batch.

    Returns the result per language, the usage, and whether the run stopped at *max_cost*. Requests that
    are already on their way when the limit is reached are still saved, so the cost can end slightly above it.
    """
    english = load_texts(directory / "en.json")
    german = load_texts(directory / "de.json")
    vocabulary = load_vocabulary(TRANSLATIONS if directory == MOBILE_TRANSLATIONS else directory)
    results = {language["code"]: Result() for language in languages}
    total = Usage()
    stopped = False
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for size in BATCH_SIZES:
            waiting = [(language, batch) for language in languages for batch in batches(todo[language["code"]], size)]
            todo = {language["code"]: [] for language in languages}
            if size != BATCH_SIZES[0]:
                german = {}  # models sometimes copy the German text; without it, equal words like "Profil" are fine
            # Small groups instead of one big queue, so that the limit is checked while the run goes on.
            for group_start in range(0, len(waiting), workers):
                if total.cost >= max_cost:
                    stopped = True
                    break
                running: list[tuple[str, list[str], Future[tuple[str, Usage]]]] = []
                for language, keys in waiting[group_start : group_start + workers]:
                    translated = load_texts(directory / f"{language['code']}.json")
                    system, user = build_prompt(language, keys, english, german, translated)
                    running.append((language["code"], keys, pool.submit(ask, system, user)))
                finished: dict[str, dict[str, str]] = {}
                failure: Exception | None = None
                for code, keys, future in running:
                    try:
                        answer, usage = future.result()
                    except Exception as error:  # noqa: BLE001 - save the other answers first, then stop
                        failure = error
                        continue
                    total.add(usage)
                    good, rejected = read_answer(answer, keys, english)
                    rejected |= drop_wrong_language(code, good, english, german, vocabulary)
                    finished[code] = finished.get(code, {}) | good
                    result = results[code]
                    result.written += len(good)
                    result.rejected = {k: v for k, v in result.rejected.items() if k not in good} | rejected
                    todo[code] += list(rejected)
                if any(finished.values()):
                    store(directory, english, finished)
                if failure:
                    raise SystemExit(f"Stopped, finished batches are saved: {failure}")
                done = min(group_start + workers, len(waiting))
                print(f"  {done} of {len(waiting)} requests, ${total.cost:.3f}", file=sys.stderr)
    return results, total, stopped


def estimate_cost(
    languages: list[dict[str, str]],
    todo: dict[str, list[str]],
    english: dict[str, str],
    price: tuple[float, float],
) -> float:
    """Return a rough cost in USD, from the length of the texts (measured on the first slice in Dec 2026)."""
    cost = 0.0
    for language in languages:
        for keys in batches(todo[language["code"]], BATCH_SIZES[0]):
            characters = sum(len(english[key]) for key in keys)
            tokens_in = 1100 + 25 * len(keys) + characters / 4
            tokens_out = 8 * len(keys) + characters / 2
            cost += (tokens_in * price[0] + tokens_out * price[1]) / 1_000_000
    return cost


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Read the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="translate and write the files (costs AI calls)")
    parser.add_argument("--check", action="store_true", help="exit with 1 while texts are missing")
    parser.add_argument("--languages", default="", help="comma-separated codes, default: all except en and de")
    parser.add_argument("--mobile", action="store_true", help="the texts of the iPhone app instead of the web pages")
    parser.add_argument("--prefix", default="", help="only keys that start with this, for example front.")
    parser.add_argument("--limit", type=int, default=0, help="at most this many texts per language")
    parser.add_argument("--changed", action="store_true", help="also renew texts whose English original changed")
    parser.add_argument("--copies", action="store_true", help="also translate texts that are still in English")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--effort", default="low", help="reasoning effort; empty for models without one")
    parser.add_argument(
        "--price", type=float, nargs=2, metavar=("IN", "OUT"), help="USD per million tokens, needed with --model"
    )
    parser.add_argument("--max-cost", type=float, default=1.0, help="stop at this many USD (default: 1)")
    parser.add_argument("--workers", type=int, default=4, help="requests at the same time (default: 4)")
    arguments = parser.parse_args(argv)
    if arguments.price is None:
        if arguments.model != DEFAULT_MODEL:
            parser.error("--model needs --price, otherwise --max-cost cannot work")
        arguments.price = DEFAULT_PRICE
    arguments.workers = max(1, arguments.workers)
    return arguments


def choose_languages(wanted: str) -> list[dict[str, str]]:
    """Return the languages to work on; refuse the ones that are written by hand."""
    available = {lang["code"]: lang for lang in SUPPORTED_LANGUAGES if lang["code"] not in HANDWRITTEN}
    codes = [code.strip() for code in wanted.split(",") if code.strip()] or list(available)
    for code in codes:
        if code in HANDWRITTEN:
            raise SystemExit(f"{code}.json is written by hand, this script does not change it")
        if code not in available:
            raise SystemExit(f"Unknown language: {code}")
    return [available[code] for code in dict.fromkeys(codes)]


def main(argv: list[str] | None = None, directory: Path | None = None) -> int:
    """Run the command line."""
    arguments = parse_arguments(argv)
    directory = directory or (MOBILE_TRANSLATIONS if arguments.mobile else TRANSLATIONS)
    languages = choose_languages(arguments.languages)
    if arguments.mobile and not arguments.languages:
        # The app only knows the languages registered in its index.ts; name a new one to add it.
        languages = [language for language in languages if (directory / f"{language['code']}.json").is_file()]
    english = load_texts(directory / "en.json")
    german = load_texts(directory / "de.json")
    state = load(directory / STATE_FILE)
    todo: dict[str, list[str]] = {}
    for language in languages:
        code = language["code"]
        translated = load_texts(directory / f"{code}.json")
        keys = open_keys(
            english, translated, state.get(code, {}), german, changed=arguments.changed, copies=arguments.copies
        )
        keys = [key for key in keys if key.startswith(arguments.prefix)]
        todo[code] = keys[: arguments.limit] if arguments.limit else keys
        print(f"{code:6} {language['name']:22} {len(todo[code]):5} to translate")
    count = sum(map(len, todo.values()))
    price = (arguments.price[0], arguments.price[1])
    print(f"{count} texts in {len(languages)} languages, about ${estimate_cost(languages, todo, english, price):.2f}")

    if arguments.check:
        return 1 if count else 0
    if not arguments.apply or not count:
        return 0

    api_key = os.environ.get("TRANSLATION_API_KEY", "")
    if not api_key:
        raise SystemExit("Set TRANSLATION_API_KEY")
    base_url = os.environ.get("TRANSLATION_BASE_URL") or DEFAULT_BASE_URL
    ask = make_ask(base_url, api_key, arguments.model, arguments.effort, price)
    results, usage, stopped = translate_all(
        directory, languages, todo, ask, max_cost=arguments.max_cost, workers=arguments.workers
    )

    for code, result in results.items():
        print(f"{code:6} {result.written:5} written, {len(result.rejected)} left out")
        for key, reason in result.rejected.items():
            print(f"         {key}: {reason}")
    print(f"{usage.input_tokens} input and {usage.output_tokens} output tokens, ${usage.cost:.3f}")
    if stopped:
        print(f"Stopped at --max-cost {arguments.max_cost}. Start again to continue.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
