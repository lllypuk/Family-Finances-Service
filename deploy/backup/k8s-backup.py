#!/usr/bin/env python3
"""Private SQLite generations over an rsync-only SSH transport.

Required for both jobs: BACKUP_DIR, BACKUP_KEEP, OFFSITE_HOST, SSH_KEY_PATH,
SSH_KNOWN_HOSTS_PATH. Nightly also needs DATABASE_PATH, CONFIG_SNAPSHOT_PATH
(flat directory containing config.env and secrets.env), APP_IMAGE, BACKUP_IMAGE,
SOURCE_SHA. Config files are archived as bytes, never parsed or sourced.
SERVER_BINARY is an absolute executable path (default /app/family-budget-service).
Weekly restore-check does not open DATABASE_PATH or the mounted config snapshot.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import uuid


SPEC = importlib.util.spec_from_file_location("sqlite_check", Path(__file__).with_name("sqlite-check.py"))
CHECK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECK)
GENERATION = re.compile(r"g-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")
IMAGE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9./:_-]*@sha256:[0-9a-f]{64}")
PAYLOAD = {"budget.db", "config.env", "secrets.env"}
FILES = PAYLOAD | {"manifest.json"}
ARCHIVE_NAME = "k3s-archive"


def require(condition):
    if not condition:
        raise CHECK.SnapshotError("backup contract failed")


def positive(value):
    require(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,8}", value) is not None)
    return int(value)


def regular(path, nonempty=True):
    """Pin a regular input through no-follow directory traversal, including live DB."""
    path = CHECK.checked_path(path)
    with CHECK.directory_fd(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and (not nonempty or info.st_size > 0))
        return fd
    except BaseException:
        os.close(fd)
        raise


def read(path, limit=4 * 1024 * 1024):
    with os.fdopen(regular(path, nonempty=False), "rb") as source:
        value = source.read(limit + 1)
    require(len(value) <= limit)
    return value


def write(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as destination:
        destination.write(value)
        destination.flush()
        os.fsync(destination.fileno())


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def status_file(root, value):
    value["recorded_at"] = datetime.now(timezone.utc).isoformat()
    atomic_file(root, "STATUS.json", encoded(value))


def checksum(path):
    with os.fdopen(regular(path, nonempty=False), "rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def private_directory(path):
    """Create our own child; never chmod a PVC mount or an existing foreign dir."""
    path = CHECK.checked_path(path)
    with CHECK.directory_fd(path.parent) as parent:
        try:
            os.mkdir(path.name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    with CHECK.directory_fd(path) as fd:
        info = os.fstat(fd)
        # fsGroup/setgid PVC roots propagate S_ISGID to child directories. It
        # grants no access; require owner-only rwx and reject every other bit.
        require(info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) & ~stat.S_ISGID == 0o700)
    return path


@contextmanager
def locked(root):
    fd = os.open(root / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def atomic_file(root, name, value):
    temporary = root / (".new-" + uuid.uuid4().hex)
    try:
        write(temporary, value)
        os.replace(temporary, root / name)
        with CHECK.directory_fd(root) as fd:
            os.fsync(fd)
    finally:
        temporary.unlink(missing_ok=True)


def generation(value):
    require(isinstance(value, str) and GENERATION.fullmatch(value) is not None)
    return value


def latest(root):
    value = read(root / "LATEST", 128).decode("ascii")
    require(value.endswith("\n"))
    return generation(value[:-1])


def manifest(directory, expected=None):
    data = read(directory / "manifest.json")
    if expected is not None:
        require(hashlib.sha256(data).hexdigest() == expected)
    value = json.loads(data)
    require(set(value) == {"format", "generation", "backup_keep", "source_sha", "app_image",
                           "backup_image", "files", "sqlite"})
    require(value["format"] == 1 and type(value["backup_keep"]) is int)
    positive(str(value["backup_keep"]))
    generation(value["generation"])
    require(re.fullmatch(r"[0-9a-f]{40}", value["source_sha"]) is not None)
    require(IMAGE.fullmatch(value["app_image"]) is not None
            and IMAGE.fullmatch(value["backup_image"]) is not None)
    require(set(value["files"]) == PAYLOAD)
    for name, digest in value["files"].items():
        require(DIGEST.fullmatch(digest) is not None and checksum(directory / name) == digest)
    require(CHECK.inspect_snapshot(directory / "budget.db") == value["sqlite"])
    return value


def complete(directory):
    marker = read(directory / "COMPLETE", 65).decode("ascii")
    require(marker.endswith("\n") and DIGEST.fullmatch(marker[:-1]) is not None)
    value = manifest(directory, marker[:-1])
    require(value["generation"] == directory.name)
    require({p.name for p in directory.iterdir()} == FILES | {"COMPLETE"})
    return value


def prune(root, keep):
    """Only validated COMPLETE generations in the new archive are eligible.

    The host calls this with its fixed scoped root. Unknown directories, legacy
    backup_*.db and incomplete generations are never deletion candidates.
    """
    current = latest(root)
    complete(root / "generations" / current)
    candidates = []
    for path in (root / "generations").iterdir():
        if GENERATION.fullmatch(path.name) is None or path.is_symlink():
            continue
        try:
            complete(path)
        except (OSError, ValueError, TypeError, CHECK.SnapshotError, sqlite3.Error):
            continue
        candidates.append(path.name)
    # Always preserve LATEST even if a host clock ran backwards.
    retained = {current}
    for name in sorted(candidates, reverse=True):
        if len(retained) < keep:
            retained.add(name)
    for name in candidates:
        # A newly uploaded COMPLETE can precede its LATEST publication. Host
        # retention must not collect it in that interval. Generation clocks are
        # required to advance; nightly refuses a backwards local clock below.
        if name not in retained and name < current:
            shutil.rmtree(root / "generations" / name)


class Transport:
    def __init__(self, env, scratch):
        self.host = env["OFFSITE_HOST"]
        require(re.fullmatch(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_-]*@)?[a-zA-Z0-9][a-zA-Z0-9.-]*",
                             self.host) is not None)
        key = CHECK.checked_path(env["SSH_KEY_PATH"])
        hosts = CHECK.checked_path(env["SSH_KNOWN_HOSTS_PATH"])
        for path in (key, hosts):
            os.close(regular(path))
        require(stat.S_IMODE(key.stat().st_mode) & 0o077 == 0)
        port = positive(env.get("SSH_PORT", "22"))
        require(port <= 65535)
        self.shell = shlex.join(["ssh", "-F", "/dev/null", "-i", str(key), "-p", str(port),
                                 "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                                 "-o", "PasswordAuthentication=no", "-o", "StrictHostKeyChecking=yes",
                                 "-o", "UserKnownHostsFile=" + str(hosts), "-o", "ConnectTimeout=15",
                                 "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
                                 "-o", "LogLevel=ERROR"])
        self.log = scratch / "transport.log"

    def transfer(self, source, destination):
        with self.log.open("ab") as log:
            subprocess.run(["rsync", "--recursive", "--perms", "--times", "--checksum", "--chmod=D700,F600",
                            "--no-links", "--no-specials", "--no-devices", "--safe-links",
                            # rrsync must see/validate the remote args (-s is
                            # forbidden). Remote paths contain fixed names and
                            # validated generation IDs only, never user text.
                            "--no-protect-args", "--timeout=60", "--mkpath", "--delay-updates",
                            "-e", self.shell, "--", source, destination],
                           stdout=log, stderr=log, timeout=300, check=True)

    def upload(self, path, remote):
        self.transfer(str(path), self.host + ":./" + remote)

    def download(self, remote, path):
        self.transfer(self.host + ":./" + remote, str(path))

    def payload(self, name, target, marker=False):
        generation(name)
        target.mkdir(mode=0o700)
        for filename in sorted(FILES | ({"COMPLETE"} if marker else set())):
            self.download("generations/" + name + "/" + filename, target / filename)


def copy_snapshot(source, target):
    # A concurrent API prune/removal/replacement before or during copy must fail,
    # even if our pinned descriptor would still yield readable unlinked bytes.
    with CHECK.snapshot_file(source) as fd:
        with os.fdopen(os.dup(fd), "rb") as origin:
            out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(out, "wb") as destination:
                shutil.copyfileobj(origin, destination)
                destination.flush()
                os.fsync(destination.fileno())


def native_snapshot(env, scratch):
    source = CHECK.checked_path(env["DATABASE_PATH"])
    os.close(regular(source))  # Never let SQLite create a missing database.
    binary = CHECK.checked_path(env.get("SERVER_BINARY", "/app/family-budget-service"))
    output = scratch / "native.stdout"
    with output.open("xb") as stdout, (scratch / "native.stderr").open("xb") as stderr:
        subprocess.run([str(binary), "backup"], env=env, stdout=stdout, stderr=stderr,
                       timeout=300, check=True)
    lines = re.findall(rb"^backup (backup_[0-9]{8}_[0-9]{9}\.db) created \([1-9][0-9]* bytes\)$",
                       read(output), re.MULTILINE)
    require(len(lines) == 1)
    return CHECK.checked_path(env["BACKUP_DIR"]) / lines[0].decode("ascii")


def nightly(env, root, scratch, transport, keep):
    name = generation("g-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ-") + uuid.uuid4().hex)
    if os.path.lexists(root / "LATEST"):
        require(name > latest(root))
    # Validate accepted identity and mounted configuration before calling the CLI.
    require(re.fullmatch(r"[0-9a-f]{40}", env["SOURCE_SHA"]) is not None)
    require(IMAGE.fullmatch(env["APP_IMAGE"]) is not None
            and IMAGE.fullmatch(env["BACKUP_IMAGE"]) is not None)
    config = CHECK.checked_path(env["CONFIG_SNAPSHOT_PATH"])
    payload = scratch / "payload"
    payload.mkdir(mode=0o700)
    for filename in ("config.env", "secrets.env"):
        write(payload / filename, read(config / filename))
    copy_snapshot(native_snapshot(env, scratch), payload / "budget.db")
    report = CHECK.restore_snapshot(payload / "budget.db", scratch / "restore")
    value = {"format": 1, "generation": name, "backup_keep": keep,
             "source_sha": env["SOURCE_SHA"], "app_image": env["APP_IMAGE"],
             "backup_image": env["BACKUP_IMAGE"], "sqlite": report,
             "files": {filename: checksum(payload / filename) for filename in sorted(PAYLOAD)}}
    write(payload / "manifest.json", encoded(value))
    digest = checksum(payload / "manifest.json")
    transport.upload(str(payload) + "/", "generations/" + name + "/")
    # Read back every byte, including raw config/secrets, before declaring complete.
    readback = scratch / "readback"
    transport.payload(name, readback)
    require(manifest(readback, digest) == value)
    CHECK.restore_snapshot(readback / "budget.db", scratch / "readback-restore")
    write(payload / "COMPLETE", (digest + "\n").encode())
    transport.upload(payload / "COMPLETE", "generations/" + name + "/COMPLETE")
    transport.download("generations/" + name + "/COMPLETE", readback / "COMPLETE")
    require(read(readback / "COMPLETE") == read(payload / "COMPLETE"))
    generations = private_directory(root / "generations")
    os.rename(payload, generations / name)
    write(scratch / "LATEST", (name + "\n").encode())
    # Rsync's delayed update renames this single file atomically on the receiver.
    # No transfer or remote command follows this publication step.
    # Address the root directory, not an existing leaf pinned by newer rrsync.
    # --checksum above also prevents a same-size/same-second LATEST being skipped.
    transport.upload(scratch / "LATEST", "")
    atomic_file(root, "LATEST", (name + "\n").encode())
    return name


def restore_check(root, scratch, transport):
    transport.download("LATEST", scratch / "LATEST")
    name = latest(scratch)
    target = scratch / name
    transport.payload(name, target, marker=True)
    complete(target)
    CHECK.restore_snapshot(target / "budget.db", scratch / "restore")
    return name


def run(command, env):
    require(command in ("nightly", "restore-check"))
    keep = positive(env["BACKUP_KEEP"])
    backups = CHECK.checked_path(env["BACKUP_DIR"])
    root = private_directory(backups / ARCHIVE_NAME)
    with locked(root):
        # Temporary plaintext is always in the private archive, never /tmp.
        try:
            with tempfile.TemporaryDirectory(prefix=".work-", dir=root) as temp:
                scratch = Path(temp)
                transport = Transport(env, scratch)
                if command == "nightly":
                    name = nightly(env, root, scratch, transport, keep)
                    # Publication succeeded. Cleanup errors are status, not a failed
                    # backup with an already advanced LATEST. Host retention is separate.
                    try:
                        prune(root, keep)
                        status = "complete"
                    except (OSError, ValueError, CHECK.SnapshotError, sqlite3.Error):
                        status = "complete-retention-pending"
                else:
                    name = restore_check(root, scratch, transport)
                    status = "verified"
                status_file(root, {"job": command, "status": status, "generation": name})
        except Exception:
            status_file(root, {"job": command, "status": "failed"})
            raise


def interrupted(_signal, _frame):
    raise TimeoutError("backup interrupted")


def main():
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        require(len(sys.argv) == 2)
        run(sys.argv[1], dict(os.environ))
    except (OSError, ValueError, KeyError, TypeError, CHECK.SnapshotError, sqlite3.Error,
            subprocess.SubprocessError):
        # Paths, SQL diagnostics, process stdout and config bytes stay private.
        print("FFS backup job failed; LATEST publication was not confirmed", file=sys.stderr)
        return 1
    print("FFS backup job completed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
