<p align="center">
  <a href="https://www.docuelevate.org"><img src="docs/images/readme-hero.png" alt="DocuElevate: one scan of a mail stack becomes single, named documents in each person's own folder" width="100%"></a>
</p>

<h1 align="center">DocuElevate</h1>

<p align="center">
  <strong>The mail room in front of your archive.</strong><br>
  Your mail, read, split and filed, where your files already are.
</p>

<p align="center">
  <a href="https://github.com/christianlouis/DocuElevate/actions/workflows/ci.yml"><img src="https://github.com/christianlouis/DocuElevate/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="https://codecov.io/github/christianlouis/DocuElevate"><img src="https://codecov.io/github/christianlouis/DocuElevate/graph/badge.svg?token=1699E7OHZG" alt="Test coverage"></a>
  <a href="https://github.com/christianlouis/DocuElevate/releases"><img src="https://img.shields.io/github/v/release/christianlouis/DocuElevate" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/christianlouis/DocuElevate" alt="Apache 2.0 license"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="https://docuelevate.readthedocs.io/">Documentation</a> ·
  <a href="ROADMAP.md">Roadmap</a> ·
  <a href="https://www.docuelevate.org">Website</a>
</p>

---

Put the whole stack of letters into the scanner. DocuElevate reads it, splits it into single documents, names them,
works out who each one is for, and files them in the cloud drive, NAS or archive you already use.

It is not another archive. It does the work that comes before one.

## Who it is for

- **Households that share one letterbox.** Everyone's mail goes through one scanner, and each person's letters end up
  in that person's own folder. The people who share documents form a *Tribe*; private documents stay private, even from
  its admins.
- **Self-employed people with a box of receipts.** Receipts and statements become a sorted folder that a tax adviser
  can use. DocuElevate prepares the documents. It does no bookkeeping and gives no tax advice. Start with
  [your first month](docs/howto/FirstMonthSelfEmployed.md).
- **People who run their own archive or AI agents.** One intake in front of
  [Paperless-ngx](docs/howto/PaperlessCompanion.md), a second brain or an agent.

## What it does

![A scan of six pages with a proposal to split it into four letters](docs/images/split-proposals.png)

- **Splits mail stacks.** Finds where one letter ends and the next begins, or splits at printed separator sheets with a
  QR code. A sheet can name the person the letters behind it are for.
- **Notices missing pages.** If a letter says "Page 2 of 3" and page 3 is not there, the document is marked. A complete
  [rescan can replace the incomplete one](docs/howto/MissingPagesAndRescans.md), and nothing is deleted.
- **Reads and names every document.** OCR plus AI extract the sender, recipient, date, type and title, and give the
  file a name that makes sense.
- **Files it where you want it.** Each person has their own destinations.
- **Keeps track of dates and tax papers.** Payments and deadlines, a tax folder per year, a
  [monthly receipts session](docs/howto/ReceiptsSession.md) and a [DATEV export](docs/howto/DatevExport.md).
- **Sorts what you already have.** Bring an unsorted archive into a clear folder structure
  [as copies](docs/howto/ArchiveSort.md). The originals stay untouched.

<table>
  <tr>
    <td width="50%"><img src="docs/images/documents.png" alt="List of documents with title, type, sender and status"></td>
    <td width="50%"><img src="docs/images/document-detail.png" alt="An electricity bill with its extracted metadata and a preview"></td>
  </tr>
  <tr>
    <td align="center"><em>Every letter with a title, type and sender</em></td>
    <td align="center"><em>One document with its data and preview</em></td>
  </tr>
</table>

<sub>All people, companies and letters in the pictures are invented.</sub>

## Two ways to use it

