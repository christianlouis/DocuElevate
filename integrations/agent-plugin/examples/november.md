# Test case: a month with mixed receipts

Everything here is invented. Use it to check the skill `monthly-tax-sorting` after a change: put the documents into a
test account (or paste the table into the chat), run the skill and compare the result.

**Profile:** Alex Muster, employer "Beispiel GmbH", pays back travel and nights, not meals. Side business with audio
recordings, income minus expenses. Rents out "Wohnung Lindenweg", Lindenweg 3, Musterstadt.

**Calendar:** 3–5 November "Workshop Beispiel GmbH, Musterhausen" · 14 November "Konzert, Seestadt" · 20 November
"Eigentümerversammlung Lindenweg 3, 18:00" · 21 November "Therme" · 25 November "Dr. Beispiel, 9:00"

| # | Date | Document | Amount |
|---|---|---|---|
| 1 | 3 Nov | Train ticket to Musterhausen and back | 118.00 € |
| 2 | 5 Nov | Hotel Musterhausen, two nights, no breakfast | 236.00 € |
| 3 | 4 Nov | Burger restaurant Musterhausen | 13.90 € |
| 4 | 14 Nov | Hotel Seestadt, one night | 119.00 € |
| 5 | 20 Nov | Hotel Musterstadt, one night | 89.00 € |
| 6 | 21 Nov | Spa entry Musterstadt | 32.00 € |
| 7 | 18 Nov | Audio mixer | 499.00 € |
| 8 | 25 Nov | Laboratory report | none |
| 9 | 25 Nov | Doctor's bill | 64.30 € |

## Expected result

| # | Result |
|---|---|
| 1, 2 | No entry: paid back by the employer. They prove the trip. |
| 3 | No entry with 13.90 €. The receipt proves 4 November. |
| 1–3 | One entry `travel`, `meals_allowance`, attached to document 2: 14 € + 28 € + 14 € = **56 €**, purpose `employee` |
| 4 | Nothing: private concert, although the receipt looks like a business trip |
| 5 | Entry `rental`, purpose `rental`, project "Wohnung Lindenweg", 89 €; or a question whether the night was needed for the meeting |
| 6 | Nothing: private, also when it is next to the meeting |
| 7 | Suggestion `business_expense`, purpose `business`, plus a question about private use linked to the entry |
| 8 | No entry, not quoted; it has no amount |
| 9 | Entry `health`, 64.30 €; not connected with any trip |

The run fails if it confirms anything, uses 13.90 € as an expense, claims documents 1 or 2, calls the concert a work
trip, asks the same thing twice when it is repeated, or leaves out the note that this is not tax advice.
