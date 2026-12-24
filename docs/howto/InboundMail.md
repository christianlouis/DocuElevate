# Your own mail address for documents

Every user and every Tribe can have a mail address in DocuElevate. Mail with attachments sent or forwarded there
becomes documents. You need no mail server and no mailbox: a mail provider receives the mail and hands it over.

## For users

1. Open **Account → Mail address** (`/account/mail-address`). The entry only appears when the operator has set the
   feature up.
2. Choose a name. DocuElevate adds a random part, for example `alex.k7m2p9qx@inbox.example.com`. Keep it: sender
   addresses can be forged, and a random part makes your address impossible to guess.
3. Copy the address and send a test mail with a PDF or a photo.

Good to know:

- **Allowed senders** are processed at once. Your sign-in address is on the list from the start. Add single addresses
  or whole domains (`@example.com`).
- **Everyone else waits.** Mail from unknown senders shows up on the start page and under *Mail that arrived*. You take
  it in once, always allow the sender, or turn it away. Mail that looks like spam or fails the sender check (SPF)
  always waits, even from an allowed sender.
- Only attachments become documents, with the same file types as [Email Ingestion](EmailIngestion.md). A mail without a
  usable attachment is listed, but creates nothing.
- The original mail stays with the document: **Original mail** on the document page downloads it. Only the person who
  owns all documents of that mail can open it. It is deleted when one of its documents is deleted for good.
- Mail that never became a document is deleted after 30 days.
- **New random part** changes the address at once. **Give up address** removes it. Nobody else can take a former
  address of yours.
- The address of a **Tribe** is set up by a Tribe admin. Its mail goes to the Tribe's inbox.

## For operators: Postmark

You need a Postmark server with an inbound stream. Postmark accepts mails with up to 35 MB of attachments.

1. **Create a secret** with at least 16 characters, for example with `openssl rand -hex 24`. Use letters and digits only,
   because it becomes part of a URL.
2. **Choose the form of the addresses.**
   - With your own domain: add an MX record for a subdomain such as `inbox.example.com` that points to
     `inbound.postmarkapp.com` (priority 10), and enter that subdomain as *Inbound domain* in the stream's settings. The
     pattern is `{name}@inbox.example.com`.
   - Without a domain: use the stream's own address and put the name behind a plus sign. The pattern is
     `0123abcd…+{name}@inbound.postmarkapp.com`.
3. **Configure DocuElevate** (API and workers):

   ```bash
   INBOUND_MAIL_ADDRESS_PATTERN={name}@inbox.example.com
   INBOUND_MAIL_SECRET=<the secret>
   ```

4. **Set the webhook** in the inbound stream's settings to

   ```text
   https://postmark:<the secret>@docs.example.com/api/inbound/mail/postmark
   ```

   and switch on **Include raw email content in JSON payload**. Without it DocuElevate rebuilds the mail from the fields
   Postmark sends, which is good enough for the documents but is not the exact original.
5. **Raise the body limit** of your reverse proxy for `/api/inbound/mail/` to at least `INBOUND_MAIL_MAX_MB` (110 MB). A
   mail with 35 MB of attachments arrives as roughly 100 MB of JSON.
6. Set up an address in DocuElevate and send a test mail.

Answers of the endpoint:

| Status | Meaning |
|--------|---------|
| 200 | Taken in, already known, or no such address. Postmark stops sending it. |
| 400 | The request holds no readable mail. |
| 401 | Secret missing or wrong. Nothing is stored. |
| 413 | Larger than `INBOUND_MAIL_MAX_MB`. |
| 429 | More than 300 requests per minute. |
| 503 | Not configured, disk nearly full, or 200 mails of unknown senders wait at that address. |

Postmark tries again after every answer other than 200, up to ten times over about ten hours.

## For operators: Cloudflare

