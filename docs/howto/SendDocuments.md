# Send a Document by E-Mail or as a Link

Open a document and choose **Send by e-mail or link**. The page has everything in one place: the mail, a link you can
pass on yourself, and the way to a [printed letter](SendLetters.md). Only the owner of a document sees it, and a
document with protection level E can never be sent.

The operator switches the two parts on with
[`FEATURE_DOCUMENT_MAIL` and `FEATURE_SHARING`](../ConfigurationGuide.md).

## Send a mail

1. Enter up to 10 addresses, or pick one you wrote to before.
2. Change subject and text if you like.
3. Choose how the document goes along: as an attachment, as a link to DocuElevate, or as a link to one of your storages.
4. Choose **Send now**.

The mail goes out once. If the mail server does not confirm it, the page says so and does not try again by itself: look
into your sent folder or ask before you repeat it.

| Sender | When it is offered | Good to know |
|---|---|---|
| Your Gmail mailbox | You [connected it](EmailIngestion.md) | The mail comes from your own address |
| Your e-mail destination | It has a mail server of its own | The mail comes from the address set there |
| Mail server of the installation | The operator set `EMAIL_HOST` | Answers go to the address in your profile; at most 50 recipients a day |

Outlook and Microsoft 365 mailboxes cannot send yet, because DocuElevate is only allowed to read them.

An attachment may have up to 18 MB. For larger files the page suggests a link.

## Make a link

Choose where the link leads, how long it works (1, 7 or 30 days, or until you end it) and **Make a link**. Everybody who
has the link can open the document without signing in.

| Place | View in the browser | Password | Ends on its last day |
|---|---|---|---|
| DocuElevate | PDF and pictures | Yes | Yes |
| Dropbox | Preview of Dropbox | No | Yes |
| Google Drive | Preview of Google Drive | No | Yes |
| OneDrive | Preview of OneDrive | No | Yes |
| Nextcloud | Preview of Nextcloud | No | Yes |

A storage is offered once the document was filed there through your own destination. Where a service cannot end a link by
itself, DocuElevate does it within about 10 minutes of the last moment.

**End link** ends it at the storage too. A link also ends when you delete the document, make it private, raise it to
level E, pass its ownership on or remove the destination. If the storage does not answer, DocuElevate tries again.

If there already was a public link to the file, you get that one. DocuElevate did not make it, so it never ends it.

## If a storage refuses

- **Dropbox: permission missing.** Open your app in the Dropbox App Console, tick `sharing.write` under *Permissions*,
  submit, then connect Dropbox again in DocuElevate. See [Dropbox setup](../DropboxSetup.md).
- **This storage does not allow public links.** Company accounts and Nextcloud servers can forbid them. Use a link to
  DocuElevate instead.
