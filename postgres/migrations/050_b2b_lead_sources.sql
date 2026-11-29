-- Migration 050 -- general B2B lead sources (W6 of docs/CLOUD_PLAN.md, 2026-11-28).
--
-- WHY. A `market: b2b` tenant (docs/tenancy.md section 5) gets its leads from two sources that are not
-- clinical: a CSV of target accounts the client provides, and Overture Maps places by category and location.
-- Both are read by n8n/b2b's ingest workflows (ingestCsv01, ingestOverture01) from a file, and both work the
-- way Workflow 1 does: the file's fingerprint is the queue, so a tick works only when the file changed.
--
-- WHAT.
--   * b2b_ingest_log -- one row per version of a lead file that was ingested (fingerprint of the columns the
--     ingest writes, FNV-1a/64 + row count, exactly Workflow 1's shape). Recorded in the same statement as
--     the upsert. A file with no valid row is never recorded (the workflow refuses it loudly instead).
--   * b2b_staging -- every row of every ingested file version, valid or not, with why a row was refused
--     (bad domain, webmail, duplicate, no country, country not in the ICP, ...) and what happened to its
--     contact. The operator reads it to fix the client's file.
--   * b2b_lead_sources -- where a b2b lead came from and what that source states about it (city, category,
--     the Overture place and its licences). Drafting may print the city and category from here: they are
--     facts the source verified, not something a model wrote.
--   * lead_company_type() -- a lead from a b2b source is an 'account', never a 'CRO' (025's ELSE branch
--     would otherwise put it in the cro niche and sign it as the clinical sender). Every other branch is
--     025's, word for word, so nothing changes for tenant amitrix (it has no b2b-source lead).
--   * niches.entity_types may hold 'account' (the b2b niche, migration 052).
--
-- Additive and re-runnable; applied to every tenant database (docs/tenancy.md section 8c). For a clinical
-- tenant the tables stay empty.
BEGIN;

CREATE TABLE IF NOT EXISTS b2b_ingest_log (
  fingerprint   text PRIMARY KEY CHECK (fingerprint ~ '^fnv1a64:[0-9a-f]{16}:[0-9]+$'),
  source        text NOT NULL CHECK (source IN ('b2b-csv', 'b2b-overture')),
  file_name     text NOT NULL,
  ingested_at   timestamptz NOT NULL DEFAULT now(),
  rows_in_file  integer NOT NULL CHECK (rows_in_file >= 0),
  rows_valid    integer NOT NULL CHECK (rows_valid >= 1),
  rows_rejected integer NOT NULL CHECK (rows_rejected >= 0),
  leads_before  integer NOT NULL CHECK (leads_before >= 0),
  leads_after   integer NOT NULL CHECK (leads_after >= 0),
  CONSTRAINT b2b_ingest_log_no_shrink CHECK (leads_after >= leads_before),
  CONSTRAINT b2b_ingest_log_rows_add_up CHECK (rows_valid + rows_rejected = rows_in_file)
);

COMMENT ON TABLE b2b_ingest_log IS
  'One row per version of a b2b lead file (client CSV or Overture harvest) that was ingested, keyed on a '
  'fingerprint of the columns the ingest writes (migration 050). Never a row for a file with no valid row. To '
  'force a re-ingest, delete the row.';

CREATE TABLE IF NOT EXISTS b2b_staging (
  fingerprint    text NOT NULL,
  row_no         integer NOT NULL CHECK (row_no >= 1),
  source         text NOT NULL CHECK (source IN ('b2b-csv', 'b2b-overture')),
  raw            jsonb NOT NULL,
  domain         text,
  company_name   text,
  country        text,
  city           text,
  category       text,
  contact_name   text,
  contact_email  text,
  contact_title  text,
  valid          boolean NOT NULL,
  reject_reason  text,
  contact_status text CHECK (contact_status IN ('none', 'written', 'kept-existing', 'off-domain', 'bad-address',
                                                'not-a-person-mailbox')),
  lead_id        bigint REFERENCES leads (id) ON DELETE SET NULL,
  staged_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (fingerprint, row_no),
  CONSTRAINT b2b_staging_reason_iff_invalid CHECK (valid = (reject_reason IS NULL)),
  CONSTRAINT b2b_staging_valid_is_complete CHECK (
    NOT valid OR (domain IS NOT NULL AND company_name IS NOT NULL AND country IS NOT NULL))
);

COMMENT ON TABLE b2b_staging IS
  'Every row of every ingested b2b lead file, valid or refused, with the reason (migration 050). Read-only '
  'for people: fix the client file and the next tick re-ingests it.';

CREATE TABLE IF NOT EXISTS b2b_lead_sources (
  lead_id           bigint PRIMARY KEY REFERENCES leads (id) ON DELETE CASCADE,
  source            text NOT NULL CHECK (source IN ('b2b-csv', 'b2b-overture')),
  city              text,
  category          text,
  overture_id       text,
  overture_licences text[] NOT NULL DEFAULT '{}',
  fingerprint       text NOT NULL,
  first_seen_at     timestamptz NOT NULL DEFAULT now(),
  last_seen_at      timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT b2b_lead_sources_overture_has_id CHECK (source <> 'b2b-overture' OR overture_id IS NOT NULL)
);

COMMENT ON TABLE b2b_lead_sources IS
  'Where a b2b lead came from and what its source states (city, category, Overture place and licences) -- '
  'facts the b2b first touch may print (migration 050). Never a contact.';

-- 025's function; the first WHEN is the only addition.
CREATE OR REPLACE FUNCTION lead_company_type(raw_extraction jsonb, source text) RETURNS text
LANGUAGE sql IMMUTABLE AS $fn$
  SELECT CASE WHEN source IN ('b2b-csv', 'b2b-overture') THEN 'account'
              -- A ClinicalTrials.gov recruiting location is a site whatever its homepage
              -- reads like to the model (Scoring's classifySite() makes the same call).
              WHEN source = 'sites-ctgov' AND raw_extraction->>'company_type' = 'CRO' THEN 'site'
              WHEN raw_extraction->>'company_type' IN ('CRO', 'site', 'SMO') THEN raw_extraction->>'company_type'
              WHEN source IN ('trialsites', 'sites-ctgov', 'sites-overture') THEN 'site'
              ELSE 'CRO' END;
$fn$;

ALTER TABLE niches DROP CONSTRAINT IF EXISTS niches_entity_types_check;
ALTER TABLE niches ADD CONSTRAINT niches_entity_types_check
  CHECK (cardinality(entity_types) >= 1 AND entity_types <@ ARRAY['CRO', 'site', 'SMO', 'account']);

COMMIT;
