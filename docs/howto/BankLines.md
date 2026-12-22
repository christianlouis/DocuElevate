# Transactions of an account

DocuElevate can hold the transactions of your accounts and cards. They are the base for matching receipts to payments
and for the package for your tax adviser.

Open **Account → Accounts and cards** and click **Transactions** next to a confirmed account. The page shows one month
with date, name, purpose, amount and where each transaction comes from. If it comes from a filed statement, the link
opens that document.

## Three ways in

| Way | Good for |
|---|---|
| **From your bank** ([FinTS](BankConnections.md) or [Enable Banking](EnableBanking.md)) | current accounts, with Enable Banking also some cards, if the operator switched it on |
| **From filed statement PDFs** | every bank, also for old months |
| **From an export file** (CSV, CAMT.053, MT940) | every bank, cards and payment services |

You can mix them. A payment that arrives in several ways is stored once: within one way date, amount and text decide,
between two ways date (booking or value date) and amount. Two equal payments on one day stay two transactions.

### Filed statements

A statement that DocuElevate files for a confirmed account is read by itself. For statements filed earlier click
**Read statements** (up to 120 at a time).

- The reading uses fixed rules on the text of the PDF. **No AI** is involved.
- Transactions are kept only if the opening balance plus all transactions gives exactly the closing balance. If a
  layout is not understood, you get nothing instead of something wrong; import an export file for that month then.
- A scanned statement works only if its text was recognised cleanly enough for that sum.
- If one PDF reports on several accounts, each of your confirmed accounts gets its own part.
- Checked with statements of DKB (current account, savings, Visa), American Express, comdirect and BHW.

### Export files

1. Download the transactions at your bank as CSV, CAMT.053 or MT940.
2. Choose the file and click **Check the file**. You see how many transactions are in it, how many are new and a few
   examples. Nothing is stored yet.
3. Click **Import**. The file itself is not kept.

These CSV formats are known: DKB, Sparkasse (CSV-CAMT and CSV-MT940), comdirect, ING, Commerzbank, N26, PayPal and
American Express. For any other CSV you say once which column is which; DocuElevate remembers it for the account.
Entries that are not booked yet are left out. A file that names another account's IBAN is refused.

## Privacy

Transactions are visible only to you, not to members of your Tribe and not to operators in the app. They are never
sent to a destination and never written into a companion file. When you delete a statement document, its transactions
stay; when you delete your account, they are deleted.

## For developers

CSV formats are data: `app/data/bank_csv_formats.json`. The rules for PDFs are in `app/utils/bank_statement_pdf.py`,
the file formats in `app/utils/bank_import.py`. API: [Transactions of an account](../API.md#transactions-of-an-account-1632).
