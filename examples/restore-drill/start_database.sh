#!/bin/sh
# Recover the downloaded base backup to TARGET_TIME and start PostgreSQL. Runs inside drill-db.
set -eu
: "${TARGET_TIME:?UTC time, for example 2026-01-01 02:55:00+00}"
P=/data/pg
# The base backup carries CloudNativePG's own settings. They point to certificates, an archive
# command and the production primary, so replace them completely.
cat > "$P/custom.conf" <<C
listen_addresses='*'
port=5432
max_connections=200
max_worker_processes=32
max_replication_slots=32
max_wal_senders=10
wal_level=logical
archive_mode=off
ssl=off
logging_collector=off
unix_socket_directories='/tmp'
restore_command='cp /data/wal/%f %p'
recovery_target_time='$TARGET_TIME'
recovery_target_action='promote'
recovery_target_timeline='current'
C
: > "$P/override.conf"
: > "$P/postgresql.auto.conf"
: > "$P/pg_ident.conf"
rm -f "$P/standby.signal"
touch "$P/recovery.signal"
printf 'local all all trust\nhost all all 0.0.0.0/0 scram-sha-256\n' > "$P/pg_hba.conf"
PATH=$PATH:/usr/lib/postgresql/17/bin
pg_ctl -D "$P" -l /data/pg.log -w -t 300 start
until [ "$(psql -h /tmp -U postgres -Atc 'select pg_is_in_recovery()')" = f ]; do sleep 1; done
grep -E 'recovery stopping|last completed transaction' /data/pg.log
