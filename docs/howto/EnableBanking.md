# Connect your bank (Enable Banking)

Some banks do not offer [FinTS](BankConnections.md). DocuElevate can read these accounts through **Enable Banking**, a
Finnish account data service under the European payment rules (PSD2). You agree on your bank's own page, DocuElevate
never sees your PIN, and new transactions then arrive every day by themselves.

**It only reads.** DocuElevate can send no payment through this service: a fixed list of reading requests is checked
before anything is sent.

**A company is in between.** Your transactions pass through Enable Banking. That is why this is off until the operator
switches it on, and why the company is named on the page **Who gets your data** (`/data-processors`). Nothing is sent
for accounts you do not connect this way.

## Set up your own access (once, free of charge)

Skip this if the page already shows **Connect a bank**: then the operator has set up an access.

1. Sign up at <https://enablebanking.com> and open the control panel.
2. Add an application for **Production**. Keep the private key file (`.pem`) it gives you.
3. Enter the redirect address that DocuElevate shows under **Use your own access**. It looks like
   `https://your-docuelevate.example/account/financial-accounts`.
4. Choose **Activate by linking accounts** and link your own accounts. Enable Banking then lets the application read
   these accounts, and only these, without a contract.
5. In DocuElevate open **Konto → Konten und Karten** (`/account/financial-accounts`), choose **Use your own access**
   and enter the application id and the content of the key file.

## Connect a bank

1. Choose **Connect a bank** and pick your bank.
2. **Go to my bank** opens the consent. Agree there; after that you come back to DocuElevate.
3. The transactions appear after a few minutes. The first fetch goes back to 1 January of last year, as far as the bank
   allows it.

After that, new transactions are fetched once a day. **Fetch new transactions** does it at once; most banks allow
about four fetches a day.

## Renew the consent

A consent ends, at most banks after 90 or 180 days. The date stands at every account and turns amber two weeks before.
**Renew consent** starts the same steps again. Accounts and transactions stay as they are. When a consent has ended,
nothing more is fetched and the page says so.

## Disconnect

**Disconnect** ends the consent at Enable Banking and deletes what DocuElevate stored for it. Transactions already
fetched stay. **Delete my access data** removes your application id and key.

## What is stored

| Data | How |
|---|---|
| Your application id and private key | encrypted, never shown again |
| The consent (session and account ids of the service) | encrypted |
| Transactions: date, amount, name, purpose | in the database, visible only to you, not to members of your Tribe |

## Limits

- No PDF statements: the service only delivers transactions.
- Which accounts a bank offers differs. Credit cards of savings banks (Sparkasse), for example, are often missing. An
  [export file](BankLines.md) or the statement PDF fills the gap.
- Pending transactions are left out until they are booked.
- An account that is connected both ways keeps each payment once.

## For operators

1. Set `ENABLE_BANKING_ENABLED=true` and make sure `PUBLIC_BASE_URL` is the https address of your DocuElevate.
2. Users then bring their own access. To provide one for everybody instead, set `ENABLE_BANKING_APPLICATION_ID` and
   `ENABLE_BANKING_PRIVATE_KEY`. An application activated by linking accounts reads only the linked accounts, so for
   other people's accounts you need a contract with Enable Banking.
3. Offering this to others can need a permission. Get legal advice before you switch it on in a service for customers.
