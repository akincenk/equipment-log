-- The version goes up by one on every change of the items. Every check keeps the version it was answered with.

ALTER TABLE checklist ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE inspection ADD COLUMN checklist_version INTEGER; -- NULL = a check from before versions
