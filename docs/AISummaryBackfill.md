# Short document description (backfill)

New documents get a two to three sentence description ("What is this?") from the normal metadata call (`summary`).
For documents processed earlier, an admin can add it afterwards:

- `POST /api/admin/summary-backfill` with `{"days": 90, "limit": 500, "level": "standard"}` queues one throttled task
  per document (newest first, 3 s apart). Documents with AI switched off (account, Tribe or source) are skipped.
- `GET /api/admin/summary-backfill/progress?days=90` counts documents of the window that still lack a description.
- `POST /api/admin/summary-backfill/compare` with `{"file_ids": [...], "level": "gruendlich"}` describes up to 20
  documents again with another quality level (or, with `"model": "<gateway model>"`, another model) and returns both
texts. It stores nothing.

The quality level is always chosen by the admin. It is never raised automatically. Only `summary` and `summary_model`
are written into the stored metadata.

The description is written in the recognised document language (`language` in the metadata). With
`"fix_language": true`, `POST /api/admin/summary-backfill` and the progress call also pick documents whose
description is clearly German or English but the document is the other language, and write them again.

The backfill is an operator job for the whole instance: it also uses the own keys of accounts and Tribes that have
one, and it skips every document whose account, Tribe or source has AI switched off. A rewrite that comes back in the
wrong language again is not stored; the document is marked (`summary_language_failed`) and later runs leave it alone.
Refusals ("I can't help with that") and documents with only blank text are never stored as a description.
