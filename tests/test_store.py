import csv
import io
from datetime import date, datetime

import pytest
from conftest import NOW, answers

from equipment_log import store
from equipment_log.db import connect, migrate, migrations


def test_migrations_are_numbered_and_idempotent(conn):
    numbers = [n for n, _, _ in migrations()]
    assert numbers == sorted(set(numbers))
    assert migrate(conn) == []
    assert conn.execute("PRAGMA user_version").fetchone()[0] == numbers[-1]


def test_add_equipment_validates_code_and_duplicates(conn):
    with pytest.raises(store.LogError, match="already exists"):
        store.add_equipment(conn, "FL-03", "Another", "forklift", "", NOW)
    with pytest.raises(store.LogError, match="Code must be"):
        store.add_equipment(conn, "FL 03", "Space in code", "forklift", "", NOW)
    with pytest.raises(store.LogError, match="Name is required"):
        store.add_equipment(conn, "FL-04", " ", "forklift", "", NOW)


def test_passing_check(conn):
    result = store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03"), "", NOW)
    assert result["passed"] and not result["failed"] and not result["taken_out"]
    rows = store.list_equipment(conn, date(2026, 11, 23))
    assert next(r for r in rows if r["code"] == "FL-03")["checked_today"]
    assert not next(r for r in rows if r["code"] == "FL-03")["out_of_service"]


def test_non_critical_fail_passes_with_defect(conn):
    result = store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Horn"]), "horn weak", NOW)
    assert result["passed"] and result["failed"] == ["Horn works"] and not result["taken_out"]
    assert not store.get_equipment(conn, "FL-03")["out_of_service"]


def test_critical_fail_takes_equipment_out_of_service(conn):
    result = store.record_inspection(
        conn, "FL-03", "S-104", answers(conn, "FL-03", ["Brakes", "Horn"]), "brake pedal soft", NOW
    )
    assert not result["passed"] and result["taken_out"]
    equipment = store.get_equipment(conn, "FL-03")
    assert equipment["out_of_service"]
    assert equipment["out_of_service_reason"] == "Failed pre-use check: Brakes and parking brake hold"
    # A second failing check on equipment already out keeps the original reason and does not "take it out" again.
    again = store.record_inspection(conn, "FL-03", "S-105", answers(conn, "FL-03", ["Brakes"]), "still soft", NOW)
    assert again["taken_out"] is False
    assert store.get_equipment(conn, "FL-03")["out_of_service_since"] == "2026-11-23 07:30:00"


def test_check_needs_every_answer_and_notes_on_fail(conn):
    partial = answers(conn, "FL-03")
    partial.pop(next(iter(partial)))
    with pytest.raises(store.LogError, match="Missing: Brakes"):
        store.record_inspection(conn, "FL-03", "S-104", partial, "", NOW)
    with pytest.raises(store.LogError, match="notes"):
        store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Horn"]), "", NOW)
    with pytest.raises(store.LogError, match="Staff ID"):
        store.record_inspection(conn, "FL-03", "Jane Doe", answers(conn, "FL-03"), "", NOW)


def test_check_without_checklist(conn):
    store.add_equipment(conn, "WR-01", "Shrink wrapper", "wrapper", "", NOW)
    with pytest.raises(store.LogError, match="no checklist for kind 'wrapper'"):
        store.record_inspection(conn, "WR-01", "S-104", {}, "", NOW)


def test_return_to_service_needs_a_fix_record(conn):
    store.take_out_of_service(conn, "LD-01", "S-104", "Bent step", NOW)
    with pytest.raises(store.LogError, match="already out"):
        store.take_out_of_service(conn, "LD-01", "S-104", "again", NOW)
    with pytest.raises(store.LogError, match="What was fixed"):
        store.return_to_service(conn, "LD-01", "M-201", "", datetime(2026, 11, 24, 9, 0))
    store.return_to_service(conn, "LD-01", "M-201", "Replaced step 3", datetime(2026, 11, 24, 9, 0))
    assert not store.get_equipment(conn, "LD-01")["out_of_service"]
    events = store.history(conn, "LD-01")
    assert events[0]["summary"] == "repair, returned to service"
    # The reason and who took it out stay in the history after the return (#30).
    assert events[1] | {"order": None} == {
        "when": "2026-11-23 07:30", "order": None, "type": "taken out of service", "who": "S-104",
        "summary": "Bent step", "notes": "",
    }  # fmt: skip
    with pytest.raises(store.LogError, match="not out of service"):
        store.return_to_service(conn, "LD-01", "M-201", "x", datetime(2026, 11, 24, 9, 0))


