import io
import shutil
import sqlite3
import tomllib
from datetime import datetime, timedelta

import pytest
from conftest import EXAMPLES, NOW, answers
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from equipment_log import accounts, store
from equipment_log.cli import main
from equipment_log.db import migrate, migrations, open_db
from equipment_log.web import COOKIE, create_app

PINS = {"S-104": "482915", "M-201": "730264", "A-001": "915538"}
ROLES = {"A-001": "admin", "M-201": "maintenance", "S-104": "inspector"}


class Clock:
    now = datetime(2026, 11, 23, 7, 30)

    def __call__(self):
        return self.now


@pytest.fixture(scope="session")
def site_db(tmp_path_factory):
    """One piece of equipment, one task and an account per role. Built once, because hashing a PIN is slow."""
    path = tmp_path_factory.mktemp("site") / "site.db"
    conn = open_db(path)
    with open(EXAMPLES / "checklists.toml", "rb") as fh:
        store.import_checklists(conn, tomllib.load(fh))
    store.add_equipment(conn, "FL-03", "Reach truck 3", "forklift", "Dock B", NOW)
    store.add_task(conn, "FL-03", "Monthly service", 30)
    for staff_id, role in ROLES.items():
        accounts.add_account(conn, staff_id, role, PINS[staff_id], NOW)
    conn.close()
    return path


@pytest.fixture
def site(site_db, tmp_path):
    return create_app(shutil.copy(site_db, tmp_path / "web.db"), clock=Clock())


def client_for(app, staff_id=None):
    client = TestClient(app, follow_redirects=False)
    if staff_id:
        r = client.post("/login", data={"staff_id": staff_id, "pin": PINS[staff_id]})
        assert r.status_code == 303 and r.headers["location"] == "/"
    return client


def failing_check(app):
    _, items = store.checklist_for(app.state.conn, "forklift")
    form = {f"item-{i['id']}": "ok" for i in items}
    form[f"item-{items[0]['id']}"] = "fail"
    return {**form, "notes": "brake pedal soft"}


# What each role may do


POSTS = {
    # route: (lowest role, form)
    "/equipment": ("admin", {"code": "LD-01", "name": "Ladder 1", "kind": "ladder"}),
    "/equipment/{code}/edit": ("admin", {"name": "Reach truck 3b", "kind": "forklift"}),
    "/equipment/{code}/retire": ("admin", {}),
    "/equipment/{code}/reactivate": ("admin", {}),
    "/equipment/{code}/check": ("inspector", None),
    "/equipment/{code}/out": ("inspector", {"reason": "Oil leak"}),
    "/equipment/{code}/return": ("maintenance", {"notes": "Bled brakes"}),
    "/equipment/{code}/defects/{defect_id}/close": ("maintenance", {"notes": "New horn"}),
    "/equipment/{code}/tasks": ("maintenance", {"title": "Annual exam", "interval_days": "365"}),
    "/checklists/{checklist_id}/items": ("admin", {"version": "1", "text": "Mirrors clean"}),
    "/checklists/{checklist_id}/items/{item_id}": ("admin", {"version": "1", "action": "down"}),
    "/tasks/{task_id}/done": ("maintenance", {"code": "FL-03"}),
}


def test_every_post_route_has_a_role_in_the_table(site):
    routes = {r.path for r in site.routes if isinstance(r, APIRoute) and "POST" in r.methods}
    assert routes == {*POSTS, "/login", "/logout"}


@pytest.mark.parametrize("staff_id", ROLES)
@pytest.mark.parametrize("route", POSTS)
def test_role_boundaries(site, route, staff_id):
    needed, form = POSTS[route]
    conn = site.state.conn
    if route.endswith("/return"):
        store.take_out_of_service(conn, "FL-03", "S-104", "Oil leak", NOW)
    if route.endswith("/reactivate"):
        store.retire_equipment(conn, "FL-03", "A-001", NOW)
    if route.endswith("/close"):
        store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Horn"]), "horn weak", NOW)
    client = client_for(site, staff_id)
    before = list(conn.iterdump())
    r = client.post(
        route.format(code="FL-03", task_id=1, defect_id=1, checklist_id=1, item_id=1), data=form or failing_check(site)
    )
    if accounts.allowed(ROLES[staff_id], needed):
        assert r.status_code == 303 and list(conn.iterdump()) != before
    else:
        assert r.status_code == 403 and f"needs the role {needed}" in r.text and "<h1>" in r.text
        assert list(conn.iterdump()) == before