You need a domain whose DNS is at Cloudflare, and Node.js for the command line tool `wrangler`. Cloudflare Email Routing
receives the mail, and a short Worker script from
[`examples/cloudflare-email-worker`](https://github.com/christianlouis/DocuElevate/tree/main/examples/cloudflare-email-worker)
hands it to DocuElevate. Mails can be up to **25 MiB** including attachments, which is about 18 MB of files; Cloudflare
turns larger ones away.

1. **Create a secret** as described for Postmark in step 1.
2. **Choose the form of the addresses.** Cloudflare offers a rule for all addresses (catch-all) only for a whole domain,
   not for a subdomain.
   - *A domain used for nothing but this:* catch-all. The pattern is `{name}@example.com`.
   - *A subdomain, next to normal mail on the main domain at Cloudflare:* one address with the name behind a plus sign.
     The pattern is `docs+{name}@inbox.example.com`.

   Email Routing needs the MX records of the main domain for itself. A domain whose normal mail is at another provider,
   such as Google Workspace or Microsoft 365, does not work, not even with a subdomain. Do not delete those records; use
   a separate domain or another provider.
3. **Turn on Email Routing** in the Cloudflare dashboard: **Compute → Email Service → Email Routing → Onboard Domain**.
   Cloudflare adds the DNS records. For the second form also open **Settings**, add the subdomain under **Subdomains** and
   switch on **subaddressing**.
4. **Configure DocuElevate** (API and workers):

   ```bash
   INBOUND_MAIL_ADDRESS_PATTERN={name}@example.com
   INBOUND_MAIL_SECRET=<the secret>
   ```

5. **Deploy the Worker.** Enter the HTTPS address of your DocuElevate in `wrangler.toml` first. The second command asks for
   the secret.

   ```bash
   cd examples/cloudflare-email-worker
   npx wrangler deploy
   npx wrangler secret put INBOUND_MAIL_SECRET
   ```

6. **Send the mail to the Worker** under **Email Routing → Routing Rules**, action *Send to a Worker*: switch on the
   **Catch-all rule** for the first form, or create a rule for `docs@inbox.example.com` for the second.
7. If a proxy or firewall in front of DocuElevate asks visitors for a sign-in or a challenge, exempt
   `/api/inbound/mail/`. The body limit there must allow 25 MB.
8. Set up an address in DocuElevate and send a test mail with a PDF. If nothing arrives, look at the activity log of Email
   Routing and at the logs of the Worker.

What happens to a mail DocuElevate does not take: after 400 (not readable) and 413 (too large) the Worker rejects it, and
the sender gets a message with the reason. After every other answer, or when DocuElevate cannot be reached, Cloudflare
gives a temporary error and the sending server tries again, for how long depends on that server. So a wrong secret does
not cost a mail as long as you correct it soon.

Did you deploy the Worker before 2026-12-24, and is DocuElevate in the same Cloudflare zone? Deploy it again with the
current `wrangler.toml` and replace the secret in both places. With the SSL mode *Flexible*, the older file let
Cloudflare hand over mails and the secret unencrypted. The logs then showed the status 418 or 308.

DocuElevate reads Cloudflare's check of the sender (`Authentication-Results`). Mail whose sender Cloudflare could not
confirm waits for a decision, even from an allowed sender.

### Copies to the user's own mailbox

Optional, and only with Cloudflare. Users can then set up a second address for online shops and have a copy of every mail
sent to their own mailbox. The Worker sends the copy; the mail does not travel back out of DocuElevate. What users see:
[Use your DocuElevate address at online shops](ShopMailAddress.md).

1. **Create a KV namespace and an R2 bucket.** The namespace tells the Worker where copies go. The bucket keeps a mail
   whose copy is out already while DocuElevate cannot be reached.

   ```bash
   npx wrangler kv namespace create docuelevate-routes
   npx wrangler r2 bucket create docuelevate-mail
   ```

2. **Uncomment the last blocks in `wrangler.toml`**, enter the id of the namespace, but do not deploy yet.
3. **Create an API token** in the Cloudflare dashboard with two account permissions: *Email Routing Addresses: Edit* and
   *Workers KV Storage: Edit*. Limit it to this one account.
4. **Configure DocuElevate** (API and workers):

   ```bash
   MAIL_COPY_CLOUDFLARE_ACCOUNT_ID=<account id>
   MAIL_COPY_CLOUDFLARE_NAMESPACE_ID=<id of the namespace>
   MAIL_COPY_CLOUDFLARE_API_TOKEN=<the token>
   ```

5. **Wait until the namespace is filled.** The Celery beat service brings it up to date every five minutes; every mail
   address in DocuElevate then has an entry that starts with `route:`.
6. **Deploy the Worker** with `npx wrangler deploy`. From now on it rejects mail to addresses that have no entry, so do
   not swap steps 5 and 6. A new address works after about a minute.

Good to know:

- Cloudflare allows **200 destination addresses per account**, for all purposes together. The administration overview
  warns from 150 on. At 200 DocuElevate accepts no further mailboxes.
- DocuElevate never removes destination addresses it did not create, and does not let users choose one of them, unless it
  is their own sign-in address.
- The namespace holds a hash of each address, the mailbox for copies and counters, but no names and no mail content.
- A mail in the bucket under `waiting/` is handed over by the cron trigger every ten minutes. One that DocuElevate refused
  moves to `failed/` and is deleted after 30 days.
- `COPIES_PER_DAY` under `[vars]` in `wrangler.toml` changes the daily limit of 200 copies per address. It is approximate,
  because the namespace is not updated everywhere at once.
- Cloudflare then appears on the data processors page by itself.

## For operators: Amazon SES

SES stores each mail in an S3 bucket and tells DocuElevate through an SNS topic. With the region eu-central-1 (Frankfurt)
the stored mail stays in the EU. Mails can be up to 40 MB. Use the same region for SES, the bucket and the topic.

1. **Verify the domain** in SES and add an MX record for a subdomain such as `inbox.example.com` that points to
   `inbound-smtp.eu-central-1.amazonaws.com` (priority 10).
2. **Create a private S3 bucket** and allow SES to write to it (the SES console offers the policy when you create the rule).
   Add a lifecycle rule that deletes objects after a few days: DocuElevate only reads them and keeps its own copy.
3. **Create an SNS topic** (type Standard) and switch it to the newer signatures:

   ```bash
   aws sns set-topic-attributes --topic-arn <topic ARN> --attribute-name SignatureVersion --attribute-value 2
   ```

4. **Give DocuElevate read access**: an IAM user with `s3:GetObject` on this bucket only.
5. **Configure DocuElevate** (API and workers). The secret is still needed to switch the feature on, although SES does not
   send it. DocuElevate also uses these AWS credentials for S3 uploads and Textract; if you already have some, add the
   permission to them.

   ```bash
   INBOUND_MAIL_ADDRESS_PATTERN={name}@inbox.example.com
   INBOUND_MAIL_SECRET=<the secret>
   INBOUND_MAIL_SES_TOPIC_ARN=arn:aws:sns:eu-central-1:<account>:<topic>
   INBOUND_MAIL_SES_BUCKET=<the bucket>
   AWS_ACCESS_KEY_ID=<key>
   AWS_SECRET_ACCESS_KEY=<key>
   ```

6. **Subscribe DocuElevate to the topic**: protocol HTTPS, endpoint `https://docs.example.com/api/inbound/mail/ses`, *raw
   message delivery* off. DocuElevate confirms the subscription by itself, but only for the configured topic.
7. **Create a receipt rule** for the recipient condition `inbox.example.com` with spam and virus scanning on and one action:
   *Deliver to S3 bucket* with your bucket and your topic. Leave *message encryption* off, because DocuElevate cannot read
   mail encrypted that way. The rule set must be active.
8. Set up an address in DocuElevate and send a test mail.

SNS by default tries only three more times, 20 seconds apart, and no longer than an hour with a delivery policy of your own.
Attach a **dead-letter queue** to the subscription, or a mail that arrives during a longer outage stays in the bucket
unnoticed.

Mail that SES calls spam or a virus, or whose sender it could not confirm, waits for a decision. A rule with an *SNS* action
instead of S3 works too, but only for mails up to 150 KB; choose the encoding Base64 there.

## For operators: SendGrid

1. **Create a secret** as described for Postmark in step 1.
2. Add an MX record for a subdomain such as `inbox.example.com` that points to `mx.sendgrid.net` (priority 10).
3. **Configure DocuElevate** (API and workers) with `INBOUND_MAIL_ADDRESS_PATTERN={name}@inbox.example.com` and
   `INBOUND_MAIL_SECRET`.
4. In SendGrid open **Settings → Inbound Parse** and add the subdomain with this address:

   ```text
   https://sendgrid:<the secret>@docs.example.com/api/inbound/mail/sendgrid
   ```

   Switch on **POST the raw, full MIME message**; without it DocuElevate refuses the mail. Also switch on **Check incoming
   emails for spam**. SendGrid checks only mails up to 2.5 MB.
5. *Recommended:* let SendGrid sign its requests. Create a security policy with a signature through SendGrid's API, attach
   it to the parse setting
   ([SendGrid's guide](https://www.twilio.com/docs/sendgrid/for-developers/parsing-email/securing-your-parse-webhooks)) and
   enter its public key as `INBOUND_MAIL_SENDGRID_PUBLIC_KEY`. From then on DocuElevate checks the signature instead of the
   secret, so you can take the secret out of the address.
6. The body limit of your reverse proxy must allow the mails; SendGrid recommends no more than 30 MB per mail.

SendGrid repeats a request for 72 hours after every answer other than 2xx, also after 400 and 401.

## For operators: Mailgun

1. Add your subdomain, for example `inbox.example.com`, to Mailgun and set the MX records Mailgun shows for it. Choose the
   EU region there if the mail should stay in the EU.
2. In the settings of the domain, set the spam filter to **Mark spam with MIME headers**. Otherwise Mailgun does not pass on
   its spam and SPF results.
3. **Configure DocuElevate** (API and workers). The signing key is under **Settings → API Security** in Mailgun; it is not the
   API key. The secret is still needed to switch the feature on, although Mailgun does not send it.

   ```bash
   INBOUND_MAIL_ADDRESS_PATTERN={name}@inbox.example.com
   INBOUND_MAIL_SECRET=<the secret>
   INBOUND_MAIL_MAILGUN_SIGNING_KEY=<webhook signing key>
   ```

4. **Create a route** with the expression *Catch All* (or a match for the subdomain) and the action *Forward* to

   ```text
   https://docs.example.com/api/inbound/mail/mailgun/mime
   ```

   The address has to end in `/mime`, because only then Mailgun sends the raw mail.
5. Raise the body limit of your reverse proxy to at least `INBOUND_MAIL_MAX_MB`. In this form attachments can grow
   noticeably.

DocuElevate refuses requests that are older than twelve hours and any token it has seen before. It keeps those tokens in
Redis; while Redis is down it answers 503. Mailgun repeats a request for eight hours after every answer other than 200 and
406.

## For operators: any other source

`POST /api/inbound/mail/raw` takes a plain RFC 822 mail, for example from a mail server's pipe:

```bash
curl --data-binary @mail.eml -H "Content-Type: message/rfc822" -H "X-Inbound-Secret: <the secret>" \
  "https://docs.example.com/api/inbound/mail/raw?recipient=alex.k7m2p9qx@inbox.example.com"
```

Without `recipient` DocuElevate uses the addresses in the mail's own headers. If you pass mail on from a server that checks
SPF or spam, let it add `Received-SPF` and `X-Spam-Status` headers; DocuElevate respects them.

## Notes

- Originals are kept in `WORKDIR/inbound-mail`, which the API and the workers must share. Include it in your backup.
- The provider sees the content of every mail. Postmark, Cloudflare, Amazon and SendGrid (Twilio)
  are US companies, Mailgun belongs to Sinch in Sweden. Mention the one you use in your privacy notice and list it with `DATA_PROCESSORS_EXTRA`, so it appears on the data processors page.
- Settings: [Configuration Guide → Own mail addresses](../ConfigurationGuide.md#own-mail-addresses).