def test_failed_check_is_one_history_line(conn):
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Brakes"]), "soft", NOW)
    assert [e["type"] for e in store.history(conn, "FL-03")] == ["check"]


def test_upgrade_keeps_the_reason_of_equipment_already_out(tmp_path):
    conn = connect(tmp_path / "old.db")
    for number, _, sql in migrations()[:2]:
        conn.executescript(f"{sql}\nPRAGMA user_version = {number};")
    for code, out, reason, since in [
        ("LD-02", 1, "Bent step 3", "2026-11-20 08:00:00"),
        ("FL-03", 1, "Failed pre-use check: Brakes", "2026-11-21 08:00:00"),
        ("SC-01", 0, "", None),
    ]:
        conn.execute(
            "INSERT INTO equipment (code, name, kind, out_of_service, out_of_service_reason, out_of_service_since,"
            " created_at) VALUES (?, 'x', 'x', ?, ?, ?, '2026-11-01 08:00:00')",
            (code, out, reason, since),
        )
    conn.commit()
    assert migrate(conn)[0] == "0003_taken_out.sql"
    store.return_to_service(conn, "LD-02", "M-201", "New step", NOW)
    assert [(e["when"], e["who"], e["summary"]) for e in store.history(conn, "LD-02")] == [
        ("2026-11-23", "M-201", "repair, returned to service"),
        ("2026-11-20 08:00", "", "Bent step 3"),
    ]
    assert store.history(conn, "FL-03") == store.history(conn, "SC-01") == []
    conn.close()


def test_defect_stays_open_until_maintenance_closes_it(conn):
    day = [datetime(2026, 11, 20 + n, 7, 30) for n in range(5)]
    horn = answers(conn, "FL-03", ["Horn"])
    # A critical fail is handled by the out-of-service rule, only the horn becomes a defect.
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Brakes", "Horn"]), "weak", day[0])
    store.record_inspection(conn, "FL-03", "S-105", horn, "weaker", day[1])
    store.record_inspection(conn, "FL-03", "S-106", answers(conn, "FL-03"), "", day[2])
    [defect] = store.open_defects(conn, day[3].date())
    assert (defect.code, defect.item, defect.days) == ("FL-03", "Horn works", 3)
    assert [(r["inspector"], r["notes"]) for r in defect.reports] == [("S-104", "weak"), ("S-105", "weaker")]

    with pytest.raises(store.LogError, match="What was done is required"):
        store.close_defect(conn, "FL-03", defect.id, "M-201", " ", day[3])
    with pytest.raises(store.LogError, match="LD-01 has no open defect"):
        store.close_defect(conn, "LD-01", defect.id, "M-201", "New horn", day[3])
    store.close_defect(conn, "fl-03", defect.id, "M-201", "New horn", day[3])
    with pytest.raises(store.LogError, match="closed already"):
        store.close_defect(conn, "FL-03", defect.id, "M-202", "Again", day[3])
    assert store.open_defects(conn, day[3].date()) == []
    event = store.history(conn, "FL-03")[0]
    assert (event["type"], event["summary"], event["who"], event["notes"]) == (
        "defect closed", "Horn works", "M-201", "New horn",
    )  # fmt: skip

    # The same item failing again after that is a new defect.
    store.record_inspection(conn, "FL-03", "S-104", horn, "quiet again", day[4])
    [again] = store.open_defects(conn, day[4].date())
    assert again.id != defect.id and again.days == 0 and len(again.reports) == 1

    rows = list(csv.DictReader(io.StringIO(store.inspections_csv(conn, day[0].date(), day[4].date()))))
    assert len(rows) == 4 * 10
    assert [
        (r["performed_at"][:10], r["defect"], r["closed_at"], r["closed_by"], r["closing_notes"])
        for r in rows
        if r["defect"]
    ] == [
        ("2026-11-20", "closed", "2026-11-23 07:30:00", "M-201", "New horn"),
        ("2026-11-21", "closed", "2026-11-23 07:30:00", "M-201", "New horn"),
        ("2026-11-24", "open", "", "", ""),
    ]


