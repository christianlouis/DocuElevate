# DocuElevate over MCP

There are two ways to give an AI assistant read access to your documents:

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

The same page lists the connected assistants. **Disconnect** ends a connection at once. A connection also ends
after 90 days without use and after one year at the latest.

### What the assistant can do

| Tool | What it does | Needs |
|---|---|---|
| `find_documents` | Finds documents by words, period, sender, recipient, type and tag, page by page with the total. Exact phrases in quotes, exclusions with a minus, up to 10 queries at once, strict or loose matching, match score. Street names match with and without abbreviation. | `read` |
| `find_in_documents` | Looks for exact words in up to 100 documents and shows the text around them | `read_fulltext` |
| `get_document` | Header data, deadlines and payments, tax entries and the text of one document | `read`; text needs `read_fulltext` (level D2 and unclassified: also `read_sensitive`), tax entries need `tax:read` |
| `search_passages` | Finds text passages by meaning with their similarity; the least similarity can be set (needs the knowledge index) | `read_fulltext` |
| `list_values` | Lists senders, recipients, types or tags with counts, for all documents or those of one query | `read` |
| `list_tax_items` | Tax entries by year, category and project | `tax:read` |

The tools are general building blocks. The assistant plans the search, combines the tools and judges the results;
DocuElevate does not decide what belongs together. Word search runs on Meilisearch, which tolerates typos and ranks
documents higher when the words stand close together. Search by meaning uses the Qdrant index.

Example: "Collect everything for the 2025 service charge statements of Example Street 12 and Example Street 14, each
on its own. Check house number and billing period in the text, and search for customer and meter numbers too. List
supplier, period and amount, and tell me what is missing or unclear."

### Limits that always hold

- The server has no tool that changes, sends or deletes anything.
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
