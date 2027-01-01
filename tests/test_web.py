import re
from datetime import datetime, timedelta

import pytest
from conftest import EXAMPLES, answers
from fastapi.testclient import TestClient

from equipment_log import store
from equipment_log.web import create_app

NOW = datetime(2026, 11, 23, 7, 30)


@pytest.fixture
def client(tmp_path):
    import tomllib

    app = create_app(tmp_path / "web.db", clock=lambda: NOW)
    with open(EXAMPLES / "checklists.toml", "rb") as fh:
        store.import_checklists(app.state.conn, tomllib.load(fh))
    with TestClient(app) as client:
        yield client


def add(client, code="FL-03", kind="forklift"):
    return client.post("/equipment", data={"code": code, "name": "Reach truck 3", "kind": kind, "location": "Dock B"})


def test_add_equipment_and_dashboard(client):
    r = add(client)
    assert r.status_code == 200 and "Added FL-03." in r.text
    r = client.get("/")
    assert "Check FL-03" in r.text and "Nothing is out of service." in r.text


def test_add_equipment_error_keeps_form(client):
    add(client)
    r = add(client)
    assert r.status_code == 400 and "already exists" in r.text and 'value="Reach truck 3"' in r.text


def test_search_returns_rows_only_for_htmx(client):
    add(client)
    add(client, "LD-01", "ladder")
    r = client.get("/equipment", params={"q": "ladder"}, headers={"HX-Request": "true"})
    assert "<html" not in r.text and "LD-01" in r.text and "FL-03" not in r.text


def test_failed_critical_check_flags_and_return_to_service(client):
    add(client)
    conn = client.app.state.conn
    _, items = store.checklist_for(conn, "forklift")
    form = {f"item-{i['id']}": "ok" for i in items}
    form[f"item-{items[0]['id']}"] = "fail"
    form.update(inspector="S-104", notes="brake pedal soft")
    r = client.post("/equipment/FL-03/check", data=form)
    assert "OUT OF SERVICE: do not use it" in r.text
    assert "Failed pre-use check: Brakes" in client.get("/").text

    r = client.post("/equipment/FL-03/return", data={"done_by": "M-201", "notes": ""})
    assert r.status_code == 400 and "What was fixed is required" in r.text
    r = client.post("/equipment/FL-03/return", data={"done_by": "M-201", "notes": "Bled brakes"})
    assert "back in service" in r.text
    assert r.text.index("returned to service") < r.text.index("check: FAILED")  # same second: repair listed first
    assert "Check FL-03" in client.get("/").text  # needs a new pre-use check after the repair


def test_open_defects_on_the_start_page(client):
    add(client)
    conn = client.app.state.conn
    assert "No open defects." in client.get("/").text
    checked = NOW - timedelta(days=7)
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Horn"]), "<b>weak</b>", checked)
    page = client.get("/").text
    assert "Open defects (1)" in page and "(7 d) by S-104: &lt;b&gt;weak" in page and "overdue" not in page
    checked -= timedelta(days=1)
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Horn", "Lights"]), "dim", checked)
    page = client.get("/").text
    assert "Open defects (2)" in page and page.count('class="overdue"') == 2 and "Reported 2 times" in page

    r = client.post("/equipment/FL-03/defects/1/close", data={"closed_by": "M-201", "notes": ""})
    assert r.status_code == 400 and "What was done is required" in r.text
    r = client.post("/equipment/FL-03/defects/1/close", data={"closed_by": "M-201", "notes": "New horn"})
    assert "Defect closed." in r.text and "defect closed: Horn works" in r.text
    assert "Open defects (1)" in client.get("/").text