def test_pages_show_only_what_the_role_can_do(site):
    conn = site.state.conn
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Horn"]), "horn weak", NOW)
    page = client_for(site, "S-104").get("/equipment/FL-03").text
    assert "S-104 (inspector)" in page and "Pre-use check" in page and "Take out of service" in page
    assert "Add a task" not in page and "Record it" not in page
    assert "horn weak" in page and "Close defect" not in page
    assert "Add equipment" not in client_for(site, "M-201").get("/equipment").text
    assert client_for(site, "M-201").get("/checklists").status_code == 403
    assert client_for(site, "M-201").get("/checklists/1").status_code == 403
    assert ">Checklists</a>" not in client_for(site, "M-201").get("/").text
    assert ">Checklists</a>" in client_for(site, "A-001").get("/checklists").text
    assert "Edit or retire" not in client_for(site, "M-201").get("/equipment/FL-03").text
    assert "Edit or retire" in client_for(site, "A-001").get("/equipment/FL-03").text
    page = client_for(site, "M-201").get("/equipment/FL-03").text
    assert "Add a task" in page and "Record it" in page and 'name="done_by"' not in page
    assert "Close defect" in page and 'name="closed_by"' not in page


def test_records_take_the_staff_id_from_the_session(site):
    conn = site.state.conn
    client_for(site, "S-104").post("/equipment/FL-03/check", data={**failing_check(site), "inspector": "M-201"})
    maintenance = client_for(site, "M-201")
    maintenance.post("/equipment/FL-03/return", data={"notes": "Bled brakes", "done_by": "S-104"})
    maintenance.post("/tasks/1/done", data={"code": "FL-03", "done_by": "S-104"})
    maintenance.post("/equipment/FL-03/out", data={"reason": "Oil leak", "taken_out_by": "S-104"})
    store.record_inspection(conn, "FL-03", "S-104", answers(conn, "FL-03", ["Horn"]), "horn weak", NOW)
    maintenance.post("/equipment/FL-03/defects/1/close", data={"notes": "New horn", "closed_by": "S-104"})
    admin = client_for(site, "A-001")
    admin.post("/equipment/FL-03/retire", data={"retired_by": "S-104"})
    admin.post("/equipment/FL-03/reactivate", data={"reactivated_by": "S-104"})
    assert {(e["type"], e["who"]) for e in store.history(conn, "FL-03")} == {
        ("check", "S-104"),
        ("maintenance", "M-201"),
        ("taken out of service", "M-201"),
        ("defect closed", "M-201"),
        ("equipment", "A-001"),
    }


# Getting in


def test_nothing_is_readable_or_writable_without_login(site):
    client = client_for(site)
    before = list(site.state.conn.iterdump())
    for route in site.routes:
        if not isinstance(route, APIRoute) or route.path in ("/login", "/logout"):
            continue
        for method in route.methods:
            r = client.request(
                method, route.path.format(code="FL-03", task_id=1, defect_id=1, checklist_id=1, item_id=1)
            )
            assert r.status_code == 303 and r.headers["location"].startswith("/login?"), route.path
            assert "FL-03" not in r.text
    assert list(site.state.conn.iterdump()) == before
    r = client.get("/equipment", headers={"HX-Request": "true"})
    assert r.status_code == 401 and r.headers["hx-redirect"] == "/login"
    assert client.get("/static/style.css").status_code == 200
    assert client.get("/login").status_code == 200


def test_login_returns_to_the_page_asked_for(site):
    client = client_for(site)
    login = client.get("/equipment/FL-03/check?a=1&b=2").headers["location"]
    page = client.get(login).text
    assert 'value="/equipment/FL-03/check?a=1&amp;b=2"' in page
    form = {"staff_id": "s-104", "pin": PINS["S-104"], "next": "/equipment/FL-03/check?a=1&b=2"}
    assert client.post("/login", data=form).headers["location"] == "/equipment/FL-03/check?a=1&b=2"


@pytest.mark.parametrize(
    "target", ["https://evil.example", "//evil.example", "/\\evil.example", "/\t/evil.example", ""]
)
def test_login_never_redirects_to_another_site(site, target):
    form = {"staff_id": "S-104", "pin": PINS["S-104"], "next": target}
    assert client_for(site).post("/login", data=form).headers["location"] == "/"


def test_cookie_flags(site):
    form = {"staff_id": "S-104", "pin": PINS["S-104"]}
    cookie = client_for(site).post("/login", data=form).headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Secure" not in cookie
    https = TestClient(site, base_url="https://testserver", follow_redirects=False)
    assert "Secure" in https.post("/login", data=form).headers["set-cookie"]


