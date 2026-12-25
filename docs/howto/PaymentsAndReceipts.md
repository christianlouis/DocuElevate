# Payments and receipts

Which receipt belongs to which payment, and what is still missing? The page is **Tax folder → Match payments and
receipts** (`/payments/2026`). It needs [transactions of your accounts](BankLines.md).

DocuElevate compares your transactions with your own documents by fixed rules, **without AI**. It does so after every
import, for every new document, and when you click **Compare again**.

## What is linked and what is only suggested

| Rule | What happens |
|---|---|
| The invoice number is in the payment text and the amount is equal | linked |
| The money went to the IBAN on the document, same amount, at most 30 days from the due date | linked |
| Same amount, similar name, at most 10 days apart | suggested |
| Two to five receipts of one sender add up to the payment | suggested |

If two payments or two receipts fit about equally well, even the first two rules only suggest. You can undo every link.
A pair you refused or undid is not proposed again; you can still link it by hand.

If you scanned an invoice twice, only the first scan takes part (same invoice number, amount and date). The second one
stays under *Business receipts without a payment* until you reject its tax entry. A receipt in another currency has no
amount in euros; link it by hand.

## Paid invoices are done by themselves

When a payment is linked, or you say yes to a suggestion or link it by hand, DocuElevate marks the payment of that
invoice as done under **What is coming up** and closes its question. The document then says *Paid on … according to the
bank statement*. Only you see this line, not the members of your Tribe.

This happens only when the invoice names exactly one payment and the same amount in the same currency left your account.
These stay open: part payments, invoices with several instalments, one payment for several invoices, and money that came
in. A mere suggestion changes nothing.

**Undo** at the payment opens the reminder again. If you marked the payment as done yourself, it stays done. You can also
open it again at the document; the link to the payment then stays.

### Payments that were linked earlier

Payments that were linked before this was added change nothing by themselves. Whoever runs the server can go through them
once:

1. See what would happen. Nothing changes:

    ```bash
    docuelevate payments-close --owner anna@example.com
    ```

2. Open a few of the listed documents and check that they are paid. A reminder that should stay open: mark the payment
   as done and open it again. DocuElevate remembers that.
3. Set `PAID_INVOICES_BACKFILL_ENABLED=true` and close them:

    ```bash
    docuelevate payments-close --owner anna@example.com --apply
    ```

**Undo** at the payment opens a reminder again. DocuElevate remembers which reminders somebody opened again only since the
version that brought this command, so check the list for older ones.

## The lists

- **Do these belong together?** Suggestions that wait for your yes or no.
- **Payments without a receipt.** Money that left an account marked as *business*, without transfers between your own
  accounts. Choose a document, or say **No receipt needed** (bank fees, salaries, private withdrawals).
- **Business receipts without a payment.** Not paid from these accounts, for example in cash, or the transactions are
  still missing.
- **Matched** and **No receipt needed**, each with undo.

While suggestions wait for your yes or no, the start page shows one entry per year with their number, also in the
iPhone app. It leads to this page and goes away when you have decided the last one. There is no push or mail for it.

The [monthly session](ReceiptsSession.md) shows how many are open for that month.

## Package for the tax adviser

**Create the package** builds one ZIP for the year:

| In the ZIP | Content |
|---|---|
| `Uebersicht.pdf` | one page: accounts with sums, number of receipts, open points |
| `Zahlungen.csv` | all payments with the file name of their receipt |
| `Zahlungen_ohne_Beleg.csv` | payments without a receipt |
| `Belege_ohne_Zahlung.csv` | receipts without a payment, with a note on probable second scans |
| `Belege/2026-03/…` | your confirmed business receipts by month, without duplicates |
| `Kontoauszuege/…` | the statements of your business accounts |

- **Business accounts** go in with every payment. From a **private account** only payments that have a confirmed
  business receipt go in; everything else stays out.
- A statement PDF that also shows a private account is left out.
- Only confirmed tax entries with the purpose *business* count. Confirm them in the tax folder first.
- The file is deleted after 24 hours. You can create a link for your tax adviser that ends with the file.

You choose what an account is for under **Account → Bank accounts and cards**.

DocuElevate sorts; it does not do bookkeeping, calculate taxes or give tax advice.

## Privacy

Only you see payments and links, not the members of your Tribe. Only documents you own are compared. Payments are never
sent to a destination or written into a companion file. They leave DocuElevate only in two ways: in a package you create
yourself, and to an assistant you allowed to see them.

## Ask an assistant what is missing

A connected assistant such as Claude or ChatGPT can answer "Which payments still lack a receipt?" and look for the
receipts in your documents. This is off until you allow it:

1. Open **Account → Claude and ChatGPT** and disconnect the assistant if it is connected already.
2. Connect it again and tick **See which payments lack a receipt**.

It then sees date, amount and payee of the payments listed under **Payments without a receipt**. It does not see your other
payments, reference texts, balances or account numbers, and it cannot link or refuse a receipt. What it reads goes to
its provider. More: [DocuElevate over MCP](../MCP.md).

## For developers

Rules: `app/utils/payment_rules.py`. Lists and links: `app/services/payment_matching.py`. ZIP:
`app/services/adviser_package.py`. API: [Payments and receipts](../API.md#payments-and-receipts-1606).
