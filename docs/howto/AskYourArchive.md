# Ask your archive

Ask a question in your own words and get an answer from your documents, with a link to each one it uses.

Open **Ask a question about your documents** on the start page or below the search field, or go to `/ask`. If you do not
see it, the operator has not switched it on (`FEATURE_DOCUMENT_CHAT`, see the
[Configuration Guide](../ConfigurationGuide.md)).

## What you can ask

| Kind of question | Example |
|---|---|
| One fact | When can I cancel my car insurance? |
| A list | Which invoices over 500 euros did I get last month? |
| What is due | Which deadlines do I have in January? |
| A sum or a comparison | How much did I pay for electricity over the years? |

Name a sender, a period or an amount if you know one. DocuElevate then looks only at the documents that fit. The period
is the date of the document or, when none was recognised, the day it arrived.

A question about what is due uses the open entries of **What is coming up**, so entries you ticked off are left out. Only
your own documents count there. When nothing is noted for the period, the texts are searched instead.

When several documents fit equally well, the newer ones are read first.

For a sum or a comparison many documents are read. That can take a few minutes; the page shows how far it is, and
**Stop** ends it.

Your next question may refer to the one before, for example "And in 2025?". **New question** starts over. The page does
not keep the conversation when you leave it.

## Check the answer

The numbers in brackets and the list **Taken from** lead to the documents. An AI writes the answer, so look at the
document before you rely on an amount or a deadline. If more documents fit than were read, the page says so.

## Which documents are used

- Only documents that you may open yourself. Private documents of other members of your Tribe are not used.
- Documents up to protection level D2, because it is your own question. Documents of level E are never used
  ([Protection levels](ProtectionLevels.md)).
- No documents of somebody who objected to AI. If AI is switched off for your own account, you cannot ask questions.
- No documents in the trash and no versions that a newer scan has replaced.

Your question and the matching passages go to the AI that the operator has configured, or to your own if you stored a key
under **Account → Privacy**.
