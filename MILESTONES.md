# DocuElevate Milestones

**Last updated:** 2026-12-24

A milestone is an outcome a user can notice. Scope lives in the GitHub
milestone of the same name; the order of work and the reasons are in
[ROADMAP.md](ROADMAP.md). There are no dates: a milestone is done when its
"done when" holds.

## Releases

| Release | Name | Milestones | Status |
|---|---|---|---|
| 1.0 | Familienpost | Kernjob, Trennung, Alltag | In work |
| Major candidates | named when they ship | Vorgänge, SaaS, and Belege und Steuer, Kontext für Agenten, Selbstbetrieb. Each is a whole new aspect; the one that is completely done first becomes 2.0, the next 3.0 | The last three are built except for a few open issues. Vorgänge: planned. SaaS: waits for the legal texts |
| Minor | no names | Vollständig, Antworten, Briefe schreiben, Aktenablage, Geld zurück, Verbreiten, Mitglieder an Bord, Ohne Login, Mobile, Einstieg, Neue Oberfläche, and noticeable parts of a major candidate | In work |

## The next stages

Decided on 2026-12-24: stage 2 comes after 1.0. Stage 3 follows it, and the order
of the stages 4 to 6 is a proposal.

| Stage | Milestone | Release | Outcome | Done when |
|---|---|---|---|---|
| 1 | `Alltag` | 1.0 | DocuElevate carries the whole mail of a real household | One month without a lost document; the share of documents that needed no correction is measured on real mail (#1932); unused features are off by default (epic #1930) |
| 2 | `Vorgänge` | major candidate | Letters that belong together form one matter with a timeline, a state and a next step | Ten real matters are put together correctly (epic #1934) |
| 3 | `Vollständig` | minor | DocuElevate notices what did not arrive and knows where the paper is | One really missing document was found with the list (epic #1946) |
| 4 | `Antworten` | minor | A letter can be answered from DocuElevate, with proof | One real contract was cancelled this way (epic #1941) |
| – | `Briefe schreiben` | minor | Any letter is written, laid out, signed, sent and followed in DocuElevate | One real registered letter was written, sent and tracked this way (epic #2070) |
| – | `Aktenablage` | minor | Every incoming document is kept as it arrived, with a time stamp, and can still be split, turned and corrected as a new version | One real scan was edited and its proof was checked outside DocuElevate (epic #2080) |
| – | `Allein leben` | minor | Somebody who lives alone for the first time keeps an eye on contracts, dates, money and taxes, without learning it all at once | One real contract was entered and one price increase answered this way (epic #2147) |
| 5 | `Geld zurück` | minor | Refunds are tracked from the invoice to the money | Decision made (#1953); if yes, one real refund tracked (epic #1952) |
| 6 | `Verbreiten` | minor | Other households use DocuElevate | Five other households still use it after four weeks (epic #1954) |

## Earlier milestones

Open issues in these milestones are finished before a new stage starts.

| Order | Milestone | Release | Outcome | Done when |
|---|---|---|---|---|
| 1 | `Kernjob` | 1.0 | Every document that comes in is read and ends in a clear state: delivered, waiting for a destination with a reason, or needing a person with a reason | Restore drill written down (#1513); unused features off by default; production confirmed multi-user safe (#1592); backlog cleaned (#1604); no open bug in intake, OCR, metadata or delivery |
| 2 | `Trennung` | 1.0 | One stack of mail becomes one scan, the scan becomes single documents, gaps are noticed, every document reaches the right person's own storage | Scanner acceptance test passed (#1510); incomplete scans and rescans handled (#1399, #1394); the copy-only carve-out for two family members has run on production (#1145) |
| 3 | `Selbstbetrieb` | major candidate | Someone else runs DocuElevate on a NAS, a Raspberry Pi or a small VM with one `docker run` | Lite image published for amd64 and arm64 (#1539); upgrades hold on SQLite; local AI tested (#1541); self-hosting page (#1542) |
| 4 | `Kontext für Agenten` | major candidate | DocuElevate is the intake layer for agents and a second brain | Companion file next to every PDF (#1578); context profile (#1579); tokens with scopes (#1580); MCP server with filtered queries (#1560); rules per destination (#1605) |
| 5 | `Belege und Steuer` | major candidate | A person with unsorted receipts, a rented property or several kinds of income gets a filing structure that tools and a tax adviser can work on directly. DocuElevate prepares the structure; it does not do the tax return | Recommended filing tree (#1617); an unsorted archive sorted as copies (#1610); monthly receipts session (#1620); property year file for external tools (#1621); accounts list and monthly fetch checklist (#1629, #1630); bank lines from PDF and CSV (#1632); tax adviser package (#1606, #1618) (epic #1624) |
| 6 | `Mitglieder an Bord` | minor | An invited Tribe member gets from the invitation mail to their own documents in a few minutes | Invitation works for a profile that already receives documents; welcome shows only what is theirs; folder templates exist (epic #1603) |
| 7 | `Ohne Login` | minor | Answer what DocuElevate asks without opening the app | One question model (#1585); signed answer links; daily mail; push actions (epic #1591) |
| 8 | `Mobile` | minor | The app shows what needs the user and lets them fix it | Crash reporting live (#1498); iOS certificate renewed before 2027-03-14 (#1512) |
| 9 | `Einstieg` | minor | From sign-up or download to the first filed letter in ten minutes | Own mail address without a mail server (#1557); one measured quality figure (#1535); front page and README tell the story (#1537) |
| 10 | `Neue Oberfläche` | minor | A simple second interface, switchable with a way back | Compared with the classic one and rolled out (#1760, epic #1761) |
| 11 | `SaaS` | major candidate | A Tribe can sign up, try for 30 days, pay and leave | Subscription per Tribe, trial, Stripe in EUR, legal pages, launch checklist (epic #1501) |
| – | `Später` | none | Parked work, kept and not deleted | – |

Closed milestones: `Arbeitslisten` (2026-12-19), `Oberfläche`, `Nach dem Ablegen`, and the planning tracks of
early 2026 (Clarity, Conductor, Signal, v1.0.0 Enterprise Edition, v2.x,
v3.0.0 Constellation), whose open issues were moved into the milestones above.

## Versioning

DocuElevate uses `python-semantic-release`. Since 2026-12-20 the numbers carry
meaning:

| Level | When | How |
|---|---|---|
| Patch (1.0.0 → 1.0.1) | Every merge to `main` with `feat:`, `fix:` or `perf:` | Automatic |
| Minor (1.0.x → 1.1.0) | A smaller milestone, or a part of a large one that users notice, is done and meets the Definition of Done | Release workflow, `bump=minor` |
| Major (1.x → 2.0.0) | A whole new aspect is done: one large milestone complete, with the Definition of Done met | Release workflow, `bump=major` |

Claude threads decide minor or major (the maintainer delegated this on
2026-12-20); the rule is in [AGENTS.md](AGENTS.md#versions-and-releases).
Until 1.0 the versions continue as 0.271.1, 0.271.2 and so on. An automatic
release run stops if it would change the first two numbers. Details are in
[docs/ReleaseNaming.md](docs/ReleaseNaming.md).

`VERSION`, `CHANGELOG.md` and the build metadata files are written by the
release workflow and never edited by hand. Production does not follow the
version number: it follows the image tag `main-<sha>` in the cluster
repository.

The iOS app and the browser extension have their own version numbers.

## Earlier releases

| Version | Date | Theme |
|---|---|---|
| v0.1.0 | 2024-Q1 | Initial release |
| v0.2.0 | 2024-Q3 | Several storage providers |
| v0.3.0 | 2025-Q4 | UI and authentication |
| v0.3.1 | 2026-01-15 | OAuth2 |
| v0.3.2 | 2026-02-06 | Security and testing hardening |
| v0.3.3 | 2026-02-08 | Drag-and-drop upload |
| v0.5.0 | 2026-02-08 | Settings in the database with encryption, set-up wizard, release automation |

Since v0.5.0 releases are continuous; see GitHub Releases for each build.

## Security fixes

Security fixes go into the current release only. Critical vulnerabilities are
fixed first, before any roadmap work. See [SECURITY.md](SECURITY.md).
