# Find the paper again

Some letters stay in a folder after the scan. Give such a paper a number, write it on the sheet, and the search leads you
from the sheet to the letter and from the letter to the folder.

## Give a paper a number

1. Open the letter and choose **Give it a number** (on the classic page too).
2. Type where the paper is, for example "Tax folder 2026". Places you used before are suggested.
3. Write the number that appears on the sheet.

The number is given when you ask for it, not for every upload, so the numbers in your folders have no gaps that
you would have to look for. If a paper has a number already, type it in; counting goes on after it.

Only people who may edit the letter can give, change or remove its number.

## Find it

Type the number into the search: `143`, `#143` or `No. 143`. The first hit is the paper with its place.

## Who counts together

- A **Tribe** has one row of numbers. Everybody in it puts paper into the same folders, so no number is there twice. This
  includes the personal letters of somebody who is in exactly one Tribe. Only people who may see a letter find its number.
- Somebody in no Tribe, or in several, has their own row for personal letters.
- Another Tribe can have the same number. It never learns about yours.

A number is never given a second time, not even after it was removed or the letter was deleted, because it may still be
written on a sheet. If you scan a letter again and the new scan replaces the old one, the number moves to the new scan. If
you hand a letter over to somebody with other folders, the number is removed.

## Paperless-ngx

If the letter is delivered to Paperless-ngx, the number becomes its archive serial number there, also when you give it
after the delivery. DocuElevate never replaces a number that was set in Paperless-ngx itself. If the number is in use
there, the letter is delivered without it and its page says so.

## Does the paper have to be kept?

