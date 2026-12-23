#!/bin/sh
# Practise the file restore with invented files on any computer with Docker. Touches no cluster and no backup.
# Backs up a small volume with Kopia, brings the files back into a new volume with restore_files.sh (read-only
# access to the backup, no network), compares the checksums and removes everything again.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
id="docuelevate-rehearsal-$$"
image=kopia/kopia:0.21.1
cleanup() {
  docker rm -f "$id" > /dev/null 2>&1 || true
  docker volume rm -f "$id-source" "$id-repo" "$id-target" > /dev/null 2>&1 || true
}
trap cleanup EXIT
for volume in source repo target; do docker volume create "$id-$volume" > /dev/null; done
run() { docker run --rm --name "$id" --network none -i -e KOPIA_PASSWORD=rehearsal -e KOPIA_CHECK_FOR_UPDATES=false "$@"; }

run -v "$id-source:/source" -v "$id-repo:/repo" --entrypoint bash "$image" -eu > /dev/null 2>&1 <<'INNER'
mkdir -p /source/original /source/processed
for n in 1 2 3; do
  head -c 20000 /dev/urandom > "/source/original/$n.pdf"
  head -c 30000 /dev/urandom > "/source/processed/Brief $n über Straße.pdf"
done
kopia repository create filesystem --path=/repo
kopia snapshot create /source
INNER

run -v "$id-source:/source:ro" -v "$id-repo:/repo:ro" -v "$id-target:/data" -v "$here:/drill:ro" \
  --entrypoint bash "$image" -eu <<'INNER'
export KOPIA_CONFIG_PATH=/tmp/k.config KOPIA_LOG_DIR=/tmp/log
kopia repository connect filesystem --readonly --path=/repo --cache-directory=/tmp/cache > /dev/null 2>&1
SNAPSHOT_ID=$(kopia snapshot list --all --json | sed -n 's/.*"obj":"\([^"]*\)".*/\1/p' | tail -1)
export SNAPSHOT_ID
kopia ls -lr "$SNAPSHOT_ID" > /data/all.txt
(cd /source && find . -type f | sed 's|^\./||' | sort) > /data/sample.txt
sh /drill/restore_files.sh
(cd /source && find . -type f -exec sha256sum {} + | sort) > /tmp/want
(cd /data/workdir && find . -type f -exec sha256sum {} + | sort) > /tmp/got
test -s /tmp/want
cmp /tmp/want /tmp/got
echo "ok  $(wc -l < /tmp/got) files restored into a new volume, all checksums equal"
INNER

cleanup
test -z "$(docker volume ls -q --filter "name=$id")$(docker ps -aq --filter "name=$id")"
echo "ok  containers and volumes removed"
