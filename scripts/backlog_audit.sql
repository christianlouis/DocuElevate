-- PostgreSQL 16+. Operator-only aggregate across the instance. Use a read-only transaction.
-- Never emit identifiers, names, document content, error details or credentials.
WITH steps AS (
    SELECT file_id,
           bool_or(status = 'failure') AS failed,
           bool_or(status = 'in_progress') AS active,
           bool_or(step_name IN ('send_to_all_destinations', 'send_to_user_destinations')
                   AND status = 'success') AS dispatched
    FROM file_processing_steps
    -- Processing status steps from app/utils/delivery_status.py plus deduplication.
    WHERE step_name IN (
        'create_file_record', 'check_for_duplicates', 'check_text', 'extract_text', 'process_with_ocr',
        'process_with_azure_document_intelligence', 'extract_metadata_with_gpt', 'embed_metadata_into_pdf',
        'finalize_document_storage', 'send_to_all_destinations', 'send_to_user_destinations'
    )
    GROUP BY file_id
), inventory AS (
    SELECT f.id,
           coalesce(f.ai_metadata, '') !~ '[^[:space:]]' AS missing,
           CASE WHEN pg_input_is_valid(f.ai_metadata, 'jsonb') THEN f.ai_metadata::jsonb END AS meta,
           f.is_duplicate OR f.duplicate_of_id IS NOT NULL AS duplicate,
           -- Keep these basename patterns aligned with app/utils/junk_attachments.py (JUNK_GROUPS).
           lower(regexp_replace(f.original_filename, '^.*[/\\]', '')) ~
             '^(u2d-desc-.*|spamassassinreport|mailscanner-information|warning([0-9].*)?|deliverystatus|deliveryproblems)\.txt$'
             AS junk_candidate,
           coalesce(f.ocr_text, '') ~ '[^[:space:]]' AS has_text,
           coalesce(f.embedding, '') !~ '[^[:space:]]' OR btrim(f.embedding) IN ('[]', 'null') AS no_vector,
           f.ai_source_locked OR f.legal_hold OR f.is_private OR f.assignment_pending
             OR coalesce(f.owner_id, '') !~ '[^[:space:]]' AS hold_for_review
    FROM files f
), classified AS (
    SELECT CASE
             WHEN NOT missing THEN
               CASE WHEN jsonb_typeof(meta) = 'object' AND meta <> '{}'::jsonb
                    THEN 'metadata_present' ELSE 'metadata_invalid_or_empty' END
             WHEN duplicate THEN 'duplicate'
             WHEN junk_candidate THEN 'junk_candidate'
             WHEN s.active THEN 'in_progress'
             WHEN s.failed THEN 'processing_failed'
             WHEN s.file_id IS NULL THEN 'no_processing_history'
             WHEN s.dispatched THEN 'dispatched_without_metadata'
             ELSE 'incomplete_or_pending'
           END AS cohort,
           missing, has_text, no_vector, hold_for_review,
           substring(btrim(meta ->> 'filename') FROM '^([0-9]{4}-[0-9]{2}-[0-9]{2})(?:_|$)') AS date_prefix
    FROM inventory i LEFT JOIN steps s ON i.id = s.file_id
)
SELECT coalesce(cohort, 'TOTAL') AS cohort,
       count(*) AS documents,
       count(*) FILTER (WHERE missing) AS missing_metadata,
       count(*) FILTER (WHERE has_text) AS with_text,
       count(*) FILTER (WHERE hold_for_review) AS held,
       count(*) FILTER (WHERE has_text AND NOT hold_for_review) AS text_without_hold,
       count(*) FILTER (WHERE date_prefix = '2023-10-01') AS suspect_date,
       count(*) FILTER (WHERE left(date_prefix, 4)::int > extract(year FROM current_date)) AS future_year,
       count(*) FILTER (WHERE no_vector) AS missing_embeddings,
       count(*) FILTER (WHERE no_vector AND has_text AND NOT hold_for_review) AS embedding_text_without_hold
FROM classified
GROUP BY GROUPING SETS ((cohort), ())
ORDER BY grouping(cohort), cohort;
