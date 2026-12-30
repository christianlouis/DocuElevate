# Full restore drill

This runbook brings the whole application back from its backups into an isolated copy: secrets,
database, files, search index and a working login. It was carried out on 2026-12-23. Repeat it every
six months. **Next date: 2027-06-23.**

It describes an installation on Kubernetes with [CloudNativePG](https://cloudnative-pg.io/) for the
database and [Velero](https://velero.io/) with Kopia for the files, both saved to S3-compatible storage.
The scripts and manifests are in `examples/restore-drill/`. They answer three questions:

| Script | Question | Needs |
| --- | --- | --- |
| `recovery_point.py` | Do this file backup and this database target belong together? | Python |
| `check_manifests.py` | Do the manifests stay inside the test namespace, on new storage? | Python, PyYAML |
| `python -m app.cli restore-check` | Do the restored records and files match? | The restored copy |

`rehearse.sh` practises the file restore on any computer with Docker, with invented files and without a cluster.
Run it once before the first drill.

!!! warning
    Never restore into or over production, and never restore a whole volume without a bandwidth limit.
    On 2026-12-22 an unthrottled Velero restore (99 GB at about 60 MB/s into the shared storage)
    overloaded the storage and restarted services of several applications. Velero has no limit for restores.

## Result of the last drill

| Step | Time | Result |
| --- | --- | --- |
| Isolation proved | under 1 min | Inside open; internet, production API, database and Redis blocked |
| Secrets | 22 s | All secrets of the namespace |
| Database | 3 min | 1.0 GB download at 7 MB/s, 1.7 s replay, 4.8 GB database |
| Files, sample | 12 min | 922 files of 500 random documents, one by one, 293 MB |
| Application start | under 1 min | Same version as at the recovery point |
| Checks | 1 min | All passed |
| **Start to checks passed** | **21 min** | With 500 documents instead of all |
| Full-text index | 30 min | 23,600 documents with text |

- **Documents:** 31,679 in the copy and 31,679 in production for the same moment.
- **Files:** every path in the database was compared with the file list of the backup. Of 25,169 processed
  files, 5 were missing, because they had been renamed between the file backup and the recovery point.
  No original was missing.
- **Sample:** all 922 files had the right size. 478 of 500 originals matched the stored checksum. The other
  22 differ in production as well, with the same bytes, so the backup is faithful.
- **Credentials:** 13 of 13 stored integration credentials could be decrypted.
- **Everything instead of a sample:** the volume holds 99.6 GB. At 10 MB/s that is about 2.8 hours
  (calculated, not measured).
- **Search index:** it slowed down while it grew (2 CPUs, 3 GB memory). The application was already usable.
- **Loss window:** up to about 5 minutes for the database (WAL is archived at least every 5 minutes). Up to
  24 hours for files, and longer if a nightly backup fails, which happened in the night of the drill.

### Not covered

| Gap | Issue |
| --- | --- |
| Database dumps made up more than a third of the file backup. Fixed, see "Since the drill" | #1826 |
| Files could be up to a day old. Fixed for originals, see "Since the drill" | #1829 |
| The full volume was not restored, only the file list was checked completely | Next drill |

### Since the drill

- **Originals:** production copies each new original to external storage since 2026-12-24
  (`ORIGINAL_COPY_DESTINATION`). Measured on 2026-12-25 over 14 hours with 13 new originals: half of them were
  copied within 49 seconds, the slowest took 62 seconds. The loss window for originals is therefore about one
  minute, plus the time an upload waits for a free worker.
- **Everything else in the volume** (processed PDFs, for example) still comes from the nightly file backup and can be
  up to 24 hours old. Processed PDFs can be made again from the originals.
- **Database dumps:** since 2026-12-25 new dumps go to their own volume (`BACKUP_DIR=/backups`), which the file backup
  leaves out. The hourly dumps exist only there. Daily and weekly dumps are also copied to a second provider, and the
  database has its own point-in-time backup. Dumps from before the change stay in `/workdir/backups` until they expire.
- **Size:** on 2026-12-25 the volume held 111.9 GB, 40.0 GB of it dumps. Without them 72 GB remain, which take about
  2 hours at 10 MB/s instead of 3.1 (calculated, not measured). `tmp` (5.8 GB) stays in the backup, because some
  documents have their only file there.

## 1. Choose the recovery point

```bash
SRC=docuelevate-prod            # production namespace
CLUSTER=docuelevate-prod-postgresql-ha
kubectl -n velero get backups.velero.io --sort-by=.metadata.creationTimestamp | tail -5
BACKUP=docuelevate-files-YYYYMMDDhhmmss   # until 2026-12-23: velero-cluster-daily-…
kubectl -n velero get podvolumebackups.velero.io -l velero.io/backup-name=$BACKUP --chunk-size=500 -o json |
  jq -r --arg ns "$SRC" '.items[] | select(.spec.pod.namespace==$ns and .spec.volume=="workdir")
    | [.status.phase, .status.snapshotID, .status.progress.totalBytes, .status.startTimestamp, .status.completionTimestamp] | @tsv'
kubectl -n "$SRC" get backups.postgresql.cnpg.io --sort-by=.metadata.creationTimestamp | tail -3
```

- Use the full resource names. `restore` and `backup` alone can match other products in the cluster.
- Production has its own file backup at 00:30 UTC, before the run for the rest of the cluster. Its database volumes
  are left out, because the database has its own backups. A notice goes out when the last completed upload of the
  `workdir` volume is older than 30 hours, implausibly small, or was followed by a failed one.
- **Do not trust the phase of the nightly run.** Look at the line for the `workdir` volume. No line means that
  the files were not saved that night. Go back to the last night that has a `Completed` line.
- Recover the database to the **start** of the file upload. The drill used the end, and five files that were
  renamed during the upload were missing under their new names.
- Pick the last base backup before that time. Note its ID and the Kopia snapshot ID.
- Files and database never come from exactly the same moment, because the file backup reads for minutes or hours.
  `recovery_point.py` in step 4 decides whether the pair is usable, before any private content is copied.
- Use a node with enough free local disk. The sample needs about 15 GB, everything about 120 GB. Local disk
  keeps the load away from the shared storage.

## 2. Create the isolated namespace

Replace the placeholders in the three manifests. Then let the check look at them. It refuses another namespace,
existing volumes and claims, access to the node, and a Velero restore of more than secrets. Go on only after `ok`.
If you add the restore from step 3 to a file, check that file as well.

```bash
python examples/restore-drill/check_manifests.py docuelevate-restore-test $SRC examples/restore-drill/*.yaml
```

```bash
T="kubectl -n docuelevate-restore-test"
started=$(date -u +%s)
kubectl apply -f examples/restore-drill/isolation.yaml
$T wait --for=condition=Ready pod/nettest pod/nettarget --timeout=60s
probe() { $T exec nettest -- sh -c "nc -w 4 -z $1 $2 && echo open || echo blocked"; }
probe "$($T get pod nettarget -o jsonpath='{.status.podIP}')" 8080   # must be open
probe 1.1.1.1 443                                                    # must be blocked
probe "$(kubectl -n $SRC get svc $CLUSTER-rw -o jsonpath='{.spec.clusterIP}')" 5432   # must be blocked
```

Repeat the last probe for the production API and Redis. Stop if anything that must be blocked is open.
Rules by host name did not work in the drill. Use the address of the backup storage.

## 3. Secrets

Restore them first, because the next steps need them. Velero carries out restores one after another.

```bash
kubectl create -f - <<YAML
apiVersion: velero.io/v1
kind: Restore
metadata: {name: restore-drill-secrets, namespace: velero, labels: {purpose: restore-drill}}
spec:
  backupName: $BACKUP
  includedNamespaces: [$SRC]
  includedResources: [secrets]
  includeClusterResources: false
  namespaceMapping: {$SRC: docuelevate-restore-test}
  existingResourcePolicy: none
YAML
```

Then create two small secrets in the test namespace through a pipe, so that no value reaches the terminal
or a file:

- `drill-kopia`: `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` for the backup storage and `KOPIA_PASSWORD`
  from the Velero repository secret.
- `drill-env`: only `SESSION_SECRET`, `MEILISEARCH_API_KEY`, `AUTH_ENABLED`, `WORKDIR` and a `DATABASE_URL`
  whose host is `drill-db:5432`. Do not load the complete production environment. It contains mail accounts,
  storage destinations and notification addresses.

## 4. Database

```bash
kubectl apply -f examples/restore-drill/restore-pods.yaml
$T wait --for=condition=Ready pod/drill-db pod/drill-files --timeout=90s
$T exec -i drill-db -- sh -c 'cat > /data/fetch.py' < examples/restore-drill/fetch_base_backup.py
$T exec -i drill-db -- sh -c 'cat > /data/start.sh' < examples/restore-drill/start_database.sh
E="env BACKUP_BUCKET=... BACKUP_PREFIX=.../$CLUSTER BACKUP_ENDPOINT=https://..."
$T exec drill-db -- $E python3 /data/fetch.py list > /tmp/drill-storage.txt
```

Connect Kopia and list the files as shown in step 5. Now all evidence is there. Check it before you copy anything:

```bash
kubectl -n velero get backups.velero.io $BACKUP -o json > /tmp/drill-backup.json
kubectl -n velero get podvolumebackups.velero.io -l velero.io/backup-name=$BACKUP --chunk-size=500 -o json > /tmp/drill-volumes.json
kubectl -n $SRC get backups.postgresql.cnpg.io -o json > /tmp/drill-base.json
kubectl -n $SRC get clusters.postgresql.cnpg.io $CLUSTER -o json > /tmp/drill-cluster.json
$T exec drill-files -- cat /data/all.txt > /tmp/drill-files.txt
python examples/restore-drill/recovery_point.py --namespace $SRC --documents NUMBER_IN_PRODUCTION \
  --backup /tmp/drill-backup.json --volume-backups /tmp/drill-volumes.json --file-list /tmp/drill-files.txt \
  --base-backups /tmp/drill-base.json --cluster /tmp/drill-cluster.json --storage-list /tmp/drill-storage.txt
```

The answer names the snapshot, the base backup and the target. Without `--target` the target is the start of the
file upload. `"usable": false` lists the reasons: a volume that was not saved, an expired backup, an empty file
list, a base backup or a WAL file that is not in the storage. A finished job alone is never enough. A failed
nightly run is fine as long as this volume is complete. Count `--documents` in production, with the query below.
Keep the record and `/tmp/drill-*` private and delete them after the drill, because the file list contains names.

```bash
$T exec drill-db -- $E python3 /data/fetch.py base YYYYMMDDThhmmss
$T exec drill-db -- $E python3 /data/fetch.py wal START_OF_BASE_BACKUP TEN_MINUTES_AFTER_TARGET
$T exec drill-db -- env TARGET_TIME='YYYY-MM-DD hh:mm:ss+00' sh /data/start.sh
$T label pod drill-db fetch-      # takes the access to the backup storage away again
```

Messages about missing `.history` files are normal. The line `last completed transaction` shows the point
that was really reached. Compare the number of documents with production, using the same cut-off time:

```sql
SELECT count(*) FROM files WHERE created_at <= 'TARGET_TIME';
```

Documents that were deleted for good after the recovery point make production smaller, not the copy.

## 5. Files

```bash
$T exec -it drill-files -- bash
export KOPIA_CONFIG_PATH=/data/k.config KOPIA_LOG_DIR=/data/log KOPIA_CHECK_FOR_UPDATES=false
kopia repository connect s3 --readonly --bucket=... --prefix=velero/kopia/docuelevate-prod/ \
  --endpoint=... --region=... --max-download-speed=9500000 --cache-directory=/data/cache
kopia ls -lr SNAPSHOT_ID > /data/all.txt      # complete file list, under a minute
```

Compare `original_file_path` and `processed_file_path` of all records with that list. Then put the paths of
500 random documents into `/data/sample.txt` and run `restore_files.sh` with `SNAPSHOT_ID` set. In a real
disaster restore the folders `processed`, `original`, `versions`, `imap-staging`, `bulk_uploads` and `tmp` as a whole.
The newest file in `versions` shares its disk space with the one in `processed`. After a restore both are files of their
own, so plan for about the size of `processed` once more.

With `ORIGINAL_COPY_DESTINATION` on, originals that arrived after the file backup are in external storage. Fetch them
last, in the restored application, and reprocess those documents. This reduces the loss from up to a day to the time
until the copy: the sweep runs every minute. A document that still waits for a free worker after its upload has no
record yet and is copied once it has one.

```bash
docuelevate restore-originals && docuelevate restore-originals --apply
```

In a drill this connection is blocked on purpose. Test the command there only with a rule for the address of that storage.

Watch the storage during every download (`ceph health detail`). Stop at the first slow operation.

## 6. Start the copy

First switch off everything in the restored database that reaches outside. The network rules block it anyway,
but both must hold:

```sql
UPDATE user_integrations SET is_active = false;
UPDATE user_imap_accounts SET is_active = false;
UPDATE webhook_configs SET is_active = false;
UPDATE user_notification_targets SET is_active = false;
DELETE FROM user_sessions;
DELETE FROM application_settings WHERE key IN ('dropbox_enabled', 'google_drive_enabled', 'nextcloud_enabled');
```

Settings in `application_settings` win over the environment, so look through that table for other
destinations. Beat is not started, so nothing runs on a schedule. The worker listens only to a queue
that nobody uses.

In `app.yaml` use the image that was live at the recovery point. `alembic heads` in the container must show
the same revision as `SELECT version_num FROM alembic_version`.

```bash
kubectl apply -f examples/restore-drill/app.yaml
$T wait --for=condition=Ready pod/drill-api --timeout=120s
# Copy the files from the restore pod into the application pod, inside the namespace
$T exec -i drill-api -c api -- python - <<'PY' &
import socket, tarfile
connection, _ = socket.create_server(("0.0.0.0", 9999)).accept()
tarfile.open(fileobj=connection.makefile("rb"), mode="r|").extractall("/workdir", filter="data")
PY
sleep 5
IP=$($T get pod drill-api -o jsonpath='{.status.podIP}')
$T exec drill-files -- bash -c "tar -C /data/workdir -cf - . > /dev/tcp/$IP/9999"; wait
```

## 7. Check

Write the IDs of the sample documents that have an original and a processed PDF to `/tmp/sample_ids.txt`.
Put the scripts into their own folder in the container, so that other files there cannot shadow a library.

```bash
$T exec -i drill-api -c api -- sh -c 'mkdir -p /tmp/drill; cat > /tmp/drill/check.py' < examples/restore-drill/check_restore.py
$T exec drill-api -c api -- python /tmp/drill/check.py $CLUSTER-rw.$SRC:5432 redis.$SRC:6379
printf 'Elapsed: %s s\n' "$(( $(date -u +%s) - started ))"
$T exec -i drill-api -c api -- sh -c 'cat > /tmp/drill/index.py' < examples/restore-drill/rebuild_search_index.py
$T exec drill-api -c api -- python /tmp/drill/index.py
```

The first script checks blocked connections, stored credentials, sign-in with a wrong and a right password,
the document list, ten random documents (checksum of the original, last page of the PDF) and the search. It
sets a throwaway password for a local account in the copy, because single sign-on is not reachable there.
A running installation fills the index by itself with the task `sync_search_index`.

### Bring search by meaning back

Qdrant is not backed up. It holds nothing that cannot be computed again from the texts in the database, and a backup
would add about 1.9 GB per night. After a disaster the embedding service rebuilds it, so the application is usable
before that is done.

| Rebuild of all 26,772 documents with text | Amount | How it is known |
| --- | --- | --- |
| Tokens | 124 million | 219,643 chunks, 564 tokens each on average in a sample of 16,000 (2026-12-24) |
| Price | 2.50 USD | `text-embedding-3-small` at 0.02 USD per million tokens (2026-12-24) |
| Time | 1 to 2 hours | Calculated from 1.8 s per document in 94 runs, with 12 free worker processes |

Start it in a worker of the restored installation. A second start computes and pays for everything again.

```bash
docker compose exec worker celery -A app.celery_worker call reindex_document_vectors
```

The drill cannot reach the embedding service, so it proves the same path with a small local model and 300 random
documents. Nothing leaves the namespace. Fetch the two model files on your computer first. The container checks their
checksums. Replace the placeholders in `vectors.yaml` and run `check_manifests.py` on it as in step 2.

```bash
REV=761b726dd34fb83930e26aab4e9ac3899aa1fa78
for file in onnx/model_quantized.onnx tokenizer.json; do
  curl -fLO "https://huggingface.co/Xenova/multilingual-e5-small/resolve/$REV/$file"
done
kubectl apply -f examples/restore-drill/vectors.yaml
$T wait --for=condition=Ready pod/drill-qdrant pod/drill-vectors --timeout=180s
M=/models/multilingual-e5-small/$(echo $REV | cut -c1-12)
$T exec drill-vectors -- mkdir -p $M /tmp/drill
for file in model_quantized.onnx tokenizer.json; do $T exec -i drill-vectors -- sh -c "cat > $M/$file" < $file; done
$T exec -i drill-vectors -- sh -c 'cat > /tmp/drill/vectors.py' < examples/restore-drill/rebuild_vector_index.py
$T exec drill-vectors -- python /tmp/drill/vectors.py 300
```

The script asks with the stored AI summaries, which are worded differently from the documents. It passes when at least 80 %
of them find their document among the first ten hits. It also prints how long the local model would need for everything.
Documents with more than 200,000 characters are left out of the sample, because one of them can take many minutes.

Result of 2026-12-24 in a restored copy without the internet:

- The database was back in under 5 minutes, with 32,709 documents in the copy and in production for the same moment.
- 300 documents became 2,586 chunks in 283 s (4 CPUs). 46 of 50 summaries found their document.
- The local model would need about 11 hours for everything, so use the embedding service after a real disaster.
- 221 of 26,185 documents were too long for the sample. The first attempt had no such limit. It was stopped after
  13 minutes, 9 of them without a new entry in the index.
- The run needs only the database, not the files or a Velero restore. Two production secrets were copied: the one for
  the database backups and the one that pulls the image. `SESSION_SECRET` was a new random value.

### Sign in as admin without single sign-on

The restored copy cannot reach the sign-in service, and after a real disaster that service may be down too. Create a
one-time password for an existing admin in a shell of the application:

```bash
$T exec drill-api -c api -- python -m app.cli emergency-login                       # lists the admins
$T exec -it drill-api -c api -- python -m app.cli emergency-login --account ACCOUNT
$T port-forward pod/drill-api 8000:8000
```

Open `http://localhost:8000/login?message=Emergency+sign-in` in Chrome or Firefox and sign in with the account id and
that password. The `message` in the address matters: without it the page goes straight to single sign-on when
`SSO_AUTO_LOGIN` is on. The copy shows the same documents as production, because the account stays the same. See the
[CLI guide](CLIGuide.md) for the limits of this password.

Tried on 2026-12-24 in the restored copy: the admin saw all 32,709 documents and the admin area, the overview showed the
use, and a second sign-in with the same password was refused.

### Compare the sample

Then compare all records of the sample with the restored files. The times come from the record in step 4:

```bash
$T exec drill-api -c api -- python -m app.cli --format json restore-check --database-at TARGET \
  --files-from FROM --files-until UNTIL --ids-from /tmp/sample_ids.txt
```

After a restore of everything, leave out `--ids-from` and add `--expected-documents`. Exit code 0 means match, 3 means
that only documents from the time between the two backups differ, 1 means that something is missing or changed. See
the [CLI guide](CLIGuide.md) for every line of the report. Originals that were already changed in production appear as
`changed`. Look those up in production before you blame the backup.

## 8. Clean up

What the drill creates, and where:

| Object | Where | Permission | Removed by |
| --- | --- | --- | --- |
| Namespace with pods, services, network rules, secrets | Test namespace | Create and delete a namespace and everything in it | Deleting the namespace |
| Restored files, database, search index | Local disk of one node (`emptyDir`) | None, comes with the pod | Deleting the namespace |
| `restore-drill-secrets` (a Velero `Restore`) | `velero` | Create and delete `restores.velero.io` | `kubectl delete` below |
| Logs and results of that restore | Backup storage | Velero writes them itself | Velero, after the restore is deleted |
| Evidence and file list | `/tmp/drill-*` on your computer | Read backups, volume backups and the database cluster | `rm` below |

The only object outside the test namespace is the Velero restore of the secrets, so ask the operator before you create
it. Files never go through Velero: Kopia reads the backup with `--readonly`. A Velero restore of the volume would start
pods of production and needs far more rights.

Clean up after a failed drill too. The namespace holds copies of private documents and all production secrets.

```bash
kubectl -n velero delete restores.velero.io restore-drill-secrets
kubectl delete namespace docuelevate-restore-test --timeout=5m
kubectl get namespace docuelevate-restore-test --ignore-not-found      # must print nothing
kubectl get pv | grep docuelevate-restore-test                         # must print nothing
kubectl -n velero get restores.velero.io,podvolumerestores.velero.io | grep restore-drill   # must print nothing
rm -f /tmp/drill-*
```

After a cancelled Velero file restore, check that the next nightly backup starts uploads on every node. The
cancelled restore of 2026-12-22 probably left the node agent on one node blocked.

## Log

| Date | What | Recovery time | Loss window | Outcome |
| --- | --- | --- | --- | --- |
| 2026-12-20 | Inventory | Not measured | Not measured | Stopped before the first change |
| 2026-12-22 | Full file restore with Velero | Not measured | Not measured | Stopped after 10 minutes, storage overloaded |
| 2026-12-23 | Whole database, 500 documents, limited to 10 MB/s | 21 min | 5 min database, 24 h files | Passed, gaps listed above |
| 2026-12-24 | Whole database and search by meaning, no files | 5 min to the database | Not measured | Passed: 46 of 50 found, emergency sign-in works |
