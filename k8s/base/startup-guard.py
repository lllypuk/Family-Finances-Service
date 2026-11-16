#!/usr/bin/env python3
"""Reject missing/uninitialized SQLite before the application can migrate it.

Unlike sqlite-check's standalone snapshot reader, this reader must honor WAL.
The data PVC is mounted writable for SQLite's shared-memory locking, never for
setup or migration. No database, family or schema is created here.
"""

import importlib.util
import os
from pathlib import Path
import sqlite3
import stat
import sys


def check_database(path, checker):
    path = checker.checked_path(path)
    with checker.directory_fd(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
                raise ValueError("existing nonempty database required")
            # mode=ro honors committed WAL; immutable=1 would silently ignore it.
            connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
            try:
                connection.execute("PRAGMA query_only = ON")
                connection.execute("PRAGMA trusted_schema = OFF")
                connection.execute("BEGIN")
                for table, columns in checker.REQUIRED_COLUMNS.items():
                    actual = {row[1] for row in connection.execute(
                        f"PRAGMA table_info({checker.quote_identifier(table)})")}
                    if not columns <= actual:
                        raise ValueError("expected FFS schema required")
                versions = connection.execute("SELECT version, dirty FROM schema_migrations").fetchall()
                if (len(versions) != 1 or type(versions[0][0]) is not int
                        or versions[0][0] <= 0 or versions[0][1] != 0):
                    raise ValueError("clean schema version required")
                if connection.execute("SELECT COUNT(*) FROM families").fetchone()[0] != 1:
                    raise ValueError("exactly one restored family required")
                if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError("database check failed")
                after = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if (info.st_dev, info.st_ino) != (after.st_dev, after.st_ino):
                    raise ValueError("database changed during guard")
            finally:
                connection.close()
        finally:
            os.close(fd)


def main():
    try:
        spec = importlib.util.spec_from_file_location(
            "sqlite_check", Path("/app/backup/sqlite-check.py"))
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        check_database(os.environ["DATABASE_PATH"], checker)
    except Exception:
        # Import/config/SQLite failures all fail closed without leaking SQL or paths.
        print("SQLite startup guard refused database; restore is required", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
