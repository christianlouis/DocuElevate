# Notes for a Second Brain

If you keep notes in Obsidian or another Markdown tool, you rarely want one note per document. You want the few that
need action, and one page that sums something up. DocuElevate can write exactly these as Markdown files into a folder
of a cloud destination. Everything is off until you switch it on.

## Switch it on

1. Open **Sources and destinations** and edit a destination that stores files in folders (Dropbox, OneDrive,
   SharePoint, Nextcloud, WebDAV, FTP, SFTP, iCloud, rclone or S3).
2. Tick **Write a note for every document that needs action**, **Write one overview per contract and per project and
   year**, or both.
3. Enter the folder, for example `/SecondBrain/DocuElevate`. Leave it empty to use a notes folder inside the folder of
   the destination. The folder is a plain path without placeholders.
4. Save.

DocuElevate checks once an hour what has changed and writes only that, at most 100 notes per run.

## What you get

| Note | File | Contents |
|---|---|---|
| Needs action | `To do/To do 123.md` | A document with an open payment, deadline or cancel-by date, as a checklist with date and amount. When everything is done, the same file says `status: erledigt`. |
| Contract | `Contracts/<provider> - 5.md` | Price, dates, earlier prices and all documents of the contract. |
| Project and year | `Projects/<project> 2026 - 7.md` | What is still open and all documents you confirmed for the [project](Projects.md) in that year. |

The notes, folder and file names are in the language of your account. Without one, the language of the page on which you
switched the notes on counts. A note keeps its file name, so links to it keep working and it is updated in
place. DocuElevate never deletes a file at the destination: a note that no longer applies is replaced by one line that
says so. Changes you make in these files are overwritten; put your own thoughts into notes that link to them.

Each file starts with a YAML header (`art`, `titel`, `status`, `link` and others) that tools such as Dataview can read.

## Older documents

From the moment you switch notes on, new documents take part. To include older ones, edit the destination again, choose
the days (90 to begin with) and press **Count**. You see how many notes would be written before you press
**Write these notes**. Look at a few of them before you go further back.

The same over the API, where `"apply": true` starts the run:

```bash
curl -X POST https://docs.example.com/api/integrations/12/notes \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{"days": 90}'
```

Contracts are listed whatever their age. The note of an entry you marked **Not a contract**, or merged into another
one, stays in the folder and only says that it is no longer kept. Projects start with the year of the first day that counts.

## Text by AI

Contract and project notes can start with a short summary written by the AI. It is off at first. **Only in the first 5
overviews** lets you judge the quality before you choose **In every overview**.

- The text is marked as written by AI and stands above the facts, which never come from the AI.
- It is made again at most once a week, and only when the facts have changed. One run asks for at most 20 texts.
- It uses the AI quality level that is the default of your installation. When AI is switched off for one of the
  documents, the note gets no AI text.

## What stays out

The notes follow the [protection levels](ProtectionLevels.md), like [companion files](AgentCompanionFiles.md):

- **Up to D1:** header data, short description, and the dates and amounts found in the text.
- **D2, not classified yet, or private:** header data only. The note says that something is open, not what. A contract
  shows neither price nor dates when one of its documents is protected like this.
- **Level E:** nothing. A note written earlier is replaced by one line, and an AI text that used the document is
  removed. The file name stays, so the provider or project in it can still be read.
- Documents the destination does not take because of its [rules](DestinationRules.md) do not appear there either.
- Bank account numbers are never written.

When you switch notes off, files that were written before stay as they are.
