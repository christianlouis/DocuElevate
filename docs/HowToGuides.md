# How-To Guides

Welcome to the DocuElevate How-To Guides. These step-by-step articles help you connect common scanners, printers, and mobile devices to DocuElevate for automatic document ingestion and processing.

---

## Document Ingestion Guides

Choose the method that matches your hardware or workflow:

### 🖨️ Scanners & Printers

| Guide | Description |
|-------|-------------|
| [Guided setup](howto/GuidedSetup.md) | Answer four questions and get the steps that fit; also by voice with your own assistant |
| [The New Interface](howto/NewInterface.md) | Switch it on, find your way around with pictures, and go back at any time |
| [Your own logo and colours](howto/Branding.md) | Name, logo, colours and font for the whole installation and for each Tribe |
| [Your first month as a self-employed user](howto/FirstMonthSelfEmployed.md) | From a box of receipts to a package your tax adviser can use, step by step |
| [Which Scanner?](howto/ScannerRecommendations.md) | Three sheet-fed scanners that reach DocuElevate without a PC, with neutral price links |
| [HP Enterprise Printer Setup](howto/HPPrinterSetup.md) | Configure HP MFPs for automatic scan-to-DocuElevate via email, network folder, or WebDAV |
| [Scan over SFTP](howto/SftpScannerIntake.md) | Let a network scanner upload big stacks straight into your account over SFTP, with no mail size limit |
| [Fujitsu ScanSnap Setup](howto/SnapScanSetup.md) | Set up ScanSnap iX1600/iX1500/iX500 to send scans directly to DocuElevate |
| [Watched Folder Setup](howto/WatchedFolderSetup.md) | Monitor a local or network folder and automatically ingest any files dropped into it |
| [Missing pages and rescans](howto/MissingPagesAndRescans.md) | See which scans lack pages, and let a complete rescan replace the incomplete one |
| [Documents you already have](howto/DuplicateDocuments.md) | Be asked before a letter that is in the archive already is filed a second time |
| [Find the paper again](howto/PaperOriginals.md) | Number the papers you keep, and find the letter and its folder by the number |
| [Correct the recognized text of a scan](howto/CorrectText.md) | Put wrongly read lines right in the search and in the PDF |
| [Edit the pages of a scan](howto/TurnPages.md) | Turn, mirror, crop, move or leave out pages and process the document again |
| [Original and versions](howto/DocumentVersions.md) | See what was changed on a document, compare versions and go back |
| [Carve-out (copies per person)](howto/CarveOut.md) | Review who gets which document and deliver copies to each person's own storage |

### 📧 Email & Cloud

