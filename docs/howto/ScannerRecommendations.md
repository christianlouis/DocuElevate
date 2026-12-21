# Which Scanner? Three Models That Work Without a PC

For the "shoebox" of paper at home, a sheet-fed scanner is the fastest way into DocuElevate: put a stack in, press one button, and each scan arrives on its own. The three models below send scans without a computer in between, either by e-mail or into a cloud folder that DocuElevate reads.

DocuElevate shows the same list in the app under **Setup → Set up a scanner** (`/setup/scanner`), section "No scanner yet?".

> **No commission.** We earn nothing from these recommendations. The links go to a public price comparison without partner or tracking codes.

## The models

Prices as of December 2026, from heise Preisvergleich.

| Model | Way to DocuElevate | Sheets and speed | Price |
|-------|--------------------|------------------|-------|
| Brother ADS-1800W | Scan to e-mail on the device: send to your DocuElevate address | 20 sheets, 30 pages per minute | [from 316 EUR](https://www.heise.de/preisvergleich/?fs=Brother+ADS-1800W) |
| Epson ES-C380W | Straight to a cloud folder (Dropbox, Google Drive, OneDrive) | 20 sheets, 30 pages per minute | [from 355 EUR](https://www.heise.de/preisvergleich/?fs=Epson+ES-C380W) |
| ScanSnap iX1600 | Straight to a cloud folder via ScanSnap Cloud (Dropbox, Google Drive, OneDrive, Box); needs ScanSnap Home on a computer once for setup | 50 sheets, 40 pages per minute | [from 444 EUR](https://www.heise.de/preisvergleich/?fs=ScanSnap+iX1600) |

## Choosing the way in

- **E-mail (Brother):** the scanner mails each scan to an address DocuElevate checks. Set the address up as described in [Email Ingestion](EmailIngestion.md), or follow the scanner guide in the app, which shows your address and the values to type into the device.
- **Cloud folder (Epson, ScanSnap):** the scanner saves into Dropbox, Google Drive or OneDrive, and DocuElevate picks the files up from there. Add that folder as a source under **Integrations**. For ScanSnap details see [Fujitsu ScanSnap Setup](SnapScanSetup.md).

### Size limit for e-mail

On the hosted DocuElevate, scans sent by e-mail pass through Postmark, which accepts at most **10 MB per mail**. A self-hosted installation uses your own mail server and the upload limit shown in the scanner guide. If large stacks break off, scan at 200 to 300 dpi in grey, split big stacks, or use a cloud folder instead.

## Updating the list

The list lives in one data file, `app/data/scanner_recommendations.json`: model, route, sheets, speed, starting price, price link and the month the prices were checked (`as_of`). Change that file to update the list; no code change is needed. Price links must point to a price comparison page and must not carry partner, affiliate or tracking parameters — `tests/test_scanner_guide.py` checks this.
