# Send Documents to Any Service (Outgoing Webhook)

A webhook is a destination like Dropbox or Notion, except that you decide what is sent. For every document DocuElevate
calls a web address of yours with a payload you design. That address can be an n8n workflow, a mail or text message
service, or a script of your own.

Destinations that DocuElevate supports directly stay the better choice for storage. A webhook is for everything else.

## Set it up

1. Open **Integrations**, add a destination and choose **Webhook (your own address)**.
2. Enter the address. It must start with `https://`. Only an operator can permit addresses in a private network
   (`INTEGRATION_ALLOWED_PRIVATE_HOSTS`); those may also use `http://`.
3. Add headers the service asks for, for example `Authorization`. Values are stored encrypted and never shown again.
4. Choose an example under **Start from an example**, or leave the template empty to send every field as JSON.
5. Click **Show with a sample document**, then **Test connection**. The test sends a made-up document and carries the
   header `X-DocuElevate-Test: true`.
6. Save. DocuElevate now shows the **signing key**, once. Copy it if your receiver checks signatures.

A webhook counts as one of your destinations. If it is your only one, your documents go there and no longer to the
destinations the operator set up for everyone.

## When it calls

| Event | When |
|---|---|
| `document.processed` | Right after a document was processed, together with your other destinations |
| `document.distributed` | When all other destinations are finished. `destinations` says for each one whether it worked |

For `document.distributed`, a failed destination counts as finished only when no automatic attempt is left. After
24 hours the webhook is called anyway and reports the rest as `waiting`. The check runs once a minute.

Event names and fields are versioned (`version` in the payload, `X-DocuElevate-Webhook-Version` as a header). Version
`1.0` may get more fields, but none is renamed or removed.

## What may leave

- **Protection level.** A webhook starts with "Up to C". Documents of level D1 and D2 go there only when you raise the
  limit yourself, and level E never does. A document without a level counts as D2. A webhook without a limit does not
  exist. See [Protection Levels](ProtectionLevels.md).
- **Full text** is sent only when you tick it.
- **The file** is not sent unless you choose a way: a download link, Base64 inside the payload, or an attached file
  (`multipart/form-data` with the parts `payload` and `file`). Files above 20 MB can only go as a link.
- **Download links** end after 1 to 30 days. Anyone who has the link can open the file. The owner of the document finds
  the link under their shared links and can end it early. If you only received a copy of somebody's document, no link
  is made. Links need an address of the server that is reachable from outside (`PUBLIC_BASE_URL`).
- The rules under [Choose What Goes to a Destination](DestinationRules.md) work here too.

## The payload

Without a template the body is this JSON:

```json
{
  "version": "1.0",
  "id": "evt_12_345_processed",
  "event": "document.processed",
  "sent_at": "2026-01-15T09:30:00+00:00",
  "document": {
    "id": 345, "title": "Invoice January", "date": "2026-01-14", "received": "2026-01-15",
    "sender": "Example Energy Ltd", "recipient": "Alex Example", "persons": ["Alex Example"],
    "type": "Invoice", "topic": "Home", "protection_level": "B", "amounts": ["84.20 EUR"],
    "reference": "2026-0042", "tags": ["electricity"], "summary": "Electricity bill for January.",
    "url": "https://docuelevate.example.com/files/345", "text": null
  },
  "deadlines": [
    {"kind": "payment_due", "label": "Pay the bill", "due_date": "2026-01-31", "amount": "84.20", "currency": "EUR"}
  ],
  "destinations": [{"name": "Archive", "type": "DROPBOX", "status": "delivered"}],
  "file": {"name": "invoice.pdf", "content_type": "application/pdf", "size": 48211, "url": null, "base64": null}
}
```

`status` of a destination is `delivered`, `skipped`, `failed` or `waiting`. Fields DocuElevate does not know are `null`
or an empty list. For a copy you received from somebody else, `persons` and `deadlines` stay empty.

### Your own template

Templates use a small part of Jinja2:

```jinja
{
  "text": {{ document.title | default("Document") | tojson }},
  "due": [{% for item in deadlines %}{{ item.due_date | tojson }}{% if not loop.last %}, {% endif %}{% endfor %}]
}
```

- Put `| tojson` behind every value in JSON, and no quotation marks around it. It adds them itself and keeps a title
  with quotation marks from breaking the payload. In form fields use `| urlencode`.
- Filters: `tojson`, `default`, `join`, `truncate`, `length`, `upper`, `lower`, `trim`, `urlencode`.
- `if` works everywhere. `for` works over `document.tags`, `document.amounts`, `document.persons`, `deadlines` and
  `destinations`.
- Calculations, function calls and macros are not possible.

DocuElevate fills the template with a sample document when you save, so mistakes show up right away.

### Examples

- **n8n:** add a Webhook node with the method POST and use its production address. The example *n8n: all fields and the
  file* sends the file as binary data. The fields arrive as text in `payload`; read them with `JSON.parse`.
- **E-mail through Postmark or SendGrid:** choose the example, replace both mail addresses and enter the key as the value
  of the header. For SendGrid that value is `Bearer <key>`.
- **Text message through Twilio:** choose the example, put your account id into the address and both numbers into the
  template. The value of `Authorization` is `Basic ` followed by the Base64 text of `<account id>:<token>`.
- **Services that sign their requests themselves**, such as Amazon SES, need a step in between, for example n8n.

## Check that a call is genuine

Every call carries these headers:

| Header | Meaning |
|---|---|
| `X-DocuElevate-Signature` | `t=<seconds>,v1=<hex>`, an HMAC-SHA256 with your signing key over `<t>.<body>` |
| `X-DocuElevate-Event` | The event |
| `X-DocuElevate-Event-Id` | The same for every repetition of this document and event |
| `X-DocuElevate-Delivery` | New for every single call |

```python
import hashlib, hmac, time

def is_genuine(header: str, body: bytes, key: str) -> bool:
    parts = [item.split("=", 1) for item in header.split(",")]
    stamp = next(value for name, value in parts if name == "t")
    if abs(time.time() - int(stamp)) > 300:
        return False  # an old call that somebody sends again
    expected = hmac.new(key.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, value) for name, value in parts if name == "v1")
```

Use the raw body, before any JSON parsing. After **Create a new signing key** the header holds two `v1` values for
24 hours, one per key, so that nothing is refused while you change the receiver.

## Retries, log and sending again

Any answer from 200 to 299 counts as received. Redirects are not followed. Otherwise DocuElevate tries again after
about 1, 5 and 15 minutes. If the receiver refuses the sign-in or cannot be reached, the destination pauses like any
other one and continues once it works again. A document that still fails appears among your failed deliveries.

A call can arrive more than once. Use `X-DocuElevate-Event-Id` to drop doubles. Processing a document again also keeps
its id.

Edit the webhook to see its **latest calls** with the status, the answer code and the attempt. The log holds no
document content and is kept for 90 days. Below it, **Send again from the last hours** repeats the calls of up to
7 days, on request only the failed ones. It counts first and sends at most 500 documents at once.

## A webhook for a Tribe

A Tribe admin can choose the Tribe under **Whose documents?**. This webhook gets the documents everybody in the Tribe
sees, including those of the other members.

- Private documents never go there, and neither does post that still waits for its recipient.
- The names of the members' own destinations are left out; only kind and status are sent.
- Every member sees name, host and protection level of the webhook on the **Tribes** page.
- It stops when the person who set it up is no longer an admin of the Tribe.
- Problems show up at the webhook and in its log, not as questions to the members.

The endpoints are described in the [API reference](../API.md#outgoing-webhooks).
