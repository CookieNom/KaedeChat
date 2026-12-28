-- Run with psql -XqAt on both stopped databases. Compare the two outputs.
-- This is a consistency check, not a substitute for verifying the archive.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path = pg_catalog;
SET LOCAL row_security = off;

SELECT 'revision', version_num FROM public.alembic_version ORDER BY 2;
SELECT 'extension', extname, extversion FROM pg_extension ORDER BY extname COLLATE "C";
SELECT 'index', c.relname, i.indisvalid, i.indisready, pg_get_indexdef(i.indexrelid)
FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
WHERE c.relnamespace = 'public'::regnamespace ORDER BY c.relname COLLATE "C";

-- Use ONLY so a partitioned table's rows are counted once, on the leaf.
SELECT format('SELECT %L, %L, count(*) FROM ONLY public.%I', 'table', relname, relname)
FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r','p')
ORDER BY relname COLLATE "C"
\gexec

SELECT format('SELECT %L, %L, last_value, is_called FROM public.%I', 'sequence', relname, relname)
FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'S'
ORDER BY relname COLLATE "C"
\gexec
COMMIT;
