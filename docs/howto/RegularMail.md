# Regular Mail That Does Not Arrive

Some letters come every month, every quarter or every year: a bill, the annual statement of the property manager, the
certificate for your tax return. When one of them is missing, you usually notice only when you need it. DocuElevate asks
you about it.

## The question

Under **What is coming up** you see **Is this mail still coming?** with the last letter, its sender and its date. If you
get the daily mail, it names the letter once. There is no push.

| Answer | What happens |
|---|---|
| **Still coming** | DocuElevate asks once more after a month if the letter is still missing, and then not again |
| **Not this time** | Quiet, until a letter of this kind comes again and a later one is missing |
| **No longer coming** | DocuElevate never asks about this mail again |

Each answer can be taken back with **Undo**. Mail that you ended stands at the bottom of the page under **Regular mail
that no longer comes**; **Watch again** takes that back.

When the letter is filed, the question goes away by itself with the next check, once a night.

## When DocuElevate asks

The date on the letters counts, not the day you scanned them.

| Rhythm | Letters it takes | Asks after the expected day |
|---|---|---|
| every month | 4 | 21 days |
| every three months | 4 | 30 days |
| every year | 3; 2 for well-known kinds such as wage tax certificates, insurance bills, running costs, property tax | 60 days |

Some days earlier or later are fine, and one letter that was skipped in the past is fine too.

## When it stays silent

- You have not filed anything newer. Then the letter probably lies in the pile that you have not scanned yet.
- The same sender wrote something else around that day, or a letter of the same kind came from a very similar sender.
- You filed a termination, or all contracts with this sender have [ended](../UserGuide.md).
- The expected day is long past, for example after you imported an old archive.
- It is a bank statement, an offer, an invitation, a ticket, or terms and conditions.

A question can be wrong, for example when a contract ended without a letter. That is why it is a question and not an
alarm. It also cannot find every missing letter: when the dates of a series vary a lot, DocuElevate says nothing.

## Privacy

Fixed rules compare dates and senders, without AI. Only your own documents count. Nobody else sees the question, not even
the admin of your Tribe, and documents that others share with you never cause one. The daily mail does not name letters
that are private or have a sensitive [protection level](ProtectionLevels.md).

## For developers

Rules: `app/utils/regular_rules.py`. Daily check and answers: `app/services/regular_mail.py`, table
`regular_mail_hints`. The task is `find_missing_mail`, every night at 03:25 UTC. The switch is
`FEATURE_TAX_AND_DEADLINES`, the same as for the page.