| Run it yourself | Use the hosted service |
|---|---|
| One container on your NAS, Raspberry Pi or server, with every feature. Start with the [quick start](#quick-start). | [app.docuelevate.org](https://app.docuelevate.org) runs the same code. It takes no new sign-ups yet; people with an account or an invitation can sign in. |

## Quick start

One container and one volume. It runs on a NAS, a Raspberry Pi 4 or 5 (64-bit) or any small server.

```bash
docker run -d --name docuelevate \
  -p 8000:8000 \
  -v docuelevate:/data \
  --restart unless-stopped \
  ghcr.io/christianlouis/docuelevate:lite
```

Open `http://<host>:8000` and sign in as `admin`. This prints the first password:

```bash
docker exec docuelevate cat /data/secrets/admin_password
```

Then connect an AI provider, a source and a destination.

> [!NOTE]
> Some features are off until you switch them on. Splitting new scans automatically needs
> `SPLIT_ON_INGEST_ENABLED=true`, and the tax folder and deadlines need `FEATURE_TAX_AND_DEADLINES=true`.
> The [Configuration Guide](docs/ConfigurationGuide.md) lists every setting.

**[Run DocuElevate yourself](docs/SelfHosting.md)** answers the next questions: lite or full, Nextcloud, NAS and S3,
AI at home or none at all, what leaves your machine, and how it compares.

### Which setup?

| Setup | Good for | Guide |
|---|---|---|
| **Lite** (one container) | A household, up to about 10,000 documents. No full-text search and no Office files unless you connect those services. | [One-container install](docs/SingleContainer.md) |
| **Docker Compose** | A server with PostgreSQL, full-text and semantic search, and Office conversion | [Deployment Guide](docs/DeploymentGuide.md) |
| **Kubernetes** | Running it at a larger scale; the Helm chart is in [`helm/docuelevate`](helm/docuelevate) | [Kubernetes Guide](docs/KubernetesDeployment.md) |

For Docker Compose:

```bash
git clone https://github.com/christianlouis/DocuElevate.git
cd DocuElevate
docker compose up -d
```

## How it works

```mermaid
flowchart LR
  A["Scanner, mail,<br>phone, browser,<br>watched folder"] --> B["Read<br>(OCR)"]
  B --> C["Split the stack,<br>check the pages"]
  C --> D["Name it and find<br>the recipient"]
  D --> E["Anna's Dropbox"]
  D --> F["Ben's Nextcloud"]
  D --> G["Paperless-ngx"]
```

| | Supported |
|---|---|
| **Sources** | Scan-to-mail and [mailboxes (IMAP)](docs/howto/EmailIngestion.md), [SFTP from the scanner](docs/howto/SftpScannerIntake.md), [watched folders](docs/howto/WatchedFolderSetup.md), web upload, [iOS app](docs/MobileApp.md), [Chrome and Edge extension](docs/BrowserExtension.md), [command line](docs/CLIGuide.md), [REST API](docs/API.md), [import from Paperless-ngx](docs/howto/PaperlessImport.md) |
| **Destinations** | Dropbox, Google Drive, OneDrive, SharePoint, Box, iCloud Drive, Nextcloud, WebDAV, Amazon S3, Azure Storage, FTP, SFTP, Rclone, e-mail, Paperless-ngx, Notion |
| **AI** | OpenAI, Azure OpenAI, Anthropic, Google Gemini, OpenRouter, Portkey, LiteLLM, or your own models through Ollama and OpenAI-compatible servers |
| **OCR** | Tesseract (local, the default), EasyOCR (local), RapidOCR (local, for phone photos), Azure Document Intelligence, Mistral, Google Document AI, AWS Textract |
| **For agents** | [Companion files in Markdown](docs/howto/AgentCompanionFiles.md) next to each PDF, a read-only [MCP server](docs/MCP.md), API tokens with limited scopes |

The iOS app and the browser extension are not in the public stores yet. The extension can be
[loaded from this repository](docs/BrowserExtension.md#installation).

## How it compares

DocuElevate does not replace [Paperless-ngx](https://docs.paperless-ngx.com/). Paperless is the archive: search, tags,
permissions and long-term storage. DocuElevate does the intake work before it (splitting stacks, noticing missing pages,
naming, finding the recipient) and files the result **into** Paperless, or into a plain cloud drive.

If you scan single letters for yourself and want one place to keep them, Paperless-ngx alone is the better choice.
[Which tool fits?](docs/SelfHosting.md#which-tool-fits) has the full table.

## Your data

- **You choose what reads your letters.** OCR runs locally by default. Text goes to the AI provider you configure, or
  to a model on your own network. Each person can switch AI off for their documents.
- **Your files stay yours.** They are filed as normal PDFs in your own storage, usable without DocuElevate.
- **Everything is open source.** There is no paid edition with extra features.

More in [Privacy](docs/PrivacyCompliance.md). To report a security problem, see [SECURITY.md](SECURITY.md).

## Project status

DocuElevate is under active development and has not reached 1.0. Releases come often, so back up your data before you
update. Version 1.0 is about one thing: a household's mail arrives safely, gets split, and reaches the right person.
The [roadmap](ROADMAP.md) shows what is next.

## Documentation

| I want to | Start here |
|---|---|
| Use DocuElevate | [User Guide](docs/UserGuide.md), [How-to guides](docs/HowToGuides.md) |
| Choose or set up a scanner | [Which scanner?](docs/howto/ScannerRecommendations.md), [HP](docs/howto/HPPrinterSetup.md), [ScanSnap](docs/howto/SnapScanSetup.md) |
| Run it for others | [Production Readiness](docs/ProductionReadiness.md), [Authentication](docs/AuthenticationSetup.md), [Configuration](docs/ConfigurationGuide.md) |
| Solve a problem | [Troubleshooting](docs/Troubleshooting.md), [Discussions](https://github.com/christianlouis/DocuElevate/discussions), [Issues](https://github.com/christianlouis/DocuElevate/issues) |

## Contributing

Bug reports, ideas and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) explains the setup and the tests,
and [AGENTS.md](AGENTS.md) has the rules for coding agents. Built with FastAPI, Celery, SQLAlchemy, Jinja2 and
Tailwind CSS; the iOS app uses React Native.

```bash
pip install -r requirements-dev.txt
./run_fast_tests.sh
```

## License

[Apache License 2.0](LICENSE). Third-party components are listed in [NOTICE](NOTICE) and the
[licensing overview](docs/LicensingCompliance.md).
