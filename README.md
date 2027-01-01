# equipment-log

[![CI](https://github.com/akincenk/equipment-log/actions/workflows/ci.yml/badge.svg)](https://github.com/akincenk/equipment-log/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/akincenk/equipment-log/badge)](https://scorecard.dev/viewer/?uri=github.com/akincenk/equipment-log)

A small web app for the equipment a team shares: forklifts, pallet jacks, ladders, handheld scanners. Staff do a pre-use check on a phone before they use a piece of equipment, maintenance tasks come due on a schedule, and anything that fails a critical check is flagged out of service until someone records the repair.

## Who it is for

Supervisors and maintenance leads in small warehouses, stockrooms, workshops and stores. A common way to track this is a paper checklist on a clipboard next to the charger and a spreadsheet of service dates, which makes it hard to answer three questions at the start of a shift: what is out of service and why, what maintenance is overdue, and what has not been checked today. The start page of equipment-log answers those three and lists the smaller defects that are still open.

## What it does

- **Pre-use checks** from a checklist per kind of equipment (forklift, ladder, ...). Every item is answered OK, Fail or Not applicable, with a staff ID.
- **Checklist editor** for admins: add, reorder and retire items and mark them critical. Every change gives the checklist a new version number, and every check is saved with the version it was answered with (the last column of the export). A check form that was open while the checklist changed is refused and has to be answered again.
- **Critical items.** A failed critical item (brakes, forks, ladder rails) takes the equipment out of service at once. A failed non-critical item (horn, label) is saved as a defect and the check still passes.
- **Open defects.** A defect stays on the start page until maintenance closes it with a note, also when a later check passes that item. A later check that fails it again is added to the same defect. Defects open for more than 7 days are highlighted (`serve --defect-days` changes that).
- **Out of service until fixed.** Equipment goes back in service only with a maintenance record that says what was fixed and by whom. After that it needs a new pre-use check before it counts as checked today.
- **Edit and retire equipment.** Name, kind and location can be changed; the code cannot, because it is painted on the equipment. Retired equipment is hidden from the start page, the equipment list and `due`, takes no new records, keeps its history and stays in the export. It can be reactivated. Nothing is deleted.
- **Scheduled maintenance** with a fixed interval in days (monthly ladder inspection, annual thorough examination). A late paper record for an older date never moves the next due date backwards. A task with no record yet is shown first as "never done" and counts as overdue.
- **History** per piece of equipment (checks, maintenance, closed defects, who took it out of service by hand and why, and who retired or reactivated it), and a **CSV export** of every answered item for audits (cells that a spreadsheet would run as formulas are prefixed with `'`). Rows of a failed non-critical item say whether the defect is open or closed, when, by whom and with what note (empty for fails that were already gone when the database was upgraded to this version). Rows are chosen by the date of the check, so use `--since` to include defects reported more than 30 days ago.
- A command line for setup and for a cron job: `equipment-log due` exits with code 2 when something is overdue.

- **Login with a staff ID and a PIN**, and three roles (see [Accounts](#accounts)). Checks and repairs are recorded under the ID that is logged in.

Staff are identified by a short staff ID such as `S-104`, not by name. By default the app only listens on 127.0.0.1.

The checklists in `examples/checklists.toml` are samples written for this project. They are not a regulator's form. Check your own local rules and the manufacturer's manual for what your checks and examinations must cover.

## Stack

- Python 3.11+, [FastAPI](https://fastapi.tiangolo.com/) with server-rendered [Jinja2](https://jinja.palletsprojects.com/) templates
- [htmx](https://htmx.org/) 2.0.11 for the live search and for recording a task without a page reload (vendored in `src/equipment_log/static/`, 0BSD licence; the file matches the npm package integrity hash)
- SQLite through the standard library `sqlite3`, with numbered SQL migrations in `src/equipment_log/migrations/` tracked by `PRAGMA user_version`
- pytest (store, web and CLI tests), ruff, GitHub Actions

## Run it

```sh
git clone https://github.com/akincenk/equipment-log.git
cd equipment-log
python3 -m venv .venv && . .venv/bin/activate
pip install -e .

equipment-log --db site.db init
equipment-log --db site.db checklists examples/checklists.toml
equipment-log --db site.db add FL-03 "Reach truck 3" forklift --location "Dock B"
equipment-log --db site.db task FL-03 "Thorough examination" --every 365 --last-done 2026-06-15
equipment-log --db site.db serve
```

Then open http://127.0.0.1:8000. `--db` can also be set with `EQUIPMENT_LOG_DB`. Every command except `init` refuses a database file that does not exist, so a cron job with a wrong path fails instead of reporting nothing due.

For a fuller made-up site with 14 pieces of equipment and their maintenance plan:

```sh
sh examples/demo-warehouse.sh demo.db
equipment-log --db demo.db due --days 14
equipment-log --db demo.db serve
```

### Commands

| Command | What it does |
| --- | --- |
| `init` | create the database or apply new migrations |
| `checklists FILE.toml` | load or replace checklists |
| `add CODE NAME KIND [--location]` | add equipment (codes are stored in upper case) |
| `task CODE TITLE --every DAYS [--last-done DATE]` | add a scheduled maintenance task (titles are unique per equipment) |
| `done CODE TITLE --by STAFF [--on DATE] [--notes]` | record that a task was done (title as `due` lists it; same rules as the web form) |
| `due [--days 7]` | list tasks due soon; exit code 2 if anything is overdue |
| `export [--since] [--until] [-o FILE]` | pre-use checks as CSV (default: last 30 days) |
| `user add STAFF --role ROLE` | add an account (asks for the PIN) |
| `user set STAFF [--role] [--pin] [--disable \| --enable]` | change an account |
| `user list` | list accounts |
| `serve [--host] [--port] [--defect-days 7]` | run the web app (default 127.0.0.1:8000) |

### Accounts

A new database has no accounts and no login: anyone who can open the app can use it, and staff IDs are typed into the forms. Adding the first account, which must be an admin, turns the login on for everyone, also when the app is already running:

```sh
equipment-log --db site.db user add A-001 --role admin
equipment-log --db site.db user add S-104 --role inspector
equipment-log --db site.db user add M-201 --role maintenance
```

| Role | Can do |
| --- | --- |
| `inspector` | see everything, save pre-use checks, take equipment out of service |
| `maintenance` | the same, plus record and add tasks, close defects and return equipment to service |
| `admin` | the same, plus add, edit, retire and reactivate equipment, and edit checklists |

The command asks for the PIN (6 to 12 digits) without showing it. In a script it reads the PIN from standard input. After five wrong PINs in a row an account is locked for 5 minutes; `user set STAFF --pin` sets a new PIN and lifts the lock. A login lasts 12 hours. The command line itself does not ask for a login: whoever can write the database file can change everything in it.

### Checklist file

```toml
[checklists.ladder]
title = "Ladder / rolling stair check"
items = [
  { text = "Rails and steps: no cracks, bends or loose rivets", critical = true },
  "Label with load rating readable",
]
```

Loading a file again replaces the items of each kind in it, including changes made in the web app, and makes a new version only when the items really differ. New kinds are added with a file; the web app edits existing ones. Past checks keep the item text they were answered with.

## Security notes

- Without accounts there is no login, so add an admin account before you use `--host` with another address. `serve` prints a warning if you do not.
- The app speaks plain HTTP. On a network, put a reverse proxy with HTTPS in front of it, or PINs and session cookies can be read on the way. The cookie is marked Secure when the request came in over HTTPS.
- PINs are stored as scrypt hashes with a salt each, and sessions as SHA-256 hashes. A PIN is still short: someone with a copy of the database file can find it by trying all of them, so protect the file and its backups.
- Cross-site form posts are refused (Origin / Sec-Fetch-Site check), templates escape all output, and every SQL statement uses parameters.

## Tests

```sh
pip install -e '.[dev]'
ruff check . && ruff format --check . && pytest -q
```

## Similar projects

- [Atlas CMMS](https://github.com/Grashjs/cmms) is a full maintenance management system (work orders, purchase orders, users, mobile app) built with Java and React. equipment-log is much smaller: one process, one SQLite file, focused on pre-use checks and the out-of-service rule.
- [Snipe-IT](https://github.com/grokability/snipe-it) and [Shelf](https://github.com/Shelf-nu/shelf.nu) track IT assets and who has them, not pre-use inspections.

## Licence

MIT, see [LICENSE](LICENSE).
