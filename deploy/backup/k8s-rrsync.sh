#!/usr/bin/env bash
# Future forced command for the scoped backup key. Install only by operator.
# The private root and .lock must already exist, owned by the restricted user.
# rrsync validates SSH_ORIGINAL_COMMAND; never evaluate it in a shell here.
set -euo pipefail
umask 077
exec flock --shared --nonblock /mnt/storage/backups/ffs/k3s/.lock \
    /usr/bin/rrsync -no-del /mnt/storage/backups/ffs/k3s