def test_same_item_text_twice_is_one_defect(conn):
    store.import_checklists(conn, {"checklists": {"ladder": {"title": "L", "items": ["Label", "Label"]}}})
    store.record_inspection(conn, "LD-01", "S-104", answers(conn, "LD-01", ["Label"]), "gone", NOW)
    [defect] = store.open_defects(conn, NOW.date())
    assert len(defect.reports) == 1
    assert store.inspections_csv(conn, NOW.date(), NOW.date()).count(",open,") == 2


def test_upgrade_opens_the_defects_of_the_last_check(tmp_path):
    conn = connect(tmp_path / "old.db")
    for number, _, sql in migrations()[:3]:
        conn.executescript(f"{sql}\nPRAGMA user_version = {number};")
    conn.executescript("""
        INSERT INTO equipment (id, code, name, kind, created_at) VALUES
            (1, 'FL-03', 'x', 'x', '2026-11-01'), (2, 'LD-01', 'x', 'x', '2026-11-01');
        INSERT INTO inspection (id, equipment_id, inspector, performed_at, passed, notes) VALUES
            (1, 1, 'S-104', '2026-11-20 07:30:00', 1, 'lamp out'), (2, 1, 'S-105', '2026-11-21 07:30:00', 0, 'horn'),
            (3, 2, 'S-104', '2026-11-20 07:30:00', 1, 'label'), (4, 2, 'S-104', '2026-11-21 07:30:00', 1, ''),
            (5, 1, 'S-106', '2026-11-19 07:30:00', 1, 'horn'), (6, 1, 'S-107', '2026-11-18 07:30:00', 1, ''),
            (7, 1, 'S-108', '2026-11-17 07:30:00', 1, 'horn, fixed on the 18th');
        INSERT INTO inspection_answer (inspection_id, item_text, critical, answer, position) VALUES
            (7, 'Horn', 0, 'fail', 2), (6, 'Horn', 0, 'ok', 2), (5, 'Horn', 0, 'fail', 2), (1, 'Horn', 0, 'fail', 2),
            (1, 'Lights', 0, 'fail', 1), (2, 'Lights', 0, 'ok', 1), (2, 'Horn', 0, 'fail', 2),
            (2, 'Brakes', 1, 'fail', 3), (3, 'Label', 0, 'fail', 1), (4, 'Label', 0, 'ok', 1);
    """)
    migrate(conn)
    [defect] = store.open_defects(conn, NOW.date())
    assert (defect.code, defect.item, [r["inspector"] for r in defect.reports]) == (
        "FL-03", "Horn", ["S-106", "S-104", "S-105"],
    )  # fmt: skip
    assert defect.days == 4
    conn.close()


def test_due_list_and_late_entries(conn):
    today = date(2026, 11, 23)
    annual = store.add_task(conn, "FL-03", "Thorough examination", 365, "2025-11-20")
    monthly = store.add_task(conn, "LD-01", "Monthly ladder inspection", 30, "2026-11-10")
    never = store.add_task(conn, "LD-01", "Replace feet", 365)
    due = store.due_list(conn, today, within_days=7)
    assert [(d.task_id, d.days) for d in due] == [(never, None), (annual, -3)]
    assert due[0].never_done and due[0].due_on is None and due[0].overdue
    assert due[1].overdue and not due[1].never_done
    # A never-done task stays overdue and first however far ahead we look.
    later = store.due_list(conn, date(2027, 6, 1), within_days=0)
    assert later[0].task_id == never and later[0].overdue
    assert [d.task_id for d in store.due_list(conn, today, within_days=30)][-1] == monthly

    store.complete_task(conn, annual, "2026-11-23", "M-201", "passed", NOW)
    store.complete_task(conn, annual, "2026-11-01", "M-202", "late paper record", NOW)
    task = next(d for d in store.tasks_for(conn, "FL-03", today) if d.task_id == annual)
    assert task.due_on == date(2027, 11, 23)  # the late entry did not move it back


