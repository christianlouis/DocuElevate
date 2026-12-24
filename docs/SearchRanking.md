# How search results are ranked

`GET /api/search` and the search page find documents by keywords (Meilisearch).
The search can also look for documents with a similar meaning and combine both in
one ranking. A search for "car insurance" then also finds the letter that only says
"motor policy".

## Switching it on

| Variable | What it does | Default |
|---|---|---|
| `HYBRID_SEARCH_MODE` | `off`: keywords only, also when a request asks for more. `on_request`: only requests with `mode=hybrid` or `mode=semantic`. `always`: the combined ranking is the standard, also on the search page. | `on_request` |
| `HYBRID_SEARCH_SEMANTIC_WEIGHT` | Share of the meaning, from 0 to 1. The rest is the share of the keywords. | `0.45` |
| `HYBRID_SEARCH_RECENCY_WEIGHT` | Bonus for recently added documents, from 0 to 1. It halves with every year of age. | `0` |

Every combined search computes one embedding of the query. With an external AI
provider the query text is sent there. Accounts that turned AI processing off always
get the keyword search.

With `VECTOR_INDEX_ENABLED=true` the meaning is compared passage by passage in Qdrant.
Without it, the stored vectors of the newest 1,000 documents of the caller are used.

## The score

| Part | Points |
|---|---|
| Keyword | (1 − semantic weight) × 61 / (60 + place in the keyword result) |
| Semantic | semantic weight × 61 / (60 + place by similarity), for the 50 closest documents above `RAG_RESEARCH_SEMANTIC_MIN_SCORE` |
| Title and file name | up to 0.15, by the share of the query words they contain |
| Sender | up to 0.10, by the share of the query words it contains |
| Reference number | 0.20 when the query contains it completely |
| Amount | 0.20 when a number of the query is the amount of the document (`1.234,56` and `1,234.56` are the same) |
| Recency | recency weight × 0.5 ^ (age in years) |

Places are combined instead of raw scores (reciprocal rank fusion), because the two
searches score on different scales. The keyword search already covers the document
text and prefers matches in the title. The bonuses are looked up for the first 200
keyword results and all semantic ones.

## When it stays a keyword search

The answer then contains `"mode": "keyword"` and a `keyword_only_reason`:

| Reason | Meaning |
|---|---|
| `disabled` | `HYBRID_SEARCH_MODE=off` |
| `sorted` | Results are sorted by date, size or confidence |
| `quoted` | The query contains a phrase in quotation marks, so the exact words count |
| `ai_disabled` | The account turned AI processing off |
| `unavailable` | The AI provider, Qdrant or Meilisearch did not answer |

**Select all matching** on the search page always uses the keyword search, so that a
bulk action never touches documents that only have a similar meaning.

## Why did this document get its place?

Administrators add `debug_ranking=true`:

```bash
curl -H "Authorization: Bearer <admin-token>" \
  "https://<host>/api/search?q=car+insurance&mode=hybrid&debug_ranking=true"
```

Each result then has `ranking_components`, for example:

```json
{
  "file_id": 42,
  "hybrid_score": 1.0427,
  "match_sources": ["keyword", "semantic"],
  "ranking_components": {
    "keyword": {"rank": 1, "raw_score": 0.93, "points": 0.55},
    "semantic": {"rank": 2, "raw_score": 0.71, "points": 0.442742},
    "sender": {"points": 0.05}
  }
}
```

For everybody else `debug_ranking` has no effect. An administrator sees only documents
they may open anyway.
