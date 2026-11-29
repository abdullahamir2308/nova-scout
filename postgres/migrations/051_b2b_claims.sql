-- Migration 051 -- the b2b claims library (W6 of docs/CLOUD_PLAN.md, 2026-11-28).
--
-- WHY. A b2b first touch says what the client sells only in the client's own approved sentences: the
-- tenant's claims library (docs/tenancy.md section 5, `claims`). Drafting prints claim bodies verbatim and
-- nothing else about the offer; the template's own lines speak only about the prospect (facts Scout
-- verified) and the sender's identity. claims_library (migrations 010-019) is the clinical shape -- slots,
-- capabilities and company types for Nova Agent Kit -- so a b2b claim has its own table, and the rules any
-- claim must obey are CHECKs here, true for every writer (seed script, NocoDB, psql).
--
-- SHAPE. One row per sentence:
--   code       'D1', 'ASK-1', ... (^[A-Z][A-Z0-9-]{0,15}$)
--   slot       description | benefit | proof | link | ask -- a first touch uses at most one of each, in that
--              order, and is only written when a confirmed description and a confirmed ask exist
--   body       the exact sentence sent; one line, 10-300 characters
--   active, confirmed -- only active AND confirmed lines are ever printed; a change to the text, slot or
--              link un-confirms the line (the 014 rule, applied here)
--   source_note where the line comes from (the client's brief, a case study, ...)
-- Rules on the text (each a CHECK):
--   * no placeholder ({...}), no HTML, no newline, no e-mail address;
--   * an ask is exactly one question and ends with it; no other slot asks anything;
--   * only a link line carries a URL -- exactly one, plain https, no query string or fragment (no
--     tracking), not a social network or a PDF; no other line carries a URL or a bare www.;
--   * no guarantee ("guarantee", "100%", "risk-free").
-- Seeded per tenant from its claims.json by n8n/b2b/seed_tenant.py (never from this file: claims are client
-- data and the repository is public). Additive and re-runnable.
BEGIN;

CREATE TABLE IF NOT EXISTS b2b_claims (
  code        text PRIMARY KEY CHECK (code ~ '^[A-Z][A-Z0-9-]{0,15}$'),
  slot        text NOT NULL CHECK (slot IN ('description', 'benefit', 'proof', 'link', 'ask')),
  body        text NOT NULL CHECK (char_length(body) BETWEEN 10 AND 300),
  active      boolean NOT NULL DEFAULT true,
  confirmed   boolean NOT NULL DEFAULT false,
  source_note text,
  note        text,
  updated_at  timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT b2b_claims_one_plain_line CHECK (
    body = btrim(body) AND body !~ '[\r\n\t]' AND body !~ '[{}<>]'),
  CONSTRAINT b2b_claims_no_address CHECK (body !~* '[^[:space:]@]+@[a-z0-9-]+(\.[a-z0-9-]+)+|mailto:'),
  CONSTRAINT b2b_claims_ask_is_one_question CHECK (
    (slot = 'ask') = (body ~ '\?$')
    AND char_length(body) - char_length(replace(body, '?', '')) = CASE WHEN slot = 'ask' THEN 1 ELSE 0 END),
  CONSTRAINT b2b_claims_url_only_on_link CHECK (
    -- A URL is counted the way Send counts one (code_decide.js URL_RE): http(s):// or www. up to whitespace.
    CASE WHEN slot = 'link'
         THEN regexp_count(body, '(https?://|www\.)[^[:space:]<>()]+', 1, 'i') = 1
              AND regexp_count(body, 'https://[^[:space:]<>()]+', 1) = 1
              AND body !~ 'https://[^[:space:]]*[?#]'
              AND body !~* '(linkedin|facebook|instagram|twitter|x)\.com|\.pdf'
         ELSE regexp_count(body, '(https?://|www\.)[^[:space:]<>()]+', 1, 'i') = 0 END),
  CONSTRAINT b2b_claims_no_guarantee CHECK (body !~* 'guarantee|100 ?%|risk[- ]free')
);

COMMENT ON TABLE b2b_claims IS
  'The b2b tenant''s claims library (migration 051): the only sentences about the client''s offer a b2b email '
  'may contain, printed verbatim. Only active AND confirmed lines are used; editing a confirmed line '
  'un-confirms it. Seeded from tenants/<id>/claims.json by n8n/b2b/seed_tenant.py.';

CREATE OR REPLACE FUNCTION b2b_claims_confirmation_follows_text()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF OLD.confirmed AND NEW.confirmed AND (NEW.body IS DISTINCT FROM OLD.body OR NEW.slot IS DISTINCT FROM OLD.slot) THEN
    NEW.confirmed := false;
  END IF;
  NEW.updated_at := now();
  RETURN NEW;
END;
$fn$;

DROP TRIGGER IF EXISTS b2b_claims_confirmation_follows_text_trg ON b2b_claims;
CREATE TRIGGER b2b_claims_confirmation_follows_text_trg
  BEFORE UPDATE ON b2b_claims
  FOR EACH ROW EXECUTE FUNCTION b2b_claims_confirmation_follows_text();

COMMIT;
