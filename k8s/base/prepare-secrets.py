#!/usr/bin/env python3
"""Materialize Kubernetes projected secrets in an owned private emptyDir child.

Atomic-writer symlinks are expected ONLY in /mounted. Backup helpers deliberately
reject symlinks, so give them byte-preserving regular files, never chmod a mount
root or source Secret. Weekly gets only SSH credentials, never runtime secrets.
"""

import os
from pathlib import Path
import stat
import sys


def read_member(directory, name):
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("invalid Secret member")
        value = source.read(4 * 1024 * 1024 + 1)
        if len(value) > 4 * 1024 * 1024:
            raise ValueError("oversized Secret member")
        return value


def revision_files(folder, names):
    """Pin the atomic-writer revision once, never follow per-file projections."""
    root = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    revision = None
    try:
        try:
            # Kubernetes ..data is the one expected symlink. Its target stays
            # pinned by this descriptor even if the projection is replaced.
            revision = os.open("..data", os.O_RDONLY | os.O_DIRECTORY, dir_fd=root)
        except FileNotFoundError:
            # Plain directories are also supported for offline smoke fixtures.
            return {name: read_member(root, name) for name in names}
        values = {name: read_member(revision, name) for name in names}
        pinned = os.fstat(revision)
        current = os.stat("..data", dir_fd=root)
        if (pinned.st_dev, pinned.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError("Secret projection changed during preparation")
        return values
    finally:
        if revision is not None:
            os.close(revision)
        os.close(root)


def prepare(mode, source=Path("/mounted"), target=Path("/private")):
    if mode not in ("nightly", "weekly"):
        raise ValueError("invalid job")
    os.umask(0o077)
    folders = {"ssh": ("key", "known_hosts")}
    if mode == "nightly":
        folders["config"] = ("config.env", "secrets.env")
    for folder, names in folders.items():
        values = revision_files(source / folder, names)
        directory = target / folder
        directory.mkdir(mode=0o700)  # A repeat must fail rather than reuse stale files.
        for name in names:
            with (directory / name).open("xb") as output:
                output.write(values[name])


if __name__ == "__main__":
    try:
        prepare(sys.argv[1])
    except (OSError, ValueError, IndexError):
        print("Secret preparation failed", file=sys.stderr)
        sys.exit(1)
