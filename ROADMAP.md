# DocuElevate Roadmap

**Last updated:** 2026-12-21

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
archives (as copies), and doing the groundwork for the tax adviser. The first
three are built; what remains is the groundwork for the tax adviser, then
agents, onboarding and use without login.

### Now

Finished rows are removed when their issue closes, so the first row is always
the next one in the maintainer's order.

| # | Issue | Why now |
|---|---|---|
| 1 | #1510 Acceptance test on the real scanner | Waits for the maintainer: hands-on, about 30 minutes; decides whether splitting and separator sheets hold |
| 2 | #1604 Clean up the backlog (in progress) | A quarter of the documents lack metadata or an embedding |
| 3 | #1147 Privacy matrix inside a Tribe (in progress) | Proof before a second person logs in |
| 4 | #1735 Prefer existing correspondents, document types and tags in AI extraction | Ready; keeps one spelling per sender and type instead of near-duplicates |
| 6 | #1577 Protection levels | Ready; the limit for agents. #1578 (companion file) and #1560 (MCP server) are built except for the parts that need it |
| 7 | #1605 Destinations per document type | Ready; rules decide what goes where |
| 8 | #1557 Own mail address through inbound webhooks | Ready; Postmark first, because the scanner already uses it |
| 9 | #1594, #1597, #1595, #1598 Invitation page, welcome, mail, "where are my documents" | Ready; a login for a member who exists only as a profile (#1593) waits for a decision |
| 10 | #1541 Local AI tested (now including local OCR engines), #1540 Paperless companion guide followed word for word | Ready; delivery to Paperless-ngx 3.6.2 is checked (#1734) |
| 11 | #1736 Rescan becomes a new version in Paperless-ngx 3 | Ready; builds on #1734 |
| 12 | #1586 Answer links, #1626 App for a member without a password | Ready since the question model (#1585) is done; both open the way for `Ohne Login` |

### Next

| Issue | Note |
|---|---|
| #1578 Companion file, #1560 MCP server: the remaining parts | After #1577 |
| #1624 Belege und Steuer: use it once for real | Everything is built (#1796, #1809). The epic stays open until the maintainer has closed one month in the receipts session and made one tax adviser package |
| #1587 Daily mail with open questions, #1588 The app as a chat (push with answer buttons) | #1587 after #1586, #1588 after #1626 |
| #1498 App crash reporting | Built (#1658); waits for the release configuration and a check on a device |

### Later

Einstieg beyond the mail address (#1535, #1536, #1537, #1151, and the landing
page for self-employed people, #1625), the whole SaaS milestone (not started
on purpose yet), the removal of unused features (#1647, no earlier than
2027-03-20), and everything in Später.

## Waiting for the maintainer

These are not blocked by code. Each issue says what the question or the step
is.

<!-- generated:waiting -->
| Issue | What is waiting | Milestone | Priority |
|---|---|---|---|
| #1498 | App: crash and error reporting | Mobile | high |
| #1510 | Acceptance test on the real scanner: separator sheets, stacks, large scans | Trennung | high |
| #1829 | Shorten the loss window for files from a day to minutes | Selbstbetrieb | high |
| #1509 | Legal for the hosted offer: terms, data processing agreement, imprint, withdrawal | SaaS | medium |
| #1512 | Before 2027-03-14: renew the iOS distribution certificate | Mobile | medium |
| #1537 | Front page and README in the "Familienpost" story | Einstieg | medium |
| #1733 | Get the automatic translation of new texts running again | SaaS | medium |
| #1826 | Leave database dumps and temporary files out of the file backup | Selbstbetrieb | medium |
| #1844 | Decide whether the active Tribe also files uploads and filters the lists | SaaS | medium |
| #1791 | Privacy rules in plain language, judged by AI | Später | low |
| #1805 | Let connected assistants read which payments lack a receipt | Später | low |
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

Open: 2 in progress.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1604 | Clean up the backlog: documents without metadata, with the placeholder date, without embedding | in progress | high |
| #1780 | Relink old records whose original file is still on the volume | in progress | medium |

### Trennung

Epic: #1142. Open: 1 blocked, 1 needs decision.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1555 | AI key per person: training opt-in only for the owner's own documents | blocked | medium |
| #1510 | Acceptance test on the real scanner: separator sheets, stacks, large scans | needs decision | high |

### Selbstbetrieb

Open: 1 in progress, 1 ready, 2 needs decision, 2 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1747 | Restore missing creation times in the audit log and 27 other tables | in progress | high |
| #1825 | Notice a missing nightly file backup and keep one stuck node from stopping it | ready | high |
| #1829 | Shorten the loss window for files from a day to minutes | needs decision | high |
| #1826 | Leave database dumps and temporary files out of the file backup | needs decision | medium |
| #1827 | Let the operator sign in to a restored copy without single sign-on | needs concept | medium |
| #1828 | Bring search by meaning back in the restore drill | needs concept | low |

### Kontext für Agenten

