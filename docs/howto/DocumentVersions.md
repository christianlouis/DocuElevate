# See the original and go back to an earlier version

DocuElevate never changes the file that came in. When it straightens a scan, or when you turn or crop a page, it makes a new
version. On the page of a document, open **Original and changes** to see them all.

- The **original** is always the first entry, with the time it came in.
- Below it stands every version: what was changed, when, and by whom. What DocuElevate did on its own is marked as such.
- A letter from a stack names its pages in the scan. The link to the scan shows only for people who may open it.
- A document that came with a mail names the mail, but only for people who may read all of it.
- The page of the scan lists the letters made from it, and the pages that went into none of them. You see the title of a
  letter only when you may open it.
- A letter from an earlier split of the same scan is marked as such.
- Letters from a stack and merged documents are made from the files that came in, not from the finished copies. When you
  turned a page before, it is turned in the new document as well, and the entry says so.
- **Open** and **Download** give you exactly the file of that version.

## Split a scan again

When the borders between the letters were wrong, open the scan's split page (the link in a letter leads there) and
choose **Split differently**. Move the borders and confirm.

- Until you confirm, nothing changes.
- A letter whose pages stay the same is kept. For every other letter DocuElevate makes a new document, which is
  processed, filed and delivered like any new one.
- The letters you had stay, also in your storage places, until you delete them.
- This works as long as the scan exists. The button is in the new interface.

## Time stamps of versions

When your operator has switched on [time stamps](ArrivalTimeStamps.md), every version that you change gets one of its
own, usually within a minute. The original keeps the stamp of its arrival. Together they tell the whole story: received
on this day, changed on that day, and what was changed. The date is never set back.

- **Not stamped yet** means that the service has not answered. The version is saved, and DocuElevate keeps asking.
- **Download proof** gives you a ZIP file for somebody else, with the original, the present version and their time
  stamps. [What is in it and how to check it](ArrivalTimeStamps.md#give-the-proof-to-somebody-else).
- When DocuElevate processes a document again on its own, the new version gets a stamp only if the file changed.
- A letter from a stack names the time stamp of the scan it was cut from.

## Compare two versions

Choose **Compare two versions** and pick two. You see the same page of both next to each other, on a phone one below the
other. Turn the pages with the arrows or with the arrow keys.

## Go back

1. Choose **Use this version again** next to the version you want.
2. Confirm. DocuElevate makes a new version that looks like the one you chose. The others stay in the list, so you can
   change your mind at any time.

You need to be the owner of the document or have the right to edit it.

- **Copies in your storage places** are replaced under the same name, but only where the place still holds a file from
  DocuElevate. A copy that you changed or moved there is left alone. Places that cannot replace a file, such as mail and
  Paperless, keep the old copy.
- **Title, date and sender** stay as they are. The recognized text stays too, except for
  [lines you corrected](CorrectText.md): they follow the version you chose.
- **When the document is processed again**, DocuElevate starts from the original. It turns the pages as in the version you
  went back to.
- **Electronically signed documents** stay as they are, see [Electronically signed PDFs](SignedPdfs.md).
- An original that is not a PDF, such as a photo, can be opened and downloaded, but not used again.

Documents from before this feature show their original and their present version. The operator can note them with
[`docuelevate versions`](../CLIGuide.md#versions-note-the-versions-of-older-documents); otherwise this happens by itself
with the next change. The page is available in the web app, not yet in the iPhone app.
