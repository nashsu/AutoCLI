-- Add sponsor licence matching columns to jobs.jobs.
-- Used by scripts/sponsor_filter.py to record Gov.uk Licensed Sponsors matches.

ALTER TABLE jobs.jobs
  ADD COLUMN IF NOT EXISTS has_sponsor_licence boolean DEFAULT false,
  ADD COLUMN IF NOT EXISTS sponsor_match_score numeric(5,2),
  ADD COLUMN IF NOT EXISTS sponsor_match_name  text;
