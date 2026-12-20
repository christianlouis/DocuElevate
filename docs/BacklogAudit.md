# Estimate a document backlog

An operator with read access to the whole instance can use PostgreSQL 16 or newer to count
work before requesting approval. Use the existing read-only database connection in the
operator environment. Keep credentials out of the command line. From the repository root run

```sh
psql -X --set ON_ERROR_STOP=1 --single-transaction \
  -c 'SET TRANSACTION READ ONLY' -c "SET LOCAL statement_timeout = '60s'" \
  -f scripts/backlog_audit.sql
```

This one statement returns counts only. It does not open files, call providers, update rows or queue work.
Record the UTC start time, application version and result privately. Share only aggregate totals approved
for the issue. Run the same command after each slice to compare like with like.

## Read the report

The rows above TOTAL are mutually exclusive. Missing metadata means SQL NULL or whitespace only.
A nonblank value that cannot be read as a nonempty JSON object is counted separately.
A nonempty object still needs a quality check. The date counters use the leading YYYY-MM-DD
in the suggested filename. A matching date is a review signal, never proof that the date is wrong.

| Cohort for missing metadata, in precedence order | Next action |
| --- | --- |
| duplicate | Keep the record. Check the original independently. |
| junk_candidate | Review known attachment name patterns. Mark confirmed junk only. Never delete. |
| in_progress | Check the queue before retrying. This takes precedence over an old failed step. |
| processing_failed | Check the failed processing step. A delivery error alone does not qualify. |
| no_processing_history | No relevant steps remain. The document may predate step tracking. Verify its source. |
| dispatched_without_metadata | Check for an intentional skip. Avoid dispatching the document again. |
| incomplete_or_pending | Investigate incomplete steps and pending jobs before a retry. |

The held count takes the union of private, unassigned, ownerless, legally held and source-locked records.
The text_without_hold and embedding_text_without_hold counts are planning ceilings inside each cohort.
**They do not grant AI consent.** Before scheduling work, exclude duplicates, possible junk, active jobs,
deletion requests and unconfirmed owners. Check the current account, Tribe and source policy with
the application consent helpers at scheduling and execution. Keep blocked documents in the breakdown.
The report counts blank, NULL, `null` and `[]` embeddings as missing. It does not validate vector dimensions.

## Request a budget

For each approved group use the eligible number of documents multiplied by the measured average
cost per document at its existing quality level. Quote OCR, extraction, date review and embeddings
separately. Include the price of a comparison for 20 samples. Do not count the same extraction twice.
At the [summary backfill](AISummaryBackfill.md) pacing of one document every three seconds, 200
documents take about ten minutes to enqueue. Processing time and throttling add to this.
Use an explicit range when measurements are unavailable.

Get approval before scheduling even the first slice. Start with at most 200, review 20 against an
explicitly approved comparison level without saving comparison results, then report coverage, errors,
time and actual cost before scaling. Never increase a document's stored quality level automatically.
Keep unconfirmed dates empty. Rebuild only missing embeddings with text at low priority.
The summary endpoint generates descriptions only and cannot run this repair.

## Reproduce the test

Set the normal PostgreSQL client environment for a disposable database and run
`sh tests/sql/test_backlog_audit.sh`. The test uses temporary tables, verifies exact output in a
read-only transaction and covers duplicate precedence, Windows and Unix paths, malformed metadata,
overlapping steps, holds, dates and missing vectors.
