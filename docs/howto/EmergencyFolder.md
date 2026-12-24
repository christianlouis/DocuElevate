# Emergency Folder for Someone You Trust

Put the documents that matter in an emergency (power of attorney, living will, insurance policies, a list of contacts)
into one folder, and name the people who may open it. They need no account. Nobody gets in behind your back: you are
told about every request and can refuse it.

You find it under **Account → Emergency folder** (`/account/emergency-folder`).

## Set it up

1. **Choose the documents.** Search for them on the page, or open a document and select **Add** in the row *Emergency
   folder*. Only the documents you add yourself are in the folder. Private documents are allowed.
2. **Name your trusted people**, up to five. Each gets a mail with a personal link. Tell them to keep it.
3. **Choose the waiting period**: 1, 3, 7, 14 or 30 days. It is 7 days until you change it. Choose it so that you would
   notice a message in that time, even on holiday.
4. **Write a note** if you like, for example who to call and where the originals are. It is stored encrypted. Do not
   write passwords into it.

## What happens in an emergency

1. The trusted person opens the link and selects **Ask for the folder**. The link shows no document.
2. You get a mail, a notification and, if you use the app, a push message. The mail has a button to refuse that works
   without signing in. The question is also on your start page.
3. A day before the folder opens you get a second mail.
4. If you did not refuse, the folder opens. The trusted person gets a second mail with the link to the documents, and
   you are told as well.
5. The folder closes again after 30 days. Until then you can close it at any time on the page.

If you refuse, the trusted person can ask again after one day, because by then it may be serious. To rule that out,
remove the person: the link then stops working at once. You can also open the folder at once instead of waiting.

## Good to know

- The waiting period starts when the mail to you has gone out. If no mail can be sent, the folder stays closed.
- If you change the waiting period, a request that is already waiting keeps its date.
- What is in the folder is checked on every visit. Documents that you delete or hand over are no longer in it.
- Documents with [protection level](ProtectionLevels.md) E are never passed on, so they cannot be in the folder.
- When a complete rescan replaces a document, the folder shows the new version.
- The audit log records requests, refusals, and every document that was opened.
- What happens to an account after a death is a legal question that this feature does not answer.

## For operators

- The emergency folder has its own switch `FEATURE_EMERGENCY_FOLDER`, which is on by default. `FEATURE_SHARING` does not
  matter for it. While the switch is off, the page and all links answer with "not found", and no folder opens.
- It needs outgoing mail (`EMAIL_HOST` and the settings next to it) and a correct `PUBLIC_BASE_URL`.
- The task `advance_emergency_folders` runs every 10 minutes. A Celery worker and beat must be running.
