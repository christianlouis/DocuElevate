# DocuElevate over MCP

There are two ways to give an AI assistant access to your documents:

- the **remote server** at `https://<your address>/mcp`, which Claude and ChatGPT add as a connector and which
  you allow by signing in (OAuth);
- the **local adapter**, a small program that a desktop client starts itself and that uses an API token.

## Remote server (Claude, ChatGPT)

### Connect an assistant

1. In DocuElevate open **Account → Claude and ChatGPT** and copy the address, for example
   `https://docuelevate.example/mcp`.
2. Add it to your assistant:
    - **Claude:** open [claude.ai/customize/connectors](https://claude.ai/customize/connectors), choose **Add**, then
      **Add custom connector**, paste the address, keep the detected sign-in settings (OAuth, automatic
      registration), choose **Add** and then **Connect**.
    - **ChatGPT:** on the web open [chatgpt.com/plugins](https://chatgpt.com/plugins), choose the plus sign, then
      **Add custom MCP server**, paste the address, choose **OAuth**, confirm the warning, choose **Create as a
      plugin** and install it.
    - **Claude Code:** `claude mcp add --transport http docuelevate https://docuelevate.example/mcp`, then `/mcp`
      to sign in.
3. DocuElevate opens. Sign in if necessary and choose what the assistant may read:
    - **Overview only:** title, date, sender, recipient, type, amounts, reference and tags.
    - **Overview and contents:** also the summary, the full text and text passages, up to
      [protection level](howto/ProtectionLevels.md) D1.
    - **Everything, including especially sensitive documents:** also the contents of level D2 and of documents
      without a level.
4. Tick what else it may do, if you want. Nothing is ticked by itself:
    - **Ask me and suggest tax entries:** its questions wait on your start page, and you confirm every tax entry.
    - **Do tasks for me:** confirm checks and split proposals, give documents to people in your Tribe, start failed
      deliveries again and mark deadlines as done. This takes effect at once. Confirming a split proposal only leaves a
      note: the scan is split when you answer yourself.
    - **Read and fill in my context profile:** what you noted for assistants under **Account → Context for
      agents**, and your answers to the guided setup. Your calendar address stays hidden.
    - **See which payments lack a receipt:** date, amount and payee of payments from your business accounts that
      have [no receipt yet](howto/PaymentsAndReceipts.md). Your other payments, balances and account numbers stay
      hidden, and it cannot link a receipt.
    - **Write letters and submit them to me for approval:** it writes letters in your name and looks up addresses in
      your address book. You read each letter, see the price and send it yourself.
    - **Send letters by post without asking me:** it has letters printed and posted at once, also as registered letters.
      This costs money from your LetterXpress credit, see [Letters by post](#letters-by-post).

A connection keeps exactly what you allowed. To allow more, disconnect the assistant and connect it again. If the
boxes are missing on the page, remove the connector in the assistant and add it anew.

The same page lists the connected assistants. **Disconnect** ends a connection at once. A connection also ends
after 90 days without use and after one year at the latest.

### What the assistant can do

| Tool | What it does | Needs |
|---|---|---|
| `find_documents` | Finds documents by words, period, sender, recipient, type, tag, amount and tax entry (year, category, purpose), page by page with the total. Exact phrases in quotes, exclusions with a minus, up to 10 queries at once, strict or loose matching, match score. Street names match with and without abbreviation. | `read`; tax filters need `tax:read` |
| `find_in_documents` | Looks for exact words in up to 100 documents and shows the text around them | `read_fulltext` |
| `get_document` | Header data, deadlines and payments, tax entries and the text of one document | `read`; text needs `read_fulltext` (level D2 and unclassified: also `read_sensitive`), tax entries need `tax:read` |
| `search_passages` | Finds text passages by meaning with their similarity; the least similarity can be set (needs the knowledge index) | `read_fulltext` |
| `similar_documents` | Finds documents with a text close to that of one document | `read_fulltext` |
| `list_values` | Lists senders, recipients, types or tags with counts, for all documents or those of one query | `read` |
| `list_tax_items` | Tax entries by year, category and project | `tax:read` |
| `list_payments_without_receipt` | Business payments of a year or month that lack a receipt: date, amount, payee | `payments:read` |
| `list_tasks` | What waits for you: checks, split proposals, assignments, failed deliveries, dates | `read` |
| `list_upcoming` | Open deadlines and payments, soonest first | `read` |
| `ask_user`, `list_answers` | Asks you a question and reads the answer later, see below | `questions:write` |
| `suggest_tax_entry` | Suggests a tax entry or changes its own suggestion; you confirm it | `tax:write` |
| `answer_task`, `mark_deadline_done` | Does one of your tasks | `tasks:write` |
| `get_context_profile` | Reads your context profile without the calendar address | `profile:read` |
| `update_context_profile` | Fills in your context profile | `profile:write` |
| `get_onboarding_questions` | Reads the questions of the [guided setup](howto/GuidedSetup.md), your answers and the next steps | `profile:read` |
| `save_onboarding_answers` | Stores your answers; you confirm the folders yourself | `profile:write` |
| `list_letter_senders`, `find_letter_addresses` | Whom you write letters as, and addresses from your address book | `letters:write` or `letters:send` |
| `write_letter` | Writes a letter on your letterhead as a draft, or changes one an assistant wrote | `letters:write` or `letters:send` |
| `get_letter`, `list_letters` | Text, state, price and tracking of letters assistants wrote, not of your own | `letters:write` or `letters:send` |
| `request_letter_sending` | Asks you to send a letter | `letters:write` or `letters:send` |
| `send_letter`, `cancel_letter` | Has a letter printed and posted at once; takes it back within 15 minutes | `letters:send` |

The tools are general building blocks. The assistant plans the search, combines the tools and judges the results;
DocuElevate does not decide what belongs together. Word search runs on Meilisearch, which tolerates typos and ranks
documents higher when the words stand close together. Search by meaning uses the Qdrant index.

Example: "Collect everything for the 2025 service charge statements of Example Street 12 and Example Street 14, each
on its own. Check house number and billing period in the text, and search for customer and meter numbers too. List
supplier, period and amount, and tell me what is missing or unclear."

### Questions from the assistant

With `ask_user` an assistant asks what it cannot find out, for example whether a receipt exists or whether a trip
was for work. The question appears on your start page under **Answer questions**, with two to four answers, the
documents it is about and, if it matters, amount, date and person. You pick an answer, write your own words or
choose **Do not answer**. The question is a [decision card](howto/NewInterface.md#decide-with-cards): the assistant can
give every answer a `consequence` of one sentence, and mark one answer as `recommended` together with a `reason`.

- The assistant gives each question a key. The same key never asks twice, also after a new connection; it returns
  your answer instead.
- A question can be about a tax entry. Each answer then says what it does, for example "Confirms the tax entry.
  Purpose: Business. Share in %: 50." DocuElevate writes this sentence itself, whatever the assistant sent. Such questions can only be answered on the web page while you are signed in,
  so an assistant cannot confirm its own suggestion.
- DocuElevate stores the question, the answer and the references, no bank transactions and no calendar entries.
- At most 50 questions wait at a time.
- Every assistant you allow to ask can read the answers you gave to the others.

Scripts use the same through [the REST API](API.md#questions-from-assistants).

### Letters by post

An assistant can write real letters that [LetterXpress](howto/SendLetters.md) prints and posts, as a registered letter
into the letter box (Einschreiben Einwurf) unless you ask for another way. Set up your access and a sender under
**Account > Send letters** first. Then say for example: "Write to my electricity provider that I read 4711 on the meter,
and send it as a registered letter."

There are two boxes on the page where you connect the assistant:

- With **Write letters and submit them to me for approval** the letter waits as a [decision card](howto/NewInterface.md#decide-with-cards).
  You open it, read and change it, and send it yourself. **Do not send** keeps it as a draft, and the assistant sees that
  you refused.
- With **Send letters by post without asking me** the letter goes out at once. You get a message about each one and can
  take it back for 15 minutes under **Account > Send letters**.

What always holds:

- Without you at most 10 letters go out within 24 hours. The limit counts all assistants together.
- Each letter goes out once. If LetterXpress did not answer, the assistant sees "unclear" and cannot send that letter again.
  The same goes for a letter that was taken back.
- A letter you refused is not sent until it has been changed.
- A letter with a gap is not sent, nor one that needs your signature by hand. Registered letters work within Germany only.
- Assistants do not see or change letters you began yourself, and cannot enclose documents of other people.
- As long as real letters are switched off under **Account > Send letters**, everything is only a test.
- Documents can contain text that tries to direct an assistant. Allow sending without approval only if you trust the
  assistant with your money and your name.

### Ready-made skills

The [assistant plugin](https://github.com/christianlouis/DocuElevate/tree/main/integrations/agent-plugin) for Claude
Code and Cowork adds two skills: one fills in your context profile, the other sorts the receipts of a month for the
German tax return and suggests entries. It only uses the tools above and is not tax advice.

### Limits that always hold

- The server has no tool that deletes documents or changes settings. Nothing goes to a new recipient, except letters by
  post if you allowed them.
- An assistant sees what the user who allowed it sees in the app, nothing more. Private documents of other
  people stay invisible, also for administrators.
- Where the assistant may not read the text, the search only looks at title, sender, tags and the like.
- Documents of protection level E never appear, whatever was allowed.
- Documents for which AI is switched off never leave as text. Such documents of other people are left out
  completely.
- The tokens work at `/mcp` only, not for the REST API. They are stored as hashes. The access token lasts one
  hour; a refresh token works once, and using an old one ends the connection.
- The pages of one search continue the same result list for 15 minutes (kept in Redis, ids and scores only). Access
  is checked again for every page.
- Two searches run at a time per API process. More wait their turn; after 25 seconds the assistant is asked to try
  again. This keeps the app responsive while an assistant works.
- What an assistant reads goes to its provider. The text of documents is marked as untrusted content.

### Switch it on (operators)

Set `MCP_REMOTE_ENABLED=true` or use the switch in the settings. It also needs:

- `AUTH_ENABLED=true` and a `SESSION_SECRET`;
- `PUBLIC_BASE_URL` with the public `https://` origin, without a path (plain `http` works for `localhost` only);
- a reverse proxy that passes these paths to the API: `/mcp`, `/authorize`, `/token`, `/register`, `/revoke`,
  `/oauth/consent`, `/.well-known/oauth-authorization-server` and `/.well-known/oauth-protected-resource/mcp`;
- for Claude and ChatGPT, an address that can be reached from the internet.

While the switch is off, all these paths answer `404`. Clients register themselves (Dynamic Client Registration);
PKCE with S256 is required.

## Local adapter

This repository includes a read-only MCP server exposing `search_documents`
and `get_document`. The server forwards a dedicated DocuElevate API token to
the existing knowledge API, so the API continues to enforce owner, sharing,
and tenant visibility rules.

The adapter requires Python 3.11 or newer and MCP Python SDK 2.3.0 or newer.
Install its small dependency set with:

```shell
python -m pip install -r requirements-mcp.txt
```

Create a dedicated token with limited scopes for MCP (see
[Token scopes](API.md#token-scopes)). On the API Tokens page choose
**Agent (read only)**; that gives `read`, `tax:read`, `profile:read` and
`questions:write`, and needs an expiry of at most 365 days. `search_documents`
needs `read`; `get_document` returns the full text and also needs
`read_fulltext`, which you add only if you want the agent to read whole
documents. At start the adapter logs (to stderr) which scopes its token has and
which tools they leave out.
The semantic knowledge index must be enabled and healthy for search results.

Install the adapter dependencies, then run it over stdio:

```shell
export DOCUELEVATE_URL=https://docuelevate.example
export DOCUELEVATE_API_TOKEN=de_your_token
python /absolute/path/to/DocuElevate/app/mcp_server.py
```

The stable adapter contract is version `1.0`. `search_documents` accepts
`query` (1–4000 characters), `limit` (1–50, default 8), and
`score_threshold` (0–1 or null, default 0.25). `get_document` accepts a
positive integer `document_id`. Both tools are read-only and preserve the
knowledge API's JSON and citation fields.

Example Claude Desktop configuration:

```json
{
  "mcpServers": {
    "docuelevate": {
      "command": "/absolute/path/to/venv/bin/python",
      "args": ["/absolute/path/to/DocuElevate/app/mcp_server.py"],
      "env": {
        "DOCUELEVATE_URL": "https://docuelevate.example",
        "DOCUELEVATE_API_TOKEN": "de_your_token"
      }
    }
  }
}
```

Cursor and other stdio MCP clients use the same command and environment.
Never put a token in tool arguments or commit it to a configuration file.
Use a dedicated, expiring token in the client process environment. The local
adapter speaks stdio only; for access over HTTP use the remote server above.
