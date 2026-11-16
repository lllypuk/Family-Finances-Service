#!/usr/bin/env python3
"""Host-only retention, never installed/executed remotely by the backup job.

Future operator timer must run as the owner of the private scoped root. Pair the
rrsync forced key with -no-del and /mnt/storage/backups/ffs/k3s; no shell access.
This helper's root is deliberately not configurable through argv/environment.
Retention comes only from the verified LATEST generation's actual BACKUP_KEEP.
No legacy roots, incomplete directories or root backup_*.db are removed.
"""

import importlib.util
import os
from pathlib import Path
import resource
import signal
import sys


SPEC = importlib.util.spec_from_file_location("k8s_backup", Path(__file__).with_name("k8s-backup.py"))
BACKUP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BACKUP)
ROOT = Path("/mnt/storage/backups/ffs/k3s")


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CPU, (900, 900))
    signal.signal(signal.SIGALRM, BACKUP.interrupted)
    signal.alarm(1800)
    try:
        BACKUP.require(len(sys.argv) == 1)
        BACKUP.require(ROOT.is_dir())  # Do not create a missing offsite root.
        root = BACKUP.private_directory(ROOT)
        with BACKUP.locked(root):
            value = BACKUP.complete(root / "generations" / BACKUP.latest(root))
            BACKUP.prune(root, value["backup_keep"])
    except (OSError, ValueError, TypeError, BACKUP.CHECK.SnapshotError, BACKUP.sqlite3.Error):
        print("FFS scoped offsite retention failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
