# Prove that an original was not changed

DocuElevate can give the original of every new document a time stamp from an independent service, usually less than a
minute after it was stored. The operator switches this on
([Configuration Guide](../ConfigurationGuide.md#time-stamps-for-new-originals)).

The document page then says when the stamp was made, who issued it, and whether the EU lists that service as qualified.

## What the stamp proves

- This exact file existed at the time in the stamp.
- Not a single byte of it has changed since.

For a **qualified** time stamp, European law presumes that the date and time are correct and that the data is intact
(Article 41 of Regulation (EU) 910/2014, eIDAS). Whoever doubts it has to show the opposite.

## What it does not prove

- **Who wrote or signed the document, or that its content is true.** Only a signature says something about the person.
- **That a scan matches the paper.** A court judges the scan of a private letter freely. Keep the paper of important
  documents, such as contracts, deeds and certificates.
- **When the document arrived.** The time is that of the stamp. It lies shortly after the arrival, or later when the
  service could not be reached.
- **What happened before DocuElevate stored it.** A photo, an office file or the text of a mail is turned into a PDF on
  arrival. For these, the PDF is the stored original that gets the stamp, not the file you sent. A mail that is stored
  as a whole has [a stamp of its own](#mails).

- **Anything about the time before the stamp.** The operator can also have older documents stamped. Such a stamp says that
  the file is unchanged since that day, not since it arrived.

If the operator has not stored a stamp for a document, for example because it is older than the switch, the page shows
nothing about it.

## Signed PDFs

The original is stamped as it is. DocuElevate writes nothing into it, so existing signatures stay valid.

## The filed copy

The copy at your storage places is a different file from the original: it has a readable name, metadata and, for scans, a
text layer. If the operator also files documents as PDF/A
([Configuration Guide](../ConfigurationGuide.md#file-documents-as-pdfa)), this copy gets a time stamp of its own inside.
It proves that the copy was not changed after DocuElevate filed it. PDF programs such as Adobe Acrobat show it under
signatures. For the state on arrival, the original with its stamp counts.

## Give the proof to somebody else

Choose **Download original with time stamp** on the document page. You get one file ending in `.asics`. This is a
standard container (ASiC-S, ETSI EN 319 162-1), a ZIP file with:

- the original, unchanged,
- `META-INF/timestamp.tst`, the time stamp.

DocuElevate compares the original with the stamp while it packs the file. If the original was changed, there is no
download.

To check the container without DocuElevate, upload it to a validation service such as the
[demonstration service of the European Commission](https://ec.europa.eu/digital-building-blocks/DSS/webapp-demo/validation).
Do that only with documents that you may show to that service. To keep the document on your own computer, unpack the
container and use OpenSSL:

```bash
unzip letter.asics -d letter && cd letter
openssl ts -reply -in META-INF/timestamp.tst -token_in -text       # time and checksum in the stamp
openssl dgst -sha256 letter.pdf                                    # must be the same checksum
openssl ts -verify -data letter.pdf -in META-INF/timestamp.tst -token_in -CAfile authority.pem -partial_chain
```

`authority.pem` is the certificate of the issuing authority from the trusted list of its country.

## Check a changed version

A document that was changed in DocuElevate has several [versions](DocumentVersions.md), and every change gets a stamp of
its own. **Download proof** next to a version gives you a ZIP file with:

- the file of that version,
- `record.json`, which says how it came about: the checksum of this file, of the version it was made from and of the
  received file, the steps, and the time stamp of the original. A letter cut from a stack also names the pages, the
  checksum and the time stamp of the scan. The record contains no names,
- `record.json.tst`, the time stamp on that record.

DocuElevate compares all of it before the download. If the file or its history was changed, there is no download.

To check it on your own computer, unpack the ZIP file and use OpenSSL:

```bash
openssl ts -verify -data record.json -in record.json.tst -token_in -CAfile authority.pem -partial_chain
openssl dgst -sha256 "letter (Version 2).pdf"                      # must be "sha256" in record.json
```

The stamp proves that this version and this record existed at that time and are unchanged since. It does not prove who
made the change.

## Mails

A mail that reached DocuElevate at [its own address](InboundMail.md) and brought documents gets a time stamp as well. On
the page of each document, open **Original and changes**. If you may read the mail, you see its subject and sender there,
the time of the stamp, and **Download mail with time stamp**. The package works like the one for an original and can be
checked in the same way. The stamp is deleted together with the mail.

Attachments that DocuElevate collects from your mailbox have a stamp of their own, but the mail itself is not kept.

## How long it holds

The certificate of a time stamping service runs out after some years; for the default service that is in 2034. Before
that, a stamp has to be renewed with a newer one. DocuElevate does not do this yet.
