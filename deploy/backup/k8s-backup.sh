#!/usr/bin/env bash
# Both jobs enter the same Python-held flock. Never source archived config.
set -euo pipefail
umask 077
ulimit -c 0
ulimit -n 256
ulimit -t 900
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
JOB_TIMEOUT_SECONDS=${JOB_TIMEOUT_SECONDS:-1800}
if [[ ! $JOB_TIMEOUT_SECONDS =~ ^[1-9][0-9]{0,3}$ ]] || (( JOB_TIMEOUT_SECONDS > 3600 )); then
    echo 'Invalid backup job timeout' >&2
    exit 1
fi
exec timeout --signal=TERM --kill-after=15s "${JOB_TIMEOUT_SECONDS}s" \
    python3 "$SCRIPT_DIR/k8s-backup.py" "$@"