def test_task_validation(conn):
    with pytest.raises(store.LogError, match="whole number"):
        store.add_task(conn, "FL-03", "Service", "monthly")
    with pytest.raises(store.LogError, match="between 1 and 3660"):
        store.add_task(conn, "FL-03", "Service", 0)
    with pytest.raises(store.LogError, match="date like"):
        store.add_task(conn, "FL-03", "Service", 30, "23/11/2026")
    with pytest.raises(store.LogError, match="Last done cannot be in the future"):
        store.add_task(conn, "FL-03", "Service", 30, "2026-11-24", today=NOW.date())
    store.add_task(conn, "FL-03", "Service", 30, "2026-11-23", today=NOW.date())
    with pytest.raises(store.LogError, match="No maintenance task"):
        store.complete_task(conn, 999, "2026-11-23", "M-201", "", NOW)


def test_import_checklists_replaces_items_and_keeps_history(conn):
    store.record_inspection(conn, "LD-01", "S-104", answers(conn, "LD-01"), "", NOW)
    store.import_checklists(conn, {"checklists": {"ladder": {"title": "Ladder v2", "items": ["Only item"]}}})
    title, items = store.checklist_for(conn, "ladder")
    assert title == "Ladder v2" and [i["text"] for i in items] == ["Only item"]
    csv_text = store.inspections_csv(conn, date(2026, 11, 23), date(2026, 11, 23))
    assert "Rails and steps" in csv_text  # old answers keep their own text


@pytest.mark.parametrize(
    "data, message",
    [
        ({}, "no \\[checklists"),
        ({"checklists": {"x": {"title": "X", "items": []}}}, "non-empty list"),
        ({"checklists": {"x": {"items": ["a"]}}}, "title is required"),
        ({"checklists": {"x": {"title": "X", "items": [{"text": "a", "critical": "yes"}]}}}, "true or false"),
        ({"checklists": {"x": {"title": "X", "items": [3]}}}, "must be a string"),
    ],
)
def test_import_checklists_errors(conn, data, message):
    with pytest.raises(store.LogError, match=message):
        store.import_checklists(conn, data)


def test_csv_export_guards_formulas(conn):
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Horn"]), "=HYPERLINK(1)", NOW)
    store.record_inspection(conn, "LD-01", "S-104", answers(conn, "LD-01"), "", datetime(2026, 11, 25, 6, 0))
    body = store.inspections_csv(conn, date(2026, 11, 23), date(2026, 11, 23))
    lines = body.splitlines()
    assert lines[0].startswith("performed_at,code")
    assert len(lines) == 1 + 10  # ten forklift items, the ladder check is outside the range
    assert "'=HYPERLINK(1)" in body


def test_edit_equipment_keeps_the_code(conn):
    store.edit_equipment(conn, "fl-03", " Reach truck 3b ", "Ladder", "")
    e = store.get_equipment(conn, "FL-03")
    assert (e["code"], e["name"], e["kind"], e["location"]) == ("FL-03", "Reach truck 3b", "ladder", "")
    with pytest.raises(store.LogError, match="Name is required"):
        store.edit_equipment(conn, "FL-03", " ", "forklift", "")


