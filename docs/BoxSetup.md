# Setting up Box

DocuElevate can file documents in a person's own Box account. The operator registers one app at Box, then everybody
connects their account by signing in there.

## For the operator: register the app

1. Open the [Box Developer Console](https://account.box.com/developers/console) and choose **New App**.
2. Give it a name people will recognise, because Box shows it during the sign-in. As the type choose the one in which
   **users** sign in (OAuth 2.0), not the one for a server.
3. On the page **Configuration**, enter this **redirect URI**, with the public address of your installation:
   `https://<your address>/box-callback`. It must match exactly and start with `https://`.
4. Under **application scopes**, allow reading and writing all files and folders. Nothing else is needed.
5. Save. Copy the **client ID** and the **client secret** into the settings `BOX_CLIENT_ID` and `BOX_CLIENT_SECRET`,
   on the settings page of the administration or in the environment.

DocuElevate builds the redirect URI from `PUBLIC_BASE_URL`, or from `EXTERNAL_HOSTNAME` when that is empty.

In a company account of Box, an administrator may have to allow the app first.

## For everybody: connect your account

1. Open **Sources and destinations** and click **Set up** at **Box**. It is only offered after the steps above.
2. Enter a folder, or keep the suggestion. Missing folders are created. [Folder templates](FolderTemplates.md) such as
   `/Post/{Eingangsjahr}` work.
3. Choose **Save and connect Box** and sign in at Box.
4. Choose the folder, or keep it.

## Good to know

- A document with the same name in the same folder gets a new version in Box. Nothing is overwritten for good as long as
  your Box plan keeps versions.
- Files from 25 MB on are sent in parts. Your Box plan sets the largest size. A document above it is reported as failed,
  the others go on.
- Box ends a sign-in that was not used for 60 days. DocuElevate renews idle ones by itself. If you withdraw the access at
  Box, the destination pauses, and the waiting documents are sent after you sign in again.
- The sign-in is stored encrypted and never reaches the browser.
- Box is a destination. It cannot be watched for new documents, and the tool that cleans up junk documents at
  destinations leaves it out.
