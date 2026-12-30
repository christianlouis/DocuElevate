# Protection levels

Every document has a protection level. It decides what AI assistants, scripts with a limited API token and
[companion files](AgentCompanionFiles.md) may contain. People who can open a document in DocuElevate still see all
of it; who can open it is decided by its owner, the Tribe and **private**.

| Level | Examples | What agents get |
|---|---|---|
| **A** public | A published brochure | Everything |
| **B** everyday | Advertising, tickets, ordinary invoices and contracts | Everything |
| **C** confidential | Salary, tax, pension, official notices, health insurer letters without a diagnosis | Everything |
| **D1** health and finances | Usual medical letters and findings, bank statements, loans, credit reports | Everything |
| **D2** especially sensitive | Psychotherapy, addiction, HIV, genetics, sexual and reproductive health, debt collection, insolvency, card data with PIN | Header data: title, date, sender, recipient, type, amounts, reference, tags. No description, no text, no file |
| **E** locked away | Whatever must never leave | Nothing. For agents the document does not exist |

A document **without a level** is treated like D2. "Everything" still depends on what you allowed the agent.

## Where the level comes from

- When a document is processed, fixed rules (sender, type, title, tags, description) and the AI each suggest a
  level. The stricter one counts. Neither ever suggests E.
- Processing it again or correcting its details can only raise the level.
- A level that a person set is never changed automatically.

Rules and AI can be wrong. Check the level of documents that matter to you.

## Change the level

Open the document and choose **Change protection level**. Everyone who can open a document may raise its level.
Only its owner may lower it.

**Level E** also makes the document private, ends its public links, blocks new ones and stops deliveries to other people. A companion file that was
already delivered is replaced by an empty note; the PDF in your storage stays. Lowering the level later does not
share the document again. A document without an owner has to be assigned to somebody first.

A merged document gets the strictest level of its pages. A part of a stack takes over a level that a person set on the
stack.

## Keep strict levels out of a destination

The level does not change where your own documents are delivered. To keep them out of a destination, for example of a
folder an assistant reads, set a limit there: [Choose what goes to a destination](DestinationRules.md).

## Release D2 to an assistant

- **Connector (Claude, ChatGPT):** choose "Everything, including especially sensitive documents" when you connect.
  This also covers documents without a level. Connections allowed with contents before protection levels existed
  keep reading documents without a level, but no document classified as D2 or E.
- **API token:** add the scope `read_sensitive`. Tokens with full access (`*`) act as you and are not restricted.

Level E cannot be released.

## Classify existing documents (administrators)

Documents from before this feature have no level. Classify them in slices, with one small AI call each. Where AI is
switched off, the rules decide alone.

```bash
# 1. Count only, nothing changes
curl -X POST https://docs.example.com/api/admin/protection-backfill -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"days": 90}'
# 2. Start: the same call with "apply": true
# 3. Watch
curl "https://docs.example.com/api/admin/protection-backfill/progress?days=90" -H "Authorization: Bearer $TOKEN"
# 4. Compare a random sample with another model; stores nothing and returns levels only
curl -X POST https://docs.example.com/api/admin/protection-backfill/compare -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"days": 90, "sample": 20, "model": "name-of-a-stronger-model"}'
```

Send `"days": null` for all documents and raise `limit` (default 500) once the sample is good. The run can be
started again at any time; it skips documents that have a level. It stops after ten failed AI
calls in a row, and only one run is active at a time (`409` otherwise). Documents the AI gave no clear answer for stay
unclassified and come first again in the next run; `"before_id"` with the last id from the worker log skips them.
The comparison shows the model that answered: accounts with their own AI key keep using it.
