-- Failed non-critical items stay open as defects until maintenance closes them.

CREATE TABLE defect (
    id INTEGER PRIMARY KEY,
    equipment_id INTEGER NOT NULL REFERENCES equipment (id),
    item_text TEXT NOT NULL,
    closed_at TEXT, -- NULL = open
    closed_by TEXT NOT NULL DEFAULT '',
    closing_notes TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX defect_open ON defect (equipment_id, item_text) WHERE closed_at IS NULL;

-- The checks that reported a defect. When, by whom and the notes are in the inspection.
CREATE TABLE defect_report (
    inspection_id INTEGER NOT NULL REFERENCES inspection (id),
    defect_id INTEGER NOT NULL REFERENCES defect (id),
    PRIMARY KEY (inspection_id, defect_id)
);

CREATE INDEX defect_report_defect ON defect_report (defect_id);

-- Checks from before this table: only what the last check of each piece of equipment still reported is opened.
INSERT INTO defect (equipment_id, item_text)
SELECT DISTINCT i.equipment_id, a.item_text
FROM inspection i JOIN inspection_answer a ON a.inspection_id = i.id
WHERE a.answer = 'fail' AND a.critical = 0
AND i.id = (SELECT l.id FROM inspection l WHERE l.equipment_id = i.equipment_id ORDER BY l.performed_at DESC, l.id DESC LIMIT 1);

INSERT INTO defect_report (inspection_id, defect_id)
SELECT (SELECT l.id FROM inspection l WHERE l.equipment_id = d.equipment_id ORDER BY l.performed_at DESC, l.id DESC LIMIT 1), d.id
FROM defect d;
