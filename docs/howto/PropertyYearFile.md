# Start your assistant on a property year

For a rented flat or house, a year has the same paperwork every time: property tax, insurance, the service charge
statement, bank statements, the lease. Before you (or an assistant such as Claude, ChatGPT or your tax software)
start the service charge statement or the rental part of the tax return, the property year file tells you two
things:

- every document of that property and year, listed once, and
- what is expected but missing.

DocuElevate does not calculate anything here. It makes sure the input is complete.

## Set it up

1. Add the property to your context profile (**Account → Context for agents**, `/account/context`), for example
   *Gartenweg 5*. The profile then shows a link *Year file* for each property.
2. Documents belong to the property when the [recommended structure](../FolderTemplates.md#recommended-structure)
   files them under *Immobilie Gartenweg 5*, or when a tax entry says *Rental* with *Gartenweg 5* as object.
3. A document belongs to the year it is about: the year of its tax entry, otherwise the year of its document date.
   A service charge statement for 2026 that arrives in March 2027 is listed in 2026, with a note.

## The page

`/properties/<code>/<year>` (linked from the context profile) shows:

- the documents grouped like the folders (*Grundsteuer und Abgaben*, *Bank*, *Dauerakte – Versicherungen* …),
  with date, sender, title and amount;
- the checklist of expected documents with what was found, for bank statements the missing months;
- a box *Not applicable this year* per expected document, for example when there was no service charge statement.

The default checklist per year: property tax, building insurance (in the permanent file), service charge statement,
twelve monthly bank statements and the lease (a lease signed in an earlier year counts). You can replace it with
your own list through the API (see below).

## The index file for your assistant

If a destination has [companion files](AgentCompanionFiles.md) switched on, DocuElevate also writes the year file as
Markdown into that destination:

```
<destination folder>/_index/Immobilie Gartenweg 5/2026.md
```

It is rewritten a few seconds after a document of that property and year is added, corrected (other year, other
property) or deleted, and after you change the *not applicable* marks. Point your assistant at this file: it can
open each listed document by its path and ask you for what is missing.

You can also download the same file from the page (*Download index*) or from
`GET /api/properties/<code>/years/<year>/index.md`.

### Format (version 1)

```markdown
---
format: docuelevate-property-year
version: 1
property: "Gartenweg 5"
year: 2026
generated_at: 2027-03-12T09:00:00+00:00
complete: false
documents: 14
---

# Gartenweg 5 2026

## Grundsteuer und Abgaben

| Datum | Absender | Titel | Betrag | Datei | Hinweis |
|---|---|---|---|---|---|
| 2026-02-15 | Stadt | Grundsteuerbescheid 2026 | 123.45 | /Archiv/2026/2026-02-15_Grundsteuer.pdf | |

## Fehlt

- Gebäudeversicherung (0/1)
- Kontoauszüge: Monate 11, 12
```

- `version` changes only when the layout changes in a way a reader must know about. New optional columns or
  sections keep version 1.
- Headings and column names follow your language setting; the YAML keys do not.
- *Datei* is the path in this destination, empty when the document has not been delivered there.
- Amounts use a dot as decimal separator.

## API

- `GET /api/properties` – your properties with their `code`.
- `GET /api/properties/{code}/years/{year}` – the year file as JSON (`format`, `version`, `groups`, `expected`,
  `missing`).
- `GET /api/properties/{code}/years/{year}/index.md` – the Markdown index above.
- `PUT /api/properties/{code}/years/{year}/not-applicable` – `{"keys": ["service_charge_statement"]}`.
- `GET` / `PUT /api/properties/{code}/expected` – your own checklist, e.g.
  `{"items": [{"key": "elevator", "area": "maintenance", "count": 2, "label": "Aufzugswartung"}]}`.
  `area` is a leaf of the property branch; `monthly: true` asks for one per month, `in_force: true` also counts
  earlier years. An empty list restores the default.

Only your own properties and documents are shown; another person's property code returns 404.
