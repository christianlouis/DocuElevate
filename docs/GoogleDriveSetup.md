# Setting up Google Drive Integration

This guide explains how to set up the Google Drive integration for DocuElevate.

## Required Configuration Parameters

| **Variable**                    | **Description**                                       |
|---------------------------------|-------------------------------------------------------|
| `GOOGLE_DRIVE_CLIENT_ID`        | Deployment-wide OAuth app Client ID                   |
| `GOOGLE_DRIVE_CLIENT_SECRET`    | Deployment-wide OAuth app secret; never sent to users |
| `GOOGLE_DRIVE_CREDENTIALS_JSON` | JSON string containing service account credentials (alternative method) |
| `GOOGLE_DRIVE_DELEGATE_TO`      | Email address to delegate permissions (optional for service accounts) |

For a complete list of configuration options, see the [Configuration Guide](ConfigurationGuide.md).

## Authentication Methods and Setup Flows

DocuElevate supports two authentication methods for Google Drive:

1. **OAuth Authentication (Recommended)** - User-based authentication that provides better security and control. Recommended for most deployments.
2. **Service Account Authentication** - Server-to-server authentication that doesn't require user interaction. Useful for specific enterprise deployments.

### Per-User OAuth Flow (Integrations Dashboard)

End users can authorize their own Google Drive integration directly from the **Integrations** dashboard — no admin involvement required:

1. Navigate to `/integrations` and click **+ Add Destination** (or **+ Add Source** for Watch Folder).
2. Create a Google Drive destination integration (or a Watch Folder with `source_type = google_drive`).
3. Choose **Save and connect Google Drive**. The sign-in page for this integration opens.
4. The server uses deployment-wide Google app credentials (`GOOGLE_DRIVE_CLIENT_ID` / `GOOGLE_DRIVE_CLIENT_SECRET`). The client secret never enters the browser.
5. Click **Start Authentication Flow** and authorize access in Google.
6. Your sign-in is saved in your personal integration record, and the page **Choose a folder** opens. Go to any subfolder and choose **Use this folder**. The folder is stored by its ID, so renaming or moving it in Google Drive changes nothing.
7. To change the folder later, use **Choose folder** in the list. If the sign-in has expired or was withdrawn, that page leads back to it, as does **Re-Authorize**.

What the page shows depends on the granted right. A source sees all your folders, including those shared with you, but cannot create one. A destination sees only folders that DocuElevate created, because `drive.file` shows nothing else: create the folder there and move it in Google Drive if you like.

> **Note:** Only the user's refresh token, granted scope, and token endpoint are stored in the encrypted integration record. Provider app credentials remain deployment-managed. Access tokens are short-lived and are refreshed automatically in the API/worker when needed.

Destination integrations request `drive.file`. Google Drive corpus sources request `drive.readonly`; a source explicitly configured to delete originals after successful intake requests full `drive` access because Google requires write permission for deletion.

## Method 1: OAuth Authentication Setup (System-Level)

The OAuth method is preferred as it:
- Provides better security with token expiration and refresh
- Integrates with personal Google accounts more seamlessly
- Doesn't require manual folder sharing
- Offers a streamlined setup process with our setup wizard

### 1. Create a Google Cloud Project

