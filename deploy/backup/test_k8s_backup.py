"""Synthetic nightly/weekly contracts, using real SQLite, CLI and rsync.

Only SSH is replaced: the fake executes rsync's server protocol in an isolated
temporary remote root. No real SSH config, credentials, DB or network is used
by transport tests. One API freshness test binds only ephemeral loopback ports.
Run: python3 -m unittest discover -s deploy/backup -v
"""

from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest import mock
import urllib.request

from test_sqlite_check import fixture, ROOT


DIRECTORY = Path(__file__).parent
SPEC = importlib.util.spec_from_file_location("k8s_backup", DIRECTORY / "k8s-backup.py")
BACKUP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BACKUP)

FAKE_SSH = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import shlex
import sys

root = Path(os.environ["FAKE_REMOTE"])
args = sys.argv[1:]
assert args[args.index("-F") + 1] == "/dev/null"
for option in ("StrictHostKeyChecking=yes", "BatchMode=yes", "IdentitiesOnly=yes",
               "PasswordAuthentication=no", "ConnectTimeout=15"):
    assert option in args
host = args.index("synthetic.invalid")
assert args[args.index("-l") + 1] == "backup"
command = args[host + 1:]
assert command[0:2] == ["rsync", "--server"], command
assert not any("delete" in arg or "remove" in arg for arg in command)
log = root / "calls.jsonl"
calls = log.read_text().splitlines() if log.exists() else []
with log.open("a") as output:
    output.write(json.dumps(args) + "\n")
number = len(calls) + 1
if str(number) == os.environ.get("FAKE_FAIL_CALL"):
    sys.exit(12)
if str(number) == os.environ.get("FAKE_CORRUPT_CALL"):
    paths = sorted((root / "generations").glob("*/budget.db"))
    paths[-1].write_bytes(b"corrupted synthetic DB")
