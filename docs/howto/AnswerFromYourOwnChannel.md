# Answer Questions from Your Own Channel (n8n, Home Assistant, Scripts)

DocuElevate asks a person when something needs a decision: a payment is due, a scan may be split, a delivery failed.
You can bring these questions into any tool you already use and send the answer back. DocuElevate sends an event when
a question opens, your tool shows it, and one request answers it.

## What you need

- `WEBHOOK_ENABLED=True` and an administrator who adds the webhook under **Admin → Webhooks**. A webhook receives the
  questions of all people on the instance; `owner_id` says whose question it is. Without administrator rights use an
  [automation hook](../API.md#automation-zapier-makecom) (`AUTOMATION_HOOKS_ENABLED=True`), which only receives your own.
- An address of your tool that is reachable from the internet. DocuElevate never sends webhooks to private addresses.
- An API token that can only answer questions: **Account → API Tokens**, access **Answer questions only**. It has the
  scope `questions:answer`, opens nothing else and answers for you alone.

## What arrives

`attention.created`, when a question opens:

```json
{
  "version": "1.0",
  "event": "attention.created",
  "timestamp": 1766480000.0,
  "data": {
    "item_id": 7,
    "kind": "fact_due",
    "question": "\"Pay the bill\" from \"Invoice\" is due soon. Done?",
    "options": [{"key": "done", "label": "Done"}],
    "file_id": 42,
    "due_at": "2026-12-28T09:00:00+00:00",
    "owner_id": "user@example.com"
  }
}
```

`attention.answered` has the same fields plus `answer_key` and `answered_via` (`web`, `app`, `link`, `api`, `mcp`).
`answer_key` is `null` when the matter was settled on another page. Use this event to remove the question from your
channel, whoever answered it. "Remind me later" is no answer and sends nothing. When someone takes an answer back,
`attention.created` comes again with the same `item_id`.

The events never hold document text. Private documents and those from protection level D1 on are not named.

## Example with n8n

1. **Webhook** node, method `POST`. Copy its production address into DocuElevate, choose the events
   `attention.created` and `attention.answered` and set a secret. Turn on the node's option for the **raw body**.
2. Check the signature: a **Crypto** node calculates the HMAC (SHA256, hex) of the raw body with your secret. Continue
   only when `sha256=` plus the result equals the header `x-webhook-signature`. Without this check anyone who knows the
   address can send you invented questions.
3. **IF** node: go on only when `event` is `attention.created` and `data.owner_id` is you.
4. A message node of your channel that waits for the reaction, such as Telegram, Slack or mail with **Send and wait for
   response**. Use `data.question` as text and the labels in `data.options` as buttons.
5. **HTTP Request** node with the key of the chosen answer:

    ```text
    POST https://docs.example.com/api/attention/items/{{ item_id }}/answer
    Authorization: Bearer de_…
    Content-Type: application/json

    {"answer_key": "done"}
    ```

    Store the token as a credential in n8n, not in the workflow.

Besides the keys in `options`, every question takes `later_1d`, `later_3d` and `later_7d`. Names of n8n nodes and
options can differ between versions.

| Status | Meaning |
|---|---|
| `200` | Answered. `confirmation` is one sentence you can show. |
| `403` | The token lacks `questions:answer`, or it may also ask questions and this one came from an assistant. |
| `404` | Not your question, or a decision about a tax entry, which is only made in DocuElevate. |
| `409` | Someone was faster. |
| `422` | Not one of the answers. |

## Without any tool: the calendar

If you subscribed to your due dates (**Account → Calendar**), every event holds a link **Done**, or **Paid** for a
payment. It opens a page that asks once more and then ticks the date off, without a sign-in. A new subscription link
ends all links of the old one.
