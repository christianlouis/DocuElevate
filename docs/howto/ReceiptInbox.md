# Send receipts to your tax software

Tax and accounting tools such as **WISO Steuer (Steuer-Box)** and **Lexware Office** give you a mail address for receipts.
DocuElevate can send your confirmed tax receipts there, one mail per document, with a file name that tells what it is.

## How it works

- You add a **mail destination** and tick **Receipt inbox: send only confirmed tax receipts**.
- At intake this destination sends **nothing**. The delivery shows "Skipped by rule" in the document's history.
- When you confirm a tax entry of a document (on the document page, in the tax folder, or with "confirm all"),
  DocuElevate sends that document to the receipt inbox. Each document goes there **once**; changing or rejecting the
  entry later recalls nothing.
- The mail has the file name as subject, the PDF as attachment and two lines of text. It has no link into DocuElevate.

## Set it up

1. Find the receipt address of your tool:
   - WISO Steuer: [Steuer-Box](https://www.buhl.de/steuer/so-funktionierts/steuer-box/) (mail forwarding).
   - Lexware Office: [Belegempfang per E-Mail](https://help.lexware.de/de-form/articles/617012-automatischen-belegempfang-per-e-mail-einrichten).
     Lexware only accepts mail from sender addresses you registered there, so register the sender address of the mail
     destination first.
2. Go to **Integrations**, add a destination of type **Email**, enter your SMTP server and the receipt address as
   recipient. The recipient must be one plain address.
3. Tick **Receipt inbox** and, if you like, change the attachment name.

## Attachment name

Default: `{date}_{sender}_{amount}_{category}.pdf`, for example `2026-03-14_Praxis_Dr._Muster_84.50_Krankheitskosten.pdf`.

| Placeholder | Value |
|---|---|
| `{date}` | Document date (from the AI file name), else the intake date |
| `{sender}` | Sender (correspondent) |
| `{amount}` | Amount of the confirmed tax entry, e.g. `84.50` |
| `{category}` | German tax category, e.g. `Krankheitskosten` |
| `{year}` | Tax year of the entry |
| `{title}` | Document title |

Unknown values are left out without double underscores. Every part is cleaned for file names.

## First fill: send a whole year

In the destination's form, pick a year and click **Show what would be sent**. You see the list of documents with a
confirmed entry for that year that this inbox has not received yet (at most 500). Click **Send** to queue them.
Only your own documents are included.

API: `POST /api/integrations/{id}/receipt-inbox/send-year` with `{"year": 2026, "apply": false}` (dry run) or
`"apply": true`.