| Guide | Description |
|-------|-------------|
| [Email Ingestion](howto/EmailIngestion.md) | Route documents sent as email attachments into DocuElevate automatically |
| [Answer Questions from Your Own Channel](howto/AnswerFromYourOwnChannel.md) | Get open questions in n8n, Home Assistant or a script and send the answer back |
| [Sign-up with a Trial](howto/SignUpWithTrial.md) | From "create account" to the first document, and how an operator opens, limits or closes sign-up |
| [Recommend DocuElevate](howto/RecommendDocuElevate.md) | One month free for a recommendation that becomes a paying customer: how it works and how an operator switches it on |
| [Own Mail Address (Postmark, Cloudflare, Amazon SES, SendGrid, Mailgun)](howto/InboundMail.md) | Give every user an address for their documents, without a mail server or a mailbox to poll |
| [DocuElevate Address at Online Shops](howto/ShopMailAddress.md) | Give shops a DocuElevate address: invoices become documents, and a copy of every mail reaches your own mailbox |
| [Scan Apps and WebDAV](howto/ScanApps.md) | Let a scan app or scanner send straight to DocuElevate, over WebDAV or as if it were Paperless-ngx |
| [Mobile Scanning](howto/MobileScanning.md) | Use iOS/Android apps to capture and upload documents from your phone |
| [Collect Everything About a House in a Project](howto/Projects.md) | Find all documents about one address, renovation or contract in one place |
| [Keep the Letters of One Matter Together](howto/Matters.md) | See how an invoice and its reminders are linked by their number |
| [Living on Your Own](howto/LivingOnYourOwn.md) | Work out the last day to cancel a contract, add your own dates, and prepare the first tax return |
| [See What Is Missing](howto/MissingDocuments.md) | One list of missing statements, bills, tax documents and receipts, and where to fetch them |
| [Notice Regular Mail That Does Not Arrive](howto/RegularMail.md) | Get one question when a letter that comes every month, quarter or year is missing |
| [Choose What Goes to a Destination](howto/DestinationRules.md) | Keep kinds of documents, for example health letters, out of one destination |
| [Say Whom Letters Are About](howto/AssignmentRules.md) | Write rules in your own words, see why a letter was assigned, and correct the rule |
| [Let Somebody Read All Your Letters](howto/LetOthersReadYourLetters.md) | Let a member of your Tribe read all your letters, and take it back |
| [Emergency Folder](howto/EmergencyFolder.md) | Let someone you trust open chosen documents in an emergency, after a waiting period in which you can refuse |
| [Send Documents to Any Service](howto/OutgoingWebhook.md) | Call n8n, a mail service or your own script for every document, with a payload you design |
| [Send a Document by E-Mail or as a Link](howto/SendDocuments.md) | Mail a document as an attachment or a link, or make a link at Dropbox, Google Drive, OneDrive or Nextcloud |
| [Send a Document as a Printed Letter or by E-Mail](howto/SendLetters.md) | Have a document printed, stamped and posted, or sent by e-mail, after a preview with the price |
| [Write Letters, Cancellations, Objections and Replies](howto/WriteLetters.md) | Write a letter about anything, or get the letter filled in from your contract or the notice, check it and file it as a PDF |
| [Companion Files for AI Assistants](howto/AgentCompanionFiles.md) | Put a Markdown file with each document's details next to every PDF, readable without DocuElevate |
| [Notes for a Second Brain](howto/NotesForSecondBrain.md) | Let DocuElevate write a Markdown note for what needs action, and one page per contract and project |
| [Send receipts to your tax software](howto/ReceiptInbox.md) | Mail confirmed tax receipts to WISO Steuer-Box, Lexware Office, sevdesk, FastBill, BuchhaltungsButler and similar inboxes |
| [Import from Paperless-ngx](howto/PaperlessImport.md) | Bring an existing Paperless-ngx archive over with its titles, correspondents, types and tags, without AI costs |

---

## Quick Comparison: Which Method Is Right for You?

| Method | Best For | Setup Complexity |
|--------|----------|-----------------|
| **Web Upload** | Occasional one-off uploads | ⭐ Very Easy |
| **Watched Folder** | Any scanner that saves to a folder | ⭐⭐ Easy |
| **Email Ingestion** | Scanners with Scan-to-Email, fax services | ⭐⭐ Easy |
| **HP Printer (SMB)** | HP Enterprise MFPs on a corporate network | ⭐⭐⭐ Medium |
| **Scan over SFTP** | Network scanners with SFTP, large scans | ⭐⭐ Easy |
| **Scan app or WebDAV** | Scan apps you already use, scanners with WebDAV | ⭐⭐ Easy |
| **ScanSnap + Cloud** | Home/office ScanSnap via Dropbox/Drive | ⭐⭐ Easy |
| **Mobile App** | On-the-go document capture | ⭐ Very Easy |
| **API Integration** | Custom workflows, developer integrations | ⭐⭐⭐⭐ Advanced |

---

## General Configuration Tips

### Enable OCR for Searchable PDFs

DocuElevate applies OCR (Optical Character Recognition) to scanned documents, making them fully searchable. Configure the OCR engine in your `.env`:

```env
OCR_ENABLED=true
OCR_ENGINE=tesseract          # or: azure, google
OCR_LANGUAGE=eng              # ISO 639-2 language code
```

### Set Up Automatic Cloud Backup

After processing, DocuElevate can store documents in your preferred cloud storage. Configure in Settings or `.env`:

```env
DEFAULT_STORAGE_TARGET=dropbox   # or: gdrive, onedrive, s3, nextcloud
```

### Configure Notifications

Get notified when documents are processed:

```env
NOTIFICATION_ENABLED=true
NOTIFICATION_EMAIL=you@example.com
```

See [Notifications Setup](NotificationsSetup.md) for webhook, Slack, and other integrations.

---

## Need Help?

- Browse the full [Documentation](UserGuide.md)
- Check [Troubleshooting](Troubleshooting.md) for common issues
- View [Configuration Reference](ConfigurationGuide.md) for all settings
- Explore the [API Reference](API.md) for programmatic access
