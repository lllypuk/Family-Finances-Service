# SQLite generation protocol

These helpers prepare the k3s backup contract; they do not install a timer, access
mini, deploy a workload or change existing backup/API retention. The image,
Kubernetes wiring and migration runbook are subsequent plan tasks.

Run `k8s-backup.sh nightly` or `k8s-backup.sh restore-check`. Both use a nonblocking
exclusive flock in `BACKUP_DIR/k3s-archive/.lock`, umask 077, a 900 CPU-second limit,
and a wall timeout of 1800 seconds (`JOB_TIMEOUT_SECONDS`: 1–3600). Each subprocess
has a 300-second timeout; rsync has a 60-second idle timeout and SSH a 15-second
connect timeout. TERM/INT clean up private scratch. SIGKILL/node loss can leave an
incomplete private scratch directory: it is not a completed backup and is not
automatically collected. Container memory/disk limits remain deployment concerns.

Both jobs require actual `BACKUP_DIR`, mandatory positive `BACKUP_KEEP`,
`OFFSITE_HOST` (`user@host` or host, no SSH options), `SSH_KEY_PATH`, and
`SSH_KNOWN_HOSTS_PATH`. `SSH_PORT` defaults to 22. Pin the real server host key;
SSH always uses StrictHostKeyChecking, BatchMode and IdentitiesOnly, without user
SSH config. Mount the readable private key with no group/other permissions.
Paths must be absolute with no symlinks, traversal or control characters. For
Kubernetes Secret volumes, mount individual files with subPath rather than pass
projected symlink paths. Do not make Secret files more permissive for these jobs.

Nightly additionally requires existing nonempty `DATABASE_PATH`, immutable
`APP_IMAGE` and `BACKUP_IMAGE` refs, accepted full 40-character `SOURCE_SHA`, and
`CONFIG_SNAPSHOT_PATH`. The latter is a mounted flat snapshot containing
`config.env` and `secrets.env`: exact actual nonsecret configuration and secret
bytes supplied by the operator. No source `.env` is opened. Files are never
sourced or parsed and their content is never passed in argv or printed. Their
SHA256 hashes, image refs and source identity are recorded in the manifest. The
renderer/image gates must establish that both images are built from that accepted
source. The job cannot infer deployed identity from an arbitrary mutable tag.

The native `/app/family-budget-service backup` command (or absolute
`SERVER_BINARY`) runs with the actual `BACKUP_DIR` and `BACKUP_KEEP`. Its stdout
and stderr are private scratch files. Exactly one anchored native success line
selects a filename; no directory scan or newest-file fallback is used. The root
snapshot remains visible to the existing API list and freshness collector. Native
CLI pruning of root `backup_*.db` remains unchanged. A concurrent API delete/prune
that removes or changes the selected file during copy aborts publication.

The job creates its own 0700 archive child without chmod of the PVC mount root.
It makes a 0600 private copy, verifies SQLite integrity/schema/rows, and performs
a real restore into a new isolated scratch directory. A generation contains:

- `budget.db`, `config.env`, `secrets.env`: exact snapshot and configuration bytes.
- `manifest.json`: format, generation ID, actual keep, images, source SHA, all file
  checksums, SQLite schema version/hash and every table's row count/content hash.
- `COMPLETE`: the SHA256 of the immutable manifest, added only after readback.

Rsync uploads a unique generation under the restricted root's `generations/`,
without delete, links, device or special-file support. The receiver's rrsync must
see remote arguments, so protected-argument mode is explicitly disabled. Remote
arguments consist only of fixed filenames and validated generation IDs. Every
uploaded payload file is downloaded again and checked, including config bytes;
the downloaded DB is restored again. The job uploads and reads back COMPLETE,
then publishes the single remote `LATEST` file via rsync's delayed atomic rename.
Local LATEST follows. No remote operation follows remote publication. Generation
contents are never reused or edited after completion. A backwards generation
clock relative to local LATEST aborts the job.

Failures before publication preserve both previous LATEST files. As with any
network commit, loss of the SSH acknowledgement during the final rename can
leave remote LATEST advanced while the local job cannot confirm it. The job
reports failure/uncertainty rather than attempting remote rollback or removing a
valid generation. Every published generation already passed readback and restore.
`STATUS.json` records the job, UTC time, outcome and confirmed generation without
data or credentials. A post-publication local retention error records
`complete-retention-pending` instead of misreporting a failed snapshot.

Weekly downloads the exact remote LATEST, its manifest, marker and payload into
private scratch, validates checksums/SQLite/table hashes and performs a real
isolated restore. It neither opens the live database nor uses app configuration,
app secrets or the app binary. Scratch and restored copies are removed afterward.

## Scoped offsite retention (future operator installation)

The only permitted host root is `/mnt/storage/backups/ffs/k3s` on RAID. Prepare it
as 0700 owned by the restricted backup user, with an owned 0600 `.lock`. Scope the
authorized key with `restrict,command="/operator/path/k8s-rrsync.sh"`; the supplied
wrapper takes a shared lock and invokes `/usr/bin/rrsync -no-del` on that fixed
root. No shell or forwarding privileges are required. Keep the wrapper and helper
code outside the writable archive and owned by the operator, not by the SSH key.
The backup job never executes an arbitrary remote shell command or deletion.

Install `k8s-offsite-prune.py`, `k8s-backup.py` and `sqlite-check.py` together on
the host with Python 3.11+ and run the prune helper as the archive owner through
an operator-managed timer after nightly. Nothing here installs/enables that timer.
The helper takes the exclusive root lock, checks LATEST/COMPLETE/DB/config hashes,
and reads the same actual keep from the current manifest. It has no configurable
root, command arguments, source env access or permission to collect legacy roots.
Local retention runs after each successful nightly; remote retention converges to
the same number after this host timer. Both preserve LATEST and ignore unknown or
incomplete directories. The host preserves COMPLETE generations newer than
LATEST because an upload can be between COMPLETE and final publication. Failed
unpublished generations require operator investigation, not automatic deletion.
The host's shared rsync lock prevents pruning files during an individual transfer.
Do not disable existing timers until the future manual/nightly/weekly proofs pass.

Tests: `python3 -m unittest discover -s deploy/backup -v`. All fixtures, passwords
and SSH pins are synthetic. Transport tests use real rsync/rrsync through fake
SSH, with deterministic failures. The API freshness test runs the real app on
ephemeral loopback ports against a temporary CLI-initialized database.
