# User Guide

This guide helps you get started with using DocuElevate for document management and processing.

## Getting Started

DocuElevate offers an intuitive web interface for uploading, managing, and processing your documents.

### Accessing the System

1. Navigate to your DocuElevate instance (typically at `http://your-server-address:8000`)
2. If authentication is enabled, you'll be prompted to log in using your credentials

### Authentication

DocuElevate supports two main authentication methods:

#### Basic Authentication
If basic authentication is configured:
1. You'll see a simple login form
2. Enter your username and password as configured in the system
3. Click "Log In" to access DocuElevate

#### OpenID Connect (OIDC)
If OpenID Connect authentication is configured:
1. You'll see a login button
2. Clicking this will redirect you to your identity provider (e.g., Authentik, Keycloak, Auth0)
3. Log in with your existing credentials on that platform
4. You'll be redirected back to DocuElevate after successful authentication

#### Local User Accounts
If public registration is enabled, choose **Create account** on the web or mobile login screen. Enter your email address, username and password, read the linked terms and privacy notice, and confirm them. Open the verification email before signing in; you can request a replacement email from the registration screen.

After the first login, complete the setup for your profile and document space. A personal space and the local archive allow you to start without connecting a cloud provider. Connect optional sources and destinations only when you want documents transferred to them. External sign-in users also confirm the current terms and privacy notice during setup.

If your administrator has created a local (email/password) account for you:

1. You'll see a "Sign in with username" form on the login page
2. Enter your **username or email address** — both are accepted
3. Enter your password and click **Sign in**

##### Sign in with a passkey or a second step
Open **Account → Sign-in and security**. Select **Add a passkey** to sign in with fingerprint, face or device PIN, or
**Set up the second step** to be asked for a code from an authenticator app after your password. Keep the ten recovery
codes in a safe place: each lets you in once if you lose your phone.

##### Forgot your password?
If you can't remember your password:
1. Click **Forgot password?** below the sign-in form
2. Enter your email address and click **Send reset link**
3. Check your inbox for a password reset email (valid for 24 hours)
4. Click the link in the email and enter your new password

##### Forgot your username?
If you can't remember your username:
1. Click **Forgot username?** below the sign-in form
2. Enter your email address and click **Send username reminder**
3. You'll receive an email with your username

> **Tip:** You can always sign in with your email address directly — you don't need to look up your username.


- Open the account menu (your name or avatar in the top right) and click **Sign Out** to end your session
- For security, sessions automatically expire after a period of inactivity

### Main Interface

