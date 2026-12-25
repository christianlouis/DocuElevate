# Reminders to change a standing order

The management of your building raises the monthly charge, or the city sends a new property tax notice. With a direct
debit you need not do anything. With a standing order or a transfer you have to change the amount yourself, and that is
when DocuElevate reminds you.

## When you get a reminder

Both must be known:

1. **The amount changes.** Either a letter names a new price and the day it starts, or a letter asks for the same amount
   on several days (such as the four instalments of a property tax notice) and your last payment to this payee was
   another amount.
2. **You pay by standing order or transfer.** Either you said so on the contract, or your bank named your last payment to
   this payee that way.

You get **one** message per letter, two weeks before the first day of the new amount. If the letter arrives later, the
message goes out with the next run, up to a month after that day. It names the day, the payee, the new amount and, if it
is known, the old one. It uses the channels you chose for **Reminders for dates and payments**; the push names no
details. If you get the daily mail, the change is listed there.

DocuElevate never changes anything at your bank. Check the letter, then change the standing order in your banking app.

## When you get none

- You pay by direct debit.
- DocuElevate does not know how you pay. It does not guess.
- Your last payment already had the new amount.
- You pay two different amounts to the same payee at about the same time, for example for two flats, and the payment
  text does not contain the number of the letter. Say on the contract how you pay; the message then names only the new
  amount.
- The letter is a single bill. It stays under **Deadlines** as before.

## Say how you pay

Open **Deadlines → Contracts** and choose **How you pay** at the contract. This is useful when DocuElevate does not
know the [transactions of the account](BankLines.md) you pay from. What you choose there wins over the transactions.

## Where the kind of a payment comes from

| Source | How it is known |
|---|---|
| FinTS, MT940, CAMT.053 | booking code of the bank, otherwise its booking text |
| Enable Banking | booking code, if the bank passes it on |
| CSV | the column with the kind of booking (Sparkasse, comdirect, ING, Commerzbank, N26, older DKB files); a creditor identifier means direct debit (DKB, Sparkasse) |
| Statement PDF | the booking text, if the statement prints it above the payee |

Some banks call a standing order just a transfer; the reminder is the same. Transactions that are stored already get
their kind when they are fetched or imported again.

## Privacy

The comparison follows fixed rules, without AI. Only you, the owner of the letter and of the account, get the message.
A letter with a sensitive [protection level](ProtectionLevels.md) is not named in it.

## For developers

Rules: `app/utils/payment_changes.py`, kinds of payments: `app/utils/payment_kind.py`. The task is
`send_fact_reminders`, once an hour from 07:00.
