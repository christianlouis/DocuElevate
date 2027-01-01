# Extraction evaluation

DocuElevate ships a small harness that measures how well an AI model extracts document metadata. Use it before
you change the extraction prompt, switch models, or change a LiteLLM alias, and compare the numbers with the
last run.

The harness sends exactly the prompt that production uses (`app/utils/metadata_prompt.py`), applies the same
clean-up, and scores the answers field by field.

## Quick start

Score several models against the bundled synthetic cases. The models are called through the configured AI
provider, so with `OPENAI_BASE_URL` pointing at a LiteLLM gateway any LiteLLM alias works:

```bash
python -m app.utils.extraction_evaluation \
  --model docuelevate-metadata --model gpt-5-mini \
  --output eval-report.json --markdown eval-report.md --save-results eval-answers.json
```

Inside a running DocuElevate container (for example a worker pod) the same command uses that deployment's AI
settings. The dataset is part of the image at `app/evaluation/extraction_cases.json`.

Without `--model`, the harness scores a dataset whose entries already contain an `actual` object. No AI calls are
made, so this mode is safe for CI:

```bash
python -m app.utils.extraction_evaluation dataset.json --output report.json
```

`--fail-under 0.8` makes the command exit with status 1 when any model's overall field accuracy is below 80 %.
Use it once a baseline exists and the check should block.

## Quality set: how many letters are split and named correctly

The open test set in `tests/quality_set/` has 100 invented letters in 20 scanned stacks, 70 German and 30 English.
It covers separator sheets, empty backs from duplex scanning, a skewed page, five-page letters next to two-page
ones, several letters from one sender in a row, and forms without a salutation. The command draws every stack as a
scan without a text layer, reads it with Tesseract, divides it with the code that divides incoming scans, and names
every letter with the production prompt.

