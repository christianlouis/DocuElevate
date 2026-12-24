# DocuElevate Roadmap

**Last updated:** 2026-12-24

![Roadmap: nine milestones in working order](docs/roadmap.svg)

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
| **1.0** | Familienpost | Mail arrives safely, stacks are split, incomplete scans are noticed, and every document reaches the right person. Two family members have received their documents out of the shared history. One household has run all its mail through it for a month. | Kernjob, Trennung, Alltag |
| **Major candidates** | named when they ship | A whole new aspect of the product is finished: one large milestone complete, with the Definition of Done met. Whichever is finished first becomes 2.0, the next one 3.0, and so on. | Vorgänge, SaaS; also Belege und Steuer, Kontext für Agenten and Selbstbetrieb, which are built except for a few open issues |
| Minor | no names | A smaller milestone, or a part of a large one that users notice | Vollständig, Antworten, Geld zurück, Verbreiten; also Mitglieder an Bord, Ohne Login, Mobile, Einstieg, Neue Oberfläche |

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
| v1.0 | **Familienpost** | Next major: Kernjob, Trennung and Alltag |

## The next stages

Proposed on 2026-12-24, after a comparison with other products and a check of
the code. The maintainer chose `Vorgänge` as the stage after 1.0 on the same
day and liked `Vollständig` as well, so it comes next. The order of the stages
4 to 6 is still a proposal.

Most of what the roadmap of 2026-12-20 asked for is built. The biggest gap is
now **proof in daily use**, not another feature. After that, a letter should
end in a finished matter and not in a folder.

| Stage | Milestone | What changes for the user | Epic |
|---|---|---|---|
| 1 | `Alltag` | All mail of a household runs through DocuElevate for a month, and nobody cleans up behind it | #1930 |
| 2 | `Vorgänge` | Invoice, reminder and reply form one matter with a state and a next step | #1934 |
| 3 | `Vollständig` | DocuElevate notices what did not arrive and knows where the paper is | #1946 |
| 4 | `Antworten` | Draft, check and send the reply; the proof lands in the matter | #1941 |
| 5 | `Geld zurück` | No invoice that somebody else pays back is forgotten. Starts with a decision | #1952 |
| 6 | `Verbreiten` | Other households use DocuElevate. Starts after 1.0 | #1954 |

## Work queue

The order below is the order of work. Finished rows are removed when their
issue closes. Open issues in the older milestones are finished first; the
maintainer decided on 2026-12-21 that nearly done milestones come before new
topics.

### Now

| # | Issue | Why now |
|---|---|---|
| 1 | #1510 Acceptance test on the real scanner | Waits for the maintainer: hands-on, about 30 minutes; decides whether splitting and separator sheets hold |
| 2 | #1624 One real month of receipts and one adviser package | Waits for the maintainer: everything is built, nobody has used it for real |
| 3 | #1931 Answer many similar questions in one step | Ready; a list with hundreds of questions is ignored |
| 4 | #1932 Measure how often DocuElevate was right on real documents | Ready; corrections are counted only when learning is switched on, so quality on real mail is unknown |
| 5 | #1939 Mark an invoice as paid when its payment is found | Ready; small, and useful before the stage `Vorgänge` |
| 6 | #1933 Count which optional features are used | The concept comes first |

### Next

| Issue | Note |
|---|---|
| #1935 Concept for matters | The first step of `Vorgänge`; all other issues of the stage wait for it |
| #1942 Calculate deadlines by fixed rules | Independent of matters; waits for the maintainer's choice of deadlines |
| #1947 Learn regular mail and notice when it is missing | Independent of matters; the concept comes first |

### Later

Everything else in the stages 3 to 6, the whole SaaS milestone (waits for the
legal texts, #1509), the removal of unused features (#1647, no earlier than
2027-03-20), and everything in Später.

## Waiting for the maintainer

These are not blocked by code. Each issue says what the question or the step
is.

