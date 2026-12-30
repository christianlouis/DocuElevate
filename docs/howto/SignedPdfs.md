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

## Who signed, and of what level

Signed documents carry a small signature mark in the document list, and the search page has the filter **Signed**. On the
page of the document you see who signed, when, who issued the certificate and which level the signature has. Open the box
to read what that means.

| Shown | What DocuElevate found |
|---|---|
| Qualified signature (QES) | The issuer stands on the EU trusted list, and the certificate was valid at that time. |
| Qualified seal | The same, but for an organisation instead of a person. |
| Probably a qualified signature (QES) | The issuer was qualified at the time the file states, but the certificate has expired since and no trusted time stamp proves the time. |
| Probably an advanced signature (AES) | The certificate names a person but does not count as qualified in the EU. |
| Signed through a service | The certificate names a service or an organisation. Many providers do this for simple and advanced signatures. |
| Probably a simple signature (SES) | The signer issued the certificate themselves. |
| Signed, level unclear | The trusted list could not be used, the certificate has expired and no trusted time stamp shows that it was still valid, the certificate calls itself qualified but its issuer is not on today's list (common for German signatures from before 2017), or something was added between two signatures. The box says which. |
| Extended after signing | What was signed is unchanged, but something was added to the file afterwards. Often that is only check data from the provider. DocuElevate cannot rule out that more was added. |
| Signature not valid | The file was changed or damaged after signing. The signature does not cover what the file says today. |

A signature that is not valid gets a red sign with a warning triangle and these words in the list instead of the small mark,
and the box on the page of the document is open and has a red border.

With several signatures, the mark shows the weakest one, and the box lists them all. "Probably" means what it says: a PDF
does not contain its level, only the provider's record proves it. DocuElevate does not check whether a certificate was
revoked. A mere picture of a signature is not an electronic signature and gets no mark.

Everyone who may open the document can see this. The operator reads the signatures of earlier documents with
[`docuelevate signatures`](../CLIGuide.md#signatures--read-who-signed-earlier-documents).

## Older documents

Documents filed before the end of December 2026 can have a filed copy whose signature is broken. The original in DocuElevate
is intact, and processing such a document again uses it. The operator can repair all older copies at once with
[`docuelevate signed-pdfs`](../CLIGuide.md#signed-pdfs--repair-older-copies-of-signed-pdfs).