def test_retired_equipment_leaves_the_lists_and_keeps_its_records(conn):
    today = NOW.date()
    task = store.add_task(conn, "FL-03", "Service", 90)
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Brakes", "Horn"]), "soft, weak", NOW)
    [defect] = store.open_defects(conn, today)
    before = store.history(conn, "FL-03")
    with pytest.raises(store.LogError, match="Staff ID"):
        store.retire_equipment(conn, "FL-03", "", NOW)
    store.retire_equipment(conn, "fl-03", "A-001", NOW)

    assert [e["code"] for e in store.list_equipment(conn, today)] == ["LD-01"]
    assert [e["code"] for e in store.list_equipment(conn, today, "reach", retired=True)] == ["FL-03"]
    assert store.list_equipment(conn, today, "ladder", retired=True) == []
    assert store.due_list(conn, today, None) == store.open_defects(conn, today) == []
    retired, *rest = store.history(conn, "FL-03")
    assert rest == before
    assert (retired["when"], retired["summary"], retired["who"]) == ("2026-11-23 07:30", "retired", "A-001")
    assert "FL-03" in store.inspections_csv(conn, today, today)
    with pytest.raises(store.LogError, match="already exists and is retired"):
        store.add_equipment(conn, "FL-03", "Another", "forklift", "", NOW)

    for change in (
        lambda: store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03"), "", NOW),
        lambda: store.take_out_of_service(conn, "FL-03", "S-104", "x", NOW),
        lambda: store.return_to_service(conn, "FL-03", "M-201", "x", NOW),
        lambda: store.close_defect(conn, "FL-03", defect.id, "M-201", "x", NOW),
        lambda: store.add_task(conn, "FL-03", "Another", 30),
        lambda: store.complete_task(conn, task, today, "M-201", "", NOW),
        lambda: store.edit_equipment(conn, "FL-03", "x", "x", ""),
        lambda: store.retire_equipment(conn, "FL-03", "A-001", NOW),
    ):
        with pytest.raises(store.LogError, match="FL-03 is retired. Reactivate it first."):
            change()

    # Back as it was: still out of service, with its task and its open defect.
    with pytest.raises(store.LogError, match="Staff ID"):
        store.reactivate_equipment(conn, "FL-03", "", NOW)
    store.reactivate_equipment(conn, "FL-03", "A-002", NOW)
    assert [(e["summary"], e["who"]) for e in store.history(conn, "FL-03")[:2]] == [
        ("reactivated", "A-002"), ("retired", "A-001"),
    ]  # fmt: skip
    assert store.get_equipment(conn, "FL-03")["out_of_service"]
    assert len(store.due_list(conn, today, None)) == len(store.open_defects(conn, today)) == 1
    with pytest.raises(store.LogError, match="not retired"):
        store.reactivate_equipment(conn, "FL-03", "A-001", NOW)


def test_upgrade_puts_retired_equipment_in_the_history(tmp_path):
    conn = connect(tmp_path / "old.db")
    for number, _, sql in migrations()[:5]:
        conn.executescript(f"{sql}\nPRAGMA user_version = {number};")
    conn.executescript("""
        INSERT INTO equipment (id, code, name, kind, created_at, retired_on) VALUES
            (1, 'FL-03', 'x', 'x', '2026-11-01', '2026-11-20'), (2, 'LD-01', 'x', 'x', '2026-11-01', NULL);
        INSERT INTO inspection (equipment_id, inspector, performed_at, passed)
            VALUES (1, 'S-104', '2026-11-20 07:30:00', 1);
    """)
    migrate(conn)
    store.reactivate_equipment(conn, "FL-03", "A-001", NOW)
    assert [(e["when"], e["summary"], e["who"]) for e in store.history(conn, "FL-03")] == [
        ("2026-11-23 07:30", "reactivated", "A-001"),
        ("2026-11-20", "retired", ""),
        ("2026-11-20 07:30", "passed", "S-104"),
    ]
    assert store.history(conn, "LD-01") == []
    conn.close()


def test_codes_are_case_insensitive(conn):
    with pytest.raises(store.LogError, match="FL-03 already exists"):
        store.add_equipment(conn, "fl-03", "Same truck", "forklift", "", NOW)
    assert store.get_equipment(conn, " fl-03 ")["code"] == "FL-03"


def test_repair_needs_a_new_check_and_history_order(conn):
    today = date(2026, 11, 23)
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Brakes"]), "soft", NOW)
    assert next(r for r in store.list_equipment(conn, today) if r["code"] == "FL-03")["checked_today"]
    store.return_to_service(conn, "FL-03", "M-201", "Bled brakes", datetime(2026, 11, 23, 9, 15))
    row = next(r for r in store.list_equipment(conn, today) if r["code"] == "FL-03")
    assert not row["checked_today"]  # the 07:30 check was before the repair
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03"), "", datetime(2026, 11, 23, 9, 20))
    assert next(r for r in store.list_equipment(conn, today) if r["code"] == "FL-03")["checked_today"]
    kinds = [e["type"] + ":" + e["summary"][:6] for e in store.history(conn, "FL-03")]
    assert kinds == ["check:passed", "maintenance:repair", "check:FAILED"]


def test_done_on_cannot_be_in_the_future(conn):
    task = store.add_task(conn, "FL-03", "Service", 90)
    with pytest.raises(store.LogError, match="future"):
        store.complete_task(conn, task, "2026-11-24", "M-201", "", NOW)


