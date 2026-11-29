-- Migration 045 -- the GPU nudge's once-a-day log (W4, docs/CLOUD_PLAN.md section 5; docs/tenancy.md 8c).
--
-- In cloud mode Enrichment and Scoring run only while the operator's PC answers over WireGuard. When the leads
-- waiting for them pass settings.gpu_backlog_threshold (default 200) or the oldest has waited longer than
-- settings.gpu_backlog_max_age_days (default 3), workflow gpunudge01 sends the operator ONE email, "Turn the PC
-- on for a while" -- at most one per day.
--
-- AT MOST ONCE, IN SQL. The primary key is the operator's day (the zone of docker-compose's GENERIC_TIMEZONE,
-- the Daily Digest's day). gpunudge01's Claim Nudge inserts the day's row with ON CONFLICT DO NOTHING and the
-- email node runs only if that insert returned a row -- claim first, then send, the Send workflow's at-most-once
-- order. So two overlapping ticks, a re-run, or a wrong proposal by the Code node cannot send twice in a day. A
-- send that fails is recorded (send_error) and is NOT retried that day: a missed nudge costs nothing a digest
-- does not also say, a duplicate is noise.
--
-- The guard trigger keeps the row honest: the day can never be changed (that would free a day), and the outcome
-- is written once.
--
-- Additive only. Reads nothing; nothing reads it but gpunudge01.

BEGIN;

CREATE TABLE IF NOT EXISTS gpu_nudge_log (
  nudge_day     date        PRIMARY KEY,
  claimed_at    timestamptz NOT NULL DEFAULT now(),
  waiting       integer     NOT NULL CHECK (waiting > 0),
  to_enrich     integer     NOT NULL CHECK (to_enrich >= 0),
  to_score      integer     NOT NULL CHECK (to_score >= 0),
  oldest_since  timestamptz,
  threshold     integer     NOT NULL,
  max_age_days  integer     NOT NULL,
  why           text        NOT NULL CHECK (why IN ('backlog', 'age', 'backlog+age')),
  notify_to     text        NOT NULL CHECK (notify_to <> ''),
  sent_at       timestamptz,
  send_error    text,
  CONSTRAINT gpu_nudge_log_one_outcome CHECK (sent_at IS NULL OR send_error IS NULL)
);

COMMENT ON TABLE gpu_nudge_log IS
  'One row per operator day on which gpunudge01 claimed its "Turn the PC on for a while" email (migration 045). '
  'The primary key is the at-most-once: the row is inserted before the email is sent.';

CREATE OR REPLACE FUNCTION gpu_nudge_log_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.nudge_day IS DISTINCT FROM OLD.nudge_day THEN
    RAISE EXCEPTION 'gpu_nudge_log.nudge_day cannot change (migration 045: it is the once-a-day claim)';
  END IF;
  IF (OLD.sent_at IS NOT NULL OR OLD.send_error IS NOT NULL)
     AND (NEW.sent_at IS DISTINCT FROM OLD.sent_at OR NEW.send_error IS DISTINCT FROM OLD.send_error) THEN
    RAISE EXCEPTION 'gpu_nudge_log %: the outcome is already recorded', OLD.nudge_day;
  END IF;
  RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS gpu_nudge_log_guard ON gpu_nudge_log;
CREATE TRIGGER gpu_nudge_log_guard BEFORE UPDATE ON gpu_nudge_log
  FOR EACH ROW EXECUTE FUNCTION gpu_nudge_log_guard();

COMMIT;
