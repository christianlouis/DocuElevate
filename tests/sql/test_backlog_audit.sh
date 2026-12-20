#!/bin/sh
# Run only against an empty, disposable PostgreSQL 16+ database with psql.
set -eu
cd "$(dirname "$0")/../.."
actual=$(
    {
        cat <<'SQL'
-- Run in an isolated, disposable database. Only connection-local test tables are used.
SET search_path TO pg_temp;
CREATE TEMP TABLE files (
    id int PRIMARY KEY, ai_metadata text, original_filename text, is_duplicate boolean DEFAULT false,
    duplicate_of_id int, ocr_text text DEFAULT 'hidden text', embedding text DEFAULT '[1]',
    ai_source_locked boolean DEFAULT false, legal_hold boolean DEFAULT false, is_private boolean DEFAULT false,
    assignment_pending boolean DEFAULT false, owner_id text DEFAULT 'hidden owner'
);
CREATE TEMP TABLE file_processing_steps (file_id int, step_name text, status text);
INSERT INTO files (id, ai_metadata, original_filename) VALUES
    (1, NULL, 'WARNING1.txt'), (2, E' \n', 'C:\mail\U2D-DESC-1.TXT'), (3, NULL, 'bill.pdf'),
    (4, NULL, NULL), (5, NULL, 'contract.pdf'), (6, NULL, 'notice.pdf'), (7, NULL, 'warning-note.txt'),
    (8, '{"filename":"2023-10-01_hidden.pdf"}', NULL), (9, '{"filename":"9999-12-01_x"}', NULL),
    (10, 'broken', NULL), (11, '{}', NULL), (12, '[]', NULL), (13, NULL, '/in/warning.txt'),
    (14, NULL, NULL), (15, NULL, 'ok.pdf');
UPDATE files SET duplicate_of_id = 3 WHERE id = 1;
UPDATE files SET is_duplicate = true WHERE id = 14;
UPDATE files SET ai_source_locked = true WHERE id = 3;
UPDATE files SET legal_hold = true WHERE id = 4;
UPDATE files SET is_private = true WHERE id = 5;
UPDATE files SET assignment_pending = true WHERE id = 6;
UPDATE files SET owner_id = '  ' WHERE id = 7;
UPDATE files SET embedding = CASE id WHEN 8 THEN 'null' WHEN 9 THEN '[]' WHEN 15 THEN ' ' END WHERE id IN (3, 8, 9, 15);
UPDATE files SET ocr_text = E'\t ' WHERE id = 9;
INSERT INTO file_processing_steps VALUES
    (1, 'check_text', 'failure'), (3, 'extract_text', 'failure'), (3, 'check_text', 'success'),
    (4, 'send_to_all_destinations', 'success'), (4, 'upload_to_dropbox', 'failure'),
    (5, 'process_with_ocr', 'in_progress'), (5, 'check_text', 'failure'), (6, 'extract_text', 'pending'),
    (15, 'queue_webdav', 'failure');
BEGIN READ ONLY;
SQL
        cat scripts/backlog_audit.sql
        echo 'ROLLBACK;'
    } | psql -XqAt -v ON_ERROR_STOP=1
)
expected='dispatched_without_metadata|1|1|1|1|0|0|0|0|0
duplicate|2|2|2|0|2|0|0|0|0
in_progress|1|1|1|1|0|0|0|0|0
incomplete_or_pending|1|1|1|1|0|0|0|0|0
junk_candidate|2|2|2|0|2|0|0|0|0
metadata_invalid_or_empty|3|0|3|0|3|0|0|0|0
metadata_present|2|0|1|0|1|1|1|2|1
no_processing_history|2|2|2|1|1|0|0|1|1
processing_failed|1|1|1|1|0|0|0|1|0
TOTAL|15|10|14|5|9|1|1|4|2'
if [ "$actual" != "$expected" ]; then
    printf 'Unexpected report:\n%s\n' "$actual" >&2
    exit 1
fi
echo 'Backlog audit matched all synthetic cohorts.'
