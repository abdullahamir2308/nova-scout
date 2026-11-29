-- 040: the settings keys the send path reads per tenant (W3 of docs/CLOUD_PLAN.md; docs/tenancy.md 5, 6, 8e).
--
-- Decide Send, Send Reply, the Reply Assistant, Follow-Ups and the Daily Digest read, from `settings`:
--   site_state       'active' | 'standby' -- written by deploy/ only (W1). Nothing sends unless 'active';
--                    no row is not active (fail closed). Tenant amitrix's live database has NO such row
--                    until the cutover writes it: this guard ships together with that write (W7).
--   tenant_kind      'operator' | 'client' -- a client's every email must end with its opt-out line
--   opt_out_enabled  'true' | 'false'      -- 'true' requires the line for any tenant
--   opt_out_text     the exact last line   -- required (Send refuses everything) when the line is required
--   daily_cap        whole number >= 1     -- lowers the warm-up ceiling, never above Section 5's 50
--   warmup_start     'YYYY-MM-DD'          -- pins the warm-up start; no row = this mailbox's first external
--                                             send (a new client mailbox starts at week 1)
-- All six are docs/tenancy.md section 5 names; W3 needs no key beyond them. W2's sync writes all but site_state.
--
-- ADDITIVE AND ORDER-FREE. W2's migrations (034-039) widen the same settings_key_check for every section 5 key.
-- This one only ADDS these six to whatever list the constraint holds when it runs, so it neither drops a key
-- another migration allowed nor depends on running after one. Re-running it changes nothing. A bad VALUE is
-- not refused here: the code refuses to send on any value it cannot read (Decide Send's bad-setting /
-- site-not-active), which is the fail-closed end either way.
DO $$
DECLARE
  def  text;
  keys text[];
  want text[] := ARRAY['site_state', 'tenant_kind', 'opt_out_enabled', 'opt_out_text', 'daily_cap', 'warmup_start'];
BEGIN
  SELECT pg_get_constraintdef(c.oid) INTO def
    FROM pg_constraint c
   WHERE c.conrelid = 'settings'::regclass AND c.conname = 'settings_key_check';
  IF def IS NULL THEN
    RAISE EXCEPTION 'settings has no settings_key_check (migrations 008/014/019 not applied?)';
  END IF;
  -- The keys as Postgres renders the constraint: `key = ANY (ARRAY['a'::text, 'b'::text])` (how an IN list is
  -- stored, and how this migration writes it), or a '{a,b}' array literal should someone have written one.
  SELECT array_agg(DISTINCT k ORDER BY k) INTO keys
    FROM (SELECT (regexp_matches(def, '''([a-z_]+)''', 'g'))[1] AS k
          UNION SELECT (regexp_matches(def, '[{,]([a-z_]+)(?=[,}])', 'g'))[1]
          UNION SELECT unnest(want)) s;
  IF NOT keys @> want OR coalesce(array_length(keys, 1), 0) <= array_length(want, 1) THEN
    -- Never narrow: the constraint held at least one key (operator_email, migration 008) before this ran.
    RAISE EXCEPTION 'could not read the keys of settings_key_check, refusing to rewrite it: %', def;
  END IF;
  EXECUTE 'ALTER TABLE settings DROP CONSTRAINT settings_key_check';
  EXECUTE format('ALTER TABLE settings ADD CONSTRAINT settings_key_check CHECK (key IN (%s))',
                 (SELECT string_agg(quote_literal(k), ', ' ORDER BY k) FROM unnest(keys) k));
END $$;
