# Send receipts to your tax software

Tax and accounting tools such as **WISO Steuer (Steuer-Box)**, **Lexware Office**, **sevdesk**, **FastBill** and
**BuchhaltungsButler** take receipts by mail.
DocuElevate can send your confirmed tax receipts there, one mail per document, with a file name that tells what it is.

## How it works

- You add a **mail destination** and tick **Receipt inbox: send only confirmed tax receipts**.
- At intake this destination sends **nothing**. The delivery shows "Skipped by rule" in the document's history.
- When you confirm a tax entry of a document (on the document page, in the tax folder, or with "confirm all"),
  DocuElevate sends that document to the receipt inbox. Each document goes there **once**; changing or rejecting the
  entry later recalls nothing.
- The mail has the file name as subject, the PDF as attachment and two lines of text. It has no link into DocuElevate.

## Set it up

1. Open **Sources and destinations**, look for your program under **Available services** and press **Set up**. For any
   program that is not in the list, set up **Forward by mail** and tick **Receipt inbox**.
2. The form shows what this program needs and links to its instructions.
3. Enter the receipt address as recipient. It must be one plain address.
4. Enter the outgoing mail server (SMTP) of your mail provider, the sender address and the sign-in. The connection uses
   STARTTLS, usually on port 587. Port 465 does not work.
5. If you like, change the attachment name. Save.
6. Confirm the tax entry of **one** document and check that it arrives in your program. A program that does not know the
   sender may drop the mail without telling anybody; DocuElevate then still shows it as sent.

| Program | Receipt address | Sender address | Good to know |
|---|---|---|---|
| [WISO Steuer-Box](https://www.buhl.de/steuer/so-funktionierts/steuer-box/) | your own address | | |
| [Lexware Office](https://help.lexware.de/de-form/articles/617012-automatischen-belegempfang-per-e-mail-einrichten) | your own address | register it in Lexware Office first | |
| [sevdesk](https://hilfe.sevdesk.de/de/articles/9453113-belege-erfassen) | `autobox@sevdesk.email` for everybody, filled in for you | must be the address stored in sevdesk under Einstellungen, Benutzer | needs the plan Buchhaltung or higher; receipts arrive as drafts |
| [FastBill](https://support.fastbill.com/hc/de/articles/225474647-Belege-erfassen) | your FastBill inbox, under Einstellungen, Übersicht | | from the Pro plan on; can take up to 10 minutes to show up |
| [BuchhaltungsButler](https://wissen.buchhaltungsbutler.de/hc/de/articles/11443147763101-Belege-hochladen-und-verarbeiten) | the address for **incoming** receipts, under Einstellungen, Belegübertragung | add it there as an authorised address | files up to 10 MB: DocuElevate makes larger PDFs smaller, and reports a failed delivery if that is not enough; text recognition there only up to three pages |

As stated by the providers on 2026-12-24. The delivery to sevdesk, FastBill and BuchhaltungsButler has not been tried with
a real account yet.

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
