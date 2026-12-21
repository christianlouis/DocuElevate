# DocuElevate Roadmap

**Last updated:** 2026-12-20

![Roadmap: three releases, eleven milestones in working order](docs/roadmap.svg)

## What DocuElevate is

DocuElevate is the **intake layer** for paper and mail. A stack of letters goes
into the scanner, or a mail arrives. DocuElevate reads it, splits it into
single documents, names them, decides whom each one is for, and files it where
that person's files already are. It is not an archive: it stands in front of
one (a cloud drive, Paperless-ngx, a second brain, an AI agent).

Three stories describe who it is for:

| Story | Who | Promise |
|---|---|---|
| **Familienpost** | A household that shares one scanner and one letterbox | Everyone's mail, read, split and filed for the right person |
| **Schuhkarton** | Tine, a self-employed photographer: good at her work, no filing system, afraid of the tax office, and her adviser is too expensive for sorting receipts | From a box of receipts to a sorted folder the adviser can use, digital or printed with separator sheets |
| **Eingangsschicht** | People who run their own archive or AI agents | One reliable intake in front of Paperless-ngx, a second brain or an agent |

Familienpost is the story on the front page. Schuhkarton was added on
2026-12-20: self-employed people are a second audience of their own, with
their own landing page (#1625) and their own milestone, `Belege und Steuer`
(epic #1624). DocuElevate is not a tax adviser and does no bookkeeping. It
prepares the structure, so that the adviser, an accounting tool or an AI
assistant can start working at once. Everything is open source (Apache-2.0).
A hosted offer sells operation, not locked features.

## How to read this roadmap

- **GitHub is the source of truth.** Issues hold scope, milestones hold
  outcomes. This file explains the order and the reasons. The tables at the end
  are generated: `python scripts/roadmap_tables.py`.
- **Releases** are outcomes, not dates. A release ships when its milestones are
  done.
- **Every open issue has exactly one status label:**

  | Label | Meaning | Who acts |
  |---|---|---|
  | `agentic-ready` | Scope, start files and acceptance are in the issue | Any agent or contributor, now |
  | `in-progress` | A branch or draft PR exists | Nobody else |
  | `blocked` | Waits for the issues named under "Depends on" | Nobody, until those close |
  | `needs-design` | A concept is missing; the first deliverable is a text, not code | Whoever is asked to write the concept |
  | `needs-decision` | A question or a hands-on step for the maintainer | Christian |

  Issues in the milestone `Später` are parked and carry no status.
- **Picking work:** take the first issue in the work queue below that is
  `agentic-ready`, then follow "Start work on an issue" in [AGENTS.md](AGENTS.md).
  Done means the [Definition of Done](AGENTS.md#definition-of-done).

## Releases

| Release | Name | It is done when | Milestones |
|---|---|---|---|
| **1.0** | Familienpost | Mail arrives safely, stacks are split, incomplete scans are noticed, and every document reaches the right person. Two family members have received their documents out of the shared history. | Kernjob, Trennung |
| **Major candidates** | named when they ship | A whole new aspect of the product is finished: one large milestone complete, with the Definition of Done met. Whichever is finished first becomes 2.0, the next one 3.0, and so on. | Belege und Steuer, Kontext für Agenten, Selbstbetrieb, SaaS |
| Minor | no names | A smaller milestone, or a part of a large one that users notice | Mitglieder an Bord, Ohne Login, Nach dem Ablegen, Mobile, Einstieg, Oberfläche |

Only 1.0 has a fixed number and name. The maintainer decided on 2026-12-20
that a major release stands for a whole new aspect that is completely done,
for example the tax groundwork for self-employed people. So there are no
fixed targets "2.0 = self-hosting" or "3.0 = hosted" any more. How version
numbers are produced is described in [MILESTONES.md](MILESTONES.md).

Release names live in `release_names.json`. A major release gets its name in
the PR before it is cut:

| Version | Name | Status |
|---|---|---|
| v0.5 | **Foundation** | Released February 2026 |
| v1.0 | **Familienpost** | Next major: Kernjob and Trennung |

## Work queue

The order below is the order of work. It follows what the maintainer set on
2026-12-20. Four things matter most to him: the family carve-out, a filing
structure that statements and tax returns can be made from, sorting unsorted
archives (as copies), and doing the groundwork for the tax adviser. Around
them: clear out what nobody uses, ship the one container, make the
agent-readable companion file the common core, then onboarding and use
without login.

### Now

| # | Issue | Why now |
|---|---|---|
| 1 | #1592 Verify that production runs in multi-user mode | Safety gate: nobody else gets a login before this is answered |
| 2 | #1510 Acceptance test on the real scanner | Hands-on, about 30 minutes; decides whether splitting and separator sheets hold |
| 3 | #1399 Detect missing pages and sort out superseded rescans | The maintainer's first wish for scan handling |
| 4 | #1145 Carve-out: review results and deliver copies | The main use case of 1.0 |
| 5 | #1566 Remove Evernote | Optional feature switches (#1636 to #1646) merged in #1650. Keep code and data until the separate review in #1647, no earlier than 2027-03-20. |
| 6 | #1539 One-container image (in progress, PR 1584), then its follow-ups | One `docker run` on a NAS, a Raspberry Pi or a small VM |
| 7 | #1599 Folder templates, #1609 Own topic folders | Needed before 1 January for year folders; both are the base of the filing tree |
| 8 | #1578 Companion file, #1579 Context profile | The base of `Kontext für Agenten` and of `Belege und Steuer`: properties and business are entries in the profile, the index is a companion file |
| 9 | #1617 Recommended filing tree | Year files and permanent files, private and business, one folder per property; after row 7 |
| 10 | #1581 Tax entry: purpose, property, share | Employment, capital, business, rental; after #1579 |
| 11 | #1610 Sort an unsorted archive as copies, #1620 Monthly receipts session | Both need a design first; the design can start now |
| 12 | #1629 Accounts list learned from filed documents | Ready now; the base for the monthly fetch checklist (#1630) and for bank lines (#1632) |
| 13 | #1649 Receipt inbox by mail (WISO Steuer-Box, Lexware) | Ready now; the mail destination exists, it gets a filter and telling file names |
| 14 | #1604 Clean up the backlog (steps 1 and 2 are read-only) | A quarter of the documents lack metadata or an embedding |
| 15 | #1580 Scoped tokens, #1585 One question model with fixed answers | The cores of the MCP server and of `Ohne Login` |
| 16 | #1147 Privacy matrix inside a Tribe, #1596 Secure destinations that use someone else's cloud account | Proof before a second person logs in |
| 17 | #1735 Prefer existing correspondents, document types and tags in AI extraction | Ready now; keeps one spelling per sender and type instead of near-duplicates |

### Next

| Issue | Note |
|---|---|
| #1621 Property year file for external tools | After #1578, #1579, #1617 and #1581 |
| #1630 Monthly fetch checklist per account, #1632 Bank lines from statement PDFs and CSV | After #1629. PDF and CSV work for every bank and card |
| #1631 Browser extension guides the monthly download, #1633 Direct bank connection | #1631 needs a design. #1633 after #1632: an account data service with your own key first (Enable Banking), FinTS second, once the product registration is back |
| #1606 Receipts matched to payments, #1618 Tax adviser package | #1606 needs a design; #1618 builds on it |
| #1622 DATEV file export for the tax adviser | Needs research first; moves forward as soon as a tax office confirms the import format |
| #1619 Print a year file as a binder | Can start any time; sections follow #1617 |
| #1394 Merge single-page scans | After #1399 |
| #1605 Destinations per document type | Rules decide what goes where |
| #1559 E-invoices: plain XML and mail with PDF plus XML | Part 1 is merged |
| #1557 Own mail address through inbound webhooks | Postmark first, because the scanner already uses it |
| #1594, #1595, #1597, #1598 Invitation page, mail, welcome, "where are my documents" | After #1592 and #1593 |
| #1541 Local AI tested (now including local OCR engines), #1540 Paperless companion guide followed word for word | Delivery to Paperless-ngx 3.6.2 is checked (#1734) |
| #1736 Rescan becomes a new version in Paperless-ngx 3 | Ready; builds on #1399 and #1734 |
| #1560 MCP server | After #1580 and #1577 |
| #1586 Answer links, #1588 The app as a chat (push with answer buttons), #1626 App for a member without a password, #1587 Daily mail | After #1585, in this order |
| #1045 Watch-folder connection tests, #1498 App crash reporting | Small and independent |
| #1527 Payment QR code, #1531 Contracts overview, #1528 Facts for filed documents | After filing |

### Later

Einstieg beyond the mail address (#1535, #1536, #1537, #1151, and the landing
page for self-employed people, #1625), the rest of Oberfläche, the whole SaaS
milestone (not started on purpose yet), and everything in Später.

## Waiting for the maintainer

These are not blocked by code. Each issue says what the question or the step
is.

<!-- generated:waiting -->
| Issue | What is waiting | Milestone | Priority |
|---|---|---|---|
| #1498 | App: crash and error reporting | Mobile | high |
| #1510 | Acceptance test on the real scanner: separator sheets, stacks, large scans | Trennung | high |
| #1513 | Restore drill: bring production back from backup once, and time it | Kernjob | high |
| #1593 | Give a login to a Tribe member who exists only as a profile | Mitglieder an Bord | high |
| #1509 | Legal for the hosted offer: terms, data processing agreement, imprint, withdrawal | SaaS | medium |
| #1512 | Before 2027-03-14: renew the iOS distribution certificate | Mobile | medium |
| #1537 | Front page and README in the "Familienpost" story | Einstieg | medium |
| #1615 | Run the lite image smoke test in CI | Selbstbetrieb | medium |
| #1733 | Get the automatic translation of new texts running again | SaaS | medium |
| #1686 | Uptime Kuma rejects every production ping (404): fix the push monitor URL | Kernjob | low |
<!-- /generated:waiting -->

## What is deliberately not built

- An own archive or document viewer beyond what filing needs. Destinations are
  the archive.
- Bookkeeping, tax advice, or paying from inside the product. A payment QR code
  for the user's own banking app is the limit.
- More native destinations. One generic outgoing webhook (#1558, parked) is the
  only planned addition.
- Android, until there is demand (decided 2026-12-19).
- Enterprise features (organisations, SAML, SCIM). The older issues are parked
  in Später, not deleted.
- Automatic escalation of AI quality levels. Only a click by the user moves a
  document one level up.
- Features only for one integration partner. The REST API with scoped tokens,
  webhooks and the MCP server are the only interfaces.

Frozen areas that get security fixes only: comments and annotations, GraphQL,
compliance templates, chat with documents and knowledge search. The review of
unused features of 2026-12-20 decides which of them are switched off by
default.

## Rules that apply to all work

- AI is on by default and every account, source and Tribe can switch it off.
  Where AI is off, nothing breaks.
- The Tribe is the unit of separation. Tribes never see each other's data,
  settings, keys or sources. Inside a Tribe the owner decides what is private;
  an admin cannot override that.
- A bulk run that costs AI calls starts with a slice, is checked on samples
  against a stronger model, and only then scales.
- Merged does not mean live. Production follows the image bump in the cluster
  repository.

## Milestones and their issues

Generated from GitHub. Status and priority are the labels on the issue.

<!-- generated:milestones -->
### Kernjob

Open: 4 in progress, 1 ready, 1 blocked, 2 needs decision.

| Issue | What | Status | Priority |
|---|---|---|---|
| #880 | Extraction evaluation harness (datasets + metrics + regressions) | in progress | high |
| #1604 | Clean up the backlog: documents without metadata, with the placeholder date, without embedding | in progress | high |
| #1703 | Files stored as PDF that are really XML, base64 text or ZIP | in progress | medium |
| #1709 | Use a user's own metadata corrections as examples for later documents from the same sender | in progress | medium |
| #1735 | Prefer the user's existing correspondents, document types and tags in AI extraction | ready | high |
| #1647 | Remove comments, annotations and saved searches after three months switched off | blocked | low |
| #1513 | Restore drill: bring production back from backup once, and time it | needs decision | high |
| #1686 | Uptime Kuma rejects every production ping (404): fix the push monitor URL | needs decision | low |

### Trennung

Epic: #1142. Open: 1 in progress, 1 needs decision, 1 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1147 | Owner-controlled document privacy inside a strictly isolated Tribe | in progress | high |
| #1510 | Acceptance test on the real scanner: separator sheets, stacks, large scans | needs decision | high |
| #1555 | AI key per person: training opt-in only for the owner's own documents | needs concept | medium |

### Selbstbetrieb

Epic: #1538. Open: 1 in progress, 6 ready, 1 blocked, 1 needs decision, 3 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1723 | Shorten the first-run wizard to four steps at home | in progress | high |
| #1540 | Paperless-ngx companion: preset and guide for DocuElevate in front of Paperless | ready | high |
| #1613 | Make database migrations work on SQLite for lite upgrades | ready | high |
| #1747 | Restore missing creation times in the audit log and 27 other tables | ready | high |
| #1541 | Local AI: test Ollama models on the evaluation sets and document what works | ready | medium |
| #1729 | Keep the Dropbox app secret on the server during sign-in | ready | medium |
| #1736 | Deliver a complete rescan to Paperless-ngx 3 as a new version of the old document | ready | medium |
| #1542 | Self-hosting page: quick start, what you get, how it compares | blocked | medium |
| #1615 | Run the lite image smoke test in CI | needs decision | medium |
| #1663 | Verify a common recovery point for PostgreSQL and document storage | needs concept | high |
| #1664 | Define a volume-only restore into an isolated test namespace | needs concept | high |
| #1134 | Make a fresh Docker install complete, guided, and multi-user safe | needs concept | medium |

### Kontext für Agenten

Epic: #1583. Open: 2 ready, 4 blocked, 1 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1577 | Protection levels in the data model: the limit for agents, companion files and MCP | ready | high |
| #1605 | Destinations per document type: keep a class of documents out of a destination | ready | high |
| #1578 | Agent-readable companion file: Markdown with YAML header next to every PDF, plus a monthly index | blocked | high |
| #1560 | MCP server and second-brain inbox: the corpus searchable for agents, action notes and condensed notes | blocked | medium |
| #1563 | Tax during the year: report missing receipts and let agents ask the user through MCP | blocked | medium |
| #1582 | Agent plugin outside the app code: context onboarding and monthly tax sorting | blocked | medium |
| #1564 | Projects as a third axis: assignment, learning, extra project destinations, guests through shared storage | needs concept | medium |

### Belege und Steuer

Epic: #1624. Open: 2 ready, 3 blocked, 2 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1630 | Monthly fetch checklist: per account, where to go and what to download | ready | high |
| #1632 | Read bank lines from statement PDFs and CSV exports | ready | medium |
| #1618 | Give solo self-employed users a tax adviser package with receipts matched to bank statements and a list of missing receipts | blocked | medium |
| #1622 | DATEV file export: hand a year's business receipts with their structure to the tax adviser | blocked | medium |
| #1633 | Connect a bank account directly: an account data service with your own key first, FinTS second | blocked | medium |
| #1606 | Shoebox to tax adviser: bank statements as a source and matching receipts to payments | needs concept | medium |
| #1631 | Browser extension: guide the monthly statement download and upload the file automatically | needs concept | medium |

### Mitglieder an Bord

Epic: #1603. Open: 6 ready, 1 needs decision, 2 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1594 | Keep the Tribe invitation through sign-in with a public invitation page | ready | high |
| #1597 | Show invited members a three-card welcome instead of the eight-step setup wizard | ready | high |
| #1595 | Welcome mails for invited members: explain DocuElevate, get the app, sign in with one tap | ready | medium |
| #1598 | Tell every user in plain words where their documents are stored | ready | medium |
| #1600 | Check the folder structure when a destination is created and suggest a template | ready | medium |
| #1601 | Warn in December when a destination still writes into a fixed year folder | ready | low |
| #1593 | Give a login to a Tribe member who exists only as a profile | needs decision | high |
| #1607 | Ask new users where their documents are and how they want to file, then set things up from the answers | needs concept | medium |
| #1611 | Run the onboarding interview as a voice conversation through the user's own assistant | needs concept | low |

### Ohne Login

Epic: #1591. Open: 2 ready, 4 blocked.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1586 | Answer a single open question from a link without signing in | ready | high |
| #1626 | Let a Tribe admin connect the app for a member without a password | ready | medium |
| #1587 | Send one daily mail with all open questions and answer links | blocked | high |
| #1588 | Use the app as a chat: push, answer buttons and a "Needs you" conversation | blocked | high |
| #1635 | Bring unanswered questions back on a schedule (Wiedervorlage) instead of acting automatically | blocked | medium |
| #1589 | Answer questions from webhooks, API tokens and the calendar feed | blocked | low |

### Mobile

Epic: #1492. Open: 1 in progress, 2 needs decision.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1520 | App: use a phone folder (Downloads, Files) as a source and sort what is in it | in progress | medium |
| #1498 | App: crash and error reporting | needs decision | high |
| #1512 | Before 2027-03-14: renew the iOS distribution certificate | needs decision | medium |

### Einstieg

Epic: #1532. Open: 3 ready, 1 blocked, 1 needs decision, 3 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1557 | Own mail address without a mail server: inbound webhooks (Postmark first, then SES, Cloudflare, SendGrid, Mailgun) | ready | high |
| #1535 | Publish one measured quality figure on an open test set | ready | medium |
| #1722 | Fix the narrow documents table and the German-only upload queue | ready | medium |
| #1634 | Copy every mail to the shops intake address on to the user's own mailbox, forwarded by the Cloudflare Email Worker | blocked | medium |
| #1537 | Front page and README in the "Familienpost" story | needs decision | medium |
| #1151 | Turn the setup wizard into a complete fresh-install onboarding journey | needs concept | high |
| #1536 | Mailbox receipts: connect Gmail or Outlook with one click and collect invoices | needs concept | medium |
| #1625 | Give self-employed people their own landing page and story | needs concept | medium |

### SaaS

Epic: #1501. Open: 3 ready, 3 blocked, 2 needs decision, 3 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1503 | Subscription belongs to the Tribe: seats and document limits counted per Tribe | ready | high |
| #1504 | Trial: 30 days per Tribe with reminders and a defined end | ready | medium |
| #1506 | Usage and AI cost per Tribe: meter it, show it to the operator and the Tribe admin | ready | medium |
| #1298 | Hosted SaaS MVP release readiness and launch notes | blocked | medium |
| #1507 | Self-serve start: sign up, name your Tribe, trial runs, first document in ten minutes | blocked | medium |
| #1508 | Stripe go-live: EUR prices with VAT, test-mode run, webhook checks | blocked | medium |
| #1509 | Legal for the hosted offer: terms, data processing agreement, imprint, withdrawal | needs decision | medium |
| #1733 | Get the automatic translation of new texts running again | needs decision | medium |
| #1146 | Tribe tenancy and delegated routing administration | needs concept | high |
| #1431 | Tribe-level AI settings: opt-out default, source scope, Tribe source AI policy, Tribe keys | needs concept | high |
| #1442 | White-label branding per instance and per Tribe (logo, name, colours, font) | needs concept | low |

### Später

Epic: #1761, #866, #865, #864, #863. Open: 2 ready, 12 blocked, 11 needs concept, 14 parked.

#199, #200, #478, #863, #864, #865, #866, #871, #882, #883, #884, #902, #1040, #1050, #1053, #1063, #1066, #1067, #1072, #1078, #1079, #1087, #1090, #1091, #1171, #1297, #1543, #1544, #1558, #1710, #1737, #1748, #1749, #1750, #1751, #1752, #1753, #1754, #1756, #1757, #1758, #1759, #1760, #1761
<!-- /generated:milestones -->

## Already done

- **Kernjob:** processing and delivery status are separate; destinations are
  paused and retried when they fail; bulk redelivery; free-space guard; repair
  of unreadable PDFs; backups verified by restore; junk clean-up.
- **Trennung:** stack scans are split by content and by QR separator sheets;
  sheets per person and for the whole Tribe; Tribe inbox; routing learned from
  customer and contract numbers; recipient profiles and the carve-out dry run;
  handing a document to another member.
- **Arbeitslisten** (milestone closed 2026-12-19): start page tiles lead to
  lists where failed, undelivered and unclear documents are fixed.
- **Mobile:** "Needs you" tab with actions, metadata correction and push.
- **Nach dem Ablegen:** document facts, "Coming up" list, reminders, calendar
  feed, tax relevance, tax folder with export, e-invoice data from PDFs.
- **Oberfläche:** slim navigation, start page, account area, admin area,
  themes.
- **Einstieg and Selbstbetrieb:** scanner set-up guide, public demo,
  Paperless-ngx companion.
- **SaaS:** plans per Tribe in EUR, Tribe isolation proven over every route,
  AI settings and keys per Tribe.

## How to contribute

Read [AGENTS.md](AGENTS.md) (it applies to people as well as to coding agents)
and [CONTRIBUTING.md](CONTRIBUTING.md). New ideas go into an issue with the
task template; they start as `needs-design` unless scope and acceptance are
already clear.
