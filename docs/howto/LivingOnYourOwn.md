# Living on Your Own: Contracts, Dates, First Tax Return

Whoever lives alone for the first time is suddenly the one who keeps an eye on contracts, dates and taxes. DocuElevate
does that and shows you a few things at a time. You do not have to set up anything first.

The pages described here have the look of the [new interface](../NewInterface.md) and open from the classic interface too.
The rules are those in Germany, as of January 2027. They are no legal or tax advice.

## Add a contract and let DocuElevate work out the last day to cancel

DocuElevate finds contracts in your letters. What you signed online or in a shop you add yourself: **Contracts →
Add a contract**. Enter what the contract says: start, minimum term, notice period, and what happens after the minimum term.
**Fill in common values, check later** fills in what is common for this kind of contract; compare it with yours.

You see at once until when your cancellation has to **arrive**, and when the contract then ends. After saving, the day
stands under **What is coming up**, and you get a reminder four weeks before. When a contract renews, DocuElevate works out the
next day by itself. **How the day to cancel comes about** on the contract shows the terms again.

If you concluded the contract online, by phone or at your door, enter that day too. You can then usually withdraw within
14 days, and DocuElevate reminds you four days before they are over.

When the contract came out of a letter, **Read it from the contract** lets the AI look up these details, if whoever runs
DocuElevate switched that on (`LETTER_DETAILS_AI_ENABLED`). You see each detail with the sentence it stands in. **Fill the
empty fields** takes them over and never changes what you entered yourself.

Before you sign, **Not signed yet? Five questions first** on the same page lists what to look at.

When you want out, press **Write a cancellation** on the contract. See [Write Letters](WriteLetters.md).

## When something gets more expensive

If a letter announces a new price, **What the new price means** stands on it. The page shows the old and the new price, the
difference in a year, and the last day to react if the letter names one. If it names none, the page says so and explains
the rule for this kind of contract. From there you write the cancellation or note the new price in the contract.

## Check the utility statement

On the yearly statement from your landlord, press **Check this statement**. The page goes through four steps:

1. **Did it come in time?** The landlord has twelve months after the end of the period.
2. **Do the items fit?** **Read the items and compare** lets the AI read the amounts, if that is switched on, and puts them
   next to those of the year before. Items that usually are no utility costs are marked. Amounts that do not stand in the
   letter are left out.
3. **Look at the receipts.** **Ask for the receipts** writes the letter to the landlord.
4. **Object.** You see until when, and can have yourself reminded.

Steps 1, 3 and 4 work without AI. The rules are in [§ 556 BGB](https://www.gesetze-im-internet.de/bgb/__556.html).

## Important papers

**Account menu → Important papers** gathers your lease, insurance policies, tax ID, social security number, certificates and
identity papers from the letters you have. Nothing is copied, and no AI is used. Papers of other people in your Tribe do not
appear. **What could still be missing?** tells you how to get the rest.

## Something is broken

**Important papers → Something is broken** finds the receipt and shows until when the shop is responsible. The same is on
every receipt under **Is it broken?**. **Write to the shop** starts a letter with the receipt behind it; you only describe what is
broken. Nothing is sent before you say so.

## Your own dates

**What is coming up → Add a date** is for a day that stands in no letter, such as an appointment at the
registration office. You get a reminder one day before.

## Your first tax return

Open **Tax → Doing it yourself for the first time?** or `/tax/first`. Four steps:

1. **How long do you have?** The last day if you hand in voluntarily, and if you have to. **Remind me** sends a reminder 30
   days before. Who has to is in [§ 46 EStG](https://www.gesetze-im-internet.de/estg/__46.html).
2. **What do you have already?** The papers of the year by group, counted from your letters.
3. **Do your work expenses count?** A rough calculation from your way to work, days at home and other expenses, compared
   with the flat rate everybody gets. What you enter is not stored.
4. **How do you hand it in?** The way through ELSTER, the free website of the tax offices.

The amounts come from `RATES` in `app/services/first_tax.py`, which also names their sources. For a year without amounts,
the page says so and calculates nothing.

## Tips

The start page shows one tip at most, when it fits: for example when you can soon cancel a contract, or the first
tax return when a wage statement arrives. There is no tip while something is waiting for you there, and the next one
comes three days after the last at the earliest. **Not now** closes a tip for good, **No more tips** turns them all off. Under
**Settings** you can turn them on again. Archives with more than 500 letters get no tips.

## What is not there yet

- DocuElevate never reads contract terms by itself, only when you press the button.
- A letter with several new prices at once gets no explanation.
- Own dates are not part of `GET /api/facts` and of what AI assistants list as upcoming.
- The iPhone app shows **What is coming up** and **Contracts** as own screens below the start page, and ticks dates off.
  Adding and changing opens the web page.
