"""Synthetic snapshot contracts. Run: python3 -m unittest discover -s deploy/backup -v"""

from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(__file__).with_name("sqlite-check.py")
SPEC = importlib.util.spec_from_file_location("sqlite_check", SCRIPT)
CHECK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECK)


def fixture(path):
    with closing(sqlite3.connect(path)) as db:
        for migration in sorted((ROOT / "migrations").glob("*.up.sql")):
            db.executescript(migration.read_text())
        db.executescript("""
            CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, dirty BOOLEAN NOT NULL);
            INSERT INTO schema_migrations VALUES (9, 0);
            INSERT INTO families (id, name, currency, timezone)
                VALUES ('family', 'Private synthetic family', 'RUB', 'Asia/Yekaterinburg');
            INSERT INTO users (id, email, password_hash, first_name, last_name, role, family_id)
                VALUES ('user', 'synthetic@example.invalid', 'synthetic-private-hash', 'Test', 'User', 'admin', 'family');
            INSERT INTO categories (id, name, type, family_id)
                VALUES ('category', 'Synthetic', 'expense', 'family');
        """)
        db.commit()


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ffs-snapshot-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.snapshots = self.root / "snapshots"
        self.snapshots.mkdir()
        self.source = self.snapshots / "source.db"
        fixture(self.source)

    def execute(self, sql, params=()):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute(sql, params)
            db.commit()

    def cli(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                              capture_output=True, text=True, timeout=20, check=False)

    def documented_restore(self):
        markdown = SCRIPT.with_name("README.md").read_text()
        recipe = markdown.split("<!-- executable-example: isolated-restore -->\n```bash\n", 1)[1].split("\n```", 1)[0]
        evidence = self.root / "evidence"
        evidence.mkdir(mode=0o700, exist_ok=True)
        env = dict(os.environ, SOURCE_SNAPSHOT=str(self.source),
                   RESTORE_TARGET=str(self.root / "restored"), EVIDENCE_DIR=str(evidence))
        return subprocess.run(["bash", "-c", recipe], cwd=ROOT, env=env,
                              capture_output=True, text=True, timeout=30)

    def test_documented_restore_recipe_proves_equality_without_changing_source(self):
        before = self.source.read_bytes()
        result = self.documented_restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        reports = [(self.root / "evidence" / name).read_bytes()
                   for name in ("source.json", "restored.json", "compared.json")]
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(reports[0], reports[2])
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(CHECK.inspect_snapshot(self.root / "restored/budget.db"),
                         CHECK.inspect_snapshot(self.source))

    def test_documented_restore_recipe_stops_on_corruption_and_never_overwrites(self):
        self.source.write_bytes(b"corrupt synthetic snapshot")
        self.assertNotEqual(self.documented_restore().returncode, 0)
        self.assertFalse((self.root / "restored").exists())
        self.source.unlink()
        fixture(self.source)
        target = self.root / "restored"
        target.mkdir()
        sentinel = target / "budget.db"
        sentinel.write_bytes(b"existing target must survive")
        self.assertNotEqual(self.documented_restore().returncode, 0)
        self.assertEqual(sentinel.read_bytes(), b"existing target must survive")

    def test_report_is_read_only_and_contains_no_row_values(self):
        before = self.source.read_bytes()
        result = self.cli("inspect", self.source)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["schema_version"], 9)
        self.assertEqual(report["tables"]["families"]["count"], 1)
        self.assertEqual(report["tables"]["transactions"]["count"], 0)
        self.assertNotIn("synthetic", result.stdout)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(list(self.snapshots.iterdir()), [self.source])

    def test_vacuum_layout_and_row_order_do_not_affect_comparison(self):
        self.execute('CREATE TABLE "odd"" table" ("select" BLOB)')
        values = [None, b"", b"\x00\xff", "", "1", 1, 1.0, -2.5, "кириллица\x00", 2**63 - 1]
        with closing(sqlite3.connect(self.source)) as db:
            db.executemany('INSERT INTO "odd"" table" VALUES (?)', [(v,) for v in values])
            db.execute('INSERT INTO "odd"" table" VALUES (CAST(x\'ff00\' AS TEXT))')
            db.commit()
            vacuum = self.snapshots / "vacuum.db"
            db.execute("VACUUM INTO ?", (str(vacuum),))
        self.assertEqual(CHECK.inspect_snapshot(self.source), CHECK.inspect_snapshot(vacuum))
        # Change page allocation and insertion order without changing rows/schema.
        reordered = self.snapshots / "reordered.db"
        shutil.copyfile(self.source, reordered)
        with closing(sqlite3.connect(reordered)) as db:
            db.execute('DELETE FROM "odd"" table"')
            db.executemany('INSERT INTO "odd"" table" VALUES (?)', [(v,) for v in reversed(values)])
            db.execute('INSERT INTO "odd"" table" VALUES (CAST(x\'ff00\' AS TEXT))')
            db.commit()
        self.assertNotEqual(self.source.read_bytes(), reordered.read_bytes())
        CHECK.compare_snapshots(self.source, reordered)

    def test_each_sql_type_and_duplicate_multiplicity_affect_hash(self):
        values = [None, b"", b"1", "", "1", 1, 1.0, -1, -1.0, 1.5, "\x00"]
        digests = [CHECK.rows_digest([(value,)])["sha256"] for value in values]
        self.assertEqual(len(set(digests)), len(values))
        self.assertNotEqual(CHECK.rows_digest([(1,)]), CHECK.rows_digest([(1,), (1,)]))
        self.assertNotEqual(CHECK.rows_digest([("ab", "c")]), CHECK.rows_digest([("a", "bc")]))

    def test_data_schema_and_metadata_mismatches_fail(self):
        for change in ("UPDATE families SET name = 'changed'", "CREATE INDEX extra_index ON families(name)",
                       "PRAGMA user_version = 42", "UPDATE schema_migrations SET version = 8"):
            with self.subTest(change=change):
                other = self.snapshots / "other.db"
                shutil.copyfile(self.source, other)
                with closing(sqlite3.connect(other)) as db:
                    db.execute(change)
                    db.commit()
                result = self.cli("compare", self.source, other)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("changed", result.stderr)

    def test_missing_empty_corrupt_directory_fifo_and_symlinks_fail(self):
        missing = self.snapshots / "missing.db"
        empty = self.snapshots / "empty.db"
        empty.touch()
        corrupt = self.snapshots / "corrupt.db"
        corrupt.write_bytes(b"not a database: synthetic-private-content")
        linked = self.snapshots / "linked.db"
        linked.symlink_to(self.source)
        fifo = self.snapshots / "fifo.db"
        os.mkfifo(fifo)
        parent_link = self.root / "linked-parent"
        parent_link.symlink_to(self.snapshots, target_is_directory=True)
        for path in (missing, empty, corrupt, self.snapshots, fifo, linked, parent_link / "source.db",
                     str(self.snapshots) + "/../snapshots/source.db", "relative.db", "/"):
            with self.subTest(path=path):
                result = self.cli("inspect", path)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, "SQLite snapshot operation failed\n")
        self.assertFalse(missing.exists())

    def test_corrupted_page_fails(self):
        with self.source.open("r+b") as db:
            db.seek(100)
            db.write(b"\xff" * 64)
        self.assertEqual(self.cli("inspect", self.source).returncode, 1)

    def test_dirty_missing_multiple_and_invalid_migration_versions_fail(self):
        for sql in ("UPDATE schema_migrations SET dirty = 1", "DELETE FROM schema_migrations",
                    "INSERT INTO schema_migrations VALUES (10, 0)",
                    "UPDATE schema_migrations SET version = 0", "DROP TABLE schema_migrations"):
            with self.subTest(sql=sql):
                other = self.snapshots / "invalid.db"
                shutil.copyfile(self.source, other)
                with closing(sqlite3.connect(other)) as db:
                    db.execute(sql)
                    db.commit()
                with self.assertRaises(CHECK.SnapshotError):
                    CHECK.inspect_snapshot(other)

    def test_uninitialized_wrong_schema_and_foreign_key_violation_fail(self):
        for sql in ("DELETE FROM families", "DROP TABLE sessions", "ALTER TABLE families RENAME TO unrelated",
                    "UPDATE users SET family_id = 'missing'"):
            with self.subTest(sql=sql):
                other = self.snapshots / "invalid.db"
                shutil.copyfile(self.source, other)
                with closing(sqlite3.connect(other)) as db:
                    db.execute(sql)  # Foreign keys off to inject damaged fixtures.
                    db.commit()
                with self.assertRaises(CHECK.SnapshotError):
                    CHECK.inspect_snapshot(other)

    def test_sidecars_rejected_without_changing_them(self):
        for suffix in CHECK.SIDECARS:
            with self.subTest(suffix=suffix):
                sidecar = Path(str(self.source) + suffix)
                sidecar.write_bytes(b"preserve me")
                self.assertEqual(self.cli("inspect", self.source).returncode, 1)
                self.assertEqual(sidecar.read_bytes(), b"preserve me")
                sidecar.unlink()

    def test_restore_copies_and_verifies_in_private_new_directory(self):
        target = self.root / "restore"
        report = CHECK.restore_snapshot(self.source, target)
        self.assertEqual(report, CHECK.compare_snapshots(self.source, target / "budget.db"))
        self.assertEqual(self.source.read_bytes(), (target / "budget.db").read_bytes())
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)
        self.assertEqual((target / "budget.db").stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(target.iterdir()), [target / "budget.db"])
        with self.assertRaises(FileExistsError):
            CHECK.restore_snapshot(self.source, target)

    def test_restore_rejects_unsafe_targets_and_validates_before_copy(self):
        live = self.root / "live"
        live.mkdir()
        (live / "budget.db").write_bytes(b"live database")
        (live / "budget.db-wal").write_bytes(b"live WAL")
        link = self.root / "target-link"
        link.symlink_to(live, target_is_directory=True)
        for target in (live, link, link / "child", self.snapshots / "inside-source", self.root,
                       str(self.root) + "/../escape", self.source):
            with self.subTest(target=target):
                self.assertEqual(self.cli("restore", self.source, target).returncode, 1)
        self.assertEqual((live / "budget.db").read_bytes(), b"live database")
        self.assertEqual((live / "budget.db-wal").read_bytes(), b"live WAL")
        self.source.write_bytes(b"corrupt")
        target = self.root / "not-created"
        self.assertEqual(self.cli("restore", self.source, target).returncode, 1)
        self.assertFalse(target.exists())

    def test_snapshot_replacement_and_mutation_fail_closed(self):
        with self.assertRaises(CHECK.SnapshotError):
            with CHECK.snapshot_file(self.source):
                replacement = self.snapshots / "replacement.db"
                shutil.copyfile(self.source, replacement)
                os.replace(replacement, self.source)
        with self.assertRaises(CHECK.SnapshotError):
            with CHECK.snapshot_file(self.source):
                self.execute("UPDATE families SET name = 'modified'")

    def test_restore_removes_partial_target_on_copy_or_validation_failure(self):
        target = self.root / "failed-restore"
        copy = shutil.copyfileobj

        def corrupt_copy(source, destination):
            destination.write(b"corrupt")

        def changed_source(source, destination):
            copy(source, destination)
            self.execute("UPDATE families SET name = 'changed during copy'")

        for operation in (mock.Mock(side_effect=OSError("disk full")), corrupt_copy, changed_source):
            with self.subTest(operation=operation):
                with mock.patch.object(CHECK.shutil, "copyfileobj", side_effect=operation):
                    with self.assertRaises((OSError, CHECK.SnapshotError, sqlite3.Error)):
                        CHECK.restore_snapshot(self.source, target)
                self.assertFalse(target.exists())
                CHECK.inspect_snapshot(self.source)


class NativeBackupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary_dir = tempfile.TemporaryDirectory(prefix="ffs-backup-binary-")
        cls.addClassCleanup(cls.binary_dir.cleanup)
        cls.binary = Path(cls.binary_dir.name) / "server"
        subprocess.run(["go", "build", "-o", str(cls.binary), "./cmd/server"],
                       cwd=ROOT, check=True, capture_output=True, timeout=180)

    def test_native_backup_preserves_committed_wal_and_old_schema(self):
        with tempfile.TemporaryDirectory(prefix="ffs-native-backup-") as temp:
            root = Path(temp)
            live = root / "live"
            live.mkdir()
            source = live / "source.db"
            fixture(source)
            with closing(sqlite3.connect(source)) as db:
                # Simulate a source preceding migrations 7 and 8. Backup must not
                # recreate these tables or stamp the current migration version.
                db.execute("DROP TABLE holding_plans")
                db.execute("DROP TABLE account_balances")
                db.execute("UPDATE schema_migrations SET version = 6")
                db.commit()
                self.assertEqual(db.execute("PRAGMA journal_mode = WAL").fetchone(), ("wal",))
                db.execute("PRAGMA wal_autocheckpoint = 0")
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                db.execute("""INSERT INTO transactions
                    (id, amount_minor, description, date, type, category_id, user_id, family_id)
                    VALUES ('wal-row', 12345, 'WAL-only synthetic expense', '2026-11-16',
                            'expense', 'category', 'user', 'family')""")
                db.commit()
                wal = Path(str(source) + "-wal")
                self.assertGreater(wal.stat().st_size, 0)
                bare = root / "bare.db"
                shutil.copyfile(source, bare)
                self.assertEqual(CHECK.inspect_snapshot(bare)["tables"]["transactions"]["count"], 0)
                before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (source, wal)}
                reference = root / "reference.db"
                with closing(sqlite3.connect(reference)) as expected:
                    db.backup(expected)
                backups = root / "backups"
                # A minimal environment prevents loading real .env, credentials or LLM config.
                env = {"PATH": os.defpath, "DATABASE_PATH": str(source), "BACKUP_DIR": str(backups),
                       "BACKUP_KEEP": "2", "LOG_LEVEL": "error"}
                result = subprocess.run([str(self.binary), "backup"], cwd=root, env=env,
                                        capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                match = re.search(r"^backup (backup_[0-9]{8}_[0-9]{9}\.db) created \([0-9]+ bytes\)$",
                                  result.stdout, re.MULTILINE)
                self.assertIsNotNone(match, result.stdout)
                snapshot = backups / match[1]
                report = CHECK.compare_snapshots(reference, snapshot)
                self.assertEqual(report["schema_version"], 6)
                self.assertEqual(report["tables"]["transactions"]["count"], 1)
                self.assertNotIn("holding_plans", report["tables"])
                self.assertNotIn("account_balances", report["tables"])
                self.assertEqual(before, {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (source, wal)})
                self.assertEqual(db.execute("SELECT version, dirty FROM schema_migrations").fetchall(), [(6, 0)])
                target = root / "restored"
                self.assertEqual(CHECK.restore_snapshot(snapshot, target), report)
                CHECK.compare_snapshots(reference, target / "budget.db")

    def test_native_backup_missing_source_fails_without_creating_database(self):
        with tempfile.TemporaryDirectory(prefix="ffs-native-missing-") as temp:
            source = Path(temp) / "absent.db"
            env = {"PATH": os.defpath, "DATABASE_PATH": str(source), "BACKUP_DIR": str(Path(temp) / "backups")}
            result = subprocess.run([str(self.binary), "backup"], cwd=temp, env=env,
                                    capture_output=True, text=True, timeout=30, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(source.exists())
            self.assertFalse((Path(temp) / "backups").exists())


if __name__ == "__main__":
    unittest.main()
