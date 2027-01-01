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
  documents, such as contracts, deeds and certificates. DocuElevate does not tell you yet which paper that is
  ([issue 1950](https://github.com/christianlouis/DocuElevate/issues/1950)).
- **When the document arrived.** The time is that of the stamp. It lies shortly after the arrival, or later when the
  service could not be reached.
- **What happened before DocuElevate stored it**, for example on the way through a mail program.
- **Anything about the time before the stamp.** The operator can also have older documents stamped. Such a stamp says that
  the file is unchanged since that day, not since it arrived.

If the operator has not stored a stamp for a document, for example because it is older than the switch, the page shows
nothing about it.

## Photos, Office files and texts

DocuElevate turns a photo, an Office file, a text or an invoice in XML into a PDF. The file exactly as it was sent is kept
as well and has a time stamp of its own. How you get it depends on the way it came:

| The file came | Where it is under **Original and changes** |
|---|---|
| by upload, watch folder, scan app, WebDAV, SFTP or the intake API | The line "Made into a PDF from the file that was sent". The link gives you the file, **Download this file with time stamp** gives you both as one `.asics` file. The PDF has a second stamp |
| with a mail, or in a bulk upload | It is the **original** itself |

The proof package holds it in both cases. When the document is deleted for good, the sent file goes with it.

- Files that were uploaded before January 2027 were kept as a PDF only. Nothing can bring the sent file back.
- When a mail holds a PDF and the matching invoice in XML, DocuElevate puts the XML into the PDF, and that file is the
  original. The mail as it came has both, if it is [kept](#mails).

## Signed PDFs

The original is stamped as it is. DocuElevate writes nothing into it, so existing signatures stay valid.

## The filed copy

The copy at your storage places is a different file from the original: it has a readable name, metadata and, for scans, a
text layer. If the operator also files documents as PDF/A
([Configuration Guide](../ConfigurationGuide.md#file-documents-as-pdfa)), this copy gets a time stamp of its own inside.
It proves that the copy was not changed after DocuElevate filed it. PDF programs such as Adobe Acrobat show it under
signatures. For the state on arrival, the original with its stamp counts.

## Give the proof to somebody else

Open **Original and changes** on the document page and choose **Download proof**. You get one ZIP file that somebody
without DocuElevate can check:

| In the package | What it is |
|---|---|
| `proof.pdf` | A page to read: what was changed and when, what the time stamps prove and what they do not |
| `files/` | The file as received (`received.pdf`) and the present version (`version-2.pdf`). For a photo or an Office file that became a PDF also the file as it was sent (`sent.jpg`) |
| `stamps/` | The answers of the time stamping service. A changed version has a record (`version-2.json`) with a stamp on it |
| `certificates.pem` | The certificates that came with the stamps |
| `check.txt` | The commands to check every stamp, ready to copy |
| `versions.json` | The same history for programs, without names |
| `SHA256SUMS` | The checksums of all files in the package |

Before you download you can choose more:

- **Add all versions**, when there are others than the received and the present one.
- **Add the whole scan**, for a letter that was cut from a stack. The scan also shows the other letters in it, so it only
  goes along when you ask for it and may see it yourself. Without it, the package names the checksum of the scan, the
  pages, and its time stamp. For a document that was put together from others, you can add those in the same way.

DocuElevate checks every file, its history and its stamps while it packs them. If something is not what was noted, there
is no package, and the message names what has changed. The names of people who changed something stand in `proof.pdf`
only. They come from DocuElevate and are not covered by a stamp.

## Check it

Unpack the ZIP file and copy the commands from `check.txt`. They need OpenSSL 1.1.1 or newer:

```bash
sha256sum -c SHA256SUMS
openssl ts -verify -data files/received.pdf -in stamps/received.tst -token_in -CAfile certificates.pem -partial_chain
openssl ts -reply -in stamps/received.tst -token_in -text          # shows the time
openssl ts -verify -data stamps/version-2.json -in stamps/version-2.json.tst -token_in -CAfile certificates.pem -partial_chain
openssl dgst -sha256 files/version-2.pdf                           # must be "sha256" in stamps/version-2.json
```

`Verification: OK` means that the file and the stamp belong together. Whether the issuer is a recognised service shows
the comparison of the certificates with the
[trusted lists of the European Union](https://eidas.ec.europa.eu/efda/trust-services/browse/eidas/tls). `check.txt` lists
their fingerprints.

Without a command line, the
[demonstration service of the European Commission](https://ec.europa.eu/digital-building-blocks/DSS/webapp-demo/validation)
checks a stamp: the `.tst` file is the signed file, the file it belongs to is the original file. Do that only with
documents that you may show to that service.

The original of a deleted stack that stays as proof has no page any more. In the trash you get it as one `.asics` file, a
standard container (ASiC-S, ETSI EN 319 162-1) with the file and `META-INF/timestamp.tst`.

## Mails

A mail that reached DocuElevate at [its own address](InboundMail.md) and brought documents gets a time stamp as well. On
the page of each document, open **Original and changes**. If you may read the mail, you see its subject and sender there,
the time of the stamp, and **Download mail with time stamp**. You get an `.asics` file, a ZIP file with the mail and
`META-INF/timestamp.tst`, which can be checked with the same commands. The stamp is deleted together with the mail.

Attachments that DocuElevate collects from your own mailbox have a stamp of their own. The mail itself is only kept, and
stamped, if you [switch that on](EmailIngestion.md#keep-whole-mails).

## How long it holds

The certificate of a time stamping service runs out after some years; for the default service that is in 2034. Before
that, a newer time stamp has to confirm the old one. The operator can have DocuElevate do this automatically
([Configuration Guide](../ConfigurationGuide.md#renewing-time-stamps)). If that is not done in time, the old stamp proves
nothing any more.

The document page then also says when the stamp was renewed. The time of the first stamp stays the one that counts. What
you download changes a little:

- An `.asics` file holds `META-INF/evidencerecord.ers` instead of `META-INF/timestamp.tst`. This is an evidence record after
  RFC 4998 with the first stamp and all later ones.
- The proof package also holds `received.ers` (the same record), `received.renewed.tst` (the old stamp together with the
  list of revoked certificates of its day) and `renewal-1.tst` (the newer stamp).

One newer stamp covers many old ones. That is why `check.txt` then has a second part: a few lines calculate the way from
the old stamp to the checksum in the newer one. They need `openssl` and `perl`, which Linux and macOS bring along. The
numbers in between are checksums and say nothing about other documents.

Two things are not renewed:

- **The stamp inside a filed PDF/A copy.** That would change the file. The original with its stamp is what counts.
- **The checksum method itself.** Should SHA-256 ever become weak, every file has to be read again and stamped with a
  stronger method. Nothing suggests that today.
