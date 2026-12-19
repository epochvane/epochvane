import sqlite3
from contextlib import closing, suppress
from pathlib import Path

MASK = "[redacted]"
_SQLITE = b"SQLite format 3\x00"


def scrub_state(root: Path, secret: str) -> None:
    if not secret or not root.is_dir():
        return
    files = [path for path in root.rglob("*") if path.is_file() and not path.is_symlink()]
    databases = [path for path in files if _is_sqlite(path)]
    for database in databases:
        with suppress(sqlite3.Error, OSError):
            _scrub_database(database, secret)
    journals = {f"{database.name}{suffix}" for database in databases for suffix in ("-wal", "-shm")}
    for path in files:
        if path not in databases and path.name not in journals:
            with suppress(OSError):
                _scrub_file(path, secret)


def _is_sqlite(path: Path) -> bool:
    with suppress(OSError), path.open("rb") as file:
        return file.read(len(_SQLITE)) == _SQLITE
    return False


def _scrub_file(path: Path, secret: str) -> None:
    data = path.read_bytes()
    if secret.encode() in data:
        path.write_bytes(data.replace(secret.encode(), MASK.encode()))


def _scrub_database(path: Path, secret: str) -> None:
    with closing(sqlite3.connect(path)) as db:
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            for column in [row[1] for row in db.execute(f"PRAGMA table_info({_quote(table)})")]:
                name = _quote(column)
                db.execute(
                    f"UPDATE {_quote(table)} SET {name} = replace({name}, ?, ?) "
                    f"WHERE typeof({name}) = 'text' AND instr({name}, ?) > 0",
                    (secret, MASK, secret),
                )
        db.commit()
        db.execute("VACUUM")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'
