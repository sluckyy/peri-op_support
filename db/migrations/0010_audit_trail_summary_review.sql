-- Clinician sign-off of the pre-op summary: who reviewed it, when, and a
-- fingerprint of what they saw (so later answers show as "changed since
-- review") -- see periop_api.app review endpoint and
-- periop_core.clinical_summary. Applied automatically at app startup
-- (periop_core.migrations).

ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS 'SUMMARY_REVIEWED';
