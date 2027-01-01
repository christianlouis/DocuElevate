# Documents you already have

You scan a stack of old paper and do not know which letters are in the archive already. DocuElevate recognises a
document with the same content even when the file is a different one: another scan, a photo, a page that lies on its
side, or the PDF from the mail next to the paper copy. It stops before the new document is filed or delivered and asks you.

The operator switches this on with `DUPLICATE_CHECK_ENABLED` (see the
[Configuration Guide](../ConfigurationGuide.md#ask-before-a-duplicate-is-filed)).

## What is compared

- **Details:** invoice, customer and contract numbers, the date, the amounts and the sender.
- **Text:** how many words and numbers both documents share. Reading errors of a scan are allowed for.
- **Look:** the pages as pictures, turned the right way round. Photos and drawings with almost no text are compared by
  their look alone.

A different invoice number or date speaks strongly against a duplicate. So the monthly invoices of one company, which look
the same, are not mixed up. The letters of a stack are checked one by one after the stack was split.

The result is a certainty in percent. From 80 % on DocuElevate asks. Nothing is sent to a service for this.

## Decide

The question is in **Decide now**, on the web and in the iPhone app. You see both documents next to each
other, the new one on the left and the one from the archive on the right, with the details that were compared. The arrows
turn both to the same page, and a click or tap shows a page large. In the app you switch between both there without
losing the place.

Each version has a **quality** from 0 to 100, from its resolution, sharpness, contrast and even lighting. A digital
original is better than every scan. DocuElevate recommends to keep the better version:

| Answer | What happens |
|---|---|
| **Don't file it again** | The new document goes to the trash and is delivered nowhere. You can restore it from there. |
| **Replace the old version** | The new document is filed and delivered. The old one is marked as replaced, not deleted. |
| **Keep both** | It is not a duplicate. The new document is filed like every other one. |

After a large stack, **Follow the recommendation on all cards** answers every card on the page at once.

Until you answer, the new document waits: no filing, no delivery, no letter in a matter, no deadline or payment.

## Good to know

- A file that is identical byte by byte was recognised before and still is, without a question.
- After the switch is turned on, DocuElevate first reads the documents that are in the archive already. That can
  take some hours for a large archive. Scan your stack after that.
- Without text only another copy of the same picture is found: resized, saved again, scanned or photographed once more
  from nearly the same place. Two photos of one house from different sides are two documents. Icons, logos and nearly
  empty sheets are not compared, because they look like many others.
- Mail for a Tribe is compared once it is known who it is for, and only with the documents of that person. Until they
  answer, it is not delivered to them. Mail for the whole Tribe is not compared.
- If a document belongs to a member who has no login, nobody could answer. It is filed without a question.
- A copy that was replaced at a storage such as Dropbox stays there. DocuElevate deletes nothing at a destination.
- A scan with more pages than your incomplete one: see [Missing pages and rescans](MissingPagesAndRescans.md).
