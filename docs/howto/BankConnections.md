# Connect your bank (FinTS)

DocuElevate can fetch the transactions of your German bank accounts directly from your bank. It uses FinTS (formerly
HBCI), the interface most German banks offer for finance programs.

**It only reads.** DocuElevate has no function for transfers, and every message to the bank is checked before it is
sent: only listing accounts, listing TAN devices, reading transactions and reading statements are allowed.

**Your PIN is not stored unless you ask for it.** You type it for every fetch. It stays in the open page until the
fetch ends and is sent with each step to the DocuElevate server and from there to your bank. It is never written to
the task queue or the logs. See [Remember the PIN](#remember-the-pin).

Your bank has no FinTS? Then [Enable Banking](EnableBanking.md) may reach it.

Open **Konto → Konten und Karten** (`/account/financial-accounts`). The card **Connect your bank** appears only when
the operator has switched the feature on (see below).

## Fetch transactions for the first time

1. Click **Connect a bank** and enter the bank code (BLZ) or one of your IBANs at this bank.
2. If the bank is not in the list, enter its FinTS address. You find it on the bank's website (search for "FinTS" or
   "HBCI"). Your PIN goes to this address, so take it only from the bank's own website.
3. Enter the sign-in name and PIN of your online banking.
4. If your bank offers several approval methods or devices, choose one. DocuElevate remembers it.
5. Approve in your banking app, or enter the TAN. After an approval in the app the page goes on by itself.

DocuElevate then adds the accounts to your [accounts list](AccountsList.md) and stores the transactions of the last
90 days. Accounts you marked as ignored stay ignored.

## Fetch again

Click **Fetch new transactions** and enter your PIN. Only new transactions are added, nothing is imported twice.
**Show transactions** opens the [page of the account](BankLines.md), month by month.

## PDF statements

If your bank offers its statements over FinTS, each account has **Also fetch PDF statements**. It is off until you
switch it on. Then every fetch also takes in new statements of the last 12 months. They go through the normal
processing like an upload, belong to you and appear at the right account and month.

- **Think first:** some banks mark a statement as delivered once it is fetched. The bank may then stop sending it by
  post or no longer show it as new. DocuElevate never confirms a statement to the bank by itself.
- A statement you already have, fetched or uploaded, is not added twice.
- If many statements are waiting, one fetch does not get them all. The page says how many are left.
- Some banks ask for an approval for the statements as well.
- If the bank offers no PDF statements, the page says so after the first fetch.

## Remember the PIN

When you type your PIN you can tick **Remember my PIN**. It is then stored encrypted for this bank, once the bank has
accepted it, and **Fetch new transactions** works without typing. Approvals in your banking app are still needed when
the bank asks for them.

Whoever controls the server could read a stored PIN and see your accounts in online banking. A transfer would still
need your approval at the bank. **Delete the PIN** removes it at any time. A PIN the bank refuses is deleted at once,
so that a changed PIN does not lock your access. The operator can switch this choice off for everybody.

## Messages you may see

| Message | What it means |
|---|---|
| Your bank does not know DocuElevate yet | Each bank enables a newly registered program by itself, which takes days to several weeks. Your PIN is fine. The connection is kept, try again in a few days. |
| The bank refused the sign-in name or the PIN | Check both before the next attempt. Most banks lock the access after three wrong attempts. |
| Your online banking access is locked | Unlock it on your bank's website first. |
| The approval took too long | An approval is open for 10 minutes. Start the fetch again. |
| The bank did not deliver the transactions for … | The other accounts were fetched. The bank's own answer is shown below the message. |

## Disconnect

**Disconnect** deletes the sign-in name and everything stored for the connection. Transactions already fetched stay.

## What is stored

| Data | How |
|---|---|
| Sign-in name, customer number | encrypted |
| Technical state (system id, TAN method, an approval that is still open) | encrypted, never with PIN or TAN |
| Transactions: date, amount, name, purpose | in the database, visible only to you, not to members of your Tribe |
| PDF statements you switched on | as documents, like an upload |
| PIN | not stored, or encrypted if you ticked **Remember my PIN** |
| TAN | not stored |

## Limits

- Nothing is fetched in the background, also not with a stored PIN: the bank can ask for an approval at any time.
- Credit cards and depots work only if the bank offers their transactions as a normal account over FinTS.

## For operators: switch it on

FinTS programs need a product registration number of the Deutsche Kreditwirtschaft.

1. Register your product at <https://www.fints.org/de/hersteller/produktregistrierung>. Registration is free. If you
   build DocuElevate from source or change it, you need your own registration.
2. Set `FINTS_PRODUCT_ID`, or enter the number under **Admin → Settings**, where it is stored encrypted. Treat it as a
   secret: it must not appear in public source code, issues or logs. The feature is hidden while it is empty.
3. Optional: registered manufacturers get a list of all banks by mail. Put the CSV file on the server and set
   `FINTS_BANK_LIST_PATH`, so that users only need their bank code. The list is not part of DocuElevate.
4. Optional: set `BANK_PIN_STORAGE_ALLOWED=false` if nobody may have their PIN stored.

> **Offering this to others:** reading payment accounts for other people as a service can be an account information
> service (Kontoinformationsdienst), which needs a permission or registration from BaFin and must not use FinTS for
> payment accounts. Self-hosting for your own accounts is what this feature is made for. Get legal advice before you
> switch it on in a service for customers.

If a reverse proxy sits in front of DocuElevate, let it wait at least 60 seconds for an answer; one step with the bank
can take up to 50 seconds.
