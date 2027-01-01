"""FastAPI app: server-rendered pages, HTMX for the small in-page updates."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import accounts, store
from .db import open_db

HERE = Path(__file__).parent
COOKIE = "equipment_log_session"
# A path on this site: "//host", "/\\host" and control characters could send the browser somewhere else.
LOCAL_PATH = re.compile(r"/(?![/\\])[^\x00-\x20\\]*")


def _need(role: str):
    """Route dependency: with login on, refuse accounts below this role."""

    def check(request: Request) -> None:
        user = request.state.user
        if user and not accounts.allowed(user["role"], role):
            raise HTTPException(403, f"Your role ({user['role']}) cannot do this. It needs the role {role}.")

    return Depends(check)


def _staff(request: Request, form, field: str) -> str:
    """Who did it: the logged-in account, or the form field while the app has no accounts."""
    return request.state.user["staff_id"] if request.state.user else form.get(field, "")


def _same_origin(request: Request) -> bool:
    """Reject cross-site form posts (CSRF). Clients that send neither header, like curl, are allowed."""
    origin = request.headers.get("origin")
    if origin:
        return urlsplit(origin).netloc == request.headers.get("host")
    site = request.headers.get("sec-fetch-site")
    if site:
        return site in ("same-origin", "none")
    return True


def create_app(db_path: str | Path, clock: Callable[[], datetime] = datetime.now, defect_days: int = 7) -> FastAPI:
    """Defects open for more than `defect_days` days are highlighted."""
    app = FastAPI(title="equipment-log", docs_url=None, redoc_url=None, openapi_url=None)
    conn = open_db(db_path)
    templates = Jinja2Templates(directory=HERE / "templates")
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def today() -> date:
        return clock().date()

    def page(request: Request, name: str, status_code: int = 200, **context) -> HTMLResponse:
        context.setdefault("message", request.query_params.get("msg", ""))
        context.setdefault("error", "")
        user = request.state.user
        context["user"] = user
        context["defect_days"] = defect_days
        context["can"] = lambda role: user is None or accounts.allowed(user["role"], role)
        return templates.TemplateResponse(request, name, context, status_code=status_code)

    def back(path: str, message: str, anchor: str = "") -> RedirectResponse:
        return RedirectResponse(f"{path}?msg={quote(message)}" + (f"#{anchor}" if anchor else ""), status_code=303)

    @app.middleware("http")
    async def csrf_guard(request: Request, call_next):
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
        # Everything except the login page and static files needs a session, so a new route is closed by default.
        request.state.user = None
        path = request.url.path
        if not path.startswith("/static/") and accounts.login_required(conn):
            request.state.user = accounts.session_account(conn, request.cookies.get(COOKIE, ""), clock())
            if request.state.user is None and path != "/login":
                return _to_login(request)
        response = await call_next(request)
        if request.state.user:
            # Shared phones: keep pages out of the cache. Safari may still show the last page after Back on plain HTTP.
            response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    def _to_login(request: Request) -> Response:
        if request.headers.get("hx-request"):
            return Response(status_code=401, headers={"HX-Redirect": "/login"})
        if request.method != "GET":
            return back("/login", "You were not logged in, so nothing was saved. Log in and enter it again.")
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(target, safe='')}", status_code=303)

    @app.exception_handler(HTTPException)
    def refused(request: Request, exc: HTTPException) -> HTMLResponse:
        return page(request, "base.html", exc.status_code, error=exc.detail)

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/"):
        if request.state.user or not accounts.login_required(conn):
            return RedirectResponse("/", status_code=303)
        return page(request, "login.html", next=next, staff_id="")

    # async on purpose: logins run one at a time, so parallel guesses cannot get past the lockout count.
    @app.post("/login")
    async def login(request: Request):
        form = await request.form()
        staff_id, target = str(form.get("staff_id", "")), str(form.get("next", ""))
        try:
            token = accounts.log_in(conn, staff_id, str(form.get("pin", "")), clock())
        except store.LogError as exc:
            return page(request, "login.html", 401, next=target, staff_id=staff_id, error=str(exc))
        response = RedirectResponse(target if LOCAL_PATH.fullmatch(target) else "/", status_code=303)
        response.set_cookie(
            COOKIE,
            token,
            max_age=int(accounts.SESSION.total_seconds()),
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
        return response

    @app.post("/logout")
    async def logout(request: Request):
        accounts.log_out(conn, request.cookies.get(COOKIE, ""))
        response = back("/login", "Logged out.")
        response.delete_cookie(COOKIE)
        return response

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        day = today()
        equipment = store.list_equipment(conn, day)
        return page(
            request,
            "dashboard.html",
            out=[e for e in equipment if e["out_of_service"]],
            unchecked=[e for e in equipment if not e["out_of_service"] and not e["checked_today"]],
            due=store.due_list(conn, day, within_days=14),
            defects=store.open_defects(conn, day),
            today=day,
        )

    @app.get("/equipment", response_class=HTMLResponse)
    def equipment_list(request: Request, q: str = "", retired: bool = False):
        rows = store.list_equipment(conn, today(), q, retired)
        name = "_equipment_rows.html" if request.headers.get("hx-request") else "equipment.html"
        return page(request, name, rows=rows, q=q, retired=retired)

    @app.post("/equipment", dependencies=[_need("admin")])
    async def equipment_add(request: Request):
        form = await request.form()
        try:
            store.add_equipment(
                conn,
                form.get("code", ""),
                form.get("name", ""),
                form.get("kind", ""),
                form.get("location", ""),
                clock(),
            )
        except store.LogError as exc:
            rows = store.list_equipment(conn, today())
            return page(request, "equipment.html", 400, rows=rows, q="", error=str(exc), form=form)
        code = form.get("code", "").strip().upper()
        return back(f"/equipment/{quote(code)}", f"Added {code}.")

    def detail(request: Request, code: str, status_code: int = 200, error: str = "") -> HTMLResponse:
        equipment = store.get_equipment(conn, code)
        _, items = store.checklist_for(conn, equipment["kind"])
        return page(
            request,
            "detail.html",
            status_code,
            e=equipment,
            tasks=store.tasks_for(conn, code, today()),
            defects=[d for d in store.open_defects(conn, today()) if d.code == equipment["code"]],
            events=store.history(conn, code),
            has_checklist=bool(items),
            today=today(),
            error=error,
        )

    @app.get("/equipment/{code}", response_class=HTMLResponse)
    def equipment_detail(request: Request, code: str):
        try:
            return detail(request, code)
        except store.LogError as exc:
            return PlainTextResponse(str(exc), status_code=404)

    @app.post("/equipment/{code}/edit", dependencies=[_need("admin")])
    async def equipment_edit(request: Request, code: str):
        form = await request.form()
        try:
            store.edit_equipment(conn, code, form.get("name", ""), form.get("kind", ""), form.get("location", ""))
        except store.LogError as exc:
            return _form_error(request, code, exc)
        return back(f"/equipment/{quote(code)}", "Changes saved.")

    @app.post("/equipment/{code}/retire", dependencies=[_need("admin")])
    async def equipment_retire(request: Request, code: str):
        form = await request.form()
        try:
            store.retire_equipment(conn, code, _staff(request, form, "retired_by"), clock())
        except store.LogError as exc:
            return _form_error(request, code, exc)
        return back(f"/equipment/{quote(code)}", f"{code} is retired.")

    @app.post("/equipment/{code}/reactivate", dependencies=[_need("admin")])
    async def equipment_reactivate(request: Request, code: str):
        form = await request.form()
        try:
            store.reactivate_equipment(conn, code, _staff(request, form, "reactivated_by"), clock())
        except store.LogError as exc:
            return _form_error(request, code, exc)
        return back(f"/equipment/{quote(code)}", f"{code} is in use again.")

    @app.get("/equipment/{code}/check", response_class=HTMLResponse)
    def check_form(request: Request, code: str):
        try:
            equipment = store.get_equipment(conn, code)
        except store.LogError as exc:
            return PlainTextResponse(str(exc), status_code=404)
        title, items = store.checklist_for(conn, equipment["kind"])
        return page(request, "check.html", e=equipment, title=title, items=items, answers={}, form={})

    @app.post("/equipment/{code}/check")
    async def check_save(request: Request, code: str):
        form = await request.form()
        try:
            equipment = store.get_equipment(conn, code)
        except store.LogError as exc:
            return PlainTextResponse(str(exc), status_code=404)
        answers = {}
        for key, value in form.items():
            if key.startswith("item-") and key[5:].isdigit():
                answers[int(key[5:])] = value
        try:
            result = store.record_inspection(
                conn,
                code,
                _staff(request, form, "inspector"),
                answers,
                form.get("notes", ""),
                clock(),
                form.get("version"),
            )
        except store.LogError as exc:
            title, items = store.checklist_for(conn, equipment["kind"])
            if items and form.get("version") not in (None, str(items[0]["version"])):
                answers = {}  # an item can have another text or meaning now
            return page(
                request, "check.html", 400, e=equipment, title=title, items=items, answers=answers, form=form,
                error=str(exc),
            )  # fmt: skip
        if result["taken_out"]:
            message = f"Check saved. {code} is now OUT OF SERVICE: do not use it."
        elif not result["passed"]:
            message = "Check saved. Critical items failed; it was already out of service."
        elif result["failed"]:
            message = "Check passed with defects. They stay on the open defects list until maintenance closes them."
        else:
            message = "Check passed."
        return back(f"/equipment/{quote(code)}", message)

    @app.post("/equipment/{code}/out")
    async def out_of_service(request: Request, code: str):
        form = await request.form()
        try:
            store.take_out_of_service(
                conn, code, _staff(request, form, "taken_out_by"), form.get("reason", ""), clock()
            )
        except store.LogError as exc:
            return _form_error(request, code, exc)
        return back(f"/equipment/{quote(code)}", f"{code} taken out of service.")

    @app.post("/equipment/{code}/return", dependencies=[_need("maintenance")])
    async def back_in_service(request: Request, code: str):
        form = await request.form()
        try:
            store.return_to_service(conn, code, _staff(request, form, "done_by"), form.get("notes", ""), clock())
        except store.LogError as exc:
            return _form_error(request, code, exc)
        return back(f"/equipment/{quote(code)}", f"{code} is back in service.")

    @app.post("/equipment/{code}/defects/{defect_id}/close", dependencies=[_need("maintenance")])
    async def defect_close(request: Request, code: str, defect_id: int):
        form = await request.form()
        try:
            store.close_defect(
                conn, code, defect_id, _staff(request, form, "closed_by"), form.get("notes", ""), clock()
            )
        except store.LogError as exc:
            return _form_error(request, code, exc)
        return back(f"/equipment/{quote(code)}", "Defect closed.")

    @app.post("/equipment/{code}/tasks", dependencies=[_need("maintenance")])
    async def task_add(request: Request, code: str):
        form = await request.form()
        try:
            store.add_task(
                conn,
                code,
                form.get("title", ""),
                form.get("interval_days", ""),
                form.get("last_done", ""),
                today(),
            )
        except store.LogError as exc:
            return _form_error(request, code, exc)
        return back(f"/equipment/{quote(code)}", "Task added.")

    @app.post("/tasks/{task_id}/done", dependencies=[_need("maintenance")])
    async def task_done(request: Request, task_id: int):
        form = await request.form()
        code = form.get("code", "")
        try:
            store.complete_task(
                conn,
                task_id,
                form.get("done_on", "") or today(),
                _staff(request, form, "done_by"),
                form.get("notes", ""),
                clock(),
            )
        except store.LogError as exc:
            if not request.headers.get("hx-request"):
                return _form_error(request, code, exc)
            error = str(exc)
        else:
            if not request.headers.get("hx-request"):
                return back(f"/equipment/{quote(code)}", "Task recorded.")
            error = ""
        # htmx does not swap 4xx responses by default, so the row comes back with 200 and the message inside it.
        task = next((t for t in store.tasks_for(conn, code, today()) if t.task_id == task_id), None)
        if task is None:
            # For example retired while this page was open: reload it, or the button would seem to do nothing.
            return PlainTextResponse("No such task for this equipment.", 404, headers={"HX-Refresh": "true"})
        return page(request, "_task_row.html", t=task, code=code, today=today(), error=error)

    def checklist_page(request: Request, checklist_id: int, status_code: int = 200, **context) -> Response:
        try:
            checklist = store.get_checklist(conn, checklist_id)
        except store.LogError as exc:
            return PlainTextResponse(str(exc), status_code=404)
        _, items = store.checklist_for(conn, checklist["kind"])
        return page(request, "checklist.html", status_code, c=checklist, items=items, **context)

    @app.get("/checklists", response_class=HTMLResponse, dependencies=[_need("admin")])
    def checklist_list(request: Request):
        return page(request, "checklists.html", rows=store.list_checklists(conn))

    @app.get("/checklists/{checklist_id}", response_class=HTMLResponse, dependencies=[_need("admin")])
    def checklist_detail(request: Request, checklist_id: int):
        return checklist_page(request, checklist_id)

    @app.post("/checklists/{checklist_id}/items", dependencies=[_need("admin")])
    async def checklist_item_add(request: Request, checklist_id: int):
        form = await request.form()
        try:
            item_id = store.add_checklist_item(
                conn, checklist_id, form.get("version", ""), form.get("text", ""), bool(form.get("critical"))
            )
        except store.LogError as exc:
            return checklist_page(request, checklist_id, 400, error=str(exc), form=form)
        return back(f"/checklists/{checklist_id}", "Item added.", f"item-{item_id}")

    @app.post("/checklists/{checklist_id}/items/{item_id}", dependencies=[_need("admin")])
    async def checklist_item_change(request: Request, checklist_id: int, item_id: int):
        form = await request.form()
        action = form.get("action", "")
        try:
            text = store.change_checklist_item(conn, checklist_id, form.get("version", ""), item_id, action)
        except store.LogError as exc:
            return checklist_page(request, checklist_id, 400, error=str(exc))
        if action == "retire":
            return back(f"/checklists/{checklist_id}", f"Retired: {text}")
        return back(f"/checklists/{checklist_id}", f"Changed: {text}", f"item-{item_id}")

    def _form_error(request: Request, code: str, exc: Exception) -> Response:
        try:
            return detail(request, code, 400, error=str(exc))
        except store.LogError:
            return PlainTextResponse(str(exc), status_code=404)

    @app.get("/export.csv")
    def export(since: str = "", until: str = ""):
        day = today()
        try:
            start = store.parse_day(since, "since") if since else day - timedelta(days=30)
            end = store.parse_day(until, "until") if until else day
        except store.LogError as exc:
            return PlainTextResponse(str(exc), status_code=400)
        body = store.inspections_csv(conn, start, end)
        name = f"inspections-{start}-{end}.csv"
        return Response(body, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})

    app.state.conn = conn
    return app
