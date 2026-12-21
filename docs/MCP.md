# DocuElevate MCP adapter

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
Use a dedicated, expiring token in the client process environment; the
current owner-bound token model has no separate read-only scopes. This first
version intentionally supports stdio only and does not provide a shared HTTP
MCP endpoint.
