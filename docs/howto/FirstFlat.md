# Your First Own Flat: Contracts, Move, First Tax Return

When you live on your own for the first time, a lot arrives at once: electricity, internet, insurance, registration, and
perhaps your first tax return. DocuElevate keeps the days in mind and shows you a few things at a time. You do not have
to set up anything first.

The pages described here have the look of the [new interface](../NewInterface.md) and open from the classic interface too.
The rules are those in Germany, as of January 2027. They are no legal or tax advice.

## Plan the move

Open **What is coming up** in your account menu and choose **Your move**, or open `/move`. Enter the day you move in. The
plan has nine steps, and you see the next three, each with its last day, the reason and a button for what to do:

| Step | Last day | Why then |
|---|---|---|
| Order the internet | 4 weeks before | A technician often has to come |
| Have your post forwarded | 10 days before | [Deutsche Post](https://www.deutschepost.de/de/n/nachsendeservice/haeufige-fragen.html) needs at least five working days, and it costs money |
| Choose an electricity supplier | 1 week before | You can [only register for a day that is still to come](https://www.verbraucherzentrale.de/wissen/energie/vertraege-und-anbieterwechsel/strom-und-gas-was-ist-bei-einem-umzug-zu-tun-10915) |
| Put away the lease and the handover record | the day you move in | The record helps you to get your deposit back |
| Photograph the meters | the day you move in | You pay only for what you used yourself |
| Check liability and household insurance | the day you move in | You may still be insured through your parents |
| Register your new home | 2 weeks after | [§ 17 BMG](https://www.gesetze-im-internet.de/bmg/__17.html) |
| Tell everybody your new address | 2 weeks after | See below |
| Settle the broadcasting fee | 30 days after | [One fee per flat](https://www.rundfunkbeitrag.de/buergerinnen-und-buerger/informationen), not per person |

**Done** ticks a step off, **I don't need this** takes it away for good. When you add an internet, energy or insurance
contract, its step is ticked off by itself. Steps that are still open also stand under **What is coming up** and in
your subscribed calendar. If the day changes, choose **Change the day**: only open steps move. If you start the plan
late, steps whose day has passed get a day in the near future instead of being overdue at once.

## Tell everybody your new address

**Your move → Tell your new address** lists who writes to you: the senders of your own letters and the partners
of your running contracts, plus employer, health insurance and bank. Enter the old and the new address once. Then, for each:

- **Write a letter** prepares a letter with both addresses and the day of the move. You check it, and nothing is sent
  without you. See [Write Letters](WriteLetters.md).
- **Knows it** ticks the sender off, for example after you changed the address in an app.

Letters of other people in your Tribe are not used for this list.

## Add a contract and let DocuElevate work out the last day to cancel

DocuElevate finds contracts in your letters. What you signed online or in a shop you add yourself: **Contracts →
Add a contract**. Enter what the contract says: start, minimum term, notice period, and what happens after the minimum term.
**Fill in common values, check later** fills in what is common for this kind of contract; compare it with yours.

You see at once until when your cancellation has to **arrive**, and when the contract then ends. After saving, the day
stands under **What is coming up**, and you get a reminder four weeks before. When a contract renews, DocuElevate works out the
next day by itself. **How the day to cancel comes about** on the contract shows the terms again.

If you concluded the contract online, by phone or at your door, enter that day too. You can then usually withdraw within
14 days, and DocuElevate reminds you four days before they are over.

Before you sign, **Not signed yet? Five questions first** on the same page lists what to look at.

When you want out, press **Write a cancellation** on the contract. See [Write Letters](WriteLetters.md).

## Your own dates

**What is coming up → Add a date** is for a day that stands in no letter, such as an appointment to read the heating
meters. You get a reminder one day before.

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

The start page shows one tip at most, when it fits: for example the plan for the move when a lease arrives, or the first
tax return when a wage statement does. There is no tip while something is waiting for you there, and the next one
comes three days after the last at the earliest. **Not now** closes a tip for good, **No more tips** turns them all off. Under
**Settings** you can turn them on again. Archives with more than 500 letters get no tips.

## What is not there yet

- DocuElevate does not read the minimum term and notice period from a contract by itself; you enter them.
- Own dates are not part of `GET /api/facts` and of what AI assistants list as upcoming.
- The iPhone app counts these dates on its start page and opens the pages in the browser.
