#!/usr/bin/env python3
"""Inspect/compare standalone FFS snapshots, or restore into a NEW isolated directory.

Usage: sqlite-check.py inspect SNAPSHOT
       sqlite-check.py compare SNAPSHOT OTHER_SNAPSHOT
       sqlite-check.py restore SNAPSHOT NEW_DIRECTORY

Paths must be absolute, without symlinks or traversal. Snapshots must have no
SQLite sidecars; this tool deliberately never opens a live WAL database. Restore
creates NEW_DIRECTORY (0700) and budget.db (0600), verifies it, and never replaces
anything. The caller must provide isolated scratch storage without a live data
mount. Reports contain only table names, counts, hashes and schema metadata.
"""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys


class SnapshotError(Exception):
    """An unsafe path, invalid snapshot, or logical mismatch."""


# Stable core shared by released schemas; newer/extra tables are hashed too.
# Do not require the latest migration: backup must work before an upgrade.
REQUIRED_COLUMNS = {
    "families": {"id", "name", "currency", "timezone"},
    "users": {"id", "email", "password_hash", "family_id", "role"},
    "categories": {"id", "name", "type", "family_id"},
    "transactions": {"id", "amount_minor", "date", "type", "category_id", "user_id", "family_id"},
    "budgets": {"id", "amount_minor", "spent_minor", "start_date", "end_date", "family_id"},
    "sessions": {"id", "user_id", "token_hash"},
    "schema_migrations": {"version", "dirty"},
}
SIDECARS = ("-wal", "-shm", "-journal")


def checked_path(value):
    raw = os.fspath(value)
    if (not raw.startswith("/") or raw == "/" or
            any(part in ("", ".", "..") for part in raw.split("/")[1:]) or
            any(ord(char) < 32 or ord(char) == 127 for char in raw)):
        raise SnapshotError("an absolute path without traversal is required")
    return Path(raw)


