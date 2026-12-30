# Receipts for DATEV

If your tax adviser works with DATEV, DocuElevate can hand over your business receipts so that the adviser does not
have to type in date, amount, invoice number and supplier again. DocuElevate books nothing: accounts are left empty
and assigned by the adviser.

> **Not yet tested with DATEV.** The ZIP follows DATEV's published format, but nobody has imported one into DATEV
> Unternehmen online so far. Try it with one month first and check the result together with your adviser. If something
> does not fit, please open an issue.

## Two ways into DATEV

| Way | What arrives | You need |
|---|---|---|
| **Receipt inbox by mail** ([Receipts to tax software](ReceiptInbox.md)) with the upload mail address of DATEV Unternehmen online | the PDF only | the upload mail address of your client account, from your tax adviser |
| **DATEV ZIP** (this page) | the PDF plus its data: date, amount, currency, invoice number, supplier, VAT rate if known | DATEV's free Windows tool *Belegtransfer* with your DATEV login, or your tax adviser uploads it for you |

The mail way is automatic; the ZIP carries the data. Plain XRechnung XML files are not accepted by the upload mail;
DocuElevate turns them into PDFs on intake, so they travel either way.

## Create the ZIP

1. Open **Tax folder** for the year and person.
2. Confirm the receipts of your self-employment and set their purpose to *Self-employed* (on the document or in the
   tax folder). Only **confirmed** entries with this purpose are exported; private receipts never are.
3. Under *For DATEV* pick the whole year or one month (by document date) and click *Check what goes in*. The dry run
   shows how many receipts and which total go in, and which receipts are left out until fixed (no date, no amount,
   file missing). Invoices you wrote yourself (*Business income*) are always left out, because the ZIP only holds
   incoming invoices; hand them over with the package for the tax adviser.
4. Click *Create DATEV ZIP* and download `DATEV-Belege-2026-11.zip`. The ZIP is kept for 24 hours; you can also
   create a download link for your adviser.

## Upload into DATEV Unternehmen online

With *DATEV Belegtransfer*: sign in, choose the client, configure the folder "as XML interface" without a document
type, put the ZIP into the transfer folder **without unpacking it**, and upload. The receipts appear in *Belege
online* as incoming invoices of their month. Your adviser can also do this for you.

## What is in the ZIP

The layout is DATEV's "XML interface online", version 6.0:

- `document.xml` lists every receipt: its data file (`accountsPayableLedger`), its period (`2026-11`), the type
  *Eingangsrechnungen* and its PDF.
- Per receipt `Beleg_<date>_<id>.pdf` and `Beleg_<date>_<id>.xml` (`LedgerImport` with date, amount, currency,
  invoice number, booking text and supplier name). Texts are cut to DATEV's lengths (invoice number 36, booking
  text 60, supplier 50 characters).
- The amount is the gross amount of the tax entry. The VAT rate is filled in only when an e-invoice states net and
  tax amounts that give 0, 7 or 19 percent.
