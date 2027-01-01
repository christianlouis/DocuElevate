# What Is Missing

DocuElevate knows from several places that a document should be there: a bank statement, a bill that comes every month, the
donation receipt for your tax return. **What is missing** shows all of it in one list, so that you do not have to look on
five pages.

The start page shows a card only when something is missing. You also find the list under **What is coming up**.

## What is listed

| Group | When a document counts as missing |
|---|---|
| **Regular mail** | A letter that usually comes did not come, see [the rules](RegularMail.md) |
| **Bank statements** | A month without a statement after the first one you filed, for [confirmed accounts](AccountsList.md); the newest month from the 10th day of the next one |
| **Tax return** | You had a wage tax statement or a donation receipt the year before and not for this year; from March on |
| **Properties** | A document of the [year file](PropertyYearFile.md) is not there; from March on, the service charge statement a year later |
| **Receipts for payments** | A payment from a business account has no receipt |

## What you can do

- **Fetch** opens the page where you download the document. It is offered once the address is known.
- **Save where to download it** stores the address for this sender, or for the account. Only `https://` addresses are
  accepted. DocuElevate never asks for a password of a portal and never signs in for you.
- **Already here** ticks the entry off, for example when you keep the paper elsewhere.
- **Not needed** ticks it off too. It counts only for this month or year: the next one is listed again.

Both answers can be taken back with **Undo**. When the document arrives, its entry disappears by itself.

With the [browser extension](../BrowserExtension.md#fetch-what-is-missing) you do not have to upload anything: open the page
from the extension, download the PDF there, and it goes to DocuElevate and to its entry.

## Privacy

Only your own documents count, and only you see your list, not even the admin of your Tribe. Fixed rules compare dates,
senders and amounts, without AI.

## For developers

`app/services/missing_documents.py` reads all sources and returns entries of the same shape. Answers are stored where the
source keeps them; only tax documents use the table `missing_document_notes`, which also remembers a fetched file until it is
processed. Addresses of senders are in `sender_portals`. The number on the start page is counted every night and whenever
the list is opened. The switch is `FEATURE_TAX_AND_DEADLINES`.
