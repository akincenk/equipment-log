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

-- Their reports: every check back to the last one that did not fail the item, so the first report keeps its date.
INSERT INTO defect_report (inspection_id, defect_id)
SELECT i.id, d.id
FROM defect d JOIN inspection i ON i.equipment_id = d.equipment_id
WHERE (i.id, d.item_text) IN (SELECT inspection_id, item_text FROM inspection_answer WHERE answer = 'fail' AND critical = 0)
AND NOT EXISTS (
    SELECT 1 FROM inspection j
    WHERE j.equipment_id = d.equipment_id AND (j.performed_at, j.id) > (i.performed_at, i.id)
    AND (j.id, d.item_text) NOT IN (SELECT inspection_id, item_text FROM inspection_answer WHERE answer = 'fail' AND critical = 0)
);
