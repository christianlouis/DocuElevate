# Accounts list

DocuElevate can learn which bank accounts, savings accounts and credit cards you have from the statements you
already filed. The list is the base for later steps such as a monthly checklist of statements to fetch.

Open **Konto → Konten und Karten** (`/account/financial-accounts`).

## Find accounts in your statements

1. Choose a period (default: the last 90 days) and click **Zeigen, was gefunden würde**. DocuElevate reads the statements you filed in
   that period and shows the accounts it found, with the number of statements and the months they cover. Nothing is
   saved yet. An account that the statement itself calls a business account ("Geschäftskonto") is suggested with the
   purpose *business*, every other one as private.
2. Click **Als Vorschläge übernehmen** to store them. They appear as suggestions.
3. For each suggestion, click **Bestätigen** or **Ignorieren**, or edit it. Look at the purpose first: only business
   accounts go into the package for the tax adviser with all their payments. Confirming reads the statements that are
   already filed, without AI.

How it works:

- Only documents that the extraction classified as a statement (Kontoauszug, credit card statement, depot statement)
  are read, and only your own documents.
- The account's own IBAN is taken from the statement header ("IBAN: …"). IBANs of people you paid are not used.
- In a scan, letters that look like digits (O for 0) are corrected; the check digits of the IBAN decide.
- Credit card statements usually show only the last four digits; the card is then identified by the issuer and
  those digits.
- No AI call is made. Running the detection again does not create duplicates and keeps your confirmations.

## Edit an account

You can set the type (current account, savings, credit card, depot, loan, payment service), a name, the statement
rhythm (monthly, quarterly, yearly, none) and the purpose (private, business, rental). For rental you can name the
property.

You can also set the page where you download the statements and a note what to click there. The
[monthly session](ReceiptsSession.md) shows both when a statement is missing.

## Transactions

**Transactions** opens the page of the account: see [Transactions of an account](BankLines.md).

## Add an account by hand

Accounts that have no statements in DocuElevate yet can be added with institution, type and IBAN or number. Added
accounts are confirmed at once.

## Fetch transactions from your bank

If the operator has switched it on, you can also [connect your bank](BankConnections.md). It adds your accounts and
fetches their transactions, read-only.

## Missing months

For monthly and quarterly accounts the list shows the months between the first filed statement and last month that
have no statement.

## Privacy

Account numbers are stored encrypted. The page and the API only ever show the last four characters. Other users,
including members of your Tribe, do not see your accounts.

## For operators: backfill from the command line

`docuelevate accounts-detect --owner <owner id> --days 90` prints what would be found for that account (dry run, the
API token must belong to that account). Add `--apply` to store the suggestions.