The main menu has three entries:
- **Start**: asks "What do you want to do today?" and shows task cards (see [Start page](#start-page))
- **Documents**: For viewing, searching and managing processed documents
- **Sources and destinations**: Everything you set up once, grouped on one page (`/setup/overview`):
  sources and storage destinations (Integrations), email import and pipelines, plus shortcuts to the
  account sections for mobile devices, API tokens, shared links, privacy rules, your Tribe and your plan.
  The cards for sources, storage destinations and email import say how many you have set up and how many
  need attention (switched on but failing or paused); the card leads straight to that list

### Before you sign in

On a hosted service with user accounts, the start page tells visitors what DocuElevate does. Some parts depend on how the
instance is set up:

| Part | Shown |
|---|---|
| **Try the demo** | on a demo instance (`DEMO_MODE`) |
| **Create an account** | while registration is open (`ALLOW_LOCAL_SIGNUP`). It says "Start free for 30 days" when new accounts start with a trial (`TRIBE_BILLING_ENABLED`); the number comes from the plan |
| **What it costs** | when a payment provider is set up (`STRIPE_SECRET_KEY`); the prices come from the plan catalogue |
| **Your own AI key** | while accounts may use one (`AI_BYOK_ENABLED`) |

An installation at home (`HOME_MODE`) skips this page and opens the sign-in page.

### Start page

The start page greets you with "Hello <name>, what do you want to do today?" and shows only task cards.
Each card leads to one thing to do; a number on a card says how much is waiting. A card appears only
when it has something for you:

| Card | Shown | Leads to |
|---|---|---|
| **Prepare a scan** | always | printing separator sheets (`/account/separator-sheets`); the second link opens the scanner guide |
| **Check documents** | when documents failed, wait for review or were not filed everywhere, or a destination is paused | the work list with the most documents (`/attention/review`, `/attention/failed` or `/attention/delivery`) |
| **Upload** | always | the upload page |
| **Find a document** | when full text search is set up | a search field that opens the search page |
| **New year, new folder?** | from 1 December, when a destination files under a fixed year | the page where you let the folder follow the year or keep it (`/account/places`), see [Folder templates](FolderTemplates.md) |
| **Where are my documents?** | always | the list of folders your documents are filed in (`/account/places`) |
| **Manage Tribe** | when you are an admin of a Tribe | your Tribe's inbox when documents wait for an assignment, else its management page; with several Tribes the list of them |
| **Prepare taxes** | January to July, when tax and deadlines are switched on | last year's tax folder |
| **Deadlines** | when dates or payments are overdue or due within 14 days | the deadlines list |
| **Continue setup** | for a new account, until setup is complete or you hide it | the next open setup step |
| **Admin** | administrators only | the admin area |

The Start page can reuse your failed document and incomplete delivery counts for up to 30 seconds.
Deleting a document, retrying processing or delivery, or resolving a review clears your cached counts.
Changes to configured providers and storage targets can take up to a minute to appear.

On the right of the header you find:
- **Upload**: the button for adding new documents, available on every page
- Icons for **Help**, **Notifications**, the **language** and **dark mode**
- The **account menu** with **Account** (your personal settings, see [Your account](#your-account)) and **Sign Out**
- **Admin** (administrators only): opens the admin area at `/admin`

### One account at a glance

As an administrator, open **Admin → Accounts → Users** (`/admin/users`) and click an account, or click a name
under *Most active* on the admin overview. The account page (`/admin/users/<account id>`) shows:

- profile and plan, whether the account is blocked, its Tribes and when it was created
- the sign-in method (email and password, or single sign-on), the last sign-in and the last upload
- the account's AI switch and whether it uses its own AI or OCR key
- document counts: total, failed, not delivered, private and duplicates, storage used, and how many documents
  arrived and were processed with AI in the last 30 days
- its sources and destinations with their health (OK, error, paused, off)
- active sessions and API tokens, each with a **Revoke** button
- the latest audit entries for the account

The page shows numbers only. It never shows document names, titles or contents, integration settings or
credentials, so a private document stays private for administrators too. Revoking a session or token is written
to the audit log.

### Document statistics

As an administrator, open **Admin → Documents → Document statistics** (`/admin/statistics`).
The page counts documents you can see, including duplicates. Counts can take up to a minute to refresh.

- **Intake year** uses the time DocuElevate received the document. Importing an old archive can put many
  documents in the same intake year.
- **Document year** uses the `YYYY-MM-DD_` prefix of the AI-suggested filename or a date alone.
  A missing or invalid date goes in **Without a date**. Documents dated `2023-10-01` count toward 2023 and appear in a
  separate count because older extractions sometimes used this date as a placeholder.
- **Without AI metadata** counts missing or blank metadata. A document with metadata can still lack a date.
  **Without an embedding** counts missing or blank vectors, including `null` and `[]`, and shows their share
  of all visible documents. These counts can overlap.

On PostgreSQL versions before 16, the page looks for a filename in the stored text. Malformed or nested
metadata can give an incorrect document date on those versions.

#### Which features are used

The table at the end of the page shows for each feature when a person last used it, how many accounts used it,
and an assessment. It helps you decide what to switch off. Nothing is switched off by itself.

| **Assessment** | **Meaning** |
|---|---|
| Could be switched off | Offered for at least 90 days and not used in that time. |
| In use | Used in the last 90 days, or set up once and still at work, such as a webhook. |
| Too early to say | Offered for less than 90 days. |
| Stays on | Protects your documents or the sign-in, such as backups and the trash. |
| Switched off | Its switch is off on this installation. |

- Only actions of people count. What the AI or an automatic run creates does not.
- Most dates come from data that exists anyway. Deleted entries do not show, so check a feature by hand
  before you switch it off.
- Seven features leave no data of their own: search, questions to the archive, similar documents, duplicates,
  translation on request, GraphQL and the calendar feed. For these DocuElevate counts the uses per month and
  notes the last day. It stores no account, no search text and no document, so the column for accounts stays empty.
- The numbers stay on your server.

The switches are described under [Optional features](ConfigurationGuide.md#optional-features).

### Work lists

On **Start**, open **Check documents** (or go to `/attention/delivery`) to see your newest 500 affected documents,
grouped by destination and cause. A document can appear under more than one destination.
Open its name to see the summary and return to the list afterwards.

- If a document is too large, choose **Send smaller copy**, **Send in parts** or **Send a link instead**.
  The choices depend on the document and destination. Use **Check options for all** to check a large
  group. Only choices supported for every remaining document appear for the group.
  **Always do this for this destination** opens the integration settings for future deliveries.
- If sign-in failed, choose **Reconnect** first. When the destination is ready, use **Send again**
  for one document or **Send all again** for the group. Retries reuse the processed file and
  do not repeat OCR or AI extraction.
- Choose **Skip this destination** and confirm to stop trying this delivery for one document
  or the displayed group. Other destinations are unaffected. A document leaves this list
  after its last failed delivery has been resolved.
- **This destination is no longer connected** means that you deleted the destination or that it is no longer used.
  Nothing can be sent there, so you can only skip it. When you delete a destination, its failed deliveries leave the
  list by themselves.

The iPhone app shows the same groups with the destination and the reason, and has **Send all again** and **Send none**
for a whole group.

If only part of a group succeeds, the list marks the confirmed actions and keeps the remaining
rows available. Refresh to see the latest status before retrying.

Open **Documents that failed** (`/attention/failed`, reached from **Start → Check documents**) to open your failed documents grouped by cause.
The list shows the newest 500 entries, including copies. Each group explains what to do next.
Open a document to inspect it, retry one entry or use **Try all again** where a retry can help.
**Try all again** keeps each document at its current recognition level. **Process group one level higher**
raises each eligible document by one level and reports how many were already at the highest level.
Group retries skip documents with AI processing turned off. They run at low priority, with at most
two active tasks per account. The others wait in line until a slot is free, even if that takes many hours;
waiting is never reported as a failure.

If deletion is enabled, you can delete one entry, the displayed group or just the extra copies.
The newest entry represents each set of copies. When the file hash is missing, the list uses the
file name and size to identify possible copies. Check the entries before confirming deletion.

#### Unlock a password-protected PDF

Open **Documents that failed** (`/attention/failed`). Under **Password-protected PDFs**, enter the password
and select **Unlock** next to one document. You can also enter the password in the failure box
on the document page. The filed PDF will open without a password. By default, DocuElevate
uses the password for this request only.

If several PDFs share the password, select **Unlock all**. The result tells you how many
documents were unlocked and how many still need a different password. Successful entries leave
the list. You can make 100 manual attempts per account every 5 minutes. Checking all your
saved passwords counts as one attempt per document. If you reach the limit, wait before
trying the remaining files. If the check times out, select one label or try fewer documents.

DocuElevate keeps the encrypted file until processing succeeds. If the file was unlocked but
processing could not start, choose **Try again**. You do not need to enter the password again.

#### Check PDF protection

When a PDF needs an opening password, its owner can check **PDF protection** on the
document page. It shows the declared method, key length and XMP metadata protection setting when
available. AES is a modern method. RC4 is obsolete. Ask the sender for a newer copy if
needed. The method and key length cannot tell you whether the password is strong.
Older processing failures have no protection details until the file is processed again.
The display does not affect how DocuElevate handles your saved passwords.

#### Save and reuse PDF passwords

When unlocking your own PDF, select **Save this password for new documents**. In **What is it
for?**, enter a label such as “Bank statements”. Keep the password out of the label. DocuElevate
saves it once a document unlocks. On another protected PDF you can select the label or click
**Try my saved passwords**. Both options also work on the failed list. Editors of someone
else’s document can enter a password for that document only.

Open **Account → PDF passwords** or **Manage saved PDF passwords** in either unlock form to visit `/account/pdf-passwords`.
You can choose to automatically save successful passwords for your own documents. This is off
by default. You can provide a label or use the suggested document number and rename it later.
A known password keeps its existing label. Switching the option off leaves saved passwords
in place. Wrong passwords and passwords for someone else's document are never saved.

There is no fixed account limit. You can see when you added each password, when it last worked and how
often it was used. Passwords are stored encrypted and never shown again. You can rename a
label or delete an entry. To change the password, delete its entry and add it again.
If encryption is unavailable, you can still unlock a document without saving the password.

#### Try saved passwords again on locked PDFs

**Locked PDFs** at the top of `/account/pdf-passwords` lists all your documents that are still waiting for a
password. If you added a password after a PDF arrived, select **Try saved passwords again**. DocuElevate
checks every saved password against every PDF on the list and shows the result next to each one. A PDF that
opens is processed and filed as usual. The others stay on the list. Select a name to open the document and
enter a password just for it. More than 100 PDFs need several runs because of the limit of 100 attempts in
5 minutes.

For new protected PDFs, DocuElevate automatically tries the document owner’s saved passwords,
most recently used first. This also applies to shared intake. By default the automatic check
skips PDFs over 50 MB and stops after 20 seconds. If it cannot unlock a PDF, use the manual
controls above. After a failed or timed-out check, retrying the same document skips the automatic
check until the file contents or your saved passwords change.

### Your account

**Account** in the account menu opens the account area at `/account`. A sidebar (on small screens a
button above the page) leads to its sections:

| Section | Address | What you do there |
|---|---|---|
| **Profile** | `/account/profile` | Picture, name, contact email, language, theme, password, signed-in sessions |
| **Sign-ins** | `/account/logins` | Connect Google or another sign-in to your account, or disconnect it; shown only when such a sign-in is set up. See [how it works](SocialLoginSetup.md#connect-a-sign-in-to-an-existing-account) |
| **Privacy and AI** | `/account/privacy` | The AI processing switch, your own AI key and cloud OCR credentials, the automatic privacy rules, and a link to the list of services that receive your data (`/data-processors`) |
| **Tribe** | `/account/tribes` | Your Tribes, members and invitations |
| **Whom letters are about** | `/account/rules` | Say in your own words which letters concern whom, see why a letter was assigned, and correct the rule ([guide](howto/AssignmentRules.md)) |
| **Who reads my letters** | `/account/readers` | Let a member of your Tribe read all your letters, and take it back ([guide](howto/LetOthersReadYourLetters.md)) |
| **Where your documents are** | `/account/places` | The folders your documents are filed in, with a link where the service has one. It says so when a folder is in someone else's account and has to be shared with you |
| **How often the AI is right** | `/account/accuracy` | How many documents the AI read each month, on how many you corrected nothing, and which field you corrected most often |
| **Devices** | `/account/devices` | Phones and tablets connected through the mobile app |
| **API tokens** | `/account/api-tokens` | Tokens for scripts and other tools |
| **Shared links** | `/account/shared-links` | Links you created to share single documents |
| **Emergency folder** | `/account/emergency-folder` | Documents a trusted person may open in an emergency, after a waiting period ([guide](howto/EmergencyFolder.md)) |
| **Plan** | `/account/plan` | Your plan, usage and upgrades; shown only when the instance sells plans |
| **Delete account** | `/account/delete` | Delete your account after typing the confirmation phrase |

The former addresses (`/profile`, `/privacy-rules`, `/tribes`, `/devices`, `/api-tokens`, `/shared-links`,
`/subscription`) still work and redirect to the new ones, so bookmarks keep working.

On small screens the same entries are behind the menu button; **Upload** stays visible.
The dedicated full-text search page is still available at `/search`.

### Other Ways to Use DocuElevate

Beyond the web interface, DocuElevate is available through several additional clients:

- **Mobile App (iOS & Android)** — Capture documents with your phone camera or upload from your photo library. See the [Mobile App Guide](MobileApp.md) for setup and usage.
- **Browser Extension** — Send the PDF open in Chrome or Edge to DocuElevate with one click, or automatically for sites you choose. See the [Browser Extension Guide](BrowserExtension.md) for installation.
- **CLI Tool** — Upload, download, search, and manage documents from the command line or scripts. See the [CLI Guide](CLIGuide.md) for details.
- **REST & GraphQL API** — REST automation endpoints plus query-only GraphQL access for dashboards and integrations. See the [API Documentation](API.md).

## Uploading Documents

DocuElevate provides multiple convenient ways to upload documents to the system.

### Web Upload (Upload Page)

1. Navigate to the **Upload** page
2. **Drag and drop** files onto the upload area, or **click** the upload area to browse your files
3. Select files to upload (supported formats include PDF, Word documents, Excel spreadsheets, PowerPoint presentations, images, and more)
4. The system will automatically validate and upload your files
5. You'll see real-time progress for each file being uploaded
6. Your documents will be processed automatically according to the system configuration

#### Supported File Types
- **Documents**: PDF, Word (.doc, .docx), Excel (.xls, .xlsx), PowerPoint (.ppt, .pptx)
- **Images**: JPEG, PNG, GIF, BMP, TIFF, WebP, SVG, HEIC, HEIF
- **Text**: Plain text (.txt), CSV, RTF, HTML, Markdown
- **E-invoices**: XRechnung as plain XML (CII or UBL); any other XML is refused (see [E-invoices](#e-invoices))
- **Maximum file size**: 500MB per file

### Drag-and-Drop on Files Page

For even more convenience, you can upload files directly from the **Files** page:

1. Navigate to the **Files** page where you view your processed documents
2. **Drag files from your computer** and drop them **anywhere** on the page
3. A visual overlay will appear to confirm you're in drag mode
4. Release the files to begin uploading
5. An upload progress modal will appear in the bottom-right corner
6. The page will automatically refresh to show your newly uploaded files once complete

This feature allows you to quickly add new files without navigating away from your document management view.

### Email Attachments (IMAP Ingestion)

DocuElevate acts as an email *client* that automatically retrieves document attachments from one or more IMAP mailboxes. You do not need to set up DocuElevate as an email server — it simply polls an existing mailbox that you designate for document delivery.

**How it works:**
1. A document is sent as an email attachment to the configured mailbox (e.g. from a scanner, a colleague, or any email client)
2. DocuElevate polls the mailbox at the configured interval (typically every 1–5 minutes)
3. Email attachments in supported formats are automatically downloaded and enqueued for processing
4. Processed emails are marked with a label or star (Gmail) or tracked locally, so they are not re-processed

> **HP Scanners and MFPs (Scan to Email)**: Configure your scanner's "Scan to Email" feature to send scanned documents to a dedicated email account. Point DocuElevate at that mailbox using the IMAP settings. DocuElevate will retrieve the scanned PDFs automatically — no manual forwarding required.

#### Per-User IMAP Accounts (Email Ingestion Dashboard)

In addition to the system-wide IMAP mailboxes configured by the administrator via environment variables, each user can configure their own personal IMAP accounts directly from the **Email Ingestion** page (`/imap-accounts`).

**To add a personal IMAP account:**

1. Click **Sources and destinations** in the main menu and open **Email import** (`/imap-accounts`).
2. Click **Add Account**.
3. Fill in:
   - **Label** — a friendly name for this account (e.g. "Work Gmail", "Scanner inbox")
   - **IMAP Host** — your mail server hostname (e.g. `imap.gmail.com`)
   - **Port** — typically `993` for SSL or `143` for plain/STARTTLS
   - **Username** — usually your full email address
   - **Password** — your email password or app-specific password
4. Select **Use SSL/TLS** (recommended).
5. Click **Test Connection** to verify the credentials before saving.
6. Click **Add Account** to save.

**Microsoft mailboxes (Outlook.com, Hotmail, Microsoft 365):** Microsoft no longer accepts passwords or app
passwords from mail programs, so these mailboxes cannot be added with the form above. Click
**Connect Microsoft mailbox** instead, sign in with Microsoft and allow access. DocuElevate adds the mailbox with the
address you signed in with and keeps the sign-in fresh on its own. If Microsoft ends the sign-in (for example after a
password change), the mailbox shows an error and a **Sign in again** button. The button only appears when your
administrator has set up the Microsoft app registration (see [OneDrive setup](OneDriveSetup.md#reading-microsoft-mailboxes-imap-sign-in)).

**Gmail:** click **Connect Gmail**, sign in with Google and allow access to Gmail. This saves you from creating an
app password. As with Microsoft, the mailbox shows **Sign in again** when Google ends the sign-in. The button only
appears when your administrator has set up the Google client for it (see
[Google Drive setup](GoogleDriveSetup.md#reading-gmail-mailboxes-imap-sign-in)). An app password in the form above still
works.

**What is collected from a mailbox you signed in to**

Nothing is collected right after signing in. DocuElevate first shows the attachments of the last 30 days that it would
collect, with sender, date and subject. Click **Start collecting** to switch the mailbox on. **Not now** keeps it
waiting; the mailbox list then shows **See what would be collected**.

- DocuElevate collects the attachments of the last 30 days and every new one. Older mails are not read.
- Every file type DocuElevate can process is collected: PDF, Word, Excel, PowerPoint, OpenDocument, CSV, HTML, pictures
  and e-invoices. To narrow this down, choose an ingestion profile under **Edit**.
- **Text files are only collected when they read like a document:** enough text, a word such as invoice or contract, and
  a date or an amount. Signatures, logs and automatic reports are left out. The preview lists the text files that are
  left out.
- Small pictures (logos, icons, signature images) are left out, and so are mails you sent to other people.
- Gmail is read from "All Mail", Microsoft mailboxes from the inbox.
- **Your mailbox stays as it is.** Nothing is deleted, moved, labelled, starred or marked as read.
- **AI may read documents from this mailbox** can be switched off for each mailbox, in the preview or under **Edit**. It
  applies to documents that arrive afterwards.
- If you pause a mailbox and switch it on again later, the mails that arrived in between are collected too.
- When Google or Microsoft ends the sign-in, the mailbox rests until you click **Sign in again**.
- Deleting the mailbox in DocuElevate deletes the stored sign-in. For Google, DocuElevate also ends its access there,
  unless you use Google Drive with DocuElevate, because Google can only end both together. For Microsoft, remove the
  access in your Microsoft account under **Privacy → Apps and services**.

**Account options:**
- **Active** — when checked, the mailbox is polled on each cycle; uncheck to pause without deleting.
- **Delete emails after processing** — when checked, processed emails are permanently deleted from the mailbox instead of being marked as read/labelled.

**Quota limits** are determined by your subscription plan:

| Plan         | IMAP accounts |
|--------------|---------------|
| Free         | None (not available) |
| Starter      | 1             |
| Professional | 3             |
| Power        | Unlimited     |

The quota bar on the Email Ingestion page shows your current usage against your plan limit. If you have reached the limit, delete an existing account or upgrade your plan.

#### Integrations Dashboard

See the [Notion destination guide](Notion.md) for setup, private links, and
attachment limits. To search and retrieve documents from an assistant, use the
[read-only MCP adapter](MCP.md).

The **Integrations** page (`/integrations`) provides a unified view of all your configured ingestion sources and storage destinations. Instead of managing each integration type separately, you can create, edit, test, and delete any integration from a single dashboard.

**Opening the dashboard:** Click **Sources and destinations** in the main menu, then **Sources** or **Storage destinations**. Both open the Integrations page.

The page lists what you have set up at the top and the services you can add below, under **Available services**. If your plan limits the number of mailboxes or destinations, one line shows how many you use.

**Adding a service:**

1. Find the service under **Available services**. Filter by group or type part of a name, for example `mail` or `NAS`.
2. Click **Set up**. The form says what you need to have at hand and asks only for that. The name is already filled in, change it if you like.
3. Open **More settings** for everything optional, such as rules, companion files or size limits.
4. Click **Test Connection** to check your entries, then **Save**.

You can set up the same service more than once, for example for two accounts. Dropbox, Google Drive, OneDrive and Box ask you to sign in after saving. Box is listed once the operator has set it up ([guide](BoxSetup.md)); for Azure Storage see [this guide](AzureStorageSetup.md).

**Your existing documents:** After you connect a storage, DocuElevate asks whether the documents you already have should be copied there too. See [Bring your existing documents to a new storage](howto/CopyExistingDocuments.md).

**Managing what you have set up:**
- Below each name you see where the documents go, for example the server and the folder.
- Click **Edit** to change the settings or the sign-in.
- The **…** button holds the rest: test the connection, choose or check the folder, sign in again, delete.

### Learning from your corrections

DocuElevate remembers the fields you correct on a document (title, sender, recipient, type, tags, date, file name)
together with what the AI had suggested, and shows you under `/account/accuracy` how often that was needed. When the
operator also switches on `METADATA_LEARN_FROM_CORRECTIONS`, it learns from them: when a later document of yours names the same sender, the AI sees your last few corrections for that sender as examples,
so it does not repeat the same mistake. Only your own corrections are used, never those of other people in your
Tribe, and no text from other documents is sent along. Fields you had already corrected before are not counted twice.

### Prefer existing names

An operator can enable `METADATA_PREFER_EXISTING_NAMES` under **AI Services**. It is off by default. To try it,
upload a new document from a sender you have filed before and check the sender, type and tags in the document
details. For example, if the AI returns “stadtwerke münchen”, DocuElevate can restore “Stadtwerke München”.
Only differences in case, whitespace and accents are ignored. A new name is fine when none fits. Your manual
edits still win, and switching this on leaves previously filed documents alone.

DocuElevate looks at the 2,000 most recent other documents you own in the same Tribe. It sends the AI up to
20 common document types, 30 tags and 15 correspondents mentioned in the new text. It sends no text from
other documents. Unowned files and documents with protection level D2 or E contribute
no names. These suggestions add input tokens, which may affect cost.
Operators can [compare results and token use](ExtractionEvaluation.md#prefer-existing-names) before enabling it.

If delivery goes to Paperless-ngx, the suggestions can also include names visible to that destination's API
token. This includes the operator's Paperless server only when global delivery applies. A Paperless on a private
address needs the same operator permission as delivery (`INTEGRATION_ALLOWED_PRIVATE_HOSTS`). Up to a third of the
type and tag lists is kept for Paperless names that the new text mentions, so frequent local names do not crowd
them out. Workers cache names per owner and destination for about an hour. If a list fails or the three-second
lookup limit expires, extraction uses local names and any Paperless lists it read completely. Workers cache this
partial result for about five minutes. Suggestions do not change which names DocuElevate may create in Paperless.

### Import an existing Paperless-ngx archive

**Sources and destinations → Import from Paperless-ngx** takes over your Paperless documents with their text,
title, correspondent, type, tags and date, without OCR or AI. Start with a dry run. Step by step:
[Import from Paperless-ngx](howto/PaperlessImport.md).

### Scan apps and WebDAV

**Account → Scan apps and WebDAV** gives a scan app or scanner its own upload-only password. It works with apps that save
to WebDAV and with apps that upload to Paperless-ngx. Step by step: [Scan apps](howto/ScanApps.md).

### Scanner upload over SFTP

If your operator has switched it on, **Account → Scanner upload (SFTP)** gives you a login that a network scanner
can upload to. Every finished scan becomes one of your documents; there is no mail size limit, and uploads that
break off are thrown away. Step by step: [Scan over SFTP](howto/SftpScannerIntake.md).

### Watch Folders (Automatic Folder Ingestion)

Watch folders allow DocuElevate to automatically monitor directories for new files and ingest them without any manual action.

#### Test a Watch Folder

1. Open **Integrations** and choose **Test** on the source card, or **Test Connection** while editing a Watch Folder.
2. For Dropbox, Google Drive and OneDrive the test appears once the account is connected: choose **Save and connect**,
   sign in and choose a folder. **Choose folder** in the list opens the same page later.
3. If the test fails, complete missing settings, reconnect an expired account, or check the folder and its permissions.
   For an unreachable provider, check the address and network. Ask your administrator about blocked private hosts.

The test does not download, import or delete documents. You can try another folder without saving the change.
Stored credentials stay on the server. Enter fresh credentials or save the settings first if you change the server.
Google Drive, OneDrive, Nextcloud and WebDAV check the selected folder. S3 checks whether it can list the bucket
with the configured prefix. An empty prefix result is valid.

Local tests check the absolute path format only. The worker checks the actual mount and folder access during scanning.
In the one-container image an administrator's test also checks that the folder exists and can be read.

#### Local Watch Folders (including SMB/CIFS and NFS)

Mount a network share or local directory into the DocuElevate worker container and configure the path in `WATCH_FOLDERS`. DocuElevate scans the folder every minute (configurable via `WATCH_FOLDER_POLL_INTERVAL`) and enqueues any new documents it finds.

This is the recommended approach for:
- **HP Scanners / MFPs** using "Scan to Network Folder" — point the scanner at a shared folder that DocuElevate also has access to
- **SMB/CIFS shares** — mount the Windows/Samba share and add the path to `WATCH_FOLDERS`
- **NFS mounts** — works identically, just configure the mount path
- **Any local directory** on the server running DocuElevate

#### FTP / SFTP Watch Folders

DocuElevate can poll an FTP or SFTP directory for new files. Enable this with `FTP_INGEST_ENABLED` or `SFTP_INGEST_ENABLED` and set the corresponding ingest folder. DocuElevate downloads new files, enqueues them for processing, and optionally deletes them from the remote server.

See [Configuration Guide — Watch Folder Ingestion](ConfigurationGuide.md#watch-folder-ingestion) for full setup instructions.

### Webhook Ingestion (API Upload)

Webhook integrations allow external systems to push documents directly into DocuElevate
via the REST API. Instead of DocuElevate polling for new files, **your application sends
files to DocuElevate** using an HTTP request with an API token for authentication.

This is ideal for:
- **CI/CD pipelines** — upload build artifacts or generated reports
- **Scanner integrations** — push scanned documents from network scanners
- **Automation scripts** — send documents from any system with HTTP support

To set up webhook ingestion:

1. Go to **Integrations** and add a new **Source → Webhook** integration.
   The integration form shows copy-ready code snippets.
2. Go to **Account → API tokens** and create a personal API token.
3. Use the token to upload documents:

```bash
curl -X POST "https://your-instance/api/files/ui-upload" \
  -H "Authorization: Bearer de_your_token_here" \
  -F "file=@/path/to/document.pdf"
```

See the [API Documentation](API.md#api-tokens) for detailed API token management.

### API Tokens

API tokens provide secure, programmatic access to the DocuElevate API. Each user
can create multiple tokens, each with a descriptive name.

**Features:**
- **Multiple tokens** — create separate tokens for different scripts or integrations
- **Usage tracking** — see when each token was last used and from which IP address
- **Revocation** — instantly disable a compromised token without affecting others

**Managing tokens:**

1. Open **Account → API tokens** from the account menu, or go to `/account/api-tokens`.
2. Enter a descriptive name and click **Create Token**.
3. Copy the token immediately — it is shown only once.
4. To revoke a token, click **Revoke** next to it in the token list.

> **Security tip:** Create a dedicated token for each integration and revoke it
> immediately if compromised. Never share tokens or commit them to source control.

## Sharing Documents

DocuElevate lets you share individual documents with anyone via a secure,
time-limited link.  Recipients do not need a DocuElevate account.

### Creating a Shared Link

1. Open the document detail page (`/files/{id}`) and click the **Share** button
   in the Actions panel — this opens the Shared Links page with the file ID
   pre-filled.  Alternatively, go to **Avatar → Shared Links** in the navigation.
2. Enter the **File ID** you want to share (shown in the document detail URL).
3. Choose an optional **label** (e.g. "For Alice") to identify the link later.
4. Set an **expiry** — choose from 1 hour up to 30 days, or leave blank for a
   link that never expires.
5. Optionally set a **max downloads** limit.  Once that number is reached the
   link is automatically invalidated.
6. Optionally set a **password**.  Recipients will be prompted to enter it before
   they can download the file.
7. Click **Create Link** and copy the generated URL to share with the recipient.

### What Recipients See

When a recipient visits the `/share/{token}` URL they see a simple landing page:

- The document filename and optional label.
- Expiry date and remaining download count (if set).
- If the link is password-protected they must enter the password first.
- A **Download** button that serves the file directly.

If the link has expired, been revoked, or reached its download limit, the
recipient sees a clear "Link Unavailable" message.

### Managing Your Shared Links

The **Shared Links** management page (`/account/shared-links`, under **Account → Shared links**) shows all links you have
created with their current status:

| Status | Meaning |
|--------|---------|
| **Active** | Link is valid and can be used by recipients |
| **Expired** | Link's expiry date has passed |
| **Limit reached** | View/download count has been exhausted |
| **Revoked** | You manually deactivated the link |

Click **Revoke** next to any active link to immediately invalidate it.

> **Security tip:** Revoke shared links as soon as they are no longer needed.
> Use short expiry times and download limits for sensitive documents.

## Managing Documents

The **Files** page provides access to all processed documents:

1. Navigate to the **Files** page
2. Use the search box to find specific documents by filename, or the full-text search bar to search document content, metadata, and tags
3. Click on any file to view its details
4. Sort the list by any column by clicking on the column header

### Document status

Each document shows one status. Processing and delivery are tracked separately, so a destination that rejects a document does not mark the document itself as failed.

| Status | Meaning | What to do |
|--------|---------|------------|
| **Completed** | Processed and delivered to every configured destination | Nothing |
| **Delivery incomplete** | Processed correctly, but at least one destination did not accept it (for example a full Google Drive or a Paperless timeout). Hover the badge to see which destination and why | Fix the destination, then retry that destination on the file's processing page |
| **Failed** | Processing failed (OCR, metadata extraction, embedding or finalizing). The document needs a person | Open the processing page, check the error and retry |
| **Processing**, **Pending** | Still running or waiting in the queue | Wait |
| **Duplicate** | The same file was uploaded before | Nothing |

To find documents that still need a delivery, filter the Files page by **Status: Delivery incomplete**. Add a **Storage provider** to see only the documents that failed to reach that destination.

> **Tip:** When documents are being processed, a blue banner appears at the top of the Files page showing how many items are queued or currently processing. Files will appear in the list once their processing completes. Admins can click "View Queue" in the banner to open **Documents in progress**.

### Deadlines and payments

DocuElevate lists due dates, payments and contract dates it finds in your letters under **Deadlines**. On a payment
with payee, IBAN and amount in euros, **Pay** opens a QR code ("GiroCode") that your banking app reads; check payee
and amount against the letter before you confirm the transfer in your bank's app. Afterwards you can mark the
payment as paid. DocuElevate never starts a payment itself. Only you, as the owner of the document, see the IBAN.

Older documents have no dates yet. Open **Account → Calendar**, choose since when, and see how many documents a
run would read before you click **Start**. You can stop it any time and continue later; titles and file names of
those documents stay as they are.

### Contracts

**Contracts** (`/contracts`, linked from the deadlines list) shows loans, insurance, phone, energy, subscriptions and rent
as one row each: what it is, provider, price per period, why it still runs, and the newest letter. **By property** puts
the contracts of each of your properties together, such as the electricity of a rented flat; the others follow by kind.
**By kind** sorts all of them by loans, insurance, energy and so on. **By person** shows the contracts of each person; see below. The top shows what your active contracts cost per
month and the next three cancel-by dates; a confirmed contract's cancel-by date also appears in your deadlines.

Add a contract that came without a letter yourself: enter its start, minimum term and notice period, and DocuElevate works out
the last day to cancel and reminds you. See [Living on Your Own](howto/LivingOnYourOwn.md).
The same page explains what a new price means, how to check a utility statement, where your important papers are, and what to
do when something breaks.

When your Tribe has more people or you do somebody else's tax return, the page also shows **what each person pays per
month**; click a name to see the contracts. The name of the holder in the letters says whose contract it is, compared
with the people of your Tribes and those under **Account > Context for agents**. Contracts for the building of an owners'
association belong to the association, while your own monthly share is yours. What two people have together is a group of its
own, so nothing counts twice. Rent you receive stands under **Income** and is no cost, and prices in other currencies are not
added up. If a contract is with the wrong person, choose the right one under **Edit**.

Your properties are your projects that have an address (**Account > Context for agents** or **Projects**). A letter that names such an address
is sorted to it, and so is a contract whose holder is named after it, as with "WEG Gartenweg 5". Your home counts only when the contract is for the home itself, because most letters are sent there.
You can choose another property under **Edit**.

**Look for contracts** lets the AI read what DocuElevate knows about all your letters, sender by sender: title, date,
number, amounts and description, not the text. It appears when your administrator switched on
`CONTRACT_REVIEW_AI_ENABLED`. Contracts that a recent letter shows to be running are added as current, those with a
confirmed end as ended. Where the letters leave it open, the contract waits under **Unclear** until you confirm or end
it. After that DocuElevate looks at new letters every night. What you
edited, ended or took off the list stays that way, unless a later letter says that the contract has ended.

Prices keep the currency of the letters. A phone, energy, insurance or home contract in another currency than most of your
letters waits under **Unclear**, because it may belong to somebody with the same name. Whose contract it is comes only from
the letters: when they name nobody, the contract has no holder until you enter one.

Without this search, a contract, policy or price notice with a contract number appears under **Unclear**; confirm it, correct
the values, merge two rows that are the same contract, or mark it ended.

Did you cancel a contract yourself? Click **Cancelled** and enter the day and, if you know it, the last day. The contract
stays on the list until then.

Tickets, vouchers and gift cards do not start a contract. Older entries that look like one say so: click **Not a
contract**, or take them all off the list at once. **Not contracts** shows what you took off, with **Put back**.

Is a contract on the list twice? Click **Merge** on the entry you want to keep and choose the other one; the most similar
ones come first, and you can search the rest. The letters of both are together then, and later letters with either number
go there too. **Undo** next to "Merged with" takes them apart again at any time. When two entries are probably the same contract, for
example because they have the same number, the row says so. Nothing is merged without your click.

Under **How you pay** you can say whether a contract is paid by standing order, transfer or direct debit. DocuElevate
then [reminds you to change the standing order](howto/StandingOrders.md) when a letter announces a new amount.

### Regular mail that does not arrive

**What is coming up** shows your payments, deadlines and appointments as a list. **Calendar** at the top shows the same
tasks as a month: click a day to see its tasks and to mark them as paid or done.

When a letter that comes every month, quarter or year is missing, **What is coming up** asks **Is this mail still
coming?**. You answer with **Still coming**, **Not this time** or **No longer coming**. See
[Regular Mail That Does Not Arrive](howto/RegularMail.md).

**What is missing** puts these letters, missing bank statements, tax documents, property documents and receipts into one
list. The start page names it only when something is missing. See [What Is Missing](howto/MissingDocuments.md).

### E-invoices

An e-invoice carries its values as data, so DocuElevate reads them exactly, without OCR or AI: invoice number, date,
seller with VAT ID, buyer, net, tax and total, due date, payment method, the seller's IBAN and the service period.
These values win over what the AI reads; the AI only adds title and tags.

- **PDF with embedded XML** (ZUGFeRD 1.0, ZUGFeRD 2.x / Factur-X in every profile, XRechnung inside a PDF): upload or
  send it like any PDF.
- **Plain XRechnung** (XML in CII or UBL syntax, common from public authorities): upload it or send it by mail.
  DocuElevate makes a readable PDF page from it and attaches the original XML to that PDF.
- **Mail with a PDF and a separate XML**: both become one document. The XML goes into the PDF with the same name,
  or into the only PDF of the mail.
- **Other XML** (for example DMARC reports) is refused on upload and skipped in mail, as before. Watch folders and
  Dropbox imports still skip XML.

Only invoices you pay by transfer appear under **Deadlines**; invoices paid by direct debit or card do not.

### Check, change and split a stack scan

When a scan looks like several documents, DocuElevate proposes where to split it. Open `/files/splits` (linked from the Documents page while proposals are open).

1. Click a page to see it large. Browse with the arrow buttons or the arrow keys; you move through the whole scan, from one part into the next. The numbers below the page show the parts as colored groups.
2. Correct the parts. The scissors between two pages start a new document there. The link symbol on a part joins it with the part before it. Both also work in the large view, and **Undo** takes a change back.
3. If the proposal is far off, click **Recalculate** and say whether you want fewer or more parts.
4. In the new interface every letter shows whom it is for, read from the address. Tap the name to choose somebody else in your Tribe. The letter then lies with them and goes to their own storage. You can still open it and bring it back on its page.
5. Click **Split into … documents** and confirm. Each part becomes a new document that is processed, filed and delivered like any new one. The whole scan stays; delete it yourself once the parts look right.

**Letters for others in your Tribe.** If you scan the post for everyone, open your scanner or mailbox under **Integrations**, then **Advanced options**, and tick **Give letters to the member of my Tribe they are addressed to**. From then on a new letter that clearly names one other member lies with that person and is filed in their storage. You can still open it. To take it back, open the letter, tap **For** and choose **Bring it back to me**; a copy already in the other storage stays there. Letters that are private, that name several people, or that wait on the split page are left alone. Recognition compares the text with the names and numbers in the Tribe's profiles and uses no AI.

**Split any document.** Did two letters end up in one PDF and nobody asked you? Open the document and tap **Split into letters** below the page. Tap the scissors where the next letter begins, then **Split into … letters** and confirm. The old version in one piece stays, also in your storage. Once the letters have been read, a link on the same page takes you to it, so that you can delete it there or everywhere.

If you answer the question about a scan with **Split is right** (on a card, in the app or with the link in the mail), it is split as proposed a minute later. Until then you can take the answer back. An assistant that answers for you only leaves a note; the scan is not split.

**Don't split** keeps the scan in one piece, **Later** puts it aside. Pages marked "Left out" are separator sheets or blank pages; open one and click **Keep this page** if it belongs to a document. Split scans and their documents are listed under **Split**.

**Invite people into your Tribe.** A Tribe admin sends the invitation under **Manage Tribe → Invite**. The link opens a page that says who invites into which Tribe. After signing in, the invitation is accepted by itself.

**Remove somebody from your Tribe.** A Tribe admin does this under **Manage Tribe**. The person keeps the documents they own: these move to their personal space, and the others no longer see them unless a document was shared with them by name. The question before it says how many documents that concerns. Post that still waits in the Tribe's inbox stays there. Removed by mistake? The operator can [move the documents back](CLIGuide.md#tribe-departures-who-was-removed-from-a-tribe).

**First visit after an invitation.** Invited people do not see the setup wizard. One page tells them how their mail gets here, where their documents are and that they have nothing to set up for the post that is scanned in the Tribe. The first button leads to their documents. **Add my own post** is for members who also get post somewhere else, for example at an address of their own: it leads to the [guided setup](howto/GuidedSetup.md), and its steps then wait on their start page. People who create their own account still get the full wizard.

![Welcome page for an invited member, in German](images/welcome-member.png)

**A short tour.** In the new interface, invited people then see a tour of five short steps: their post, finding a letter, adding one, the Tribe and their account. It opens by itself on the start page or the letter list until they finish or skip it, also for members who joined before the tour existed. Everybody can open it again with **Tour** in the account menu.

**Choose the Tribe you work in.** If you belong to a Tribe, the menu has a selector with **All Tribes**, your personal space and each of your Tribes. The choice is remembered for your account and decides three things:

- **Uploads.** What you upload on the website or with the iPhone app goes to the chosen Tribe. While a document is being processed, only you see it. Your privacy rules are applied first, then it moves to the Tribe and its members can see it, unless it is private. If processing fails, or you have left the Tribe in the meantime, it stays in your personal space. Splitting or merging documents of one Tribe keeps the new ones in that Tribe.
- **Lists and search** show only documents of the chosen Tribe. A line above the list says so.
- **Plan.** If the operator uses plans per Tribe, the upload counts for that Tribe's plan.

With **All Tribes** you see everything you may see, and uploads go to your personal space. Changing the selection never moves documents that are already there, and nobody gets to see more than before. The [iPhone app](MobileApp.md#the-tribe-you-work-in) has the same selection in its profile, and changing it in one place changes it in the other. Mailboxes, watched folders, phone folders, the browser extension and API tokens do not follow the selection.

**Members without a sign-in.** Someone can be a member with documents and destinations before they ever sign in. The member list then says "no sign-in yet". **Give access** sends that person an invitation mail. They open the link and continue with Google or Apple; from then on that sign-in opens the existing profile. Their Google or Apple address may differ from the invited address. It is used only for signing in: DocuElevate does not store it and keeps sending mails to the address of the profile. Only the link in the mail can do this, not the link a Tribe admin copies, so nobody else can take over the profile. It needs Google or Apple sign-in on this instance ([setup](SocialLoginSetup.md)) and working mail.

**The app for members without a sign-in.** A Tribe admin can connect the iPhone app for such a member: **Manage Tribe → Connect app → Show QR code**. On the member's phone, open the app, choose "Sign in with QR code" and scan it. The code works once, for two minutes. The app then shows that member's documents, answers questions about them and adds new ones. It cannot change settings, create tokens, manage the Tribe or delete the account, and it does not show documents of protection level E. The member gets a mail about it. The admin sees the phones connected this way on the same page and can disconnect them. Whoever can sign in connects their phone themselves under **Account → Devices**.

**What an invited member gets by mail.** A member whose profile exists already gets a mail in their own language: who invites them, how many documents are waiting (only the number, no titles or senders) and one button. Replies go to the inviter. If the server knows where the app is (`MOBILE_APP_URL`), three more steps follow:

1. The mail also links to the app.
2. A few minutes after the first tap on that link, a second mail brings a code. In the app, tap "Sign in", then "I have a code from an email", and enter it. The code works once, for 30 minutes; a new one can be requested in the same place. It gives the same limited rights as the QR code above and does not sign in a browser.
3. A last mail says that a phone was connected, with a button to disconnect it.

Whoever does not use the code gets one new code after three days, then no more mails. Codes stop working when the invitation is withdrawn or expired, or once the member has a sign-in of their own.

**Let someone else distribute the post.** The role **Routing manager** is for a member who hands out the shared post without running the Tribe. Under **Tribe** they find the inbox, the people and households, and the history. They can give waiting documents to members and maintain names and numbers. They cannot invite or remove anyone, change AI settings, keys or shared sources, or start the carve-out. The role opens no documents: in the inbox they see the title, and for confidential letters only the number. If they give a document to themselves, it belongs to them like any other, and the history shows it.

**Try a change before you save it.** Under **Tribe → Sort by person**, **Try it first** compares the newest 100 waiting documents with and without your change and lists those that would be recognised differently. Nothing is saved or assigned.

**History and undo.** **Tribe → History** lists every change of people and households, of the AI rule for shared sources, of roles and of forgotten numbers, with who did it and when. It also lists every document that left the inbox: who got it, why, and which state of the rules applied. **Undo** takes a rule change back. If the same thing was changed again since, undo the newer change first. Handing over a document cannot be undone there, because it belongs to its new owner; they can give it to someone else on its page. The history starts with this version and names no document titles. Entries about a person go when their account is deleted.

**Colours for people.** In a Tribe every person has their own colour. You see it next to the name on the Tribe page and as a band on separator sheets printed for that person, so in a paper stack you see at once whose post comes next. A Tribe admin changes colours on the Tribe page under **Members**. A black-and-white printer works as well: the name is always printed on the sheet.

**Whose letter is it?** A letter behind a sheet "For: Julia" lies with Julia and goes to her destinations. The person who scanned it can still open it and bring it back. With "For: Julia, Chris" it lies with both.

**Copy for the person who scanned it.** A letter that is only for others is also filed in the storage of the person who scanned it. A Tribe admin can switch that off for the whole Tribe under **Manage Tribe → Letters for others**. New letters of this kind are then filed only with the people they are for. If none of them has connected a storage, the letter is still filed with the person who scanned it. Files that are already in a storage stay there, and a destination of a project still gets the letters of that project.

Only the owner of a scan or someone with edit rights can split it. A Tribe admin can correct the proposal of a shared scan.

### Original and changes

The file that came in never changes. When a scan is straightened or somebody turns a page, DocuElevate makes a new
version. On the page of a document, **Original and changes** lists the original and all versions with what was changed,
when and by whom. You can open or download each one, compare two of them page by page, and use an earlier one again.
Going back makes a new version too, so nothing is lost. Everybody who may see the document sees the list; going back
needs the right to edit it. More in [Original and versions](howto/DocumentVersions.md).

### Merge single-page scans

Older scans sometimes hold one letter as several files, one page each. Open `/files/merges` (linked from the split proposals page, and from the Documents page while proposals are open):

1. Click **Check only** to see how many of your recent single-page files look like pages of one document. Nothing is saved.
2. Click **Find and keep proposals** to keep the proposals for review.
3. Each proposal shows the first page of every file in the order they would be merged. Click **Merge** to create one new document from them, or **Not one document** to drop the proposal.

The merged document is filed and delivered like any new document. The single files stay as they are, so you can delete them yourself once the merged one looks right. Only your own files of the same Tribe and privacy setting that arrived within a few minutes of each other are proposed together.

### Papers you keep

Give a paper that stays in a folder a number and write it on the sheet. Typing the number into the search then shows the
letter and the place of the paper. See [Find the paper again](howto/PaperOriginals.md).

### Trash

Deleting a document from the Documents page moves it to the trash instead of removing it right away. A banner lets you undo the delete. You find all deleted documents under **Trash** (`/trash`), next to the Documents heading.

Before a document is deleted, DocuElevate looks where you filed copies of it and asks:

- **Delete everywhere** also deletes the copies at the storages it names. This works for Dropbox, Google Drive, OneDrive, Notion, Paperless, S3, WebDAV, Nextcloud and SFTP destinations that you connected yourself and that are switched on.
- **Delete only in DocuElevate** leaves the copies where they are.

The same choice is on the question cards ("Needs you"), in the search results and on the page of a letter. Without a copy that can be deleted there is just one button. Some copies always stay, and the question says so: what went out by mail or to another kind of storage, and copies that other people received.

DocuElevate starts deleting at the storages after 20 seconds, so **Undo** right away leaves them alone. A copy also stays, with the reason in the trash, when:

- the file was changed at a storage without a trash of its own (WebDAV, Nextcloud, SFTP, S3 without versions),
- another document uses the same copy, or several files could be meant,
- Paperless has no trash (older versions).

In the trash:

- **Restore** puts a document back in your list and in search, and brings deleted copies back: from the trash of the storage where it has one, otherwise by filing the document again.
- Below each document you see what happened to its copies. If a storage did not answer, DocuElevate tries again for a few hours and then tells you. **Delete in … too** tries once more, or deletes the copies later if you first chose only DocuElevate.
- **Delete now** removes it for good, including its files. This cannot be undone.
- **A scan you split into letters:** its original stays as proof, because the letters were never received on their own. The scan leaves lists and search, and everything DocuElevate made from it is removed. You find the original under **Kept as proof** at the end of the trash page, where you can download it, also together with its time stamp if it has one, or remove it for good. **Delete now** asks whether to keep it. It goes by itself with the last letter made from it.
- **A mail with several attachments:** the stored mail stays until the last document from it is deleted for good. It still holds the attachment you deleted. **Delete everything** removes the mail as well.
- Documents in the trash are removed for good after 30 days, together with their files on the server. Copies that are still at your storage destinations stay, and backups keep theirs until they expire. The operator can change this with `TRASH_RETENTION_DAYS`. Documents under legal hold are never removed automatically.

Documents in the trash do not show up in lists, search, counts or the MCP and API results.

## Documents in Progress (Admin)

**Admin → Documents in progress** (`/admin/queue`) answers the question "where is my document?". It lists your own documents in three groups:

- **Needs you**: documents that got stuck in the last 24 hours. Each one says in plain words why, and shows only the buttons that can help:
  - For text recognition and AI it names the service (for example Microsoft Azure or Tesseract on your own server), what went wrong there, and the service's own message.
  - A locked PDF asks for its password. A damaged, mislabelled or oversized file needs a new upload, so there is no **Try again**, but you can move the entry to the trash.
  - A refused key or a missing setting leads to the settings. A document the AI refused can be read with the next AI level, if there is one.
  - **Try again** appears when a service was unreachable or busy, or when one more attempt can really change something. It disappears when DocuElevate has already tried three times by itself with the same error.
  - A storage that did not get the document offers what fits: make it smaller, split it, send only a link, connect the storage again, try again, or leave it out.
  - Older entries may not have a stored reason. The page says so; after one more attempt the reason is there.
  - **All documents that are stuck** opens the full work list.
- **In progress**: the current step in plain words, how long it has taken, and which of the five parts (arrived, read the text, understand the content, give it a name, file it) the document has reached. When nothing has happened to a waiting document for an hour, a button starts it again.
- **Just finished**: documents that arrived in the last 24 hours, with the places they were filed at. For a duplicate there is a link to the first copy, and a stack scan says into how many documents it was split.

DocuElevate gives documents a new name. The list therefore also shows the name a document was uploaded with, and the search field finds it by either name, however old it is.

The list updates every 10 seconds. Administrators see only their own documents here. For other accounts the page shows how many documents are running, but no names. **Technical details for the operator** shows the number of workers, running tasks and the length of each queue.

## Searching Documents

DocuElevate provides two ways to search your documents:

### Search on the Documents Page

The **Documents** page (`/files`) has one search field above the list. It finds documents by file name and, when full-text search (Meilisearch) is available, also by content: OCR text, title, tags, sender, recipient and document type. Type a term and press Enter. If full-text search is switched off or not reachable, the field still filters by file name.

- **Filter** opens the filters (status, MIME type, date range, storage provider, tags, OCR quality). Active filters appear as chips below the search field; the × on a chip removes that filter.
- **Saved Searches** is a dropdown next to the search field. It lists your saved searches and saves the current search and filters under a name.
- **Advanced search** opens the dedicated search page with the current term.

Open a document and choose **Back to documents** to return to the same search, filters, sort order and page.
Each browser tab remembers its own list. From a work list, the link reads **Back to the list**.
Without JavaScript or browser storage, the link opens the unfiltered Documents page.

The status column uses plain words: **Filed** (processed and delivered), **Processing** (waiting or being processed), **Needs attention** (processing failed, or a destination did not receive the file) and **Duplicate**. Hover over a status, or move to it with the Tab key, to read the reason.

If several processing steps failed, the tooltip shows the latest step with a recognized cause, such as a password-protected PDF or a missing file. If no cause is recognized, it shows the latest failed processing step and its error. Delivery errors are tracked separately.

### Dedicated Search Page

For a more focused content-finding experience, use the **Search** page (`/search`). It is reached through the **Advanced search** link on the Documents page:

1. Navigate to the **Search** page
2. Type your query into the search box — results appear automatically as you type (or press Enter)
3. Use the **content-finding filters** to narrow results:
   - **Document Type** — e.g. Invoice, Contract
   - **Tags** — filter by a specific tag
   - **Sender** — filter by sender / absender
   - **Language** — filter by ISO language code (e.g. `de`, `en`)
   - **Text Quality** — filter by OCR text quality (High, Medium, Low, No text)
   - **Date From / Date To** — restrict results to a date range
4. Results are displayed in a Google-style format showing:
   - **Document title** (linked to the file detail page)
   - **Filename**
   - **Document type**, **sender**, and **tag** badges
   - **Content preview** with highlighted matching terms
5. Use pagination to browse through large result sets

### Ask Your Archive

If the operator has switched it on, **Ask a question about your documents** on the start page, the search page or
**Find** opens `/ask`. Ask in your own words, for example "Which invoices over 500 euros did I get last month?". The
answer links every document it uses. See [Ask your archive](howto/AskYourArchive.md).

### Search over the API

API clients can choose `mode=keyword`, `mode=semantic`, or `mode=hybrid` on
`GET /api/search`. Hybrid mode also finds documents that say the same in other words.
The operator can make it the standard for everybody, and administrators can request
`debug_ranking=true` to see why a document got its place. See
[How search results are ranked](SearchRanking.md).

Search results also support bulk actions. Select individual documents on the current page, or use **Select all matching** to select every document returned by the current query and filters across all result pages. You can then reprocess or delete the selection in one action. Reprocessing progress is saved in the browser and restored when you return to or reload the Search page, so a long-running operation is not lost when the page is closed.

### Saved Searches

Both the **Files** and **Search** pages support **saved searches** — named filter presets you can create and reuse:

1. Apply your desired filters (and optionally a search query on the Search page)
2. Click **Save Current** in the saved searches bar
3. Enter a name for the saved search
4. Your saved search appears as a clickable tag — click it to restore its query, filters, and sort order
5. Use the pencil button to rename it and the star button to pin important searches ahead of the rest
6. Click the **×** button next to a saved search to delete it

On the **Search** page, saved searches store the full-text query (`q`) along with all active content-finding filters. On the **Files** page, saved searches store the file management filters (filename search, MIME type, status, etc.).
Saved searches are private to your user account for now; organization-shared smart views are planned for a later permissions model.

The search page is also accessible via URL with a pre-filled query: `/search?q=invoice`

### Document summary

Open a document to see processing failures and delivery errors above the document details.
The summary explains the cause and shows the failed step and its error. Owners and editors
can choose **Process again**, or **Process again with cloud OCR** when cloud OCR is available
for this document. The page checks the queued task every five seconds for up to five minutes.
You can refresh the page later if the task is still running.

Choose **Edit details** to correct metadata in place. Save the changes or choose **Save and file again**.
The back link still returns to your filtered list.

For incomplete deliveries, choose **Send again** beside the failed destination to retry just
that upload with the existing processed PDF. This skips recognition and metadata extraction.
The owner can delete the entry when deletion is enabled and there is no legal hold.

#### Recognition levels

The summary shows the level used for recognition. On the summary, the review page and the failed
documents list, **Process again** keeps this level. For a difficult scan, choose **Process more
thoroughly** to try the next level. This can take longer. If all three levels are available, one
click takes a document from **Standard** to **Thorough**. After that run, a second click can take
it to **Maximum**. The second button appears only when a higher level is available.

Automatic processing uses the configured default level. A low confidence score or a failure never
triggers a higher level. If you use your own AI key, **Process again** uses that key and there is
no level choice. Documents that cannot use AI have no recognition level buttons.

### File Detail View

When you click on a file, you'll see a comprehensive detail view with the following sections:

#### File Information
This section displays metadata about the file:
#### File Information
This section displays metadata about the file:
- File ID and original filename
- File hash (SHA-256)
- File size and MIME type
- Creation timestamp
- Original file path and status (shows if the immutable original is available)
- Processed file path and status (shows if the final processed file is available)

#### Extracted Metadata (GPT)
If metadata has been extracted by GPT, this section displays structured information including:
- **Document Type**: Classification (Invoice, Receipt, Contract, etc.)
- **Suggested Filename**: AI-recommended filename based on content
- **Document Date**: Extracted date from document
- **Sender (Absender)**: Sender or issuing party information
- **Recipient (Empfänger)**: Recipient information
- **Amount (Betrag)**: Financial amounts (for invoices, receipts)
- **Account Number**: Bank account information
- **Tags**: Document categories and labels

**Show JSON**: Click this button to toggle the full metadata in JSON format. This is useful for:
- Viewing all extracted fields at once
- Debugging metadata extraction issues
- Copying metadata for external use
- Understanding the complete data structure

#### Correcting document metadata

Open the document detail page and choose **Edit** in **Document Metadata**.
You can change the title, type, sender, recipient, communication type, date, tags
and suggested filename. Separate tags with commas. Check the suggested filename
too if you want it to reflect a corrected date or title.

- **Save** updates the document and resolves pending reviews. Future automatic
  processing keeps the fields you changed. The confidence score still describes
  the original recognition.
- **Save and file again** also creates a PDF with the saved metadata and sends
  it to the owner's configured destinations. This skips OCR and AI. Copies already
  delivered under the old name remain there.

Owners and editors can make corrections. Viewers can read the metadata.

#### Document Previews
View your documents with type-specific viewers:
- **Original Document**: The immutable original file as first ingested, before any processing
- **Processed Document**: The final file with embedded metadata

**PDF Preview (pdf.js)**:
- In-browser PDF rendering via pdf.js — no native browser PDF plugin required
- Page navigation controls (previous / next) with page counter
- High-quality canvas-based rendering that works consistently across browsers
- Side-by-side comparison of original vs processed versions on the detail page

**Image Preview (JPEG, PNG, TIFF, WebP)**:
- In-browser image display with zoom and pan controls
- Zoom in / out buttons and mouse-wheel zoom
- Click-and-drag panning for large or zoomed images
- Reset button to return to the original size
- Zoom percentage indicator

**Text File Preview**:
- Syntax-highlighted display with line numbers
- Monospace font for readable code and data
- Copy-to-clipboard button for the full text content
- Supports plain text, CSV, source code, and other text MIME types

**View Extracted Text** buttons below each preview to see the full text content

**Text Extraction Modals**: Click "View Extracted Text" to open a fullscreen modal showing:
- Complete extracted text from OCR or PDF text layer
- Dark-themed, scrollable display for easy reading
- Copy-friendly pre-formatted text
- Close by clicking the close button or clicking outside the modal

**Note**: The original file is stored in an immutable archive (`workdir/original/`) and is never modified. The processed file is stored in `workdir/processed/` with the suggested filename and embedded metadata.

#### Processing History
View the complete processing history with a timeline showing:
- Each processing step that was executed
- Status of each step (success, failure, in progress, pending)
- Error messages for failed steps
- Timestamps for each operation

**Retry Processing**: If a file's processing has failed, you can use the "Retry Processing" button to reprocess the entire file. This is useful when:
- External API services (like the configured AI provider) had temporary issues
- Network connectivity was lost during processing
- Configuration has been updated and you want to reprocess with new settings

**Force Cloud OCR**: For files with low-quality embedded text, you can use the "Reprocess with Cloud OCR" option to force high-quality Azure Document Intelligence OCR processing, even if the PDF already contains embedded text. This is useful when:
- The embedded text quality is poor or contains errors
- OCR accuracy needs to be improved
- The embedded text is corrupted or garbled
- You need the highest quality text extraction possible

#### Process Flow Visualization
The process flow visualization shows a visual representation of the document processing pipeline:
- **Green indicators**: Successful stages
- **Red indicators**: Failed stages with error messages
- **Gray indicators**: Stages that were not executed (e.g., because a previous stage failed)

This helps you understand:
- Which processing path your document took (local text extraction vs. OCR)
- Where exactly the processing failed
- Which stages were skipped and why

#### File Previews
If your file is still available on disk, you can preview it directly in the browser:
- **Original File**: The immutable original file as it was first ingested
- **Processed File**: The file after metadata has been embedded (if processing completed)

Both previews support:
- In-browser PDF viewing with pdf.js (canvas-based, no browser plugin needed)
- Image viewing with zoom/pan for JPEG, PNG, TIFF, and WebP
- Text file viewing with line numbers for plain text, CSV, and source code
- Side-by-side comparison of original and processed versions
- Full text extraction viewing via modal overlays

**Quick Preview from File List**: On the main Files page, each file row includes an eye icon button that opens a slide-out side panel with a quick preview. This lets you:
- Preview PDFs, images, and text files without leaving the file list
- Navigate PDF pages within the panel
- Zoom and pan images
- Open the full document view or download the file from the panel footer

**View Extracted Text**: Each preview includes a button to view the complete extracted text in a fullscreen modal. When you click this button:
- The system extracts text from the PDF file on-demand using pypdf
- A loading indicator shows while extraction is in progress
- The extracted text is displayed in a scrollable, copy-friendly format
- The text is cached so subsequent views load instantly

This is useful for:
- Verifying OCR accuracy
- Searching within document content
- Copying text for external use
- Reading documents without downloading them

**Note**: The original file is stored in an immutable archive (`workdir/original/`) and is never modified. This ensures you always have access to the file exactly as it was uploaded, which is valuable for:
- Auditing and compliance
- Debugging processing issues
- Reprocessing with improved algorithms

Your operator can switch on time stamps for new originals. The document page then shows since when the original is proven
to be unchanged, see [Prove That an Original Was Not Changed](howto/ArrivalTimeStamps.md). A version
that you change gets a time stamp of its own.

## Document Processing Features

Depending on the system configuration, DocuElevate can perform:

- **OCR** - Extract text from images and scanned PDFs
- **Metadata Extraction** - Automatically identify document types, dates, and other key information
- **PDF Conversion** - Convert various file formats to PDF
- **Document Distribution** - Store documents in Dropbox, Nextcloud, or Paperless NGX

### Paperless-ngx Integration

If Paperless-ngx is configured, DocuElevate can automatically upload processed documents and set custom fields with extracted metadata:

1. **Automatic Upload**: After processing, documents are automatically uploaded to Paperless-ngx
2. **Custom Fields Support**: DocuElevate can automatically populate custom fields in Paperless with extracted metadata
3. **Flexible Field Mapping**: Map any extracted metadata field to any custom field in Paperless

#### Setting Up Custom Fields

**Basic Setup (Single Field)**:
```bash
# In your .env file
PAPERLESS_CUSTOM_FIELD_ABSENDER=Absender
```

**Advanced Setup (Multiple Fields)**:
```bash
# Map multiple metadata fields to Paperless custom fields
PAPERLESS_CUSTOM_FIELDS_MAPPING='{"absender": "Sender", "empfaenger": "Recipient", "language": "Language", "correspondent": "Correspondent"}'
```

**Available Metadata Fields**:
- `absender` - Sender/author
- `empfaenger` - Recipient
- `correspondent` - Issuing company (short name)
- `language` - Document language (e.g., "de", "en")
- `document_type` - Classification (Invoice, Contract, etc.)
- `reference_number` - Invoice/order/reference number
- `kommunikationsart` - Communication type
- `kommunikationskategorie` - Communication category
- And more...

**Requirements**:
- Create the custom fields in Paperless-ngx first (Settings → Custom Fields)
- The field names in your configuration must exactly match the names in Paperless
- Ensure `PAPERLESS_HOST` and `PAPERLESS_NGX_API_TOKEN` are configured

**How It Works**:
1. DocuElevate extracts metadata from your documents using AI
2. The document is uploaded to Paperless-ngx
3. After successful upload, custom fields are automatically populated
4. You can view the populated fields in your Paperless-ngx document details

## Processing Profiles

Processing profiles let you select defaults and OCR behavior for uploaded documents. The current processor still uses DocuElevate's system-managed execution flow; profiles do not yet act as an ordered workflow engine.

After routing selects a profile, DocuElevate stores an immutable execution-plan snapshot on the file. The processing-status view and per-step retry controls use this saved plan rather than the current profile definition. Editing a profile therefore affects future documents without rewriting the history or expected stages of documents already in progress.

At runtime, profile OCR settings are honored:

- `ocr_language`
- `force_cloud_ocr`

Other step entries, ordering, and enabled flags determine the saved status/retry plan for each new document and remain profile metadata for future worker-chain automation.

### Key concepts

| Term | Meaning |
|------|---------|
| **Pipeline / profile** | A named processing profile used for defaults and OCR behavior |
| **Step** | A profile setting entry. OCR config is applied at runtime; all enabled entries contribute to the file's immutable status/retry plan |
| **System pipeline** | Created by an admin; visible to all users as a shared default |
| **User pipeline** | Created by a regular user; private to that user |
| **Default pipeline** | Marked `is_default=true`; used automatically for new uploads |

### Managing your pipelines

1. Click **Sources and destinations** in the main menu and open **Pipelines**.
2. Click **New Pipeline** to create a profile, give it a name and optional description.
3. Expand the profile card and add an OCR setting when you need per-profile OCR behavior.
4. Mark a profile as **Default** so new documents use it automatically.

Profiles begin as drafts. Publishing validates the enabled steps and saves an
immutable numbered version. Later edits return the profile to draft without
changing files already using a saved execution plan. Published versions can be
restored when a configuration change needs to be rolled back.

### Confidence review

AI metadata includes an extraction confidence score. Documents below
`CONFIDENCE_REVIEW_THRESHOLD` (70 by default) are queued once for human review.
Open **Check documents** on the start page, or go to `/attention/review`. The list shows your own pending reviews, 25 per page. Sort by date
or confidence. **Nothing recognised** groups documents with zero confidence
or no text. **Unsure** shows the rest.

Open the document name for its summary or **Preview** to check the processed file
in a new tab. Use **Correct** to edit the details. Saving a correction closes
the review. **Process again** starts recognition and leaves the review open.

Choose **Looks right** to confirm the result or **Not needed** to dismiss the
review. You can apply either action to selected rows, including all documents
on the current page. Neither action deletes the document.

See `docs/ExtractionEvaluation.md` for the CI-friendly quality dataset and baseline metrics.

### Available step types

| Step Type | Description |
|-----------|-------------|
| `ocr` | Applied at runtime. Supports multi-language configuration and force-cloud OCR |
| `convert_to_pdf` | Metadata only today. Conversion runs in the system-managed flow |
| `check_duplicates` | Metadata only today. Duplicate handling uses global settings |
| `extract_metadata` | Metadata only today. Metadata extraction runs in the system-managed flow |
| `embed_metadata` | Metadata only today. PDF metadata embedding runs in the system-managed flow |
| `compute_embedding` | Metadata only today. Embedding runs in the system-managed flow |
| `send_to_destinations` | Metadata only today. Destination uploads use configured integrations |
| `classify` | Metadata only today. Classification rules use their own settings |

#### Classify step – rule-based document classification

The `classify` step assigns a category to each document by evaluating **built-in** and **custom** classification rules.  Rules are matched against three signals:

- **Filename patterns** — regex matched against the original filename (e.g. `(?i)invoice` matches filenames containing "invoice").
- **Content keywords** — pipe-separated keywords matched against the OCR text (e.g. `invoice number|amount due`).
- **Metadata match** — `field=value` matched against existing AI metadata (e.g. `document_type=Invoice`).

**Pre-built categories** include: Invoice, Contract, Receipt, Letter, Report, Bank Statement, Tax Document, Insurance, and Payslip.  You can also define your own custom categories.

The classification result is stored in the document's `ai_metadata` under the `classification` key with the matched category, confidence score, and list of matched rules.  If no `document_type` was previously set by AI metadata extraction, the classify step will also populate it.

> **Tip:** Manage custom classification rules via **Settings → Classification Rules** or the `/api/classification-rules/` API.  See the [API Documentation](./API.md#classification-rules) for details.

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `use_builtin_rules` | boolean | `true` | Include the pre-built classification rules |

#### OCR step options

The `ocr` step supports two optional configuration fields:

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `force_cloud_ocr` | boolean | `false` | Always run OCR even if the PDF already has embedded text |
| `ocr_language` | string | `"auto"` | Language(s) to use for OCR text extraction (see below) |

**`ocr_language` — per-pipeline language override**

This option enables manual language control per profile, overriding the global Tesseract/EasyOCR language settings for all documents processed by that profile. The following values are supported (28 languages total):

| Value | Language | Value | Language |
|-------|----------|-------|----------|
| `auto` | Auto (use system default) | `jpn` | Japanese |
| `ara` | Arabic | `kor` | Korean |
| `chi_sim` | Chinese (Simplified) | `nor` | Norwegian |
| `chi_tra` | Chinese (Traditional) | `pol` | Polish |
| `ces` | Czech | `por` | Portuguese |
| `dan` | Danish | `ron` | Romanian |
| `nld` | Dutch | `rus` | Russian |
| `eng` | English | `spa` | Spanish |
| `fin` | Finnish | `swe` | Swedish |
| `fra` | French | `tha` | Thai |
| `deu` | German | `tur` | Turkish |
| `ell` | Greek | `ukr` | Ukrainian |
| `heb` | Hebrew | `vie` | Vietnamese |
| `hin` | Hindi | | |
| `hun` | Hungarian | | |
| `ita` | Italian | | |

> **Notes:**
> - The language override applies to **Tesseract** and **EasyOCR** providers. **Azure Document Intelligence** and **Mistral OCR** perform automatic language detection regardless of this setting.
> - For multi-language documents with Tesseract, combine codes with `+`, e.g. `eng+deu`.
> - Setting `ocr_language` to `auto` or leaving it unset uses the global `TESSERACT_LANGUAGE` / `EASYOCR_LANGUAGES` environment variables.

### Assigning a profile to a file

You can assign (or change) the pipeline for an individual document via the file detail page or the API:

```bash
POST /api/files/{file_id}/assign-pipeline?pipeline_id=3
```

Pass no `pipeline_id` to clear the assignment and fall back to the system default profile.

### Admin: system-wide pipelines

Admins can create **system pipelines** that appear in every user's pipeline list. These can be set as the global default so all users benefit from a consistent processing profile. Navigate to **Pipelines** and check the **System pipeline** box when creating a new one (admin only).

### Conditional routing rules

Routing rules automatically assign incoming documents to the right profile
based on their properties — no manual pipeline selection required.

**How it works:**

1. Define one or more routing rules via the API
   (`POST /api/routing-rules`).
2. Each rule specifies a **field** to inspect, an **operator** (condition),
   a **value** to compare against, and a **target pipeline**.
3. During initial ingestion, rules are evaluated **in position order**
   (lowest first) using the fields that are already known before OCR and
   metadata extraction: `file_type`, `filename`, and `size`.  The first
   matching rule wins and the document is routed to that profile.
4. If no rule matches, the document is processed by the default pipeline.

**Available fields:**

| Field | Description |
|-------|-------------|
| `file_type` | MIME type, e.g. `application/pdf` |
| `filename` | Original filename |
| `size` | File size in bytes |
| `document_type` | AI-classified type (Invoice, Contract, …); available after classification |
| `category` | Alias for `document_type`; available after classification |
| `metadata.<key>` | Any key from the AI-extracted metadata JSON; available after classification |

**Available operators:**

| Operator | Description |
|----------|-------------|
| `equals` / `not_equals` | Exact match (case-insensitive) |
| `contains` / `not_contains` | Substring match (case-insensitive) |
| `regex` | Full Python regex match (case-insensitive) |
| `gt` / `lt` / `gte` / `lte` | Numeric comparison (greater/less than) |

**Example:** Route invoices to one pipeline and large files to another:

```
Rule 1: field=document_type, operator=equals, value=Invoice, target_pipeline=3
Rule 2: field=size,          operator=gt,     value=1048576, target_pipeline=5
```

At ingestion time, Rule 2 can select the initial profile because file size is
known before processing starts.  Rule 1 depends on AI classification metadata,
so it is available for dry-run evaluation and post-classification routing logic
rather than initial profile selection.

You can test your rules without actually routing a document using the
**evaluate** endpoint (`POST /api/routing-rules/evaluate`).  For the full
API reference, see [API Documentation](API.md#routing-rules).

## Comments & Annotations

The file detail page includes a **collaboration panel** for threaded
comments and PDF annotations, allowing team members to discuss documents
directly within DocuElevate.

### Comments

The **Comments** panel is on the left side of the collaboration section at
the bottom of the file detail page.

#### Viewing Comments
Open any file's detail page (`/files/{id}/detail`). Existing comments load
automatically, displayed in a threaded tree — replies are nested under their
parent.

#### Adding a Comment
1. Type your comment in the text area at the bottom of the Comments panel.
2. Use `@username` to mention another user — an autocomplete dropdown
   appears as you type after the `@` symbol. Use arrow keys and Enter to
   select a user.
3. Click **Add comment** to post.

#### Replying to a Comment
Click the **Reply** button on any top-level comment. A reply text area
appears inline; type your response and click **Reply** to post.

#### Editing & Deleting
You can edit or delete your own comments using the **Edit** and trash
buttons. Edits re-extract @mentions automatically.

#### Resolving Threads
Click **Resolve** on a top-level comment to mark the thread as resolved
(shown with a green badge). Click **Reopen** to re-open it.

### Annotations

The **Annotations** panel is on the right side of the collaboration
section.

#### Adding an Annotation
1. Type the annotation content in the text area.
2. Set the **Page** number the annotation refers to.
3. Choose a **Type**: Note, Highlight, Underline, or Strikethrough.
4. Pick a **Color** using the color picker.
5. Click **Add annotation** to save.

#### Editing & Deleting
You can edit or delete your own annotations using the pencil and trash
buttons. When editing, you can also change the annotation type.

### @Mention Autocomplete

When typing `@` followed by characters in the comment input, an
autocomplete dropdown shows matching users (sourced from the
`/api/users/mentionable` endpoint). Navigate with arrow keys and press
Enter or click to insert the mention.

## API Access

For programmatic access, DocuElevate provides a comprehensive REST API:

1. Navigate to `/docs` on your DocuElevate instance
2. The interactive Swagger documentation allows you to test API endpoints directly
3. Obtain an API token if authentication is enabled

## Troubleshooting

If you encounter issues while using DocuElevate, please refer to the [Troubleshooting Guide](Troubleshooting.md).

### Delete your account

Open **Account → Delete account** in the web application (or **Profile → Delete account** in the mobile app) and enter the displayed confirmation phrase. This permanently removes the account and its managed DocuElevate data. Legal holds can block deletion; a temporary cleanup failure requires retry. Exported copies and backups have separate retention rules. See [Account deletion](AccountDeletion.md).


### Large documents in Email and Notion destinations

Edit the destination under **Integrations** to choose what happens when a file
is too large: stop with a clear error, send an authenticated DocuElevate link,
or (for email PDFs) send numbered pages in separate messages. You can try a
smaller PDF without reducing quality and set exceptions for individual sources.
Your original document remains unchanged. Notion transfers large attachments
in parts automatically, while preserving one complete file in the workspace.

For email, the limit includes the encoded attachment and the rest of the message.
If a split delivery stops, retry just that destination from the document details.
Already accepted parts are skipped. An uncertain delivery must be checked at the
destination before resending, to prevent duplicate messages.
