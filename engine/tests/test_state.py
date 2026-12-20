import sqlite3

from epochvane.runtimes import scrub_state

TOKEN = "epv_per-run-token-0123456789"


def test_scrubs_the_token_from_files_and_databases(tmp_path):
    (tmp_path / "log").mkdir()
    log = tmp_path / "log" / "run.log"
    log.write_text(f"config apiKey={TOKEN}\n")
    database = tmp_path / "opencode.db"
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute('CREATE TABLE "part" (id TEXT, data TEXT, size INTEGER)')
        db.execute("INSERT INTO part VALUES ('p1', ?, 1)", (f'{{"output": "{TOKEN}"}}',))
        db.execute("INSERT INTO part VALUES ('p2', 'unrelated', 2)")
    untouched = tmp_path / "notes.txt"
    untouched.write_text("nothing secret")

    scrub_state(tmp_path, TOKEN)

    assert log.read_text() == "config apiKey=[redacted]\n"
    assert untouched.read_text() == "nothing secret"
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert TOKEN.encode() not in path.read_bytes(), path
    with sqlite3.connect(database) as db:
        rows = db.execute("SELECT id, data FROM part ORDER BY id").fetchall()
    assert rows == [("p1", '{"output": "[redacted]"}'), ("p2", "unrelated")]


def test_missing_state_is_ignored(tmp_path):
    scrub_state(tmp_path / "absent", TOKEN)
