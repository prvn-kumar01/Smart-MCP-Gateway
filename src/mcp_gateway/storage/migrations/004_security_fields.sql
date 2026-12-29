-- Phase 6: Store policy firewall decisions and response guard findings on traces.

ALTER TABLE traces ADD COLUMN policy_json TEXT;
ALTER TABLE traces ADD COLUMN guard_json TEXT;
