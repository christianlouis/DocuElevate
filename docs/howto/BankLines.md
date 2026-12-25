# Transactions of an account

DocuElevate can hold the transactions of your accounts and cards. They are the base for matching receipts to payments
and for the package for your tax adviser.

Open **Account → Accounts and cards** and click **Transactions** next to a confirmed account. The page shows one month
with date, name, purpose, amount and where each transaction comes from. If it comes from a filed statement, the link
opens that document.

If the bank says how the money left, the list also names it: standing order, transfer or direct debit. DocuElevate uses
this to [remind you of standing orders you have to change](StandingOrders.md).

## Three ways in

| Way | Good for |
|---|---|
| **From your bank** ([FinTS](BankConnections.md) or [Enable Banking](EnableBanking.md)) | current accounts, with Enable Banking also some cards, if the operator switched it on |
| **From filed statement PDFs** | every bank, also for old months |
| **From an export file** (CSV, CAMT.053, MT940) | every bank, cards and payment services |

You can mix them. A payment that arrives in several ways is stored once: within one way date, amount and text decide,
between two ways date (booking or value date) and amount. Two equal payments on one day stay two transactions.

### Filed statements

A statement that DocuElevate files for a confirmed account is read by itself. When you confirm an account, the
statements that are already filed for it are read too (up to 120). **Read statements** reads the next ones.

- The reading uses fixed rules on the text of the PDF. **No AI** is involved.
- Transactions are kept only if the opening balance plus all transactions gives exactly the closing balance. If a
  layout is not understood, you get nothing instead of something wrong; import an export file for that month then.
- A scanned statement is read from its recognised text. It works only if that text is clean enough for the same sum.
- If one PDF reports on several accounts, each of your confirmed accounts gets its own part.
- A statement that gives nothing can be [read with AI](#read-one-statement-with-ai), one at a time.
- Checked with statements of DKB (current account, savings, Visa), American Express, comdirect and BHW.

### Read one statement with AI

Below **Read statements** you see the filed statements that have no transactions. **Read with AI** has a single one
read by the AI. It never happens without this click, and never for several statements at once.

- The fixed rules try once more first. Only if they give nothing, the text of this one statement goes to the AI
  provider, in one request and at the normal quality level.
- The same check applies as for the rules: the opening balance plus all transactions must give exactly the closing
  balance. In addition every amount, both balances and every date must be printed in the statement. If anything does
  not fit, nothing is stored and the page says so.
- There is no button if you, your Tribe or the source switched AI off, or if no AI is set up. A document with
  [protection level](ProtectionLevels.md) E never goes to AI. For every other level your click is the permission.
- Names and purposes are not covered by the sum. Look over them once.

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
reading with AI in `app/utils/bank_statement_ai.py`,
the file formats in `app/utils/bank_import.py`. API: [Transactions of an account](../API.md#transactions-of-an-account-1632).
