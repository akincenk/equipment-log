"""Everything the web app and the CLI do to the database goes through here."""

from __future__ import annotations

import csv
import io
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
STAFF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,19}$")
ANSWERS = ("ok", "fail", "na")


class LogError(ValueError):
    """A user mistake the UI or CLI should show as a message."""


@dataclass
class Due:
    code: str
    equipment: str
    task_id: int
    title: str
    interval_days: int
    due_on: date | None  # None = never done
    days: int | None  # negative = overdue by that many days

    @property
    def never_done(self) -> bool:
        return self.due_on is None

    @property
    def overdue(self) -> bool:
        # A task with no record has no proof it was ever done, so it counts as overdue.
        return self.days is None or self.days < 0


@dataclass
class Defect:
    id: int
    code: str
    equipment: str
    item: str
    reports: list[sqlite3.Row]  # the checks that reported it, oldest first: performed_at, inspector, notes
    days: int  # since the first report


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _clean(value: str, field: str, limit: int = 200, required: bool = True) -> str:
    value = (value or "").strip()
    if required and not value:
        raise LogError(f"{field} is required.")
    if len(value) > limit:
        raise LogError(f"{field} is longer than {limit} characters.")
    return value


def clean_staff(value: str) -> str:
    value = (value or "").strip()
    if not STAFF_RE.match(value):
        raise LogError("Staff ID must be 1-20 letters, digits, dots, dashes or underscores (for example S-104).")
    return value


def parse_day(value: str | date, field: str) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        raise LogError(f"{field} must be a date like 2026-11-23.") from None


# Equipment


def _equipment_fields(name: str, kind: str, location: str) -> tuple[str, str, str]:
    return (
        _clean(name, "Name", 80),
        _clean(kind, "Kind", 40).lower(),
        _clean(location, "Location", 80, required=False),
    )


def add_equipment(conn: sqlite3.Connection, code: str, name: str, kind: str, location: str, now: datetime) -> None:
    code = (code or "").strip().upper()
    if not CODE_RE.match(code):
        raise LogError("Code must be 1-32 letters, digits, dots, dashes or underscores, for example FL-03.")
    name, kind, location = _equipment_fields(name, kind, location)
    try:
        with conn:
            conn.execute(
                "INSERT INTO equipment (code, name, kind, location, created_at) VALUES (?, ?, ?, ?, ?)",
                (code, name, kind, location, stamp(now)),
            )
    except sqlite3.IntegrityError:
        retired = get_equipment(conn, code)["retired_on"]
        raise LogError(f"Equipment {code} already exists" + (" and is retired." if retired else ".")) from None


