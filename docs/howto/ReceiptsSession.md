# Monthly Receipts Session

Once a month you go through what came in, so nothing is missing when the tax return or the tax adviser asks for it.
The page is **Tax folder → Receipts of the month** (`/receipts`, it opens the previous month).

## The three steps

1. **Statements.** One line per confirmed account from your [accounts list](AccountsList.md): is the statement of this
   month there? An account counts from the month it was added or its first statement was filed. Quarterly accounts are
   asked for every third month. For a missing one you see where to get it:
   - **Open the bank's page** opens the page of the institution in a new tab, with a short note what to look for.
     DocuElevate only opens the page and never asks for your sign-in here. For common German institutions the link is
     built in; you can set your own link and note for each account in the accounts list.
   - **Upload statement** files the PDF for exactly this account and month, even if its number cannot be read.
   - **Not needed this month** takes the account off this month's list. You can undo it.

   The [browser extension](../BrowserExtension.md#fetch-statements) can lead you through the missing ones and send each
   PDF as you download it.

   A statement that arrives another way (mail, scanner, watch folder) is ticked by itself: DocuElevate recognises the
   account by its IBAN or card number and the month by the printed period. A statement dated on the first five days of a
   month counts for the month before.
2. **Documents.** Everything that came in during the month (by intake date, not by document date), without duplicates,
   replaced scans and stacks that were cut into their documents (you see the documents instead), in three groups:
   - **For tax**: documents with a tax entry, grouped by purpose (private, employee, business, rental). Each shows
     its suggestion and the reason. "Confirm all" confirms the suggested entries of one purpose; you can also
     confirm or reject each entry.
   - **Unclear**: a suggestion without a purpose, or a document that was not processed yet.
   - **Not relevant**: everything else.
3. **Close the month.** If you have transactions, a line shows how many payments have no receipt yet and how many
   [matches](PaymentsAndReceipts.md) wait for your yes. If a statement is missing or something is unclear or unconfirmed, the month is closed
   "with gaps" and stays visible as such. You can reopen it at any time.

Your own decisions are kept: when a document is processed again, a confirmed or rejected entry is not replaced.

## Reminder

The reminder is **off** by default. Switch it on at the bottom of the page and choose the day, for example the first
Saturday or the last Sunday of the month. On that day, after 7:00, you get a notice and an email to your active mail
targets (unless you switched off "Monthly Receipts Session" in your notification settings), with the names of the
accounts whose statement is missing and the link. Account numbers, also shortened ones, never appear in it. Each month is reminded once. The date also appears in your calendar feed.

## API

See [API: Monthly receipts session](../API.md#monthly-receipts-session).
