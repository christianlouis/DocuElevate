#!/bin/sh
# Restore a list of files (one path per line, relative to the volume) from a Kopia snapshot.
# Runs inside drill-files after the repository has been connected. Starting Kopia once per file is
# slow (about 1.3 files per second). To bring back everything, restore whole folders instead:
#   kopia restore "$SNAPSHOT_ID/processed" /data/workdir/processed
set -eu
: "${SNAPSHOT_ID:?}" "${LIST:=/data/sample.txt}"
export SNAPSHOT_ID
tr '\n' '\0' < "$LIST" | xargs -0 -P6 -n1 sh -c '
  target="/data/workdir/$1"
  mkdir -p "$(dirname "$target")"
  kopia restore "$SNAPSHOT_ID/$1" "$target" --no-progress > /dev/null 2>> /data/errors.txt ||
    printf "%s\n" "$1" >> /data/failed.txt
' _
test ! -s /data/failed.txt