def test_task_titles_are_unique_per_equipment(conn):
    store.add_task(conn, "FL-03", "Thorough examination", 365)
    with pytest.raises(store.LogError, match="already has a task"):
        store.add_task(conn, "fl-03", "  thorough EXAMINATION ", 365)
    store.add_task(conn, "LD-01", "Thorough examination", 365)  # other equipment is fine


def test_find_task_by_title(conn):
    task = store.add_task(conn, "FL-03", "Thorough examination", 365)
    assert store.find_task(conn, "fl-03", " thorough examination") == task
    with pytest.raises(store.LogError, match="FL-03 has no task 'Load test'. Tasks: Thorough examination"):
        store.find_task(conn, "FL-03", "Load test")
    # Databases from before titles were unique can still hold two with the same title.
    with conn:
        conn.execute("INSERT INTO maintenance_task (equipment_id, title, interval_days) SELECT equipment_id, title, 30"
                     " FROM maintenance_task WHERE id = ?", (task,))  # fmt: skip
    with pytest.raises(store.LogError, match="2 tasks called"):
        store.find_task(conn, "FL-03", "Thorough examination")


def test_checklist_editor_makes_a_version_per_change(conn):
    def state():
        _, items = store.checklist_for(conn, "ladder")
        return items[0]["version"], [(i["text"][:5], i["critical"]) for i in items]

    [ladder] = [c["id"] for c in store.list_checklists(conn) if c["kind"] == "ladder"]
    first = [("Rails", 1), ("Feet ", 1), ("Handr", 1), ("Steps", 0), ("Label", 0)]
    assert state() == (1, first)
    ids = [i["id"] for i in store.checklist_for(conn, "ladder")[1]]
    store.change_checklist_item(conn, ladder, 1, ids[4], "up")
    store.change_checklist_item(conn, ladder, 2, ids[4], "critical")
    assert store.change_checklist_item(conn, ladder, 3, ids[1], "retire").startswith("Feet")
    store.change_checklist_item(conn, ladder, 4, ids[0], "down")
    store.add_checklist_item(conn, ladder, 5, " Spreader locks ", True)
    edited = [("Handr", 1), ("Rails", 1), ("Label", 1), ("Steps", 0), ("Sprea", 1)]
    assert state() == (6, edited)

    # Refused, and the version stays.
    forklift = store.checklist_for(conn, "forklift")[1][0]["id"]
    for version, item, action, message in [
        (5, ids[0], "up", "has changed since"),
        ("", ids[0], "up", "has changed since"),
        (6, ids[2], "up", "cannot move"),
        (6, ids[0], "critical", "already critical"),
        (6, ids[1], "up", "not on this checklist"),
        (6, forklift, "up", "not on this checklist"),
        (6, ids[0], "delete", "Unknown action"),
    ]:
        with pytest.raises(store.LogError, match=message):
            store.change_checklist_item(conn, ladder, version, item, action)
    for text, message in [(" ", "Item is required"), ("spreader LOCKS", "already on this checklist")]:
        with pytest.raises(store.LogError, match=message):
            store.add_checklist_item(conn, ladder, 6, text, False)
    with pytest.raises(store.LogError, match="No checklist 99"):
        store.add_checklist_item(conn, 99, 1, "x", False)
    assert state() == (6, edited)

    store.record_inspection(conn, "LD-01", "S-104", answers(conn, "LD-01"), "", NOW, version=6)
    rows = store.inspections_csv(conn, NOW.date(), NOW.date()).splitlines()
    assert rows[0].endswith(",checklist_version") and len(rows) == 6 and all(r.endswith(",6") for r in rows[1:])


def test_last_checklist_item_cannot_be_retired(conn):
    store.import_checklists(conn, {"checklists": {"cart": {"title": "Cart", "items": ["Wheels"]}}})
    [item] = store.checklist_for(conn, "cart")[1]
    cart = next(c["id"] for c in store.list_checklists(conn) if c["kind"] == "cart")
    with pytest.raises(store.LogError, match="at least one item"):
        store.change_checklist_item(conn, cart, 1, item["id"], "retire")


