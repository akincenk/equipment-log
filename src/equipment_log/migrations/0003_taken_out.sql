-- Equipment taken out of service by hand. A failed check is already in the history as an inspection.

CREATE TABLE taken_out (
    id INTEGER PRIMARY KEY,
    equipment_id INTEGER NOT NULL REFERENCES equipment (id),
    taken_out_at TEXT NOT NULL,
    taken_out_by TEXT NOT NULL, -- empty for rows copied below: it was not recorded before
    reason TEXT NOT NULL
);

CREATE INDEX taken_out_equipment ON taken_out (equipment_id, taken_out_at);

-- Keep the reason of equipment that is out right now; it is cleared when the equipment returns to service.
INSERT INTO taken_out (equipment_id, taken_out_at, taken_out_by, reason)
SELECT id, out_of_service_since, '', out_of_service_reason FROM equipment
WHERE out_of_service = 1 AND out_of_service_reason NOT LIKE 'Failed pre-use check: %';
