# Monthly Receipts Session

Once a month you go through what came in, so nothing is missing when the tax return or the tax adviser asks for it.
The page is **Tax folder → Receipts of the month** (`/receipts`, it opens the previous month).

## The three steps

1. **Statements.** One line per account from your [accounts list](AccountsList.md): is the statement of this month
   there? An account counts from the month it was added or its first statement was filed. Quarterly accounts are
   asked for every third month.
2. **Documents.** Everything that came in during the month (by intake date, not by document date), without duplicates
   and replaced scans, in three groups:
   - **For tax**: documents with a tax entry, grouped by purpose (private, employee, business, rental). Each shows
     its suggestion and the reason. "Confirm all" confirms the suggested entries of one purpose; you can also
     confirm or reject each entry.
   - **Unclear**: a suggestion without a purpose, or a document that was not processed yet.
   - **Not relevant**: everything else.
3. **Close the month.** If a statement is missing or something is unclear or unconfirmed, the month is closed
   "with gaps" and stays visible as such. You can reopen it at any time.

Your own decisions are kept: when a document is processed again, a confirmed or rejected entry is not replaced.

## Reminder

The reminder is **off** by default. Switch it on at the bottom of the page and choose the day, for example the first
Saturday or the last Sunday of the month. On that day, after 7:00, you get a notice and an email to your active mail
targets (unless you switched off "Monthly Receipts Session" in your notification settings), with the accounts whose
statement is missing and the link. Each month is reminded once. The date also appears in your calendar feed.

## API

See [API: Monthly receipts session](../API.md#monthly-receipts-session).
