# SQLite backup and isolated restore

These tools package the existing server backup command; API/domain/schema and
legacy backup retention stay the same. The [k3s migration runbook](../../k8s/README.md)
covers first restore, source fencing, routing and rollback. Runtime execution,
remote installation and scheduled-night evidence belong to DevOps T0060.
No real database, source env, SSH host or cluster is needed for local tests.

## Tools and image identity

| Tool | Contract |
|---|---|
| `sqlite-check.py inspect SNAPSHOT` | Existing standalone regular DB, read-only, integrity/FK/FFS schema/one family/clean migration checks; schema and all table counts/hashes only |
| `sqlite-check.py compare SNAPSHOT OTHER` | Logical schema/row equality, independent of VACUUM page layout; nonzero on mismatch |
| `sqlite-check.py restore SNAPSHOT NEW_DIRECTORY` | Validate first, exclusively create directory 0700 and budget.db 0600, verify restored contents; never overwrite |
| `k8s-backup.sh nightly` | Native backup → private copy → verify/restore → immutable generation → rsync/readback/restore → COMPLETE → atomic LATEST |
| `k8s-backup.sh restore-check` | Exact remote LATEST, manifest, marker and payload verified/restored in isolated scratch; no live DB access |
| `k8s-rrsync.sh` | Host forced-command key, shared lock, rrsync -no-del scoped to fixed RAID root |
| `k8s-offsite-prune.py` | Separate host-only timer, exclusive lock, verified actual KEEP, fixed root only |

Both OCI images must have the same accepted full SOURCE_SHA and VERSION. Build
the backup Dockerfile from the published immutable app `@sha256:` ref: it inherits
the actual server binary/migrations and checks build-info. Mutable parent refs
are rejected. Only unpublished local MR smoke allows a `ffs-local-app:*` parent
with explicit LOCAL_SMOKE=1. Neither local config IDs nor fixture digests prove
registry identity. Full protocol details: [PROTOCOL.md](PROTOCOL.md).

## Inputs, secrets and retention

Both jobs require actual BACKUP_DIR, mandatory positive BACKUP_KEEP, OFFSITE_HOST,
SSH_KEY_PATH and SSH_KNOWN_HOSTS_PATH. SSH_PORT defaults to 22; manifests currently
use that port, so confirm the actual endpoint supports it before runtime. Pin
known_hosts; BatchMode, IdentitiesOnly, StrictHostKeyChecking are mandatory.
No arbitrary shell or delete transport. Paths are absolute and reject traversal,
symlinks and control characters. Secret key files must be private regular files.
Kubernetes init materializes projected Secret bytes into an owned private child;
never chmod a Secret/mount root to bypass these checks. A pair of projected Secret
files is pinned to one ..data revision; rotation during preparation fails closed.
An inherited setgid bit is allowed on owned owner-only archive directories;
root PVC permissions remain unchanged.

Nightly additionally needs existing DATABASE_PATH, immutable APP_IMAGE/BACKUP_IMAGE,
full SOURCE_SHA and CONFIG_SNAPSHOT_PATH. The snapshot has flat `config.env` and
`secrets.env` files supplied by DevOps from the accepted actual configuration,
including any rotation. Bytes are copied without parsing/sourcing and never
printed or put in argv. Renderer nonsecret config is separate from these files.
Do not commit real snapshots, env, DB, manifests carrying secrets, keys or tokens.

The native backup uses actual /backups and actual KEEP, so API listing/download
and `ffs_backup_latest_file_timestamp_seconds` still see nightly snapshots.
Native root `backup_*.db` pruning remains unchanged. Private archive retention
only touches owned `BACKUP_DIR/k3s-archive/generations`; it never removes legacy
root snapshots or unknown/incomplete directories. Preserve ALL old files before
the first native command, which may apply its original root retention policy.
Complete generations local/offsite use the same actual KEEP, preserving LATEST.
Host pruning converges after its separate timer; the SSH backup key cannot prune.

Both jobs use umask077, the shared nonblocking flock, bounded subprocess/SSH/rsync
timeouts and private scratch. Cron concurrency Forbid is per CronJob; flock
protects nightly vs weekly and manual duplicates. Inspect exit/STATUS.json;
`complete-retention-pending` means a published backup needs local prune attention.
SIGKILL may leave incomplete scratch, which requires operator investigation.
Loss of acknowledgement at the final remote LATEST rename is uncertain publication:
verify remote state before any operator retry, never blindly roll it back. No
automatic retries for failed upload/publication are promised.

## Standalone restore recipe

Use only a quiescent standalone snapshot without WAL/SHM/journal, never a live DB.
Absolute paths must contain no symlinks/traversal. SOURCE_SNAPSHOT points to a
validated transfer copy, RESTORE_TARGET is an absent directory OUTSIDE its
parent, and EVIDENCE_DIR is an existing private directory. No source/live mount
may be present in the offline restore consumer. From the repo root:

