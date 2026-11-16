#!/usr/bin/env python3
"""Container-only synthetic fixture for k8s-image-smoke.sh; never use live mounts."""

from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat
import subprocess


ROOT = Path("/work")
TOOLS = Path("/app/backup")
SPEC = importlib.util.spec_from_file_location("backup", TOOLS / "k8s-backup.py")
BACKUP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BACKUP)

# Exercise packaged rsync and both job entrypoints offline. The SSH transport
# itself (strict pins and scoped rrsync) is covered by test_k8s_backup.py.
FAKE_SSH = '''#!/usr/bin/env python3
import os
from pathlib import Path
import sys
args = sys.argv[1:]
command = args[args.index("synthetic.invalid") + 1:]
assert command[:2] == ["rsync", "--server"]
assert not any("delete" in arg or "remove" in arg for arg in command)
os.chdir("/work/remote")
os.execvp("rsync", command)
'''


def command(args, env, ok=True, **kwargs):
    result = subprocess.run(args, env=env, capture_output=True, timeout=90, check=False, **kwargs)
    assert b"synthetic-private-secret" not in result.stdout + result.stderr
    assert (result.returncode == 0) == ok, ("synthetic container command failed: " + str(args[:2])
                                           + "\n" + result.stderr.decode(errors="replace")[:2000])
    return result


