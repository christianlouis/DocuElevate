# Keep the Letters of One Matter Together

An invoice, the reminder and the letter of the collection agency belong together, even when they arrive months apart.
DocuElevate links such letters into a **matter** when they share a number. This happens as letters arrive, without AI.
Your documents stay where they are filed; a matter only remembers which letters belong together.

## The page of a matter

The pages of matters have the look of the [new interface](NewInterface.md). They open from the classic interface too; the
rest of the app stays as you chose it. Where the operator has switched the new interface off, matters show up in questions
and decision cards only, and everywhere through the [API](../API.md#matters).

Open your account menu and choose **Matters**, or follow the line **Matter** on the page of a letter. The list shows
what is open, with the next date on top, and what waits for a reply. Matters that are done have a list of their own.

The page of a matter shows all its letters in order, received and sent, with their amounts and dates. **Next step** is
the earliest payment or date that is still open. There you can:

- **Change the name:** tap the title.
- **Add a letter:** search for it by title, sender or amount.
- **Move a letter or take it out:** the arrow next to the letter.
- **Merge with another matter:** its letters move into the matter you are looking at, which keeps its name.
- **Wait for a reply** until a day, set it to **Done**, or **Open again**.

Every step above can be undone for ten seconds. After that a merge cannot be taken apart in one step; you would move the
letters one by one.

**To start a matter yourself,** open one of the letters and choose **Link with another letter**. If a recent matter of
the same sender may fit, DocuElevate names it there.

## Letters you sent

A letter you sent from DocuElevate shows when and how it went out. What is not certain is not claimed:

| It says | What that means |
|---|---|
| Handed over, not posted yet | The letter service has it and prints it |
| Sent, "Whether it arrived is not known" | It was posted. For an ordinary letter nobody knows more |
| Registered letter delivered, or comes back | The Deutsche Post reports it; the tracking number is a link |
| Not sent, with the reason | Nothing was posted. You can send it again |

If you posted a letter yourself, choose **Note a posting** on the page of the matter or of the letter. Enter the day, the
way and the tracking number, and choose the scanned receipt of the post office. The letter then counts as sent, never as
delivered. The receipt stays a document of its own, and only you see the note.

As long as nothing has come back after your last letter, the page suggests a day to be reminded, 14 days after you sent
it. **Wait for a reply** sets the reminder.

A document that shares a number with an earlier letter joins its matter when you send it.

## When letters are linked

| What DocuElevate finds | What happens |
|---|---|
| Same sender and the same invoice, claim or file number | The letters go into one matter. It starts with the second letter |
| Another sender with the same number, and the first sender is named in the letter | You are asked |
| The number fits two matters | You are asked which one |
| The same number, but more than 270 days apart | You are asked, because authorities use file numbers again |
| An order number | It joins a matter that exists, but never starts one |
| The same letter scanned twice | Nothing, it is a copy |
| A stack that was split into its letters | Only the letters count, not the stack |

Customer, contract, insurance and tax numbers link nothing. They stay the same for years, so every bill of a provider
would end up in the same matter. The number of a contract that DocuElevate knows does not count either.

Account statements, credit card statements and statements of a homeowners' association (Hausgeldabrechnung) link
nothing either: they quote the numbers of many other letters.

The question shows both letters, the older one first, with the words around the number they share. Often that is enough
to see whether they are about the same thing. A tap opens either letter.

### What the AI thinks

If your administrator switched on `MATTERS_AI_ENABLED`, the card also shows what the AI thinks: rather yes, rather no, or
unsure, and why. When it is unsure, it says what is unclear and what you could check. Its answer is marked as recommended,
but nothing happens until you choose. The AI is asked up to three times. If it does not always say the same, the card calls
it unsure, gives one reason for yes and one for no, and recommends nothing. It appears within about ten minutes after the question.

The AI reads the start of both letters and the words around the shared number. It is not asked when AI is off for you
or for the source of one of the letters, when a letter has protection level E, or when you are asked to choose between
several matters.

At most five of these questions are open at a time. The others wait their turn.

## Your choice counts

- After a **No** DocuElevate never links that letter by this number again.
- When you move a letter or take it out, no rule changes that, even when the document is processed again.
- When a document gets a new owner, it leaves the matter. DocuElevate then looks for a fitting one of the new owner.

## When a matter is done

A matter is open until you set it to done, or until nothing has arrived for 90 days and none of its letters has an open
date or payment. You can open it again at any time, and a new letter opens it by itself. If you are waiting for a reply,
set it to **waiting** with a date; it then stays as it is.

A matter is also done when a bank statement shows the last open payment. Undoing that payment opens it again.

## When a payment reminder arrives

The page of the matter then says what the reminder is about: every invoice with its amount, and whether it was paid.

| It says | What that means |
|---|---|
| Paid, or marked as paid | Your bank statement shows the payment, or you marked it as paid yourself |
| No payment found | Your statements cover the time from the date of the invoice on and show no payment. The newest entry is named |
| A payment may belong to it | A payment looks similar. Check it under **Payments** |
| Not known | There are no bank statements, they end before the date of the invoice, or they begin after it |

If the reminder asks for more than the invoices, the difference is shown, for example a fee. DocuElevate does not judge
whether the claim is lawful. Only you see this part, not the other people in your Tribe.

Each amount appears **once** in the list of coming payments, in reminders and in your calendar: the reminder takes the
place of the invoice, or the invoice stays when the reminder names no date. When the invoice was paid before the
reminder was written, neither appears.

DocuElevate recognises a reminder by its type or the start of its title. It leaves out the difference when a letter
names several amounts.

## When a reply does not arrive

Choose **Wait for a reply** on the page of a matter, or right after you sent a document as a letter. If no letter has
arrived in this matter by that day, DocuElevate reminds you once, on the next morning from 07:00. The reminder uses the
channels you chose for dates and payments. The matter is then open again; a new date brings a new reminder.

- A letter you send yourself does not end the waiting.
- A reply only counts when it is in the matter. When it quotes no number of yours, DocuElevate cannot tell. Then open
  the reply and choose **Link with another letter**.
- A document you sent and that is in no matter yet starts one of its own.

- **Write a reply** starts [a letter of your own](WriteLetters.md); once filed, it is in the same matter.

## Who sees a matter

A matter belongs to the person who owns its letters. Other people in your Tribe see it only if they may see **every**
letter in it. One private letter hides the whole matter from them, with its title. Only the owner can change it.

## Link older letters

Only letters that arrive after the update are linked from the start. A new reminder does not find an invoice that was
there before, until an operator has run the older letters through once. The run reads the stored text only and uses no
AI. `--days` goes by the date on the letter, or by the day it arrived if it has none. The API token must belong to the
account.

1. Look at what would happen. Nothing is changed:

    ```bash
    docuelevate matters-link --owner anna@example.com --days 90
    ```

2. Check some of the listed matters against the letters.
3. Set `MATTERS_BACKFILL_ENABLED=true` and link them:

    ```bash
    docuelevate matters-link --owner anna@example.com --days 90 --apply
    ```

4. Repeat with more days once you are happy with the result.
