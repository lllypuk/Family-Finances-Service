#!/usr/bin/env python3
"""Materialize Kubernetes projected secrets in an owned private emptyDir child.

Atomic-writer symlinks are expected ONLY in /mounted. Backup helpers deliberately
reject symlinks, so give them byte-preserving regular files, never chmod a mount
root or source Secret. Weekly gets only SSH credentials, never runtime secrets.
"""

import os
from pathlib import Path
import sys


def prepare(mode, source=Path("/mounted"), target=Path("/private")):
    if mode not in ("nightly", "weekly"):
        raise ValueError("invalid job")
    os.umask(0o077)
    folders = {"ssh": ("key", "known_hosts")}
    if mode == "nightly":
        folders["config"] = ("config.env", "secrets.env")
    for folder, names in folders.items():
        directory = target / folder
        directory.mkdir(mode=0o700)  # A repeat must fail rather than reuse stale files.
        for name in names:
            value = (source / folder / name).read_bytes()
            with (directory / name).open("xb") as output:
                output.write(value)


if __name__ == "__main__":
    try:
        prepare(sys.argv[1])
    except (OSError, ValueError, IndexError):
        print("Secret preparation failed", file=sys.stderr)
        sys.exit(1)