def main():
    os.umask(0o077)
    assert os.geteuid() != 0
    assert Path("/app/build-info").read_text().splitlines() == [os.environ["SOURCE_SHA"], os.environ["SMOKE_VERSION"]]
    for name in ("sqlite3", "python3", "bash", "flock", "rsync", "ssh", "timeout"):
        assert shutil.which(name), "missing packaged tool: " + name
    assert "CapEff:\t0000000000000000" in Path("/proc/self/status").read_text()
    assert "NoNewPrivs:\t1" in Path("/proc/self/status").read_text()
    for path, mode in ((ROOT, 0o777), (ROOT / "backups", 0o2777)):
        assert path.stat().st_uid == 0 and stat.S_IMODE(path.stat().st_mode) == mode
    try:
        Path("/app/unexpected-write").touch()
    except OSError:
        pass
    else:
        raise AssertionError("app root must be read-only")
    source = ROOT / "source" / "budget.db"
    env = {"PATH": "/work/bin:" + os.defpath, "PYTHONDONTWRITEBYTECODE": "1",
           "DATABASE_PATH": str(source), "BACKUP_DIR": "/work/backups", "BACKUP_KEEP": "2",
           "LOG_LEVEL": "error", "CONFIG_SNAPSHOT_PATH": "/work/input",
           "OFFSITE_HOST": "backup@synthetic.invalid", "SSH_KEY_PATH": "/work/input/key",
           "SSH_KNOWN_HOSTS_PATH": "/work/input/known_hosts"}
    env.update({name: os.environ[name] for name in ("SOURCE_SHA", "APP_IMAGE", "BACKUP_IMAGE")})
    (ROOT / "input/config.env").write_bytes(b"synthetic-config\r\nraw=\xff\x00\n")
    (ROOT / "input/secrets.env").write_bytes(b"synthetic-private-secret\n")
    (ROOT / "input/key").write_bytes(b"synthetic-key-not-used\n")
    (ROOT / "input/known_hosts").write_bytes(b"synthetic-host-pin-not-used\n")
    (ROOT / "bin/ssh").write_text(FAKE_SSH)
    (ROOT / "bin/ssh").chmod(0o700)
    command(["/app/family-budget-service", "setup", "--family", "Synthetic smoke family",
             "--currency", "RUB", "--timezone", "Asia/Yekaterinburg", "--email", "smoke@example.invalid",
             "--first-name", "Smoke", "--last-name", "Test", "--password-stdin"],
            env, input=(secrets.token_urlsafe(24) + "\n").encode())
    archive = ROOT / "backups/k3s-archive"
    with closing(sqlite3.connect(source)) as live:
        live.execute("PRAGMA foreign_keys=ON")
        assert live.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        live.execute("PRAGMA wal_autocheckpoint=0")
        live.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        family, user = live.execute("SELECT family_id, id FROM users").fetchone()
        category = live.execute("SELECT id FROM categories WHERE type='expense' LIMIT 1").fetchone()[0]
        for index, amount in enumerate((12345, 98765, 100)):
            live.execute("""INSERT INTO transactions
                (id, amount_minor, description, date, type, category_id, user_id, family_id)
                VALUES (?, ?, ?, '2026-11-16', 'expense', ?, ?, ?)""",
                         ("smoke-" + str(index), amount, "Known WAL row " + str(index), category, user, family))
        live.commit()
        assert Path(str(source) + "-wal").stat().st_size > 0
        bare = ROOT / "bare.db"
        shutil.copyfile(source, bare)
        assert BACKUP.CHECK.inspect_snapshot(bare)["tables"]["transactions"]["count"] == 0
        reference = ROOT / "reference.db"
        with closing(sqlite3.connect(reference)) as destination:
            live.backup(destination)
        report = BACKUP.CHECK.inspect_snapshot(reference)
        assert report["tables"]["transactions"]["count"] == 3
        previous = None
        for _ in range(2):
            command([str(TOOLS / "k8s-backup.sh"), "nightly"], env)
            current = BACKUP.latest(archive)
            assert current != previous and BACKUP.latest(ROOT / "remote") == current
            previous = current
            directory = archive / "generations" / current
            value = BACKUP.complete(directory)
            assert value["sqlite"] == report and value["backup_keep"] == 2
            for key in ("source_sha", "app_image", "backup_image"):
                assert value[key] == env[key.upper()]
            for name in ("config.env", "secrets.env"):
                assert (directory / name).read_bytes() == (ROOT / "input" / name).read_bytes()
            assert BACKUP.CHECK.compare_snapshots(reference, directory / "budget.db") == report
            # Weekly must work without a database path or config/identity access.
            weekly = {key: value for key, value in env.items()
                      if key not in ("DATABASE_PATH", "CONFIG_SNAPSHOT_PATH", "SOURCE_SHA", "APP_IMAGE", "BACKUP_IMAGE")}
            command([str(TOOLS / "k8s-backup.sh"), "restore-check"], weekly)
            assert json.loads((archive / "STATUS.json").read_bytes())["status"] == "verified"
        assert len(list((archive / "generations").iterdir())) == 2
        assert len(list((ROOT / "backups").glob("backup_*.db"))) == 2
        BACKUP.CHECK.restore_snapshot(directory / "budget.db", ROOT / "restored")
        # Native CLI and wrapper must both fail closed for missing/corrupt input.
        corrupt = ROOT / "source/corrupt.db"
        corrupt.write_bytes(b"synthetic corrupt SQLite")
        missing = ROOT / "source/missing.db"
        for bad in (missing, corrupt):
            bad_env = env | {"DATABASE_PATH": str(bad)}
            command(["/app/family-budget-service", "backup"], bad_env, ok=False)
            command([str(TOOLS / "k8s-backup.sh"), "nightly"], bad_env, ok=False)
            assert BACKUP.latest(archive) == current and BACKUP.latest(ROOT / "remote") == current
        assert not missing.exists()
        # A damaged remote generation cannot pass the packaged weekly restore.
        remote_db = ROOT / "remote/generations" / current / "budget.db"
        original = remote_db.read_bytes()
        remote_db.write_bytes(b"synthetic remote corruption")
        command([str(TOOLS / "k8s-backup.sh"), "restore-check"], weekly, ok=False)
        remote_db.write_bytes(original)
        command([str(TOOLS / "k8s-backup.sh"), "restore-check"], weekly)
    assert not list(archive.glob(".work-*"))
    assert archive.stat().st_uid == os.geteuid() and stat.S_IMODE(archive.stat().st_mode) == 0o2700
    for path, mode in ((ROOT, 0o777), (ROOT / "backups", 0o2777)):
        assert path.stat().st_uid == 0 and stat.S_IMODE(path.stat().st_mode) == mode
    for path in archive.rglob("*"):
        assert stat.S_IMODE(path.stat().st_mode) == (0o2700 if path.is_dir() else 0o600)


if __name__ == "__main__":
    main()