@contextmanager
def directory_fd(path):
    """Walk from / using pinned directory descriptors; never follow a symlink."""
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def no_sidecars(parent_fd, name):
    for suffix in SIDECARS:
        try:
            os.stat(name + suffix, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise SnapshotError("expected a standalone snapshot without SQLite sidecars")


def fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def snapshot_file(value):
    path = checked_path(value)
    with directory_fd(path.parent) as parent_fd:
        no_sidecars(parent_fd, path.name)
        # NONBLOCK also makes a malicious FIFO fail immediately instead of hanging.
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_size == 0:
                raise SnapshotError("snapshot must be an existing nonempty regular file")
            yield fd
            no_sidecars(parent_fd, path.name)
            after = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            if fingerprint(before) != fingerprint(os.fstat(fd)) or fingerprint(before) != fingerprint(after):
                raise SnapshotError("snapshot changed during verification")
        finally:
            os.close(fd)


def encode(value):
    """Lossless, type-tagged serialization (no text/numeric/NULL/BLOB collisions)."""
    if value is None:
        return ["null"]
    if isinstance(value, bytes):
        return ["blob", value.hex()]
    if isinstance(value, str):
        return ["text", value]
    if isinstance(value, int):
        return ["integer", str(value)]
    if isinstance(value, float):
        return ["real", value.hex()]
    raise SnapshotError("unsupported SQLite value")


def serialized_row(row):
    return json.dumps([encode(value) for value in row], ensure_ascii=True, separators=(",", ":")).encode("ascii")


def rows_digest(rows):
    # Sort fixed-size row digests, not values: mixed SQLite types are incomparable
    # in Python. Keep duplicates, so this represents a multiset of complete rows.
    hashes = sorted(hashlib.sha256(serialized_row(row)).digest() for row in rows)
    return {"count": len(hashes), "sha256": hashlib.sha256(b"".join(hashes)).hexdigest()}


def quote_identifier(name):
    return '"' + name.replace('"', '""') + '"'


def inspect_fd(fd):
    # immutable prevents sidecar writes and SQLite locking. The pinned Linux fd
    # keeps reads on the opened inode even if a path is exchanged concurrently.
    uri = f"file:/proc/self/fd/{fd}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True)
    # SQLite TEXT can contain invalid UTF-8; preserve those bytes in the digest
    # while keeping TEXT distinct from BLOB. JSON escapes surrogate code points.
    connection.text_factory = lambda raw: raw.decode("utf-8", errors="surrogateescape")
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA trusted_schema = OFF")
        connection.execute("BEGIN")
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise SnapshotError("snapshot integrity check failed")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise SnapshotError("snapshot foreign key check failed")
        schema = connection.execute("SELECT type, name, tbl_name, sql FROM sqlite_schema").fetchall()
        tables = sorted(row[1] for row in schema if row[0] == "table")
        for table, required in REQUIRED_COLUMNS.items():
            if table not in tables:
                raise SnapshotError("expected FFS tables are missing")
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({quote_identifier(table)})")}
            if not required <= columns:
                raise SnapshotError("expected FFS columns are missing")
        versions = connection.execute("SELECT version, dirty FROM schema_migrations").fetchall()
        if (len(versions) != 1 or type(versions[0][0]) is not int or versions[0][0] <= 0 or
                type(versions[0][1]) is not int or versions[0][1] != 0):
            raise SnapshotError("expected one clean positive schema migration version")
        if connection.execute("SELECT COUNT(*) FROM families").fetchone()[0] != 1:
            raise SnapshotError("expected exactly one initialized family")
        # Virtual tables may execute extension code; no FFS schema uses them.
        if any(row[3] and row[3].lstrip().upper().startswith("CREATE VIRTUAL TABLE") for row in schema):
            raise SnapshotError("virtual tables are not supported")
        return {
            "format": 1,
            "schema_version": versions[0][0],
            "schema_sha256": rows_digest(schema)["sha256"],
            "pragmas": {name: connection.execute(f"PRAGMA {name}").fetchone()[0]
                        for name in ("application_id", "user_version", "encoding")},
            "tables": {table: rows_digest(connection.execute(f"SELECT * FROM {quote_identifier(table)}"))
                       for table in tables},
        }
    finally:
        connection.close()


def inspect_snapshot(path):
    with snapshot_file(path) as fd:
        return inspect_fd(fd)


def compare_snapshots(first, second):
    report = inspect_snapshot(first)
    if report != inspect_snapshot(second):
        raise SnapshotError("snapshot schema or rows differ")
    return report


def restore_snapshot(source, target):
    source = checked_path(source)
    target = checked_path(target)
    if target.is_relative_to(source.parent):
        raise SnapshotError("restore directory must be outside the snapshot directory")
    report = inspect_snapshot(source)  # Validate before creating any restore files.
    with directory_fd(target.parent) as parent_fd:
        os.mkdir(target.name, mode=0o700, dir_fd=parent_fd)  # Exclusive: never reuse a target.
        target_fd = os.open(target.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            try:
                with snapshot_file(source) as source_fd:
                    fd = os.open("budget.db", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=target_fd)
                    with os.fdopen(fd, "wb") as destination, os.fdopen(os.dup(source_fd), "rb") as snapshot:
                        shutil.copyfileobj(snapshot, destination)
                        destination.flush()
                        os.fsync(destination.fileno())
                if report != inspect_snapshot(target / "budget.db"):
                    raise SnapshotError("restored schema or rows differ")
                os.fsync(target_fd)
                os.fsync(parent_fd)
            except BaseException:
                # Only files in the directory we exclusively created are ours.
                try:
                    os.unlink("budget.db", dir_fd=target_fd)
                except FileNotFoundError:
                    pass
                os.rmdir(target.name, dir_fd=parent_fd)
                raise
        finally:
            os.close(target_fd)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name, arguments in (("inspect", ("snapshot",)), ("compare", ("snapshot", "other")),
                            ("restore", ("snapshot", "target"))):
        command = subparsers.add_parser(name)
        for argument in arguments:
            command.add_argument(argument)
    args = parser.parse_args()
    try:
        if args.command == "inspect":
            report = inspect_snapshot(args.snapshot)
        elif args.command == "compare":
            report = compare_snapshots(args.snapshot, args.other)
        else:
            report = restore_snapshot(args.snapshot, args.target)
    except (SnapshotError, OSError, sqlite3.Error, UnicodeError):
        # Never include SQL diagnostics, paths or row values in job logs.
        print("SQLite snapshot operation failed", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