<!-- generated:waiting -->
| Issue | What is waiting | Milestone | Priority |
|---|---|---|---|
| #1498 | App: crash and error reporting | Mobile | high |
| #1510 | Acceptance test on the real scanner: separator sheets, stacks, large scans | Trennung | high |
| #1942 | Calculate deadlines by fixed rules and show how | Antworten | high |
| #1955 | Find five test households and learn where they get stuck | Verbreiten | high |
| #1509 | Legal for the hosted offer: terms, data processing agreement, imprint, withdrawal | SaaS | medium |
| #1512 | Before 2027-03-14: renew the iOS distribution certificate | Mobile | medium |
| #1949 | Put a number on paper originals that are kept | Vollständig | medium |
| #1950 | Advise whether a paper original should be kept | Vollständig | medium |
| #1953 | Decide whether and for whom refunds are tracked | Geld zurück | low |
<!-- /generated:waiting -->

## What is deliberately not built

- An own archive or document viewer beyond what filing needs. Destinations are
  the archive.
- Bookkeeping, tax advice, or paying from inside the product. A payment QR code
  for the user's own banking app is the limit.
- More native destinations. The generic outgoing webhook (#1558) covers the
  rest.
- A workflow editor, trained OCR templates, or a promise of audit-proof
  archiving (GoBD).
- Signing in to customer portals for the user. The browser extension may guide
  the way; passwords are never stored.
- Legal advice. Drafts and calculated deadlines always show how they came
  about, and the user checks them.
- Android, until there is demand (decided 2026-12-19).
- Enterprise features (organisations, SAML, SCIM). The older issues are parked
  in Später, not deleted.
- Automatic escalation of AI quality levels. Only a click by the user moves a
  document one level up.
- Features only for one integration partner. The REST API with scoped tokens,
  webhooks and the MCP server are the only interfaces.

Frozen areas that get security fixes only: comments and annotations, GraphQL,
and compliance templates. Questions about the whole archive (#478) are built
and not extended further for now. #1933 decides which other unused features
are switched off by default.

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

Open: 3 in progress.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1604 | Clean up the backlog: documents without metadata, with the placeholder date, without embedding | in progress | high |
| #1914 | Keep the original when an old document is processed again | in progress | medium |
| #1913 | Stop the translation tests from failing by chance in parallel runs | in progress | low |

### Trennung

Epic: #1142. Open: 1 blocked, 1 needs decision.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1555 | AI key per person: training opt-in only for the owner's own documents | blocked | medium |
| #1510 | Acceptance test on the real scanner: separator sheets, stacks, large scans | needs decision | high |

### Alltag

Epic: #1930. Open: 2 ready, 1 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1931 | Answer many similar questions in one step | ready | high |
| #1932 | Measure how often DocuElevate was right on real documents | ready | high |
| #1933 | Count which optional features are used and propose what to switch off | needs concept | medium |

### Vorgänge

Epic: #1934. Open: 1 ready, 4 blocked, 1 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1939 | Mark an invoice as paid when its payment is found in the bank statement | ready | high |
| #1936 | Link letters of the same matter by their reference numbers | blocked | high |
| #1937 | Show one page per matter with timeline, state and next step | blocked | high |
| #1938 | Remind me when a reply has not arrived | blocked | medium |
| #1940 | Show on a payment reminder whether the invoice was already paid | blocked | medium |
| #1935 | Write the concept for matters: what belongs together and how it ends | needs concept | high |

### Vollständig

Epic: #1946. Open: 2 blocked, 2 needs decision, 1 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1948 | Bring everything that is missing into one list | blocked | medium |
| #1951 | Fetch missing documents from customer portals with the browser extension | blocked | medium |
| #1949 | Put a number on paper originals that are kept | needs decision | medium |
| #1950 | Advise whether a paper original should be kept | needs decision | medium |
| #1947 | Learn regular mail and notice when it is missing | needs concept | high |

### Antworten

Epic: #1941. Open: 2 blocked, 1 needs decision, 1 needs concept.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1944 | Collect the documents a letter asks for and attach them to the reply | blocked | medium |
| #1945 | File a sent letter and its proof in the matter | blocked | medium |
| #1942 | Calculate deadlines by fixed rules and show how | needs decision | high |
| #1943 | Draft a reply, a cancellation or an objection from a letter | needs concept | high |

### Geld zurück

Epic: #1952. Open: 1 needs decision.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1953 | Decide whether and for whom refunds are tracked | needs decision | low |

### Verbreiten

Epic: #1954. Open: 2 blocked, 1 needs decision.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1956 | Offer DocuElevate in the app stores of Unraid, TrueNAS and CasaOS | blocked | medium |
| #1957 | Introduce DocuElevate to the Paperless-ngx community | blocked | medium |
| #1955 | Find five test households and learn where they get stuck | needs decision | high |

### Selbstbetrieb

Open: 4 in progress.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1825 | Notice a missing nightly file backup and keep one stuck node from stopping it | in progress | high |
| #1829 | Shorten the loss window for files from a day to minutes | in progress | high |
| #1826 | Leave database dumps and temporary files out of the file backup | in progress | medium |
| #1915 | Notification credentials (Pushover) appear unmasked in the start-up log | in progress | medium |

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

Epic: #1591. Open: 1 blocked.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1588 | Use the app as a chat: push, answer buttons and a "Needs you" conversation | blocked | high |

### Mobile

Epic: #1492. Open: 1 in progress, 2 needs decision.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1520 | App: use a phone folder (Downloads, Files) as a source and sort what is in it | in progress | medium |
| #1498 | App: crash and error reporting | needs decision | high |
| #1512 | Before 2027-03-14: renew the iOS distribution certificate | needs decision | medium |

### Einstieg

Epic: #1532. Open: 1 blocked.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1536 | Mailbox receipts: connect Gmail or Outlook with one click and collect invoices | blocked | medium |

### Neue Oberfläche

Epic: #1761. Open: 1 in progress, 1 blocked.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1760 | Roll out the new interface step by step and compare it with the classic one | in progress | medium |
| #1759 | Bring the new design to the iPhone app, switchable like on the web | blocked | low |

### SaaS

Epic: #1501. Open: 1 ready, 2 blocked, 1 needs decision.

| Issue | What | Status | Priority |
|---|---|---|---|
| #1927 | Invitation code in the sign-up of the iPhone app | ready | low |
| #1298 | Hosted SaaS MVP release readiness and launch notes | blocked | medium |
| #1508 | Stripe go-live: EUR prices with VAT, test-mode run, webhook checks | blocked | medium |
| #1509 | Legal for the hosted offer: terms, data processing agreement, imprint, withdrawal | needs decision | medium |

### Später

Open: 1 in progress, 1 ready, 2 needs concept, 1 parked.

#902, #1297, #1544, #1647, #1928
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
  Paperless-ngx companion, one-container image, own mail address, collecting
  attachments from Google and Microsoft mailboxes, upload from scan apps.
- **Belege und Steuer:** sorting of old archives as copies, monthly receipts
  session, bank statements matched to receipts, tax adviser package.
- **Kontext für Agenten:** companion files, MCP server, protection levels,
  rules per destination, projects and notes.
- **Built on 2026-12-24:** outgoing webhook, sending letters, emergency folder,
  own branding, passkeys, decision cards.
- **SaaS:** plans per Tribe in EUR, Tribe isolation proven over every route,
  AI settings and keys per Tribe.

## How to contribute

Read [AGENTS.md](AGENTS.md) (it applies to people as well as to coding agents)
and [CONTRIBUTING.md](CONTRIBUTING.md). New ideas go into an issue with the
task template; they start as `needs-design` unless scope and acceptance are
already clear.