A letter is **correct** only if its pages, sender, date and type (`kommunikationsart`) are all right. The names are
compared with the rules under [Dataset format](#dataset-format). Empty backs and separator sheets do not count as
pages of a letter. A stack that DocuElevate would leave for a person to divide counts as not split.

### Result

| Date | Commit | Naming model | Splitting model | Correct | Split only | Naming only | Cost | Median AI time per letter |
|---|---|---|---|---|---|---|---|---|
| 2026-12-23 | `02ac2fa` | `openai/gpt-6-luna?reasoning_effort=low` | `claude-haiku-5-5` | **97 of 100** | 100 | 97 | 0.05 USD | 4.8 s |
| 2026-12-23 | clearer type rule (#1855) | `openai/gpt-6-luna?reasoning_effort=low` | `claude-haiku-5-5` | **100 of 100** (two runs) | 100 | 100 | 0.04 USD | 4.4 s |

The three misses of the first run were all the type: a library reminder and two English appointment letters came
back as `Sonstiges` (other). The prompt only said `kommunikationsart: One of [Behoerdlicher_Brief, Rechnung, …,
Werbung, Sonstiges]` and never said when `Sonstiges` applies, so the model used it for letters whose topic matched no
type name. A new rule decides by who wrote to whom and keeps `Sonstiges` for documents that are not a message to
somebody. The old prompt, measured again on the same day, got 96 of 100, with all four misses being the type.

The rule contains no text from the set, but it was written after looking at its misses. Read 100 as "this known
mistake is gone", not as "no mistakes left". A repeat can differ by a letter or two.

**The set is synthetic, and real mail is harder.** The letters are cleanly printed, have simple layouts and no
handwriting, stamps, logos or creased paper. Read the number as "the basics work", not as a promise for your post.

### Run it yourself

The command needs the source code, `tesseract-ocr` with English and German, `poppler-utils` and the font package
`fonts-dejavu-core`. It uses no user data. One full run makes about 130 AI calls and takes about three minutes.

```bash
export EVAL_AI_API_KEY=…   # a gateway key with a small budget
docuelevate eval quality-set \
  --model "openai/gpt-6-luna?reasoning_effort=low" --split-model claude-haiku-5-5 \
  --base-url https://litellm.example.com/v1 --output quality.json --markdown quality.md
```

Without `--base-url` the configured AI provider answers and the report has no cost. `--limit 5` tries only the first
five stacks. If AI calls fail, the report names the errors and the command ends with an error,
because the number does not count then. `PermissionDeniedError` means that the key may not use one of the models.

On GitHub, start the workflow **Quality Set** by hand (Actions, Quality Set, Run workflow). It uses the secrets
`EVAL_AI_BASE_URL` and `EVAL_AI_API_KEY`, and the report is in the summary of the run. The key must be allowed to
use both models. It never starts by itself.

The letters come from `tests/quality_set/generate.py`. After a change there, run that file and measure again,
because results of different sets cannot be compared.

## Deadlines by rule

`--model "name?deadline_rules=true"` runs the same model as with `DEADLINE_RULES_ENABLED`, next to a plain `--model name`.
The parameter is not sent to the model. A gold deadline may carry `due_date_by_rule`, the date the law gives; it replaces
`due_date` in such a run.

## Learning from corrections

With `--model` and the default dataset, the harness also runs the 12 synthetic German and English documents in
`app/evaluation/learning_cases.json` twice, first without examples and then with each sender's earlier corrections
in the production prompt. Four cases switch document kind to check whether the model copies an unsuitable answer.
The comparison uses no database records and leaves `METADATA_LEARN_FROM_CORRECTIONS` unchanged. It adds **24 calls
per distinct model specification** before retries. Each `model?key=value` variant keeps its parameters in both
passes. `--runs` repeats only the main evaluation. Use `--no-learning` to skip the comparison. It also skips
automatically with `--cases`, a custom dataset or offline scoring.

The **Learning from corrections** table shows accuracy across all expected fields and separately for
`document_type` and `title_keywords`. Each field counts only where the case specifies it. The difference is
accuracy with corrections minus accuracy without them, in percentage points (pp). In JSON, `learning` is keyed by
model specification. Its `field_exact_match` and each entry in `field_accuracy` contain `without`, `with` and
`difference` as fractions. The main `models` reports, `--save-results` and `--fail-under` use only the main dataset.

## Prefer existing names

With `--model` and the default dataset, the harness runs 12 invented documents from
`app/evaluation/known_names_cases.json` twice. The second pass adds the candidate names to the production prompt
and maps the answer to existing spellings just as extraction does. Eight documents have matching names. In the
other four, the known company is the recipient and none of the proposed types or tags fit. The harness uses
synthetic candidates only. It never queries Paperless or user records for names and leaves
`METADATA_PREFER_EXISTING_NAMES` unchanged.

This adds **24 calls per distinct model specification** before retries. Use `--no-known-names` to skip this
comparison independently of `--no-learning`. Both comparisons run once per model even with `--runs` and are
skipped for `--cases`, a custom dataset or offline scoring. To compare existing names alongside the main
benchmark, run

```bash
python -m app.utils.extraction_evaluation --model docuelevate-metadata --no-learning \
  --output names.json --markdown names.md
```

The **Prefer existing names** table and the JSON object `known_names` compare accuracy with and without names,
using the same columns and units as the corrections comparison. Here the correspondent and document type must
match the exact spelling, including case and accents. Tags count as one field. All expected tags must appear
with their exact spelling, in any order. Additional tags are allowed unless they copy a distractor. These
scores stay separate from the main results, saved answers and `--fail-under`.

`extra_prompt_tokens_per_document` is the mean increase in input tokens for the same documents. When the
provider reports both counts, the difference includes retries. Otherwise the harness estimates the added
section at about one token per three characters. `token_source` is `provider` or `estimate` and
`estimated_documents` counts how many documents needed the fallback. Use `--base-url` for gateway token counts.

## Comparing models on a private case set

To compare models on real documents, keep the case file **outside the repository** (for example in the
production work directory) and call the gateway directly:

```bash
export EVAL_AI_API_KEY=…   # a dedicated gateway key with a budget
python -m app.utils.extraction_evaluation \
  --cases /workdir/model-eval/cases.jsonl \
  --base-url https://litellm.example.com/v1 \
  --model "openai/gpt-6-luna?reasoning_effort=low" --model anthropic/claude-haiku-5-5 \
  --runs 2 --markdown report.md --output report.json --save-results answers.json
```

| Option | Meaning |
|---|---|
| `--cases PATH` | Case file (same as the positional dataset argument) |
| `--base-url URL` | Call this OpenAI-compatible gateway directly instead of the configured provider. The report then also shows input and output tokens per case and the cost per 1,000 documents (from LiteLLM's `x-litellm-response-cost` header). |
| `--api-key-env NAME` | Environment variable with the key for `--base-url` (default `EVAL_AI_API_KEY`) |
| `model?key=value` | Extra request parameters for one model, such as `reasoning_effort=low` or `max_tokens=1500`, so two settings of the same model can be compared |
| `--runs N` | Run every model N times; later runs appear as `model #2` … to show variance |

`temperature=0` is sent first and dropped automatically for models that reject it.

## Real golden set from your own documents

The cases in `app/evaluation/extraction_cases.json` are synthetic. To measure on real letters (#880), build a
private case file from documents you checked yourself. It contains document text, so it never goes into the
repository; keep it in a private, encrypted bucket.

1. Open each document you want in the set, check title, sender, recipient, date and type, and correct them.
2. Add the tag `goldset` to the document. Aim for about 50 documents of different types.
3. On the server, export them:

   ```bash
   docuelevate goldset-export --owner <your owner id> --out /workdir/goldset/cases.jsonl \
     --s3-url s3://<private bucket>/goldset/cases.jsonl
   ```

   Only the owner's own documents with the tag are exported; duplicates are left out, and documents without
   text are listed as `skipped_without_text`. The expected values are the stored metadata: date (from the
   file date), correspondent, sender, recipient, type, language, reference number and two title keywords.
   Empty or `Unknown` values are not checked.
4. Run the harness on it with `--cases /workdir/goldset/cases.jsonl` as shown above.

## How often was it right on your own documents

The test sets above are prepared. **Account → How often the AI is right** (`/account/accuracy`) shows the figure for a
person's own documents (#1932): for each of the last 12 months how many documents the AI read, how many of them the
person corrected, and which fields were corrected most often. It covers only documents the person owns. The month is
the one in which the document arrived (UTC).

**A document without a correction is not proof that it was right.** Nobody may have looked at it. The figure is an upper
limit, and as long as nothing was corrected the page shows no percentage at all, neither for the year nor for a month.

What counts as a correction:

- Every change to title, sender, recipient, type, category, date, tags, file name, amount or topic on the document
  page, in the iPhone app, on the review page or through the API (`PATCH /api/files/{id}/metadata`). A field counts once per
  document, however often it is changed.
- A value that is set back to what the AI had said no longer counts.
- Tagging many documents at once does not count, because it sorts documents and says nothing about the AI.
- Documents in the trash do not count. When a document is deleted for good, its corrections are deleted as well.

Corrections are always recorded. They reach the AI only when `METADATA_LEARN_FROM_CORRECTIONS` is on. To judge whether
learning helps, compare the months before and after switching it on. Corrections made before this was recorded are
taken over as "field corrected", without the values and dated by the last edit of the document.

## CI report

The workflow `.github/workflows/extraction-eval.yml` runs the harness as a non-blocking job. It never fails the
pipeline. It runs on pull requests that change the prompt, the harness or the dataset, every Monday (for a trend
over time), and on demand ("Run workflow", where you can name the models to compare).

The Markdown comparison appears in the job summary; the JSON report and the raw model answers are kept as an
artifact for 90 days. The job needs two repository secrets and skips with a notice without them:

| Secret / variable | Meaning |
|---|---|
| `EVAL_AI_BASE_URL` (secret) | OpenAI-compatible endpoint, e.g. the LiteLLM gateway (`https://…/v1`) |
| `EVAL_AI_API_KEY` (secret) | Key for that endpoint. Use a dedicated key with a small budget. |
| `EVAL_MODELS` (variable, optional) | Space-separated models or aliases, default `docuelevate-metadata` |

One run of the bundled cases costs a few cents per model with small models.

## Dataset format

A dataset is a JSON array, an object with a `cases` array, or a JSON Lines file (`.jsonl`). Each case has:

| Key | Meaning |
|---|---|
| `id` | Stable, unique name of the case |
| `text` | Document text as OCR would deliver it (needed for `--model` runs) |
| `expected` | Gold values per field |
| `actual` | Extractor output (only for offline scoring; `null` means the model returned no valid JSON) |
| `note` | Optional: why the case exists |

```json
{
  "id": "invoice-de-standard",
  "note": "Due date must not win over invoice date.",
  "text": "Stadtwerke Musterstadt GmbH ... Rechnungsdatum: 03.11.2026 ...",
  "expected": {
    "date": "2026-11-03",
    "correspondent": "Stadtwerke Musterstadt",
    "kommunikationsart": "Rechnung",
    "language": "de",
    "reference_number": "SW-2026-104577"
  }
}
```

Rules for gold values:

- `facts` is a list of the facts the document states (see [Document facts](API.md#document-facts)). Each entry has
  `kind`, `due_date` (or `null`) and, for payments and prices, `amount_cents`. An empty list means "this document
  has no fact". Facts are scored on their own and are not part of `field_exact_match`.

- `date` is compared with the date at the start of the suggested `filename` (`YYYY-MM-DD_…`), because that is
  where DocuElevate stores the document date.
- `null` means "the document has none". The extraction must then be empty, `"Unknown"` or similar. For `date`,
  the filename must not start with a date.
- A list means any of these values is accepted. Use it where two answers are both reasonable.
- `correspondent`, `absender` and `empfaenger` match when one name contains the other, ignoring case and
  punctuation ("Stadtwerke Musterstadt" matches "Stadtwerke Musterstadt GmbH").
- `reference_number` ignores spaces and punctuation.
- `title_keywords` is a list of words that must all occur in the extracted `title` (letters and digits only,
  case-insensitive). A list inside the list means any one of those words is enough:
  `["Kfz-Steuer", ["Bescheid", "Notice"]]`. Use it instead of an exact title, which no two models write alike.
- Every other field is compared case-insensitively after trimming.

## Metrics

| Metric | How to read it |
|---|---|
| `field_exact_match` | Share of all gold fields the model got right. The headline number. |
| `field_accuracy` | The same per field. Shows *where* a model or prompt change helps or hurts. |
| `complete_example_rate` | Share of cases where every field is right. |
| `json_failure_rate` | Share of cases where no valid JSON came back, even after one re-ask. |
| `invented_date_count` | Cases where the model wrote a real-looking date whose year does not occur in the text (an invented default). Production removes these too. |
| `placeholder_date_count` | Cases where the model wrote a fake date such as `0000-00-00`. Production removes these, so they no longer hurt the `date` field, but a rising count shows a model drifting. |
| `confidence_calibration_error` | Mean gap between the model's `confidence_score` and its real per-case accuracy. Lower is better. A high value means the confidence-review threshold cannot be trusted for that model. |
| `latency_s` | Mean, median, p95 and maximum seconds per case, including a re-ask. |
| `usage` | Mean input and output tokens per case, total cost and cost per 1,000 documents (only with `--base-url` or a chat function that reports usage). |

| `facts` | Precision and recall of `(kind, date, amount)` over the cases that have gold facts, overall and per kind (`payment_due`, `deadline`, `appointment`, `contract_end`, `cancel_by`, `price_change`). The model's facts go through the same validation as in production first, and advertising or newsletters count as having none. |

The Markdown report puts all models side by side and lists every mismatch with the expected and actual value.

## Adding cases

1. Add the case to `app/evaluation/extraction_cases.json`. Write the text yourself or adapt a real document so
   that every name, address, number and amount is invented. **Never add real or production documents.**
2. Add only the fields you are sure about. Leave a field out rather than guessing.
3. Use `note` to say what the case tests (a tricky date, a missing date, an unusual type).
4. Run `pytest tests/test_extraction_evaluation.py --no-cov` to check the file is valid, then run the harness
   against the current model to see the new case's result.

Good cases cover a failure that happened in production: the gold values describe what should have happened.

## Known model quirks

- When a document has no date, models tend to write a default date instead. In production (Dec 2026) about
  12,000 documents had October 2023 dates (mostly `2023-10-01`, the training cut-off of the model that wrote
  them) although "2023" appears nowhere in their text. `normalize_metadata()` now removes a date whose year is
  not in the text, either as four digits or as the two-digit year of a numeric date (`31.10.15`).
- Some models (seen with `gpt-6-luna`) write `0000-00-00` as the date when a document has none. The prompt now
  forbids placeholders, and `normalize_metadata()` removes a placeholder or impossible date from the filename
  before it is stored, so such documents are filed under their title alone.

## Correcting stored metadata

`python -m app.utils.metadata_date_backfill` applies the same date rule to documents that were processed before
the fix. It is a dry run by default and prints counts and example file ids. `--apply` removes the date from
`ai_metadata.filename` and keeps the old value in `filename_before_date_check`; `--revert` restores it. Only
the database changes: files already delivered to storage destinations keep their names. A date that only the name of
the uploaded file contains stays, for example on photos, faxes and account statements.

The command is stricter with `2023-10-01`, the default that `gpt-4o-mini` wrote into undated documents: this date stays
only when the text or the name of the uploaded file contains that very day. Documents without text are checked too.
Dates after the next year (expiry dates, misread years) are removed here and from new extractions.

## Postage labels and possible dates

A digital stamp such as `IM 15.12.25 3,45` carries neither the word "date" nor a currency. On a postage label or an
envelope (at most 50 words) DocuElevate therefore reads date and price from the stamp itself, without the AI, and takes
the name of the printed return address as sender when the AI named the postal company or the recipient. The price is postage that was already paid, so it never
creates an open payment. A letter that only shows its stamp keeps its own date and amounts.

`python -m app.utils.postage_backfill` applies this to documents that were processed before. It is a dry run by default;
`--apply` keeps the old values in `before_postage` and `--revert` restores them. `--only ID ...` limits a run to a sample. Details a person changed stay.

Where no trustworthy date was found, `app/utils/date_candidates.py` lists the days in the text that could be the date,
each with its meaning (for example printed, received, sample taken) and the place in the text. Dates of birth,
deadlines, periods and days after the upload are left out. They are suggestions only and are never stored by themselves.

## Tax relevance

Cases with `expected.tax` (`{"relevant": true, "year": 2026, "category": "donations"}` or `{"relevant": false}`) are scored apart from the plain fields. A document counts as found only when category and year both match. The report shows precision and recall per category. The dataset has 12 relevant cases across the categories and 4 that are not relevant.
