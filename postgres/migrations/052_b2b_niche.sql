-- Migration 052 -- the b2b niche and its approval rule (W6 of docs/CLOUD_PLAN.md, 2026-11-28).
--
-- WHY. Migration 025 made a niche a row; drafts_approval_rules() lets a template draft approve itself only
-- for an active, auto-approving niche whose identity the text signs with. A b2b tenant's leads
-- (lead_company_type() = 'account', migration 050) need such a row, signed with THAT tenant's sender -- which
-- is tenant data, so the row is seeded inactive here and switched on per tenant by b2b_configure(), called by
-- n8n/b2b/seed_tenant.py from tenants/<id>/tenant.json. Until then no b2b draft can approve itself
-- ('niche accounts is not active').
--
-- WHAT.
--   * niches row 'accounts' (a niche code is ^[a-z][a-z_]*$, so no digit): entity_types {account}, sources {b2b-csv, b2b-overture}, min_fit_score 50 (the
--     contact gate, Master Ref Section 9 Workflow 3), inactive, not auto-approving, placeholder identity.
--   * b2b_configure(sender_name, sender_title, opt_out_text, templates, auto_approve) -- the one writer of the
--     row's identity, opt-out line and wording. opt_out_text NULL = no line (only an operator tenant may run
--     so; the tenant schema refuses it for a client).
--   * drafts_b2b_rules() / drafts_b2b_rules_trg -- runs AFTER drafts_approval_rules_trg (BEFORE triggers
--     fire in name order: draft_review_rules_trg, drafts_approval_rules_trg, drafts_b2b_rules_trg), and only
--     for an AUTOMATIC approval of a draft whose lead is in niche accounts. It can only take an approval away
--     (status pending, hold_reason 'db-guard: b2b: ...'), never give one. The rules:
--       - the opt-out line (docs/tenancy.md section 8e): the body's last line is exactly the niche's
--         opt_out_text, after one blank line, and the line occurs once;
--       - at most one URL (Send's count);
--       - claims only from the library: drafts.claim_check->'b2b_claims' lists the codes the draft printed;
--         each must be an active, confirmed b2b_claims row whose body is in the text, and a first touch must
--         carry a description and an ask. A follow-up prints no claim.
--     A human approval is not touched here: Send's opt-out guard (W3) refuses a client email without the line
--     whoever approved it.
-- Re-runnable: the seed never overwrites a configured row; CREATE OR REPLACE throughout.
BEGIN;

INSERT INTO niches (code, label, active, entity_types, sources, excluded_sources, min_fit_score, scoring,
                    templates, sender_name, sender_title, auto_approve, approval)
VALUES ('accounts', 'General B2B accounts (client tenant)', false, ARRAY['account'], ARRAY['b2b-csv', 'b2b-overture'],
        '{}', 50,
        '{"contact_gate": ">= 50 (Master Ref Section 9, Workflow 3)", "fit": {"fits": 75, "unclear": 45, "does_not_fit": "disqualified"}, "decided_by": "the tenant ICP (icp.description), qwen3.5:9b structured output"}'::jsonb,
        '{"source": "n8n/b2b/code_b2b_template.js", "set_by": "b2b_configure()"}'::jsonb,
        '(not configured)', '(not configured)', false,
        '{"holds": ["no-address", "unverified-address", "no-send-clock", "blocklisted", "auto-approve-off"], "opt_out_text": null}'::jsonb)
ON CONFLICT (code) DO NOTHING;

CREATE OR REPLACE FUNCTION b2b_configure(p_sender_name text, p_sender_title text, p_opt_out_text text,
                                         p_templates jsonb, p_auto_approve boolean)
RETURNS void LANGUAGE plpgsql AS $fn$
BEGIN
  IF coalesce(btrim(p_sender_name), '') = '' OR coalesce(btrim(p_sender_title), '') = ''
     OR p_sender_name ~ '[\r\n]' OR p_sender_title ~ '[\r\n]' THEN
    RAISE EXCEPTION 'b2b_configure: a sender name and title, one line each, are required';
  END IF;
  IF p_opt_out_text IS NOT NULL AND (char_length(p_opt_out_text) < 10 OR p_opt_out_text ~ '[\r\n]') THEN
    RAISE EXCEPTION 'b2b_configure: the opt-out text must be one line of at least 10 characters';
  END IF;
  UPDATE niches
     SET active = true,
         sender_name = p_sender_name,
         sender_title = p_sender_title,
         templates = coalesce(p_templates, templates),
         auto_approve = coalesce(p_auto_approve, false),
         approval = jsonb_set(approval, '{opt_out_text}', coalesce(to_jsonb(p_opt_out_text), 'null'::jsonb)),
         updated_at = now()
   WHERE code = 'accounts';
  IF NOT FOUND THEN
    RAISE EXCEPTION 'b2b_configure: no niche accounts (migration 052 not applied?)';
  END IF;
END;
$fn$;

COMMENT ON FUNCTION b2b_configure(text, text, text, jsonb, boolean) IS
  'Switches the b2b niche (code accounts) on with this tenant''s identity, opt-out line and wording (migration 052). Called by '
  'n8n/b2b/seed_tenant.py from tenants/<id>/tenant.json.';

CREATE OR REPLACE FUNCTION drafts_b2b_rules()
RETURNS trigger LANGUAGE plpgsql AS $fn$
DECLARE
  nch      niches%ROWTYPE;
  problems text[] := '{}';
  body     text := replace(coalesce(NEW.body, ''), E'\r', '');
  optout   text;
  codes    text[];
  c        text;
  cl       b2b_claims%ROWTYPE;
  slots    text[] := '{}';
BEGIN
  IF NEW.status IS DISTINCT FROM 'approved' OR NEW.approved_by IS DISTINCT FROM 'auto' THEN
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE' AND OLD.status IN ('approved', 'sent') THEN
    RETURN NEW;   -- not a new approval; a text change after auto-approval is drafts_approval_rules()'s
  END IF;
  SELECT n.* INTO nch
    FROM leads l LEFT JOIN enrichments e ON e.lead_id = l.id
    JOIN niches n ON n.code = lead_niche(e.raw_extraction, l.source)
   WHERE l.id = NEW.lead_id;
  IF nch.code IS DISTINCT FROM 'accounts' THEN
    RETURN NEW;
  END IF;

  optout := nch.approval->>'opt_out_text';
  IF optout IS NOT NULL THEN
    IF right(body, char_length(optout) + 2) IS DISTINCT FROM E'\n\n' || optout
       OR right(body, char_length(optout) + 3) = E'\n\n\n' || optout THEN
      problems := array_append(problems, 'the opt-out line is not the last line after one blank line');
    END IF;
    IF (char_length(E'\n' || body || E'\n') - char_length(replace(E'\n' || body || E'\n', E'\n' || optout || E'\n', '')))
       <> char_length(E'\n' || optout || E'\n') THEN
      problems := array_append(problems, 'the opt-out line is not there exactly once');
    END IF;
  END IF;

  IF regexp_count(body, '(https?://|www\.)[^[:space:]<>()]+', 1, 'i') > 1 THEN
    problems := array_append(problems, 'more than one URL');
  END IF;

  IF jsonb_typeof(NEW.claim_check->'b2b_claims') = 'array' THEN
    codes := ARRAY(SELECT jsonb_array_elements_text(NEW.claim_check->'b2b_claims'));
  ELSE
    codes := '{}';
  END IF;
  FOREACH c IN ARRAY codes LOOP
    SELECT * INTO cl FROM b2b_claims WHERE code = c;
    IF cl.code IS NULL THEN
      problems := array_append(problems, 'claim ' || c || ' is not in the library');
    ELSIF NOT (cl.active AND cl.confirmed) THEN
      problems := array_append(problems, 'claim ' || c || ' is not active and confirmed');
    ELSIF position(cl.body IN body) = 0 THEN
      problems := array_append(problems, 'claim ' || c || ' is not in the text as written');
    ELSE
      slots := array_append(slots, cl.slot);
    END IF;
  END LOOP;
  IF coalesce(NEW.variant, '') LIKE 'template/%'
     AND NOT (slots @> ARRAY['description', 'ask']) THEN
    problems := array_append(problems, 'a first touch needs a confirmed description and ask from the library');
  END IF;

  IF cardinality(problems) > 0 THEN
    NEW.status      := 'pending';
    NEW.approved_by := NULL;
    NEW.approved_at := NULL;
    NEW.hold_reason := 'db-guard: b2b: ' || array_to_string(problems, ', ');
  END IF;
  RETURN NEW;
END;
$fn$;

DROP TRIGGER IF EXISTS drafts_b2b_rules_trg ON drafts;
CREATE TRIGGER drafts_b2b_rules_trg
  BEFORE INSERT OR UPDATE ON drafts
  FOR EACH ROW EXECUTE FUNCTION drafts_b2b_rules();

COMMIT;
