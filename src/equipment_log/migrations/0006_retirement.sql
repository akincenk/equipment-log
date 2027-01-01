-- Who retired or reactivated equipment, and when. equipment.retired_on stays the current state.

CREATE TABLE retirement (
    id INTEGER PRIMARY KEY,
    equipment_id INTEGER NOT NULL REFERENCES equipment (id),
    changed_at TEXT NOT NULL, -- only a date for rows copied below: the time was not recorded before
    changed_by TEXT NOT NULL, -- empty for rows copied below
    retired INTEGER NOT NULL CHECK (retired IN (0, 1)) -- 0 = reactivated
);

CREATE INDEX retirement_equipment ON retirement (equipment_id, changed_at);

INSERT INTO retirement (equipment_id, changed_at, changed_by, retired)
SELECT id, retired_on, '', 1 FROM equipment WHERE retired_on IS NOT NULL;
