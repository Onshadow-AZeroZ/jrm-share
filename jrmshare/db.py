import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

MIGRATIONS = Path(__file__).parent / "migrations"
DATA = Path(os.environ.get("JRM_DATA", "/data"))
WORK = Path(os.environ.get("JRM_WORK", "/work"))


@contextmanager
def postgres(worker=False, autocommit=False):
    import psycopg
    from psycopg.rows import dict_row

    name = "JRM_WORKER_DATABASE" if worker else "JRM_DATABASE"
    dsn = os.environ.get(name)
    if not dsn:
        dsn = Path(os.environ[name + "_FILE"]).read_text().strip()
    with psycopg.connect(dsn, row_factory=dict_row, autocommit=autocommit, connect_timeout=5) as db:
        yield db


@contextmanager
def local():
    db = sqlite3.connect(DATA / "client.sqlite3", timeout=15, factory=SQLite)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        with db:
            yield db
    finally:
        db.close()


class SQLite(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        return super().execute(sql.replace("%s", "?"), parameters)


def migrate(side):
    if side == "client":
        DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
        with local() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS schema_version (name TEXT PRIMARY KEY)")
            for script in sorted((MIGRATIONS / side).glob("*.sql")):
                if db.execute("SELECT 1 FROM schema_version WHERE name=%s", (script.name,)).fetchone():
                    continue
                db.executescript("BEGIN IMMEDIATE;\n" + script.read_text() +
                                 f"\nINSERT INTO schema_version VALUES ('{script.name}');\nCOMMIT;")
    else:
        with postgres() as db:
            db.execute("SELECT pg_advisory_xact_lock(1908721300)")
            db.execute("CREATE TABLE IF NOT EXISTS schema_version (name text PRIMARY KEY)")
            for script in sorted((MIGRATIONS / side).glob("*.sql")):
                if not db.execute("SELECT 1 FROM schema_version WHERE name=%s", (script.name,)).fetchone():
                    db.execute(script.read_text())
                    db.execute("INSERT INTO schema_version VALUES (%s)", (script.name,))
            db.execute("""GRANT SELECT ON config, users, schema_version TO jrm_worker""")
            db.execute("""GRANT SELECT, UPDATE ON jobs TO jrm_worker""")
            db.execute("""GRANT SELECT, INSERT, UPDATE ON worker, attempts, usage, fairness TO jrm_worker""")
            db.execute("""GRANT USAGE, SELECT ON SEQUENCE fair_order TO jrm_worker""")