1. Go to the [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project or select an existing one
3. Navigate to "APIs & Services" > "Library"
4. Search for and enable the "Google Drive API"

### 2. Configure OAuth Consent Screen

1. In "APIs & Services", go to "OAuth consent screen"
2. Select "External" user type (or "Internal" if this is for an organization)
3. Fill out the required application information:
   - App name: "DocuElevate" (or your preferred name)
   - User support email: Your email
   - Application homepage link: Your application URL
   - Authorized domains: Your domain
   - Developer contact information: Your email
4. Click "Save and Continue"
5. On the Scopes screen, click "Add or Remove Scopes" and add:
   - `https://www.googleapis.com/auth/drive.file` (allows access to files created or opened by the app)
6. Click "Save and Continue" through the rest of the setup

### 3. Create OAuth Credentials

1. Go to "APIs & Services" > "Credentials"
2. Click "Create Credentials" > "OAuth client ID"
3. Select "Web application" for Application type
4. Add a name (e.g., "DocuElevate Web Client")
5. Under "Authorized JavaScript origins" add your application URL (e.g., `https://your-docuelevate-instance.com`)
6. Under "Authorized redirect URIs" add:
   - `https://your-docuelevate-instance.com/google-drive-callback`
7. Click "Create"
8. Note down your Client ID and Client Secret

### 4. Configure the DocuElevate OAuth app

DocuElevate includes a built-in OAuth setup wizard that makes configuration simple:

1. Store `GOOGLE_DRIVE_CLIENT_ID` and `GOOGLE_DRIVE_CLIENT_SECRET` in the deployment secret manager.
2. Deploy the operator app credentials to API and workers once. They are bootstrap credentials, not user configuration.
3. Each user creates a Google Drive destination or Google Drive Watch Folder source under `/integrations`.
4. The user clicks **Authorize**, signs into their own Google account, and grants consent.
5. DocuElevate exchanges the code server-side and immediately saves the refresh token encrypted in the database. No application restart or refresh-token environment variable is required.

Reauthorization, scope changes and folder changes take effect for the next queued job. Workers fetch the integration record at task start and refresh short-lived access tokens themselves. Global database-backed settings are version-invalidated through Redis; during a Redis outage workers fall back to a direct database reload.

### 5. Legacy system-level OAuth configuration

The older global configuration remains available for compatibility. New installations should use per-user integrations. A legacy global connection requires:

1. Set `GOOGLE_DRIVE_USE_OAUTH=true` in your configuration
2. Set `GOOGLE_DRIVE_CLIENT_ID` and `GOOGLE_DRIVE_CLIENT_SECRET` from the credentials you created
3. Obtain a refresh token using OAuth2 authorization flow (outside the scope of this document)
4. Set `GOOGLE_DRIVE_REFRESH_TOKEN` with the obtained refresh token
5. Set `GOOGLE_DRIVE_FOLDER_ID` to your desired folder ID

## OAuth Token Expiration Notice

When using the OAuth method with Google Drive, there are important limitations to be aware of:

### Non-Verified Apps

If your Google Cloud project is not verified by Google (displayed as "unverified" during the OAuth consent screen):

- **Refresh tokens expire after 7 days** for test/development applications
- You will need to re-authenticate every 7 days
- The application will show "This app isn't verified" warning during authentication

This limitation primarily affects development environments. For production use, you should:

1. Complete the Google OAuth verification process
2. Submit your app for verification in the Google Cloud Console
3. Provide the required information including privacy policy and application testing instructions

### Verified Apps

Once your app is verified by Google:

- Refresh tokens remain valid until explicitly revoked
- Users won't see the "unverified app" warning
- You can request access to more sensitive scopes

For internal applications within your organization, consider using the Service Account method instead, which doesn't have the 7-day token expiration limitation.

## Folder Selection

DocuElevate provides two ways to select your Google Drive destination folder:

### 1. Web Interface Folder Picker

The DocuElevate web interface includes an integrated Google Drive folder picker that allows you to:

- Browse your Google Drive folders visually
- Select the destination folder through a user-friendly interface
- Automatically save the selected folder ID to your configuration

To use the folder picker:

1. Complete the OAuth authentication flow
2. On the Google Drive setup page, click the "Select Folder with Picker" button
3. Browse and select your desired folder in the popup window
4. The folder ID will be automatically filled in and saved

### 2. Manual Folder ID Entry

You can also manually specify the folder ID:

1. Navigate to the desired folder in Google Drive
2. Extract the folder ID from the URL: `https://drive.google.com/drive/folders/YOUR_FOLDER_ID`
3. Enter this ID in the "Folder ID" field in the DocuElevate setup page

For the root folder of your Google Drive, use `root` as the folder ID.

**Note:** The folder selector requires that you've already authenticated with OAuth. It's not available when using the Service Account method, as it requires user interaction.

## Method 2: Service Account Setup (Alternative)

Service accounts are useful for specific enterprise deployments where interactive login is not possible or when you need to access shared drives with domain-wide delegation.

### 1. Create a Google Cloud Project

1. Go to the [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project or select an existing one
3. Navigate to "APIs & Services" > "Library"
4. Search for and enable the "Google Drive API"

### 2. Create Service Account

1. Go to "APIs & Services" > "Credentials"
2. Click "Create Credentials" > "Service Account"
3. Fill in the service account details and click "Create"
4. Add appropriate roles (e.g., "Editor" for full access)
5. Click "Continue" and then "Done"
6. Note down the service account's email address (it will look like: `service-name@project-id.iam.gserviceaccount.com`)

### 3. Generate Service Account Key

1. Find your service account in the list and click on it
2. Go to the "Keys" tab
3. Click "Add Key" > "Create New Key"
4. Choose JSON format and click "Create"
5. The key file will be downloaded automatically

### 4. Share Your Google Drive Folder with the Service Account

1. Navigate to the desired folder in Google Drive
2. Right-click on the folder and select "Share"
3. Enter the service account's email address that you noted down in step 2
4. Set the permission to "Editor" (to allow the service account to create/upload files)
5. Click "Send" to share the folder (you can uncheck "Notify people" as the service account won't receive emails)

### 5. Get Google Drive Folder ID

To find your Google Drive folder ID:

1. Navigate to the desired folder in Google Drive web interface
2. The URL will look like: `https://drive.google.com/drive/folders/1a2b3c4d5e6f7g8h9i0j`
3. The string after "folders/" is your folder ID (in this example: `1a2b3c4d5e6f7g8h9i0j`)
4. Set this value as `GOOGLE_DRIVE_FOLDER_ID` in your configuration

### 6. Configure DocuElevate

1. Open the downloaded JSON key file
2. Set the entire JSON content as the `GOOGLE_DRIVE_CREDENTIALS_JSON` environment variable
3. For security, ensure the JSON is properly escaped if your deployment method requires it
4. Make sure `GOOGLE_DRIVE_USE_OAUTH` is set to `false`

## Domain-Wide Delegation (Optional, for Service Accounts)

If you need the service account to access files on behalf of users in your Google Workspace:

1. In your [Google Workspace Admin Console](https://admin.google.com/), go to:
   - Security > API Controls > Domain-wide Delegation
2. Click "Add new" and provide:
   - Client ID: your service account's client ID (found in the JSON credentials file)
   - OAuth Scopes: `https://www.googleapis.com/auth/drive`
3. Set `GOOGLE_DRIVE_DELEGATE_TO` to the email address of the user to impersonate

This setup is only relevant for Google Workspace environments where you need the service account to access user-specific files.

## Reading Gmail mailboxes (IMAP sign-in)

The same Google OAuth client lets users connect Gmail mailboxes for mail intake on the **Email import** page
(`/imap-accounts`, button **Connect Gmail**). No extra secret is needed: `GOOGLE_DRIVE_CLIENT_ID` and
`GOOGLE_DRIVE_CLIENT_SECRET` are reused. The button is hidden while they are empty.

In the Google Cloud console:

1. **Credentials → your OAuth client → Authorized redirect URIs:** add
   `https://<your DocuElevate address>/api/imap-accounts/oauth/google/callback`. Set `PUBLIC_BASE_URL` when
   DocuElevate runs behind a proxy, so the address matches.
2. **Google Auth Platform → Data access:** add the scope `https://mail.google.com/` (IMAP only accepts this full
   scope), plus `openid` and `email`.

**The Gmail scope is "restricted".** What this means for you:

- **Self-hosting for yourself and a few people:** keep the app in *Testing* and add every Gmail address as a test
  user. In testing mode Google ends the sign-in after 7 days, so the mailbox asks to **Sign in again** once a week.
  Publishing the app *In production* without verification lifts the 7-day limit for up to 100 users, who see an
  "unverified app" warning when they sign in.
- **A public hosted instance** must pass Google's restricted-scope verification, including a yearly security
  assessment, before it can offer Gmail sign-in to everyone. Price lists of approved assessors start at about
  540 USD for the usual level (Tier 2, as of December 2026), and Google says the review can take several weeks.
- Users can always use an app password instead (Google account → Security → 2-Step Verification → App passwords).

DocuElevate opens these mailboxes read-only and changes nothing in them, although the scope would allow it. After the
sign-in the user sees a preview and has to switch the mailbox on, see the
[User guide](UserGuide.md#per-user-imap-accounts-email-ingestion-dashboard).

Tokens are stored encrypted and refreshed before they expire. When Google refuses a refresh, the mailbox shows
"Google sign-in has expired" and is skipped until the user signs in again.

## Troubleshooting

### Authentication Issues

- **Error: "The caller does not have permission"**
  - For OAuth: Make sure you're signed in with an account that has access to the folder
  - For Service Account: Ensure you've properly shared the target folder with the service account email
  - Check that you've enabled the Google Drive API in your project

- **Error: "Invalid credentials"**
  - For OAuth: Your tokens may have expired. Try refreshing authentication in the setup wizard
  - For Service Account: Verify that your JSON credentials are properly formatted and not corrupted
  - Check that the account has not been deleted or disabled

- **OAuth Errors**
  - Ensure your redirect URIs exactly match your application URL
  - Check that you've added the correct scopes
  - Make sure your OAuth consent screen is properly configured

### File Upload Issues

- **Error: "File not found"**
  - Verify your folder ID is correct
  - Make sure the folder still exists and hasn't been deleted

- **Error: "Insufficient permissions"**
  - For OAuth: Ensure you've granted the necessary permissions during authorization
  - For Service Account: Ensure the service account has "Editor" permissions on the folder

### Testing Your Setup

To test if your Google Drive integration is working:

1. Go to your DocuElevate instance and navigate to Settings > Google Drive Setup
2. Click the "Test Connection" button
3. If the test is successful, your integration is properly configured

For further assistance, see the [Troubleshooting Guide](Troubleshooting.md).