def test_five_wrong_pins_lock_the_account(site):
    client, clock = client_for(site), Clock()
    login = lambda pin, staff="S-104": client.post("/login", data={"staff_id": staff, "pin": pin})  # noqa: E731
    for _ in range(5):
        r = login("111112")
        assert r.status_code == 401 and accounts.REFUSED in r.text
    assert login(PINS["S-104"]).status_code == 401  # locked: the right PIN is refused with the same message
    assert login("111112", "S-999").text.replace("S-999", "S-104") == login("111112").text
    assert login(PINS["M-201"], "M-201").status_code == 303  # other accounts are not affected

    conn, later = site.state.conn, clock.now + timedelta(minutes=5)
    with pytest.raises(store.LogError):
        accounts.log_in(conn, "S-104", "111112", later)  # the lock is over, but one more wrong PIN locks again
    with pytest.raises(store.LogError):
        accounts.log_in(conn, "S-104", PINS["S-104"], later + timedelta(minutes=4))
    assert accounts.log_in(conn, "S-104", PINS["S-104"], later + timedelta(minutes=5))


def test_session_ends_after_12_hours_and_on_logout(site):
    conn = site.state.conn
    client = client_for(site, "S-104")
    token = client.cookies[COOKIE]
    assert client.get("/").headers["cache-control"] == "no-store"
    assert accounts.session_account(conn, token, NOW + timedelta(hours=11, minutes=59))
    for hours in (12, 13):
        assert not accounts.session_account(conn, token, NOW + timedelta(hours=hours))
    assert token not in "\n".join(conn.iterdump())  # only its hash is stored
    client.post("/logout")
    client.cookies.set(COOKIE, token)  # a kept copy of the cookie no longer works
    assert client.get("/").status_code == 303


def test_role_change_new_pin_and_disable_apply_to_open_sessions(site):
    conn = site.state.conn
    client = client_for(site, "M-201")
    accounts.update_account(conn, "M-201", role="inspector")
    assert client.post("/tasks/1/done", data={"code": "FL-03"}).status_code == 403
    accounts.update_account(conn, "M-201", pin="264730")
    assert client.get("/").status_code == 303
    client = client_for(site, "S-104")
    accounts.update_account(conn, "s-104", active=False)
    assert client.get("/").status_code == 303
    assert client.post("/login", data={"staff_id": "S-104", "pin": PINS["S-104"]}).status_code == 401
    accounts.update_account(conn, "S-104", active=True)
    assert client.get("/").status_code == 303  # the old session does not come back


# Accounts


def test_account_rules(conn):
    with pytest.raises(store.LogError, match="first account"):
        accounts.add_account(conn, "S-104", "inspector", "482915", NOW)
    for pin in ("12345", "1234567890123", "48291a", "٤٨٢٩١٥", "000000", "123456", "987654", ""):
        with pytest.raises(store.LogError, match="PIN"):
            accounts.add_account(conn, "A-001", "admin", pin, NOW)
    assert not accounts.login_required(conn)
    accounts.add_account(conn, "A-001", "admin", "915538", NOW)
    with pytest.raises(store.LogError, match="already exists"):
        accounts.add_account(conn, "a-001", "admin", "915538", NOW)
    for change in ({"role": "inspector"}, {"active": False}):
        with pytest.raises(store.LogError, match="last active admin"):
            accounts.update_account(conn, "A-001", **change)
    row = accounts.list_accounts(conn)[0]
    assert tuple(row) == ("A-001", "admin", 1)
    assert "915538" not in "\n".join(conn.iterdump())


def test_migration_keeps_the_data_of_a_0_1_0_database(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(migrations()[0][2] + "PRAGMA user_version = 1;")
    old.execute("INSERT INTO equipment (code, name, kind, created_at) VALUES ('FL-01', 'Truck', 'forklift', 'x')")
    old.commit()
    old.close()
    conn = open_db(path)
    assert store.get_equipment(conn, "FL-01")["name"] == "Truck"
    assert not accounts.login_required(conn) and migrate(conn) == []


def test_user_commands(tmp_path, capsys, monkeypatch):
    db = str(tmp_path / "cli.db")

    def run(*args, stdin=""):
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = main(["--db", db, *args])
        out = capsys.readouterr()
        return code, out.out + out.err

    run("init")
    assert run("user", "add", "S-104", "--role", "inspector", stdin="482915\n")[0] == 1
    assert run("user", "add", "A-001", "--role", "admin", stdin="915538\n") == (0, "A-001: admin account added\n")
    run("user", "add", "S-104", "--role", "inspector", stdin="482915\n")
    assert run("user", "set", "S-104")[0] == 1
    assert run("user", "set", "S-104", "--role", "maintenance", "--disable")[0] == 0
    assert run("user", "set", "S-104", "--pin", stdin="730264\n")[0] == 0
    assert run("user", "set", "S-999", "--enable") == (1, "equipment-log: No account S-999.\n")
    code, out = run("user", "list")
    assert [line.split() for line in out.splitlines()] == [
        ["A-001", "admin", "active"],
        ["S-104", "maintenance", "disabled"],
    ]