def test_import_makes_a_new_version_only_when_items_differ(conn):
    def load(title, *items):
        store.import_checklists(conn, {"checklists": {"cart": {"title": title, "items": list(items)}}})
        title, rows = store.checklist_for(conn, "cart")
        return title, rows[0]["version"], [r["id"] for r in rows]

    first = load("Cart", "Wheels", "Brake")
    assert first[:2] == ("Cart", 1)
    assert load("Cart check", "Wheels", "Brake") == ("Cart check", 1, first[2])  # the open check forms stay valid
    assert load("Cart", "Brake", "Wheels")[1] == 2
    assert load("Cart", {"text": "Brake", "critical": True}, "Wheels")[1] == 3
    assert load("Cart", "Brake")[1] == 4


def test_upgrade_gives_checklists_version_1_and_old_checks_none(tmp_path):
    conn = connect(tmp_path / "old.db")
    for number, _, sql in migrations()[:6]:
        conn.executescript(f"{sql}\nPRAGMA user_version = {number};")
    conn.executescript("""
        INSERT INTO equipment (id, code, name, kind, created_at) VALUES (1, 'FL-03', 'x', 'x', '2026-11-01');
        INSERT INTO checklist (id, kind, title) VALUES (1, 'x', 'X');
        INSERT INTO checklist_item (checklist_id, position, text) VALUES (1, 1, 'Horn');
        INSERT INTO inspection (id, equipment_id, inspector, performed_at, passed)
            VALUES (1, 1, 'S-104', '2026-11-22 07:30:00', 1);
        INSERT INTO inspection_answer (inspection_id, item_text, critical, answer, position)
            VALUES (1, 'Horn', 0, 'ok', 1);
    """)
    migrate(conn)
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03"), "", NOW)
    rows = store.inspections_csv(conn, date(2026, 11, 22), NOW.date()).splitlines()
    assert [r.rpartition(",")[2] for r in rows] == ["checklist_version", "", "1"]
    conn.close()


def test_import_never_gives_an_old_item_id_to_another_item(conn):
    """A check form can be open, without a version if it is from an older release, while the items are replaced."""

    def load(kind, *items):
        store.import_checklists(conn, {"checklists": {kind: {"title": kind, "items": list(items)}}})
        return {i["id"]: "ok" for i in store.checklist_for(conn, kind)[1]}

    store.add_equipment(conn, "CT-01", "Cart 1", "cart", "", NOW)
    old_form = load("cart", "Horn works", "Brakes hold")
    assert not old_form.keys() & load("cart", "Brakes hold", "Horn works").keys()
    assert not old_form.keys() & load("trolley", "Wheels").keys()
    with pytest.raises(store.LogError, match="Answer every item"):
        store.record_inspection(conn, "CT-01", "S-104", old_form, "", NOW)


def test_refused_edit_writes_nothing(conn):
    """Other requests read through the same connection, so they would see a version that is rolled back later."""
    ladder = store.checklist_for(conn, "ladder")[1]
    checklist = next(c["id"] for c in store.list_checklists(conn) if c["kind"] == "ladder")
    before = conn.total_changes
    with pytest.raises(store.LogError, match="cannot move"):
        store.change_checklist_item(conn, checklist, 1, ladder[0]["id"], "up")
    with pytest.raises(store.LogError, match="already on"):
        store.add_checklist_item(conn, checklist, 1, ladder[0]["text"], False)
    assert conn.total_changes == before


def test_retired_without_a_time_and_reactivated_on_the_same_day(conn):
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03"), "", NOW)
    with conn:  # as migration 0006 copies it
        conn.execute("UPDATE equipment SET retired_on = '2026-11-23' WHERE code = 'FL-03'")
        conn.execute("INSERT INTO retirement (equipment_id, changed_at, changed_by, retired)"
                     " SELECT id, retired_on, '', 1 FROM equipment WHERE code = 'FL-03'")  # fmt: skip
    store.reactivate_equipment(conn, "FL-03", "A-001", datetime(2026, 11, 23, 15, 0))
    store.record_inspection(conn, "FL-03", "S-105", answers(conn, "FL-03"), "", datetime(2026, 11, 23, 16, 0))
    assert [e["summary"] for e in store.history(conn, "FL-03")] == ["passed", "reactivated", "retired", "passed"]