def get_equipment(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    """Codes are stored in upper case, so FL-03 and fl-03 are the same equipment."""
    code = (code or "").strip().upper()
    row = conn.execute("SELECT * FROM equipment WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise LogError(f"No equipment with code {code}.")
    return row


def _in_use(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    """Like get_equipment, for everything that changes the equipment or adds a record to it."""
    equipment = get_equipment(conn, code)
    if equipment["retired_on"]:
        raise LogError(f"{equipment['code']} is retired. Reactivate it first.")
    return equipment


def edit_equipment(conn: sqlite3.Connection, code: str, name: str, kind: str, location: str) -> None:
    """The code cannot change: it is painted on the equipment."""
    equipment = _in_use(conn, code)
    with conn:
        conn.execute(
            "UPDATE equipment SET name = ?, kind = ?, location = ? WHERE id = ?",
            (*_equipment_fields(name, kind, location), equipment["id"]),
        )


def retire_equipment(conn: sqlite3.Connection, code: str, retired_by: str, now: datetime) -> None:
    equipment = _in_use(conn, code)
    _set_retired(conn, equipment["id"], retired_by, now, True)


def reactivate_equipment(conn: sqlite3.Connection, code: str, reactivated_by: str, now: datetime) -> None:
    equipment = get_equipment(conn, code)
    if not equipment["retired_on"]:
        raise LogError(f"{equipment['code']} is not retired.")
    _set_retired(conn, equipment["id"], reactivated_by, now, False)


def _set_retired(conn: sqlite3.Connection, equipment_id: int, changed_by: str, now: datetime, retired: bool) -> None:
    changed_by = clean_staff(changed_by)
    with conn:
        conn.execute(
            "UPDATE equipment SET retired_on = ? WHERE id = ?",
            (now.date().isoformat() if retired else None, equipment_id),
        )
        conn.execute(
            "INSERT INTO retirement (equipment_id, changed_at, changed_by, retired) VALUES (?, ?, ?, ?)",
            (equipment_id, stamp(now), changed_by, retired),
        )


def list_equipment(conn: sqlite3.Connection, today: date, query: str = "", retired: bool = False) -> list[dict]:
    """Equipment in use, or the retired equipment, with its last check and whether it was checked today.

    A check made before the equipment was last returned to service does not count: after a repair it needs a new one.
    """
    like = f"%{query.strip()}%"
    rows = conn.execute(
        """
        SELECT e.*,
            (SELECT MAX(performed_at) FROM inspection i WHERE i.equipment_id = e.id) AS last_check,
            (SELECT MAX(recorded_at) FROM maintenance_record r
             WHERE r.equipment_id = e.id AND r.returned_to_service = 1) AS last_return
        FROM equipment e
        WHERE (e.code LIKE ? OR e.name LIKE ? OR e.kind LIKE ? OR e.location LIKE ?)
        AND (e.retired_on IS NOT NULL) = ?
        ORDER BY e.kind, e.code
        """,
        (like, like, like, like, retired),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        last_check, last_return = row["last_check"], row["last_return"]
        item["checked_today"] = (
            bool(last_check) and last_check[:10] == today.isoformat() and (not last_return or last_check > last_return)
        )
        result.append(item)
    return result


def take_out_of_service(conn: sqlite3.Connection, code: str, taken_out_by: str, reason: str, now: datetime) -> None:
    equipment = _in_use(conn, code)
    taken_out_by = clean_staff(taken_out_by)
    reason = _clean(reason, "Reason")
    if equipment["out_of_service"]:
        raise LogError(f"{code} is already out of service.")
    with conn:
        conn.execute(
            "UPDATE equipment SET out_of_service = 1, out_of_service_reason = ?, out_of_service_since = ? WHERE id = ?",
            (reason, stamp(now), equipment["id"]),
        )
        conn.execute(
            "INSERT INTO taken_out (equipment_id, taken_out_at, taken_out_by, reason) VALUES (?, ?, ?, ?)",
            (equipment["id"], stamp(now), taken_out_by, reason),
        )


def return_to_service(conn: sqlite3.Connection, code: str, done_by: str, notes: str, now: datetime) -> None:
    """Back in service only with a maintenance record saying what was fixed and by whom."""
    equipment = _in_use(conn, code)
    if not equipment["out_of_service"]:
        raise LogError(f"{code} is not out of service.")
    done_by = clean_staff(done_by)
    notes = _clean(notes, "What was fixed", 500)
    with conn:
        conn.execute(
            "INSERT INTO maintenance_record (equipment_id, done_on, done_by, notes, returned_to_service, recorded_at)"
            " VALUES (?, ?, ?, ?, 1, ?)",
            (equipment["id"], now.date().isoformat(), done_by, notes, stamp(now)),
        )
        conn.execute(
            "UPDATE equipment SET out_of_service = 0, out_of_service_reason = '', out_of_service_since = NULL"
            " WHERE id = ?",
            (equipment["id"],),
        )


# Checklists


def import_checklists(conn: sqlite3.Connection, data: dict) -> list[str]:
    """Load checklists from parsed TOML: [checklists.<kind>] title = "...", items = ["text" | {text, critical}].

    Re-importing a kind replaces its items, which makes a new version unless they are the same.
    Past inspections keep the item text they were answered with.
    """
    checklists = data.get("checklists")
    if not isinstance(checklists, dict) or not checklists:
        raise LogError("The file has no [checklists.<kind>] tables.")
    loaded = []
    with conn:
        for kind, table in checklists.items():
            kind = _clean(str(kind), "Checklist kind", 40).lower()
            if not isinstance(table, dict):
                raise LogError(f"checklists.{kind} must be a table.")
            title = _clean(str(table.get("title", "")), f"checklists.{kind}.title", 80)
            items = table.get("items")
            if not isinstance(items, list) or not items:
                raise LogError(f"checklists.{kind}.items must be a non-empty list.")
            parsed = []
            for n, item in enumerate(items, 1):
                if isinstance(item, str):
                    text, critical = item, False
                elif isinstance(item, dict) and isinstance(item.get("text"), str):
                    text, critical = item["text"], item.get("critical", False)
                    if not isinstance(critical, bool):
                        raise LogError(f"checklists.{kind}.items[{n}].critical must be true or false.")
                else:
                    raise LogError(
                        f"checklists.{kind}.items[{n}] must be a string or {{ text = ..., critical = ... }}."
                    )
                parsed.append((_clean(text, f"checklists.{kind}.items[{n}]", 200), critical))
            conn.execute(
                "INSERT INTO checklist (kind, title) VALUES (?, ?)"
                " ON CONFLICT (kind) DO UPDATE SET title = excluded.title",
                (kind, title),
            )
            loaded.append(kind)
            _, current = checklist_for(conn, kind)
            if [(item["text"], bool(item["critical"])) for item in current] == parsed:
                continue
            if current:
                conn.execute("UPDATE checklist SET version = version + 1 WHERE kind = ?", (kind,))
            checklist_id = conn.execute("SELECT id FROM checklist WHERE kind = ?", (kind,)).fetchone()[0]
            # Not deleted: SQLite would give their ids to new items, and an open check form would answer those.
            conn.execute("UPDATE checklist_item SET active = 0 WHERE checklist_id = ?", (checklist_id,))
            conn.executemany(
                "INSERT INTO checklist_item (checklist_id, position, text, critical) VALUES (?, ?, ?, ?)",
                [(checklist_id, pos, text, int(crit)) for pos, (text, crit) in enumerate(parsed, 1)],
            )
    return loaded


def checklist_for(conn: sqlite3.Connection, kind: str) -> tuple[str, list[sqlite3.Row]]:
    """The title and the items in use. Every item row carries the version of the checklist."""
    row = conn.execute("SELECT id, title, version FROM checklist WHERE kind = ?", (kind,)).fetchone()
    if row is None:
        return "", []
    items = conn.execute(
        "SELECT id, text, critical, position, ? AS version FROM checklist_item"
        " WHERE checklist_id = ? AND active = 1 ORDER BY position",
        (row["version"], row["id"]),
    ).fetchall()
    return row["title"], items


def list_checklists(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT c.*, (SELECT COUNT(*) FROM checklist_item i WHERE i.checklist_id = c.id AND i.active = 1) AS items"
        " FROM checklist c ORDER BY c.kind"
    ).fetchall()


def get_checklist(conn: sqlite3.Connection, checklist_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM checklist WHERE id = ?", (checklist_id,)).fetchone()
    if row is None:
        raise LogError(f"No checklist {checklist_id}.")
    return row


def _new_version(conn: sqlite3.Connection, checklist_id: int, version: int | str) -> None:
    """First write of every edit, in its transaction, after the edit is found valid. Refuses one from an old page."""
    if not conn.execute(
        "UPDATE checklist SET version = version + 1 WHERE id = ? AND version = ?", (checklist_id, version)
    ).rowcount:
        raise LogError("The checklist has changed since you opened this page. Nothing was saved; look at it again.")


def add_checklist_item(
    conn: sqlite3.Connection, checklist_id: int, version: int | str, text: str, critical: bool
) -> int:
    text = _clean(text, "Item")
    with conn:
        _, items = checklist_for(conn, get_checklist(conn, checklist_id)["kind"])
        if text.casefold() in (item["text"].casefold() for item in items):
            raise LogError(f"'{text}' is already on this checklist.")
        _new_version(conn, checklist_id, version)
        cur = conn.execute(
            "INSERT INTO checklist_item (checklist_id, position, text, critical) VALUES (?, ?, ?, ?)",
            (checklist_id, max((item["position"] for item in items), default=0) + 1, text, critical),
        )
    return int(cur.lastrowid or 0)


def change_checklist_item(
    conn: sqlite3.Connection, checklist_id: int, version: int | str, item_id: int, action: str
) -> str:
    """Action: up, down, critical, not-critical or retire. Returns the text of the item."""
    with conn:
        _, items = checklist_for(conn, get_checklist(conn, checklist_id)["kind"])
        at = next((n for n, item in enumerate(items) if item["id"] == item_id), None)
        if at is None:
            raise LogError("That item is not on this checklist.")
        item = items[at]
        if action in ("up", "down"):
            to = at - 1 if action == "up" else at + 1
            if not 0 <= to < len(items):
                raise LogError("The item cannot move further.")
            _new_version(conn, checklist_id, version)
            conn.executemany(
                "UPDATE checklist_item SET position = ? WHERE id = ?",
                [(items[to]["position"], item_id), (item["position"], items[to]["id"])],
            )
        elif action in ("critical", "not-critical"):
            critical = action == "critical"
            if bool(item["critical"]) == critical:
                raise LogError(f"The item is already {action.replace('-', ' ')}.")
            _new_version(conn, checklist_id, version)
            conn.execute("UPDATE checklist_item SET critical = ? WHERE id = ?", (critical, item_id))
        elif action == "retire":
            if len(items) == 1:
                raise LogError("A checklist needs at least one item.")
            _new_version(conn, checklist_id, version)
            conn.execute("UPDATE checklist_item SET active = 0 WHERE id = ?", (item_id,))
        else:
            raise LogError("Unknown action.")
    return item["text"]


# Inspections


def record_inspection(
    conn: sqlite3.Connection,
    code: str,
    inspector: str,
    answers: dict[int, str],
    notes: str,
    now: datetime,
    version: int | str | None = None,
) -> dict:
    """Save a pre-use check. A failed critical item takes the equipment out of service.

    A failed non-critical item opens a defect, or is added to the one already open for that item.

    `version` is the checklist version the answers were given for; a check of an older one is refused.

    Returns {"id", "passed", "failed": [texts], "taken_out": bool}.
    """
    equipment = _in_use(conn, code)
    inspector = clean_staff(inspector)
    notes = _clean(notes, "Notes", 500, required=False)
    _, items = checklist_for(conn, equipment["kind"])
    if not items:
        raise LogError(f"There is no checklist for kind '{equipment['kind']}'. Import one first.")
    if version is not None and str(version) != str(items[0]["version"]):
        raise LogError("The checklist has changed since you opened this page. Nothing was saved; answer it again.")
    missing = [item["text"] for item in items if answers.get(item["id"]) not in ANSWERS]
    if missing:
        raise LogError("Answer every item. Missing: " + "; ".join(missing))
    failed = [item for item in items if answers[item["id"]] == "fail"]
    critical_failed = [item["text"] for item in failed if item["critical"]]
    if failed and not notes:
        raise LogError("Describe the problem in the notes when an item fails.")
    passed = not critical_failed
    taken_out = bool(critical_failed) and not equipment["out_of_service"]
    with conn:
        cur = conn.execute(
            "INSERT INTO inspection (equipment_id, inspector, performed_at, passed, notes, checklist_version)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (equipment["id"], inspector, stamp(now), int(passed), notes, items[0]["version"]),
        )
        conn.executemany(
            "INSERT INTO inspection_answer (inspection_id, item_text, critical, answer, position)"
            " VALUES (?, ?, ?, ?, ?)",
            [
                (cur.lastrowid, item["text"], item["critical"], answers[item["id"]], pos)
                for pos, item in enumerate(items, 1)
            ],
        )
        for text in {item["text"] for item in failed if not item["critical"]}:
            conn.execute(
                "INSERT INTO defect (equipment_id, item_text) VALUES (?, ?) ON CONFLICT DO NOTHING",
                (equipment["id"], text),
            )
            conn.execute(
                "INSERT INTO defect_report (inspection_id, defect_id)"
                " SELECT ?, id FROM defect WHERE equipment_id = ? AND item_text = ? AND closed_at IS NULL",
                (cur.lastrowid, equipment["id"], text),
            )
        if taken_out:
            conn.execute(
                "UPDATE equipment SET out_of_service = 1, out_of_service_reason = ?, out_of_service_since = ?"
                " WHERE id = ?",
                ("Failed pre-use check: " + "; ".join(critical_failed), stamp(now), equipment["id"]),
            )
    return {
        "id": cur.lastrowid,
        "passed": passed,
        "failed": [item["text"] for item in failed],
        "taken_out": taken_out,
    }


# Defects


def open_defects(conn: sqlite3.Connection, today: date) -> list[Defect]:
    """Every open defect of equipment in use with the checks that reported it, the longest open first."""
    rows = conn.execute(
        """
        SELECT d.id, e.code, e.name, d.item_text, i.performed_at, i.inspector, i.notes
        FROM defect d
        JOIN equipment e ON e.id = d.equipment_id
        JOIN defect_report r ON r.defect_id = d.id
        JOIN inspection i ON i.id = r.inspection_id
        WHERE d.closed_at IS NULL AND e.retired_on IS NULL
        ORDER BY i.performed_at, i.id, e.code, d.id
        """
    )
    found: dict[int, Defect] = {}
    for row in rows:
        if row["id"] not in found:
            days = (today - date.fromisoformat(row["performed_at"][:10])).days
            found[row["id"]] = Defect(row["id"], row["code"], row["name"], row["item_text"], [], days)
        found[row["id"]].reports.append(row)
    return list(found.values())


def close_defect(
    conn: sqlite3.Connection, code: str, defect_id: int, closed_by: str, notes: str, now: datetime
) -> None:
    equipment = _in_use(conn, code)
    closed_by = clean_staff(closed_by)
    notes = _clean(notes, "What was done", 500)
    with conn:
        closed = conn.execute(
            "UPDATE defect SET closed_at = ?, closed_by = ?, closing_notes = ?"
            " WHERE id = ? AND equipment_id = ? AND closed_at IS NULL",
            (stamp(now), closed_by, notes, defect_id, equipment["id"]),
        ).rowcount
    if not closed:
        raise LogError(f"{equipment['code']} has no open defect {defect_id}. It may be closed already.")


# Scheduled maintenance


def add_task(
    conn: sqlite3.Connection,
    code: str,
    title: str,
    interval_days: int | str,
    last_done: str = "",
    today: date | None = None,
) -> int:
    equipment = _in_use(conn, code)
    title = _clean(title, "Task", 120)
    try:
        interval = int(interval_days)
    except (TypeError, ValueError):
        raise LogError("Interval must be a whole number of days.") from None
    if not 1 <= interval <= 3660:
        raise LogError("Interval must be between 1 and 3660 days.")
    last = parse_day(last_done, "Last done") if (last_done or "").strip() else None
    if last and last > (today or date.today()):
        raise LogError("Last done cannot be in the future.")
    if _tasks_called(conn, equipment["id"], title):
        raise LogError(f"{equipment['code']} already has a task called '{title}'.")
    with conn:
        cur = conn.execute(
            "INSERT INTO maintenance_task (equipment_id, title, interval_days, last_done) VALUES (?, ?, ?, ?)",
            (equipment["id"], title, interval, last.isoformat() if last else None),
        )
    return int(cur.lastrowid or 0)


def _tasks_called(conn: sqlite3.Connection, equipment_id: int, title: str) -> list[sqlite3.Row]:
    rows = conn.execute("SELECT id, title FROM maintenance_task WHERE equipment_id = ?", (equipment_id,)).fetchall()
    return [row for row in rows if row["title"].strip().casefold() == title.strip().casefold()]


def find_task(conn: sqlite3.Connection, code: str, title: str) -> int:
    """The id of the task with this title on this equipment (case and outer spaces ignored)."""
    equipment = get_equipment(conn, code)
    title = (title or "").strip()
    found = _tasks_called(conn, equipment["id"], title)
    if not found:
        names = [row["title"] for row in conn.execute(
            "SELECT title FROM maintenance_task WHERE equipment_id = ? ORDER BY title", (equipment["id"],)
        )]  # fmt: skip
        raise LogError(f"{equipment['code']} has no task '{title}'. Tasks: " + ("; ".join(names) if names else "none"))
    if len(found) > 1:
        raise LogError(f"{equipment['code']} has {len(found)} tasks called '{title}'; record it in the web app.")
    return int(found[0]["id"])


def complete_task(
    conn: sqlite3.Connection, task_id: int, done_on: str | date, done_by: str, notes: str, now: datetime
) -> None:
    task = conn.execute(
        "SELECT t.*, e.code FROM maintenance_task t JOIN equipment e ON e.id = t.equipment_id WHERE t.id = ?",
        (task_id,),
    ).fetchone()
    if task is None:
        raise LogError(f"No maintenance task {task_id}.")
    _in_use(conn, task["code"])
    day = parse_day(done_on, "Done on")
    if day > now.date():
        raise LogError("Done on cannot be in the future.")
    done_by = clean_staff(done_by)
    notes = _clean(notes, "Notes", 500, required=False)
    # A late entry for an older date must not move the next due date backwards.
    last = max(filter(None, [task["last_done"], day.isoformat()]))
    with conn:
        conn.execute(
            "INSERT INTO maintenance_record (equipment_id, task_id, done_on, done_by, notes, recorded_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (task["equipment_id"], task_id, day.isoformat(), done_by, notes, stamp(now)),
        )
        conn.execute("UPDATE maintenance_task SET last_done = ? WHERE id = ?", (last, task_id))


def tasks_for(conn: sqlite3.Connection, code: str, today: date) -> list[Due]:
    code = (code or "").strip().upper()
    return [d for d in due_list(conn, today, within_days=None) if d.code == code]


def due_list(conn: sqlite3.Connection, today: date, within_days: int | None = 7) -> list[Due]:
    """Tasks of equipment in use due within `within_days` (overdue included), soonest first. None = every task.

    A task never done has no due date, is overdue, and comes first.
    """
    rows = conn.execute(
        """
        SELECT t.id, t.title, t.interval_days, t.last_done, e.code, e.name
        FROM maintenance_task t JOIN equipment e ON e.id = t.equipment_id
        WHERE e.retired_on IS NULL
        """
    ).fetchall()
    result = []
    for row in rows:
        due_on = days = None
        if row["last_done"]:
            due_on = date.fromisoformat(row["last_done"]) + timedelta(days=row["interval_days"])
            days = (due_on - today).days
        if within_days is None or days is None or days <= within_days:
            result.append(Due(row["code"], row["name"], row["id"], row["title"], row["interval_days"], due_on, days))
    result.sort(key=lambda d: (d.due_on is not None, d.due_on or today, d.code, d.title))
    return result


# History and export


def history(conn: sqlite3.Connection, code: str, limit: int = 50) -> list[dict]:
    """Checks, maintenance, closed defects, times taken out by hand and retirements of one piece, newest first."""
    equipment = get_equipment(conn, code)
    events = []
    for row in conn.execute(
        "SELECT * FROM inspection WHERE equipment_id = ? ORDER BY performed_at DESC, id DESC LIMIT ?",
        (equipment["id"], limit),
    ):
        failed = [
            a["item_text"]
            for a in conn.execute(
                "SELECT item_text FROM inspection_answer WHERE inspection_id = ? AND answer = 'fail' ORDER BY position",
                (row["id"],),
            )
        ]
        events.append(
            {
                "when": row["performed_at"][:16],
                "order": (row["performed_at"][:10], row["performed_at"], 0),
                "type": "check",
                "who": row["inspector"],
                "summary": ("passed" if row["passed"] else "FAILED")
                + (f", defects: {'; '.join(failed)}" if failed else ""),
                "notes": row["notes"],
            }
        )
    for row in conn.execute(
        """
        SELECT r.*, t.title FROM maintenance_record r LEFT JOIN maintenance_task t ON t.id = r.task_id
        WHERE r.equipment_id = ? ORDER BY r.done_on DESC, r.id DESC LIMIT ?
        """,
        (equipment["id"], limit),
    ):
        summary = row["title"] or "repair"
        if row["returned_to_service"]:
            summary += ", returned to service"
        events.append(
            {
                "when": row["done_on"],
                "order": (row["done_on"], row["recorded_at"], 1),
                "type": "maintenance",
                "who": row["done_by"],
                "summary": summary,
                "notes": row["notes"],
            }
        )
    for row in conn.execute(
        "SELECT * FROM taken_out WHERE equipment_id = ? ORDER BY taken_out_at DESC, id DESC LIMIT ?",
        (equipment["id"], limit),
    ):
        events.append(
            {
                "when": row["taken_out_at"][:16],
                "order": (row["taken_out_at"][:10], row["taken_out_at"], 0),
                "type": "taken out of service",
                "who": row["taken_out_by"],
                "summary": row["reason"],
                "notes": "",
            }
        )
    for row in conn.execute(
        "SELECT * FROM defect WHERE equipment_id = ? AND closed_at IS NOT NULL"
        " ORDER BY closed_at DESC, id DESC LIMIT ?",
        (equipment["id"], limit),
    ):
        events.append(
            {
                "when": row["closed_at"][:16],
                "order": (row["closed_at"][:10], row["closed_at"], 1),
                "type": "defect closed",
                "who": row["closed_by"],
                "summary": row["item_text"],
                "notes": row["closing_notes"],
            }
        )
    newer = ""
    for row in conn.execute(
        "SELECT * FROM retirement WHERE equipment_id = ? ORDER BY id DESC LIMIT ?", (equipment["id"], limit)
    ):
        when = at = row["changed_at"]
        if len(when) == 10:
            # Retired before the time was recorded: last of that day, or right before it was reactivated.
            at = newer if newer[:10] == when else when + " 24"
        newer = when
        events.append(
            {
                "when": when[:16],
                "order": (when[:10], at, 2 if at == when else 1),
                "type": "equipment",
                "who": row["changed_by"],
                "summary": "retired" if row["retired"] else "reactivated",
                "notes": "",
            }
        )
    # Same day: in the order they were entered (same second: the repair after the check that found the fault).
    # A late entry for an earlier day stays on that day.
    events.sort(key=lambda e: e["order"], reverse=True)
    return events[:limit]


def _cell(value: object) -> object:
    # Spreadsheet apps run cells starting with these as formulas.
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def inspections_csv(conn: sqlite3.Connection, since: date, until: date) -> str:
    """One row per answered item between two dates (inclusive), for audits.

    A failed non-critical item also says whether its defect is open or closed now.
    """
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(
        ["performed_at", "code", "equipment", "inspector", "passed", "item", "critical", "answer", "notes"]
        + ["defect", "closed_at", "closed_by", "closing_notes", "checklist_version"]
    )
    rows = conn.execute(
        """
        SELECT i.performed_at, e.code, e.name, i.inspector, i.passed, a.item_text, a.critical, a.answer, i.notes,
            d.id, d.closed_at, d.closed_by, d.closing_notes, i.checklist_version
        FROM inspection i
        JOIN equipment e ON e.id = i.equipment_id
        JOIN inspection_answer a ON a.inspection_id = i.id
        LEFT JOIN (defect_report r JOIN defect d ON d.id = r.defect_id)
            ON r.inspection_id = i.id AND d.item_text = a.item_text AND a.answer = 'fail' AND a.critical = 0
        WHERE substr(i.performed_at, 1, 10) BETWEEN ? AND ?
        ORDER BY i.performed_at, e.code, a.position
        """,
        (since.isoformat(), until.isoformat()),
    )
    for row in rows:
        writer.writerow(
            [_cell(v) for v in (row[0], row[1], row[2], row[3], "yes" if row[4] else "no", row[5])]
            + ["yes" if row[6] else "no", row[7], _cell(row[8])]
            + ["" if row[9] is None else "closed" if row[10] else "open", row[10], _cell(row[11]), _cell(row[12])]
            + [row[13]]
        )
    return out.getvalue()