def test_edit_retire_and_reactivate(client):
    add(client)
    r = client.post("/equipment/FL-03/edit", data={"name": "Reach truck 3b", "kind": "forklift", "location": "Dock C"})
    assert "Changes saved." in r.text and "FL-03 Reach truck 3b" in r.text and "forklift, Dock C" in r.text
    r = client.post("/equipment/FL-03/edit", data={"name": "", "kind": "forklift"})
    assert r.status_code == 400 and "Name is required" in r.text

    client.post("/equipment/FL-03/tasks", data={"title": "Service", "interval_days": "30"})
    r = client.post("/equipment/FL-03/retire")
    assert r.status_code == 400 and "Staff ID must be" in r.text
    r = client.post("/equipment/FL-03/retire", data={"retired_by": "A-001"})
    assert "<td>equipment: retired</td><td>A-001</td>" in r.text
    assert "Retired on 2026-11-23" in r.text and "Pre-use check" not in r.text and "Take out of" not in r.text
    assert "FL-03" not in client.get("/").text and "/equipment/FL-03" not in client.get("/equipment").text
    assert "This equipment is retired." in client.get("/equipment/FL-03/check").text
    page = client.get("/equipment?retired=1").text
    assert "retired 2026-11-23" in page and 'hx-get="/equipment?retired=1"' in page and "Add equipment" not in page
    r = client.post("/equipment/FL-03/out", data={"taken_out_by": "S-104", "reason": "Oil leak"})
    assert r.status_code == 400 and "Reactivate it first" in r.text

    r = client.post("/tasks/1/done", data={"code": "FL-03", "done_by": "M-201"}, headers={"HX-Request": "true"})
    assert r.status_code == 404 and r.headers["HX-Refresh"] == "true"

    assert "In service." in client.post("/equipment/FL-03/reactivate", data={"reactivated_by": "A-001"}).text
    assert "Check FL-03" in client.get("/").text


def test_check_form_errors_keep_answers(client):
    add(client)
    conn = client.app.state.conn
    _, items = store.checklist_for(conn, "forklift")
    form = {f"item-{items[0]['id']}": "na", "inspector": "S-104"}
    r = client.post("/equipment/FL-03/check", data=form)
    assert r.status_code == 400 and "Answer every item" in r.text
    assert 'value="na" required checked' in r.text


def test_task_done_htmx_returns_row(client):
    add(client)
    r = client.post("/equipment/FL-03/tasks", data={"title": "Annual exam", "interval_days": "365", "last_done": ""})
    assert "Task added." in r.text
    assert 'class="overdue"' in r.text and "never done" in r.text
    page = client.get("/").text
    assert "never done" in page and "Annual exam" in page
    task = store.tasks_for(client.app.state.conn, "FL-03", NOW.date())[0]
    r = client.post(
        f"/tasks/{task.task_id}/done",
        data={"code": "FL-03", "done_on": "2026-11-23", "done_by": "M-201", "notes": ""},
        headers={"HX-Request": "true"},
    )
    assert r.text.lstrip().startswith(f'<tr id="task-{task.task_id}"') and "2027-11-23" in r.text
    r = client.post(
        f"/tasks/{task.task_id}/done", data={"code": "FL-03", "done_by": "bad id!"}, headers={"HX-Request": "true"}
    )
    assert r.status_code == 200 and 'role="alert">Staff ID' in r.text and r.text.lstrip().startswith("<tr")