Epic: #1583. Open: 1 blocked.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1582 | Agent plugin outside the app code: context onboarding and monthly tax sorting | blocked | medium |

### Belege und Steuer

Epic: #1624. Open: .

| Issue | What | Status | Priority |
|---|---|---|---|

### Mitglieder an Bord

Epic: #1603. Open: 2 in progress.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1593 | Give a login to a Tribe member who exists only as a profile | in progress | high |
| #1595 | Welcome mails for invited members: explain DocuElevate, get the app, sign in with one tap | in progress | medium |

### Ohne Login

Epic: #1591. Open: 2 in progress.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1588 | Use the app as a chat: push, answer buttons and a "Needs you" conversation | in progress | high |
| #1589 | Answer questions from webhooks, API tokens and the calendar feed | in progress | low |

### Mobile

Epic: #1492. Open: 1 in progress, 2 needs decision.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1520 | App: use a phone folder (Downloads, Files) as a source and sort what is in it | in progress | medium |
| #1498 | App: crash and error reporting | needs decision | high |
| #1512 | Before 2027-03-14: renew the iOS distribution certificate | needs decision | medium |

### Einstieg

Epic: #1532. Open: 2 in progress, 5 blocked, 1 needs decision, 3 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1557 | Own mail address without a mail server: inbound webhooks (Postmark first, then SES, Cloudflare, SendGrid, Mailgun) | in progress | high |
| #1535 | Publish one measured quality figure on an open test set | in progress | medium |
| #1837 | Receive mail for documents through Amazon SES | blocked | high |
| #1634 | Copy every mail to the shops intake address on to the user's own mailbox, forwarded by the Cloudflare Email Worker | blocked | medium |
| #1838 | Receive mail for documents through Cloudflare Email Workers | blocked | medium |
| #1839 | Receive mail for documents through SendGrid Inbound Parse | blocked | low |
| #1840 | Receive mail for documents through Mailgun Routes | blocked | low |
| #1537 | Front page and README in the "Familienpost" story | needs decision | medium |
| #1151 | Turn the setup wizard into a complete fresh-install onboarding journey | needs concept | high |
| #1536 | Mailbox receipts: connect Gmail or Outlook with one click and collect invoices | needs concept | medium |
| #1625 | Give self-employed people their own landing page and story | needs concept | medium |

### SaaS

Epic: #1501. Open: 2 ready, 3 blocked, 3 needs decision, 3 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1845 | Cancel the Stripe subscription when the paying account or Tribe is deleted | ready | high |
| #1843 | Show the active Tribe in the app and let people switch it | ready | medium |
| #1298 | Hosted SaaS MVP release readiness and launch notes | blocked | medium |
| #1507 | Self-serve start: sign up, name your Tribe, trial runs, first document in ten minutes | blocked | medium |
| #1508 | Stripe go-live: EUR prices with VAT, test-mode run, webhook checks | blocked | medium |
| #1509 | Legal for the hosted offer: terms, data processing agreement, imprint, withdrawal | needs decision | medium |
| #1733 | Get the automatic translation of new texts running again | needs decision | medium |
| #1844 | Decide whether the active Tribe also files uploads and filters the lists | needs decision | medium |
| #1146 | Tribe tenancy and delegated routing administration | needs concept | high |
| #1431 | Tribe-level AI settings: opt-out default, source scope, Tribe source AI policy, Tribe keys | needs concept | high |
| #1442 | White-label branding per instance and per Tribe (logo, name, colours, font) | needs concept | low |

### Später

Epic: #866, #865, #864, #863. Open: 2 ready, 2 blocked, 2 needs decision, 11 needs concept, 15 parked.

#199, #200, #478, #863, #864, #865, #866, #871, #882, #883, #884, #902, #1040, #1050, #1053, #1063, #1066, #1067, #1072, #1078, #1079, #1087, #1090, #1091, #1171, #1297, #1543, #1544, #1558, #1647, #1710, #1737, #1791, #1804, #1805, #1806

### Neue Oberfläche

Epic: #1761. Open: 6 in progress, 4 blocked.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1750 | Build the base of the new interface: colours, type, header, navigation and person colours | in progress | medium |
| #1751 | Build the new start page with one compartment per person | in progress | medium |
| #1752 | Build the "stack arrives" page: see and correct how a scan was split | in progress | medium |
| #1753 | Build the question page: one letter, one question, big answers | in progress | medium |
| #1754 | Build the "Leg es auf den Tisch" page for new post | in progress | medium |
| #1757 | Build the letter page and the find page in the new interface | in progress | medium |
| #1756 | Build the Tribe page as compartments and pass letters on inside the Tribe | blocked | medium |
| #1760 | Roll out the new interface step by step and compare it with the classic one | blocked | medium |
| #1758 | Write the concept for settings, the operator area and the tax pages in the new interface | blocked | low |
| #1759 | Bring the new design to the iPhone app, switchable like on the web | blocked | low |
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
