# DocuElevate plugin for AI assistants

Two skills for Claude Code and Cowork that work with your DocuElevate documents:

| Skill | What it does |
|---|---|
| `context-onboarding` | Fills in your context profile (employer, business, properties) from your notes or a short interview |
| `monthly-tax-sorting` | Groups the receipts of a month into trips and appointments, suggests tax entries and asks about what is unclear |

The reasoning happens in your assistant. The plugin contains no program, only instructions and the connection to your
DocuElevate through its [connector (MCP)](../../docs/MCP.md). It can suggest tax entries but never confirm them.
**It is not tax advice.** The tax rules are for Germany.

## Install

You need a DocuElevate address that your assistant can reach, with the connector switched on
([operators](../../docs/MCP.md#switch-it-on-operators)).

1. In Claude Code:

    ```bash
    claude plugin marketplace add christianlouis/DocuElevate --sparse .claude-plugin integrations/agent-plugin
    claude plugin install docuelevate@docuelevate --config server_url=https://docuelevate.example/mcp
    ```

    The address is under **Account → Claude and ChatGPT** in DocuElevate.

2. Start Claude Code, type `/mcp`, choose **docuelevate** and sign in.
3. On the page that opens choose **Overview and contents** and tick **Ask me and suggest tax entries** and **Read and
   fill in my context profile**. Leave **Do tasks for me** off; the skills do not need it.

If your assistant is already connected to DocuElevate and those boxes were not ticked, disconnect it in DocuElevate
and connect it again.

Other assistants that can use MCP: connect DocuElevate as described in the [MCP page](../../docs/MCP.md) and give the
assistant the text of the `SKILL.md` you want to use.

## Use

```text
/docuelevate:context-onboarding
/docuelevate:monthly-tax-sorting November 2026
```

A calendar makes the result much better. Connect your calendar to the assistant itself. The calendar address stored
in DocuElevate is never given out.

## Example (invented)

Alex works for Beispiel GmbH, which pays back travel and nights but not meals, and rents out a flat at Lindenweg 3.

> **Alex:** Sort my November.
>
> **Assistant:** I looked at 9 documents and your calendar.
>
> | What | Suggestion | Why |
> |---|---|---|
> | Workshop Musterhausen, 3–5 November | Meals flat rate 56 € | 14 € + 28 € + 14 €. Train and hotel are paid back; the burger receipt only proves the day. |
> | Hotel Musterstadt, 20 November | Rental, Wohnung Lindenweg, 89 € | Owners' meeting at 18:00 |
> | Doctor's bill, 25 November | Health, 64.30 € | |
> | Audio mixer, 499 € | Business, share open | I will ask how much you use it privately |
>
> Not included: hotel in Seestadt (concert), spa. Shall I enter these four suggestions and the question?
> This is preliminary sorting, not tax advice.
>
> **Alex:** Yes.

The question about the mixer then waits on the DocuElevate start page, and Alex confirms the suggestions there. Next
month the assistant reads the answer first. The whole case with the expected result is in
[examples/november.md](examples/november.md).

## What it may do

- It reads documents up to the [protection level](../../docs/howto/ProtectionLevels.md) you allow.
- It writes suggestions, questions and your context profile, nothing else. It deletes and sends nothing.
- What it reads goes to the provider of your assistant.
- **Disconnect** under **Account → Claude and ChatGPT** ends its access at once.
