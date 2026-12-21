# Sort an Archive as Copies

You have an old, unsorted folder in Dropbox (scans, downloads, "Neuer Ordner (3)") and want it in the
[recommended folder structure](../FolderTemplates.md) without risking anything. DocuElevate sorts a **copy**: your
originals are never moved, renamed or deleted.

## Before you start

1. Connect the folder as a Dropbox source (**Setup → Sources**) and import its existing files. There is no button for
   the import yet: it is started with `POST /api/dropbox-imports` and the source's `integration_id` (see
   [API](../API.md)). DocuElevate processes every file and, with the recommended structure switched on, gives it a
   place in the tree (private or business, permanent file or year file, area).
2. Your administrator switches on `ARCHIVE_SORT_ENABLED` for the copy step. Preview and dry run work without it.

## Steps

Open **Setup → Sort an archive** (`/files/archive-sort`).

1. **Choose the archive.** Keep "Only the newest 90 days first" ticked for the first round: it shows a small slice so
   you can judge the result before the whole archive.
2. **Proposed folders.** A table of target folders with the number of documents and three examples each, and up to
   20 samples with their reason: filed by its content, no folder found, or not processed yet. Documents without a
   place go to "Noch nicht zugeordnet".
3. **Dry run and copy.** "Download dry run (CSV)" lists every file exactly once with its source path and its target
   path under `/DocuElevate sortiert`. Two files with the same name in one folder get `name (2).pdf`.
   "Copy into sorted folders" copies with Dropbox's own server-side copy. A file that already exists at the target
   is left alone and counted as "already there". A stopped run continues where it stopped.

If the archive changed between your dry run and the start (new files imported), the start is refused; look at the
proposal again.

Renaming or merging proposed folders before the copy is not part of this first version.