<!-- executable-example: isolated-restore -->
```bash
set -euo pipefail
umask 077
: "${SOURCE_SNAPSHOT:?standalone snapshot required}"
: "${RESTORE_TARGET:?new isolated directory required}"
: "${EVIDENCE_DIR:?private evidence directory required}"
python3 deploy/backup/sqlite-check.py inspect "$SOURCE_SNAPSHOT" > "$EVIDENCE_DIR/source.json"
python3 deploy/backup/sqlite-check.py restore "$SOURCE_SNAPSHOT" "$RESTORE_TARGET" > "$EVIDENCE_DIR/restored.json"
python3 deploy/backup/sqlite-check.py compare "$SOURCE_SNAPSHOT" "$RESTORE_TARGET/budget.db" > "$EVIDENCE_DIR/compared.json"
diff -u "$EVIDENCE_DIR/source.json" "$EVIDENCE_DIR/restored.json"
diff -u "$EVIDENCE_DIR/source.json" "$EVIDENCE_DIR/compared.json"
```

All commands must exit zero. Reports contain every table's count/type-aware row
hash, schema hash and migration version, without row values. Restore refuses an
existing target, empty/missing/corrupt/dirty/unsafe source; it never removes live
sidecars. A report mismatch stops the transfer. Keep reports private as metadata.
For archived generations verify COMPLETE = SHA256(manifest.json), manifest
identity and every payload checksum before this recipe; use restore-check for
the automated generation verifier. A DB-only compare does not verify config.

Before starting the accepted app on stage, rehearse its automatic migrations on
another isolated copy. Compare the final restored DB against the source snapshot
before migrations, then compare post-migration stage against the expected rehearsal
result before user traffic. Health200/setup_complete/version are additional
checks, not row preservation evidence. Setup/reset-password are forbidden during
migration. Keep old backups with exact bytes/permissions and original data/WAL/SHM.
See the main runbook for compatibility and rollback after new writes.

## Future offsite installation and proofs (§6)

DevOps prepares only `/mnt/storage/backups/ffs/k3s` on RAID as 0700 owned by a
dedicated restricted user, with owned 0600 `.lock` and `generations/`. Never point
the key at `/mnt/storage`, another service or the old FFS archive. Install
operator-owned executable `k8s-rrsync.sh` outside that writable root, with
authorized_keys `restrict,command="/operator/path/k8s-rrsync.sh"`. Restrict key and
host pin by the actual preflight; no forwarding/general shell permissions.

Install `k8s-offsite-prune.py`, `k8s-backup.py`, `sqlite-check.py` together outside
the writable root (Python3.11+, rsync/rrsync/flock available). Run prune as archive
owner with an operator-managed host timer after nightly, not as a remote command
from the pod. Root is hardcoded, no argv/env overrides; actual keep comes from
verified LATEST manifest. Shared transport locks and exclusive prune prevent
deletion during transfers. Newer/unpublished/incomplete generations are preserved
for investigation, not silently counted or removed. Nothing here installs a timer.

After DevOps has fenced source writers and restored stage, run manual nightly
from the accepted rendered job template using DevOps privileges; wait and inspect
STATUS/readback/restore. Run weekly restore-check from its template and verify it
has no live data/runtime/config Secret mounts. Then collect a REAL scheduled
night and scheduled weekly restore evidence (timestamps, generation, manifest,
checksums, outcome, local/offsite complete counts, preserved LATEST/legacy files).
Pending DevOps: scoped-key negative check, RAID/readback proof, host prune and
actual scheduled execution. Unit tests use deterministic fake SSH and cannot
establish any of these runtime facts. Old timers remain installed until proof;
they are stopped during final transfer and while stage is the active writer.
No cloud policy/third copy is added and no old data/volumes/images are deleted.

## Local checks

`python3 -m unittest discover -s deploy/backup -v` exercises real synthetic
SQLite/WAL/native CLI/API freshness/isolated restore, corruption, locking,
retention and deterministic rsync failures. The k8s and delivery suites cover
render and CI gates. Their executable documentation examples also run offline.

Build unpublished app/backup with identical SOURCE_SHA/VERSION and run
`bash deploy/backup/k8s-image-smoke.sh APP_IMAGE BACKUP_IMAGE`. Disposable Docker
volumes only, UID1000 and prepared UID23456, readonly rootfs/capdrop/networknone,
two generations, both scripts, active WAL, restored app health plus logical
row equality, corrupt/missing negatives. Transport in this smoke is a local
bridge, with strict-SSH transport covered separately. No real .env/DB/keys.

Required repository gates and handoff format are in [k8s/README.md](../../k8s/README.md#локальные-гейты-и-передача).