def test_cross_site_post_is_refused(client):
    r = client.post("/equipment", data={"code": "X-1"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/equipment", data={"code": "X-1"}, headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403


def test_output_is_escaped(client):
    client.post("/equipment", data={"code": "SC-1", "name": "<script>alert(1)</script>", "kind": "scanner"})
    r = client.get("/equipment/SC-1")
    assert "<script>alert(1)</script>" not in r.text and "&lt;script&gt;" in r.text


def test_unknown_equipment_and_export(client):
    assert client.get("/equipment/NOPE").status_code == 404
    r = client.get("/export.csv", params={"since": "2026-11-01"})
    assert r.headers["content-type"].startswith("text/csv") and r.text.startswith("performed_at")
    assert client.get("/export.csv", params={"since": "yesterday"}).status_code == 400


def test_out_by_hand_needs_a_staff_id_and_stays_in_history(client):
    add(client)
    assert 'name="taken_out_by"' in client.get("/equipment/FL-03").text
    r = client.post("/equipment/FL-03/out", data={"reason": "Oil leak"})
    assert r.status_code == 400 and "Staff ID" in r.text and "In service." in r.text
    client.post("/equipment/FL-03/out", data={"taken_out_by": "S-104", "reason": "Oil leak"})
    r = client.post("/equipment/FL-03/return", data={"done_by": "M-201", "notes": "New seal"})
    assert "<td>taken out of service: Oil leak</td><td>S-104</td>" in r.text


def test_new_task_refuses_a_future_last_done(client):
    add(client)
    task = {"title": "Service", "interval_days": "30", "last_done": "2026-11-24"}
    r = client.post("/equipment/FL-03/tasks", data=task)
    assert r.status_code == 400 and "Last done cannot be in the future." in r.text
    assert "Task added." in client.post("/equipment/FL-03/tasks", data={**task, "last_done": "2026-11-23"}).text


def test_stacked_rows_name_their_columns(client):
    """On a phone these tables have no header row, so each cell carries its column name."""
    add(client)
    client.post("/equipment/FL-03/tasks", data={"title": "Service", "interval_days": "30"})
    page = client.get("/equipment").text
    assert 'class="stacked"' in page and 'data-label="Status">in service' in page
    page = client.get("/equipment/FL-03").text
    assert 'class="stacked"' in page and 'data-label="Due">never done' in page


def test_stacked_tables_keep_their_roles_and_the_done_button_its_focus(client):
    """display: block can hide a table from screen readers; htmx restores the focus by id after it swaps the row."""
    add(client)
    client.post("/equipment/FL-03/tasks", data={"title": "Service", "interval_days": "30"})
    done = {"code": "FL-03", "done_by": "M-201"}
    row = client.post("/tasks/1/done", data=done, headers={"HX-Request": "true"}).text
    stacked = (
        client.get("/equipment/FL-03").text.partition('<table class="stacked" role="table">')[2].partition("</table>")
    )
    pages = [client.get("/equipment").text, client.get("/equipment?q=nothing").text, row, stacked[0]]
    for page in pages:
        for tag, role in {
            "thead": "rowgroup",
            "tbody": "rowgroup",
            "tr": "row",
            "th": "columnheader",
            "td": "cell",
        }.items():
            tags = re.findall(rf"<{tag}\b[^>]*>", page)
            assert all(f'role="{role}"' in t for t in tags), tags
    assert all('<button id="done-1">' in page for page in (row, stacked[0]))


def test_checklist_editor_and_a_check_form_opened_before_the_change(client):
    add(client)
    conn = client.app.state.conn
    forklift = next(c["id"] for c in store.list_checklists(conn) if c["kind"] == "forklift")
    url = f"/checklists/{forklift}"
    assert f'<a href="{url}">Forklift pre-use check</a>' in client.get("/checklists").text
    _, items = store.checklist_for(conn, "forklift")
    horn = next(i["id"] for i in items if i["text"] == "Horn works")
    check = {f"item-{i['id']}": "ok" for i in items} | {"inspector": "S-104", "notes": "typed already", "version": "1"}

    r = client.post(f"{url}/items/{horn}", data={"version": "1", "action": "critical"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith(f"#item-{horn}")
    assert "version 2" in client.get(url).text and "Horn works <strong>(critical)</strong>" in client.get(url).text

    r = client.post("/equipment/FL-03/check", data=check)
    assert r.status_code == 400 and "The checklist has changed" in r.text
    assert 'name="version" value="2"' in r.text and "typed already" in r.text and " checked>" not in r.text
    assert "Check passed." in client.post("/equipment/FL-03/check", data={**check, "version": "2"}).text

    r = client.post(f"{url}/items", data={"version": "1", "text": "<b>Mirrors</b>", "critical": "1"})
    assert r.status_code == 400 and "&lt;b&gt;Mirrors" in r.text and 'value="1" checked' in r.text
    r = client.post(f"{url}/items", data={"version": "2", "text": "<b>Mirrors</b>"})
    assert "Item added." in r.text and "version 3" in r.text and "<b>Mirrors" not in r.text
    r = client.post(f"{url}/items/{horn}", data={"version": "3", "action": "retire"})
    assert "Retired: Horn works" in r.text and f'id="item-{horn}"' not in r.text
    assert client.get("/checklists/99").status_code == 404
    assert client.post("/checklists/99/items", data={"version": "1", "text": "x"}).status_code == 404
