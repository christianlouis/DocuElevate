# Choose what goes to a destination

By default every document goes to every active destination. You can change that per destination, for example to keep
health letters out of the folder your AI assistant reads.

1. Open **Integrations** and edit the destination.
2. Under **Which documents go here** choose **All except these** or **Only these**.
3. Tick the kinds of documents and save.

A small label in the list shows that a destination has a rule.

## Kinds of documents

| Kind | Recognised by |
|---|---|
| Health | Sender, title, type, tags and description, so a doctor's bill counts too |
| Invoices and receipts, Bank and credit, Contracts and policies, Salary, pension and tax, Authorities and courts, Travel and tickets, Advertising and newsletters | Document type and title |
| Documents without a clear type | None of the other kinds fits and the type is missing or says nothing, for example because AI is switched off |

A document can be of several kinds. A doctor's bill is both Health and Invoices. With **All except these**, one match
keeps it out. With **Only these**, one match lets it in.

Under **Further document types** you can add exact names such as `Invitation`. Upper and lower case do not matter,
other spellings do.

The kinds come from what the AI read and from fixed words, and both can be wrong. If something must never arrive at a
destination, also tick **Documents without a clear type**, or use **Only these**.

## Limit by protection level

**Strictest protection level that may go here** works on its own or together with the kinds above. With "Up to C",
documents of level D1, D2 and E stay out. See [Protection levels](ProtectionLevels.md).

A document **without a level** counts as D2, so "Up to D1" keeps it out. It is not sent later on its own when it gets
a level: process it again. If many of your older documents have no level yet, classify them before you rely on this.

A [webhook](OutgoingWebhook.md) always has a limit. It starts with "Up to C".

## Documents from your Tribe

**Documents from my Tribe may arrive here** decides whether a destination takes documents that reach you through your
Tribe: copies another member gives you, documents they hand over to you, and post from a shared scanner. The box appears
when you share a Tribe with others.

- A **new** destination starts without the tick. Until you set it, only your own documents arrive.
- Destinations you had before this question existed keep receiving, until you take the tick away.
- Only you can change it, a Tribe admin cannot. The admin sees whether you receive anything from the Tribe, but not
  where.
- Taking the tick away works at once, also for copies that are already waiting. Copies that arrived earlier stay.
- **Account → Where your documents are** says so for every destination that takes nothing from the Tribe.

A document that was held back is not sent later on its own. Process it again, or ask for it to be delivered again.

## What happens to a document that stays out

- The document page shows **Skipped by rule** for that destination, with the kind that matched. The delivery counts as
  done, not as failed or waiting.
- The rule is checked right before every upload. Sending the document again does not go around it. After you change
  the rule or correct the document's type, process the document again to have it delivered.
- Its [companion file](AgentCompanionFiles.md) is not written or updated there, and new overviews in `_index` leave it
  out. The [property year file](PropertyYearFile.md) in that destination may therefore list it as missing.
- People you share documents with have their own destinations and their own rules.

Files that arrived before you set the rule stay where they are. Delete them there if you want them gone. The rule
applies to your own destinations, not to destinations the operator set up for everyone.