The operator can switch on a hint with `PAPER_KEEP_HINT_ENABLED` (see the
[Configuration Guide](../ConfigurationGuide.md#hint-whether-paper-has-to-be-kept)). It is **off** by default, and the table
below should be checked before it is switched on.

The hint names only what has to be kept, with the reason and the source. It never tells you that a paper may go:

- **Keep the paper:** certificates, contracts, deeds, wills and the like, whatever their age.
- **Keep the paper at least until ...:** counted from the end of the year on the letter.
- **Not known:** everything else, also when the last day of a rule is over. When in doubt, keep it.

If several rules fit, the strictest one counts. The hint uses what was recognised, no AI, and never changes or deletes a
document. It is no legal advice, and a scan does not replace an original. The rules are those of Germany.

| Rule | Papers | Keep | Reason | Source |
|---|---|---|---|---|
| `civil_status` | Birth, marriage and death certificates, divorce rulings | for good | Civil status certificates prove who you are. Offices want to see the original. | [§ 54 PStG](https://www.gesetze-im-internet.de/pstg/__54.html) |
| `will` | Wills, contracts of inheritance | for good | A handwritten will only counts as the original. | [§ 2247 BGB](https://www.gesetze-im-internet.de/bgb/__2247.html) |
| `directive` | Advance directives (Patientenverfügung) | for good | An advance directive has to be at hand in the original when it is needed. | [Verbraucherzentrale, Aufbewahrungspflichten (23.10.2025)](https://www.verbraucherzentrale.de/wissen/digitale-welt/datenschutz/aufbewahrungspflichten-welche-unterlagen-muss-ich-wie-lange-behalten-84296) |
| `inheritance` | Certificates of inheritance (Erbschein) | for good | A certificate of inheritance proves who the heir is. | [Verbraucherzentrale, Aufbewahrungspflichten (23.10.2025)](https://www.verbraucherzentrale.de/wissen/digitale-welt/datenschutz/aufbewahrungspflichten-welche-unterlagen-muss-ich-wie-lange-behalten-84296) |
| `deed` | Notarial deeds, land register, land charges | for good | Only the official copy of a notarial deed stands in for the original at the notary. | [§ 47 BeurkG](https://www.gesetze-im-internet.de/beurkg/__47.html) |
| `court` | Judgments and enforcement orders | for good | Claims from a judgment or an enforcement order last for 30 years. | [§ 197 BGB](https://www.gesetze-im-internet.de/bgb/__197.html) |
| `vehicle` | Vehicle registration certificates | for good | The vehicle registration certificate has to be shown when the vehicle changes hands. | [§ 15 FZV](https://www.gesetze-im-internet.de/fzv_2023/BJNR0C70B0023.html) |
| `identity` | Passports, identity cards, social insurance cards | for good | Identity documents only count as the original. | [Verbraucherzentrale, Aufbewahrungspflichten (23.10.2025)](https://www.verbraucherzentrale.de/wissen/digitale-welt/datenschutz/aufbewahrungspflichten-welche-unterlagen-muss-ich-wie-lange-behalten-84296) |
| `security` | Savings books, securities, life insurance policies | for good | With a savings book or a security, the paper itself can be needed to get the money. | [§ 808 BGB](https://www.gesetze-im-internet.de/bgb/__808.html) |
| `certificate` | Diplomas, references, school reports and every other certificate (Urkunde, Zeugnis) | for good | Certificates and diplomas are often asked for in the original, even after many years. | [Verbraucherzentrale, Aufbewahrungspflichten (23.10.2025)](https://www.verbraucherzentrale.de/wissen/digitale-welt/datenschutz/aufbewahrungspflichten-welche-unterlagen-muss-ich-wie-lange-behalten-84296) |
| `pension` | Wage tax statements, social insurance reports, pension notices | for good | It can prove times that count for your pension. | [Verbraucherzentrale, Aufbewahrungspflichten (23.10.2025)](https://www.verbraucherzentrale.de/wissen/digitale-welt/datenschutz/aufbewahrungspflichten-welche-unterlagen-muss-ich-wie-lange-behalten-84296) |
| `tax_assessment` | Tax assessments | for good | Tax assessments can matter for a long time, for example for applications. | [Verbraucherzentrale, Aufbewahrungspflichten (23.10.2025)](https://www.verbraucherzentrale.de/wissen/digitale-welt/datenschutz/aufbewahrungspflichten-welche-unterlagen-muss-ich-wie-lange-behalten-84296) |
| `contract` | Contracts, agreements, guarantees, powers of attorney | for good | A signed contract is the strongest proof as the original. | [§ 416 ZPO](https://www.gesetze-im-internet.de/zpo/__416.html) |
| `accounts` | Annual accounts, balance sheets, cash books and other books of a business | 10 years | Annual accounts and books of a business have to be kept for ten years, counted from the end of the year. | [§ 147 AO](https://www.gesetze-im-internet.de/ao_1977/__147.html) |
| `business` | Documents with a tax entry for your own business | 8 years | Business receipts have to be kept for eight years, counted from the end of the year. | [§ 147 AO](https://www.gesetze-im-internet.de/ao_1977/__147.html) |
| `tax` | Documents with any other tax entry | 4 years | It belongs to a tax return. The advice is to keep such receipts for four years. | [Verbraucherzentrale, Aufbewahrungspflichten (23.10.2025)](https://www.verbraucherzentrale.de/wissen/digitale-welt/datenschutz/aufbewahrungspflichten-welche-unterlagen-muss-ich-wie-lange-behalten-84296) |
| `bank` | Bank statements | 3 years | A bank statement proves payments until claims expire after three years. | [Verbraucherzentrale, Aufbewahrungspflichten (23.10.2025)](https://www.verbraucherzentrale.de/wissen/digitale-welt/datenschutz/aufbewahrungspflichten-welche-unterlagen-muss-ich-wie-lange-behalten-84296) |
| `craftsman` | Invoices of craftspeople | 2 years | Invoices for work on a building or land have to be kept for two years, also by private persons. | [§ 14b UStG](https://www.gesetze-im-internet.de/ustg_1980/__14b.html) |
| `purchase` | Receipts and guarantee cards | 2 years | The receipt helps you if something breaks within two years. | [Verbraucherzentrale, Aufbewahrungspflichten (23.10.2025)](https://www.verbraucherzentrale.de/wissen/digitale-welt/datenschutz/aufbewahrungspflichten-welche-unterlagen-muss-ich-wie-lange-behalten-84296) |

The laws and the page of the Verbraucherzentrale were read on 2027-01-01. The table in the code is `RULES` in
`app/utils/paper_keep.py`; a test compares both.