os.chdir(root)
os.environ["SSH_ORIGINAL_COMMAND"] = shlex.join(command)
os.execv("/usr/bin/rrsync", ["rrsync", "-no-del", str(root)])
'''


class K8sBackupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build_dir = tempfile.TemporaryDirectory(prefix="ffs-k8s-binary-")
        cls.addClassCleanup(cls.build_dir.cleanup)
        cls.binary = Path(cls.build_dir.name) / "server"
        subprocess.run(["go", "build", "-o", str(cls.binary), "./cmd/server"],
                       cwd=ROOT, check=True, capture_output=True, timeout=180)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ffs-k8s-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root / "remote"
        self.remote.mkdir(mode=0o700)
        self.backups = self.root / "backups"
        # Model a writable PVC root that is not private. Its mode must not change.
        self.backups.mkdir(mode=0o755)
        self.source = self.root / "source.db"
        fixture(self.source)
        self.config = self.root / "config"
        self.config.mkdir()
        (self.config / "config.env").write_bytes(b"actual-config\r\nraw-bytes=\xff\x00\n")
        (self.config / "secrets.env").write_bytes(b"LLM_YANDEX_API_KEY=synthetic-secret-NEVER-LOG\n")
        self.key = self.root / "key"
        self.key.write_text("synthetic key, never connected")
        self.key.chmod(0o600)
        self.hosts = self.root / "known_hosts"
        self.hosts.write_text("synthetic host pin")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "ssh").write_text(FAKE_SSH)
        (self.bin / "ssh").chmod(0o700)
        self.env = {"PATH": str(self.bin) + ":" + os.defpath,
                    "DATABASE_PATH": str(self.source), "BACKUP_DIR": str(self.backups),
                    "BACKUP_KEEP": "2", "SERVER_BINARY": str(self.binary), "LOG_LEVEL": "error",
                    "CONFIG_SNAPSHOT_PATH": str(self.config), "SOURCE_SHA": "a" * 40,
                    "APP_IMAGE": "example.invalid/ffs@sha256:" + "1" * 64,
                    "BACKUP_IMAGE": "example.invalid/ffs-backup@sha256:" + "2" * 64,
                    "OFFSITE_HOST": "backup@synthetic.invalid", "SSH_KEY_PATH": str(self.key),
                    "SSH_KNOWN_HOSTS_PATH": str(self.hosts), "FAKE_REMOTE": str(self.remote)}
        self.archive = self.backups / BACKUP.ARCHIVE_NAME

    def job(self, command="nightly", ok=True, **updates):
        env = self.env | updates
        result = subprocess.run(["bash", str(DIRECTORY / "k8s-backup.sh"), command],
                                env=env, cwd=self.root, capture_output=True, text=True,
                                timeout=60, check=False)
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        self.assertNotIn("synthetic-secret", result.stdout + result.stderr)
        self.assertNotIn(str(self.source), result.stdout + result.stderr)
        if self.archive.exists():
            self.assertFalse(list(self.archive.glob(".work-*")))
        return result

    def calls(self):
        path = self.remote / "calls.jsonl"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def latest(self, remote=False):
        return BACKUP.latest(self.remote if remote else self.archive)

    def completed(self, root):
        return sorted(p.name for p in (root / "generations").iterdir() if (p / "COMPLETE").is_file())

    def test_two_generations_manifest_config_bytes_and_real_isolated_weekly_restore(self):
        with closing(sqlite3.connect(self.source)) as live:
            live.execute("PRAGMA journal_mode=WAL")
            live.execute("PRAGMA wal_autocheckpoint=0")
            live.execute("UPDATE families SET name='WAL-only value'")
            live.commit()
            self.job()
            first = self.latest()
            live.execute("UPDATE families SET name='second WAL value'")
            live.commit()
            self.job()
        second = self.latest()
        self.assertNotEqual(first, second)
        self.assertEqual(second, self.latest(remote=True))
        self.assertEqual(self.completed(self.archive), self.completed(self.remote))
        self.assertEqual(len(self.completed(self.archive)), 2)
        value = BACKUP.complete(self.archive / "generations" / second)
        self.assertEqual(value["source_sha"], self.env["SOURCE_SHA"])
        self.assertEqual(value["backup_keep"], 2)
        self.assertEqual(value["app_image"], self.env["APP_IMAGE"])
        BACKUP.CHECK.compare_snapshots(self.source, self.archive / "generations" / second / "budget.db")
        for filename in ("config.env", "secrets.env"):
            self.assertEqual((self.config / filename).read_bytes(),
                             (self.remote / "generations" / second / filename).read_bytes())
        self.assertEqual(self.backups.stat().st_mode & 0o777, 0o755)
        for path in self.archive.rglob("*"):
            self.assertEqual(path.stat().st_mode & 0o077, 0, path)
        # Weekly must need neither live DB, app executable, accepted pins nor app secrets.
        self.source.unlink()
        shutil.rmtree(self.config)
        weekly_env = {key: value for key, value in self.env.items() if key not in
                      {"DATABASE_PATH", "CONFIG_SNAPSHOT_PATH", "SERVER_BINARY", "SOURCE_SHA",
                       "APP_IMAGE", "BACKUP_IMAGE"}}
        with mock.patch.dict(self.env, weekly_env, clear=True):
            self.job("restore-check")
        self.assertFalse(self.source.exists())
        self.assertEqual(self.latest(), second)
        self.assertEqual(json.loads((self.archive / "STATUS.json").read_text())["status"], "verified")

    def test_setgid_pvc_supports_repeated_nightly_and_weekly_without_root_chmod(self):
        self.backups.chmod(0o2770)
        self.job()
        self.assertEqual(self.archive.stat().st_mode & 0o7777, 0o2700)
        self.job()
        self.job("restore-check")
        self.assertEqual(self.backups.stat().st_mode & 0o7777, 0o2770)
        self.assertEqual(self.latest(), self.latest(remote=True))
        # Only inherited setgid is harmless; owner-only access is mandatory.
        for mode in (0o2750, 0o4700, 0o1700):
            with self.subTest(mode=oct(mode)):
                self.archive.chmod(mode)
                self.job(ok=False)
        self.archive.chmod(0o2700)
        self.job("restore-check")

    def test_retention_same_actual_keep_preserves_latest_legacy_and_incomplete(self):
        legacy = self.backups / "old-archive"
        legacy.mkdir()
        (legacy / "private.db").write_bytes(b"legacy")
        for _ in range(3):
            self.job(BACKUP_KEEP="1")
        newest = self.latest()
        self.assertEqual(self.completed(self.archive), [newest])
        # Native CLI still owns root snapshot pruning; new archive cleanup does not.
        self.assertEqual(len(list(self.backups.glob("backup_*.db"))), 1)
        for root in (self.archive, self.remote):
            incomplete = root / "generations" / ("g-20000101T000000000000Z-" + "0" * 32)
            incomplete.mkdir()
            (incomplete / "budget.db").write_bytes(b"not complete")
            (root / "backup_old.db").write_bytes(b"must survive archive pruning")
            unknown = root / "generations" / "old-unrecognized-directory"
            unknown.mkdir()
            BACKUP.prune(root, 1)
            self.assertTrue(incomplete.exists())
            self.assertTrue(unknown.exists())
            self.assertEqual((root / "backup_old.db").read_bytes(), b"must survive archive pruning")
        self.assertEqual(self.completed(self.remote), [newest])
        self.assertEqual((legacy / "private.db").read_bytes(), b"legacy")

    def test_transfer_failures_at_each_phase_keep_previous_latest(self):
        self.job()
        old = self.latest()
        # Initial upload, readback, COMPLETE, COMPLETE readback, LATEST transfer.
        for phase in (1, 2, 6, 7, 8):
            with self.subTest(phase=phase):
                self.job(ok=False, FAKE_FAIL_CALL=str(self.calls() + phase))
                self.assertEqual(self.latest(), old)
                self.assertEqual(self.latest(remote=True), old)
                self.assertEqual(json.loads((self.archive / "STATUS.json").read_text())["status"], "failed")

    def test_readback_corrupt_database_cannot_publish(self):
        self.job()
        old = self.latest()
        self.job(ok=False, FAKE_CORRUPT_CALL=str(self.calls() + 2))
        self.assertEqual(self.latest(), old)
        self.assertEqual(self.latest(remote=True), old)

    def test_weekly_rejects_missing_corrupt_manifest_marker_and_path_attacks(self):
        self.job()
        latest_bytes = (self.remote / "LATEST").read_bytes()
        for value in (b"../outside\n", b"/etc/passwd\n", b"-option\n", latest_bytes + b"trailing\n"):
            with self.subTest(latest=value):
                (self.remote / "LATEST").write_bytes(value)
                self.job("restore-check", ok=False)
        (self.remote / "LATEST").write_bytes(latest_bytes)
        directory = self.remote / "generations" / self.latest()
        for filename in ("budget.db", "manifest.json", "COMPLETE", "secrets.env"):
            path = directory / filename
            original = path.read_bytes()
            for attack in ("missing", "corrupt", "symlink"):
                with self.subTest(filename=filename, attack=attack):
                    path.unlink()
                    if attack == "corrupt":
                        path.write_bytes(b"corrupt")
                    elif attack == "symlink":
                        path.symlink_to(self.key)
                    self.job("restore-check", ok=False)
                    path.unlink(missing_ok=True)
                    path.write_bytes(original)
        self.job("restore-check")

    def test_invalid_inputs_fail_before_cli_or_transport(self):
        for updates in ({"BACKUP_KEEP": ""}, {"BACKUP_KEEP": "0"}, {"BACKUP_KEEP": "-1"},
                        {"BACKUP_KEEP": "1.5"}, {"BACKUP_KEEP": "01"}, {"SOURCE_SHA": "main"},
                        {"APP_IMAGE": "example:latest"}, {"BACKUP_IMAGE": "example:latest"},
                        {"OFFSITE_HOST": "host;touch /tmp/attack"}, {"OFFSITE_HOST": "-oProxyCommand=bad"},
                        {"DATABASE_PATH": str(self.root / "absent.db")},
                        {"CONFIG_SNAPSHOT_PATH": str(self.config) + "/../config"},
                        {"SSH_PORT": "65536"}, {"JOB_TIMEOUT_SECONDS": "9999"}):
            with self.subTest(updates=updates):
                self.job(ok=False, **updates)
                self.assertEqual(self.calls(), 0)
                self.assertFalse(list(self.backups.glob("backup_*.db")))
        self.assertFalse((self.root / "absent.db").exists())

    def test_symlink_inputs_unsafe_archive_and_busy_shared_lock_fail(self):
        for path in (self.source, self.config / "secrets.env", self.key, self.hosts):
            with self.subTest(path=path):
                moved = path.with_name(path.name + ".real")
                path.rename(moved)
                path.symlink_to(moved)
                self.job(ok=False)
                path.unlink()
                moved.rename(path)
        self.archive.chmod(0o755)
        self.job(ok=False)
        self.archive.chmod(0o700)
        with BACKUP.locked(self.archive):
            self.job(ok=False)
            self.job("restore-check", ok=False)
        outside = self.root / "outside"
        outside.mkdir()
        shutil.rmtree(self.archive)
        self.archive.symlink_to(outside, target_is_directory=True)
        self.job(ok=False)
        self.assertEqual(list(outside.iterdir()), [])

    def test_cli_output_is_anchored_and_does_not_fallback_to_another_snapshot(self):
        script = self.root / "untrusted-cli"
        script.write_text("#!/bin/sh\nprintf '%s\\n' \"$FAKE_CLI_OUTPUT\"\n")
        script.chmod(0o700)
        for output in ("backup ../../source.db created (100 bytes)",
                       "log: backup backup_20261116_010203123.db created (100 bytes)",
                       "backup backup_20261116_010203123.db created (100 bytes)",
                       "backup backup_20261116_010203123.db created (100 bytes)\n" * 2):
            with self.subTest(output=output):
                self.job(ok=False, SERVER_BINARY=str(script), FAKE_CLI_OUTPUT=output)
                self.assertEqual(self.calls(), 0)
                self.assertFalse((self.archive / "LATEST").exists())

    def test_snapshot_removal_or_replacement_during_copy_is_fail_closed(self):
        self.job()
        old = self.latest()
        original = BACKUP.native_snapshot
        original_copy = BACKUP.shutil.copyfileobj
        for attack in ("prune", "replace", "symlink", "during-copy"):
            with self.subTest(attack=attack):
                selected = []

                def raced(env, scratch):
                    path = original(env, scratch)
                    selected.append(path)
                    if attack != "during-copy":
                        path.unlink()
                    if attack == "replace":
                        path.write_bytes(b"API/prune replacement")
                    if attack == "symlink":
                        path.symlink_to(self.source)
                    return path

                def during_copy(source, target):
                    original_copy(source, target)
                    if selected:
                        selected[0].unlink()

                # Real CLI, real SQLite; deterministic interleaving of concurrent
                # API DELETE/prune after stdout and during the pinned copy.
                with mock.patch.dict(os.environ, self.env, clear=True), \
                        mock.patch.object(BACKUP, "native_snapshot", side_effect=raced), \
                        mock.patch.object(BACKUP.shutil, "copyfileobj", side_effect=during_copy
                                          if attack == "during-copy" else original_copy):
                    with self.assertRaises((OSError, sqlite3.Error, BACKUP.CHECK.SnapshotError)):
                        BACKUP.run("nightly", self.env)
                self.assertEqual(self.latest(), old)
                self.assertEqual(self.latest(remote=True), old)

    def test_remote_prune_preserves_uploaded_complete_before_latest_publication(self):
        self.job(BACKUP_KEEP="1")
        old = self.latest(remote=True)
        # Fail the final publication, leaving a fully checked COMPLETE generation.
        self.job(ok=False, BACKUP_KEEP="1", FAKE_FAIL_CALL=str(self.calls() + 8))
        candidates = self.completed(self.remote)
        self.assertEqual(len(candidates), 2)
        BACKUP.prune(self.remote, 1)
        self.assertEqual(self.completed(self.remote), candidates)
        self.assertEqual(self.latest(remote=True), old)

    @staticmethod
    def free_port():
        with socket.socket() as connection:
            connection.bind(("127.0.0.1", 0))
            return connection.getsockname()[1]

    def test_api_list_and_metrics_see_native_nightly_snapshot(self):
        # Separate synthetic DB initialized through the real CLI; no fixture password
        # hash or production account is needed. Password is sent only through stdin.
        self.source.unlink()
        result = subprocess.run([str(self.binary), "setup", "--family", "Synthetic",
                                 "--currency", "RUB", "--timezone", "Asia/Yekaterinburg",
                                 "--email", "synthetic@example.invalid", "--first-name", "Test",
                                 "--last-name", "User", "--password-stdin"], cwd=ROOT, env=self.env,
                                input="synthetic-test-password\n", capture_output=True, text=True,
                                check=False, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        port, metrics_port = self.free_port(), self.free_port()
        env = self.env | {"SERVER_HOST": "127.0.0.1", "SERVER_PORT": str(port),
                          "METRICS_ADDR": "127.0.0.1:" + str(metrics_port)}
        with (self.root / "server.log").open("wb") as log:
            server = subprocess.Popen([str(self.binary)], cwd=ROOT, env=env, stdout=log, stderr=log)
            try:
                base = "http://127.0.0.1:" + str(port)
                deadline = time.monotonic() + 15
                while True:
                    try:
                        with urllib.request.urlopen(base + "/health", timeout=1) as response:
                            self.assertEqual(response.status, 200)
                        break
                    except OSError:
                        if server.poll() is not None or time.monotonic() > deadline:
                            self.fail("synthetic app failed to start")
                        time.sleep(0.05)
                login = urllib.request.Request(base + "/api/v1/auth/login", method="POST",
                                               headers={"Content-Type": "application/json"},
                                               data=json.dumps({"email": "synthetic@example.invalid",
                                                                "password": "synthetic-test-password"}).encode())
                with urllib.request.urlopen(login, timeout=10) as response:
                    token = json.load(response)["data"]["token"]
                self.job()
                snapshot = next(self.backups.glob("backup_*.db"))
                request = urllib.request.Request(base + "/api/v1/backups",
                                                 headers={"Authorization": "Bearer " + token})
                with urllib.request.urlopen(request, timeout=5) as response:
                    body = json.load(response)
                self.assertEqual([item["name"] for item in body["data"]], [snapshot.name])
                with urllib.request.urlopen("http://127.0.0.1:" + str(metrics_port) + "/metrics",
                                            timeout=5) as response:
                    metrics = response.read().decode()
                line = next(line for line in metrics.splitlines()
                            if line.startswith("ffs_backup_latest_file_timestamp_seconds "))
                self.assertAlmostEqual(float(line.split()[1]), snapshot.stat().st_mtime, delta=1)
            finally:
                server.terminate()
                server.wait(timeout=15)


if __name__ == "__main__":
    unittest.main()
