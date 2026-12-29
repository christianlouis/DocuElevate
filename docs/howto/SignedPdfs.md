# Electronically signed PDFs

A PDF that was signed electronically, for example with Skribble, DocuSign or D-Trust, is filed exactly as it arrived.
Not one byte changes, so the signature can still be checked years later. This holds for every way in and for every storage
place, and for all levels of signatures, from simple to qualified (QES).

There is no second version. DocuElevate reads text, sender and dates from the file and keeps them next to it. Only the file
name follows your naming rules, and that does not affect the signature.

## What DocuElevate leaves out for signed files

- **Writing the title into the PDF**, adding a text layer, straightening or turning pages.
- **Splitting.** An incoming signed PDF is not checked for several letters and cannot be split by hand. In parts, the
  signature would no longer be valid. Single signed pages are not proposed for merging either.
- **An extra PDF/A copy.** Converting would break the signature. If your provider signs PDF/A files, the filed document is
  that PDF/A.
- **Making the file smaller for a storage place or a mail.** When a signed PDF is too large, Notion gets a link instead of
  parts if a link is possible. Otherwise the delivery stops and tells you the size. You can then choose a link yourself.
- **Putting the XML of an e-invoice into the PDF.** It stays a document of its own.

If a signed PDF is protected by a password, the unlocked copy has no valid signature, because unlocking changes the file. In
that case DocuElevate also keeps the protected original.

## Older documents

Documents filed before the end of December 2026 can have a filed copy whose signature is broken. The original in DocuElevate
is intact, and processing such a document again uses it. The operator can repair all older copies at once with
[`docuelevate signed-pdfs`](../CLIGuide.md#signed-pdfs--repair-older-copies-of-signed-pdfs).
