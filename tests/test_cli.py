from conftest import EXAMPLES

from equipment_log.cli import main


def test_cli_flow(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    assert main(["--db", db, "init"]) == 0
    assert "applied 0001_initial.sql" in capsys.readouterr().out
    assert main(["--db", db, "init"]) == 0
    assert "already up to date" in capsys.readouterr().out
    assert main(["--db", db, "checklists", str(EXAMPLES / "checklists.toml")]) == 0
    assert "forklift: 10 items" in capsys.readouterr().out
    assert main(["--db", db, "add", "FL-03", "Reach truck 3", "forklift"]) == 0
    assert main(["--db", db, "task", "FL-03", "Annual exam", "--every", "365", "--last-done", "2025-11-20"]) == 0
    capsys.readouterr()
    assert main(["--db", db, "due", "--today", "2026-11-23"]) == 2
    assert "overdue 3 d" in capsys.readouterr().out
    assert main(["--db", db, "due", "--today", "2026-11-01", "--days", "7"]) == 0
    assert "nothing due" in capsys.readouterr().out
    assert main(["--db", db, "task", "FL-03", "Load test", "--every", "365"]) == 0
    capsys.readouterr()
    assert main(["--db", db, "due", "--today", "2026-11-01", "--days", "7"]) == 2
    assert capsys.readouterr().out.splitlines() == ["never done  overdue        FL-03      Load test"]
    out = tmp_path / "checks.csv"
    assert main(["--db", db, "export", "-o", str(out)]) == 0
    assert out.read_text().startswith("performed_at")


def test_export_rejects_reversed_dates_without_writing(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    assert main(["--db", db, "init"]) == 0
    capsys.readouterr()

    args = ["--db", db, "export", "--since", "2026-12-05", "--until", "2026-12-01"]
    out = tmp_path / "checks.csv"
    out.write_text("existing report\n", encoding="utf-8")
    for destination in ([], ["-o", str(out)]):
        assert main([*args, *destination]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "--since is after --until" in captured.err
    assert out.read_text(encoding="utf-8") == "existing report\n"


def test_export_allows_the_same_start_and_end_date(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    assert main(["--db", db, "init"]) == 0
    capsys.readouterr()

    assert main(["--db", db, "export", "--since", "2026-12-05", "--until", "2026-12-05"]) == 0
    assert capsys.readouterr().out.startswith("performed_at")


def test_cli_errors(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    assert main(["--db", db, "init"]) == 0
    assert main(["--db", db, "add", "FL 03", "x", "forklift"]) == 1
    assert "Code must be" in capsys.readouterr().err
    bad = tmp_path / "bad.toml"
    bad.write_text("[checklists.x\n")
    assert main(["--db", db, "checklists", str(bad)]) == 1
    assert "bad.toml" in capsys.readouterr().err
    assert main(["--db", db, "checklists", str(tmp_path / "missing.toml")]) == 1


def test_missing_database_is_refused(tmp_path, capsys):
    db = tmp_path / "typo.db"
    for argv in (["due"], ["export"], ["add", "FL-03", "Reach truck 3", "forklift"], ["serve"]):
        assert main(["--db", str(db), *argv]) == 1
        assert "run 'equipment-log --db" in capsys.readouterr().err
    assert not db.exists()


def test_done_records_a_task(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    main(["--db", db, "init"])
    main(["--db", db, "add", "FL-04", "Reach truck 4", "forklift"])
    main(["--db", db, "task", "FL-04", "Thorough examination", "--every", "365"])
    capsys.readouterr()
    argv = ["--db", db, "done", "fl-04", "thorough examination", "--on", "2026-11-02", "--by", "M-201"]
    assert main([*argv, "--notes", "Paper record"]) == 0
    assert capsys.readouterr().out == "FL-04: Thorough examination done on 2026-11-02, next due 2027-11-02\n"
    # A late paper record for an older date does not move the due date back.
    assert main([*argv[:-4], "--on", "2026-10-01", "--by", "M-202"]) == 0
    assert "next due 2027-11-02" in capsys.readouterr().out
    assert main(["--db", db, "due", "--today", "2026-11-23"]) == 0
    assert main([*argv[:-4], "--on", "2999-01-01", "--by", "M-201"]) == 1
    assert "cannot be in the future" in capsys.readouterr().err
    assert main([*argv[:-4], "--by", "Jane Doe"]) == 1
    assert "Staff ID" in capsys.readouterr().err
    assert main(["--db", db, "done", "FL-04", "Load test", "--by", "M-201"]) == 1
    assert "has no task 'Load test'" in capsys.readouterr().err
