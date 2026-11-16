#!/usr/bin/env bash
# Build separately, then run: k8s-image-smoke.sh APP_IMAGE BACKUP_IMAGE
# Uses only disposable named volumes (also works with a remote/dind daemon).
set -euo pipefail
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
app=${1:?app image required}
backup=${2:?backup image required}
containers=()
volumes=()
cleanup() {
    local item
    for item in "${containers[@]}"; do docker rm -f "$item" >/dev/null 2>&1 || true; done
    for item in "${volumes[@]}"; do docker volume rm "$item" >/dev/null 2>&1 || true; done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

revision=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$app")
version=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$app")
[[ $revision =~ ^[0-9a-f]{40}$ && -n $version ]]
[[ $(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$backup") == "$revision" ]]
[[ $(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$backup") == "$version" ]]
for image in "$app" "$backup"; do
    [[ $(docker image inspect --format '{{.Config.User}}' "$image") == 1000:1000 ]]
done

# Local images have no registry manifest digest. These explicitly synthetic refs
# use their immutable config IDs only as fixture identities, never release pins.
app_id=$(docker image inspect --format '{{.Id}}' "$app")
backup_id=$(docker image inspect --format '{{.Id}}' "$backup")
app_sum=$(docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --entrypoint sh "$app" -c 'sha256sum /app/family-budget-service /app/migrations/* /app/build-info')
backup_sum=$(docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --entrypoint sh "$backup" -c 'sha256sum /app/family-budget-service /app/migrations/* /app/build-info')
[[ $app_sum == "$backup_sum" ]]

for uid in 1000 23456; do
    volume=$(docker volume create)
    volumes+=("$volume")
    # Provision permissions before dropping all capabilities. The simulated PVC
    # mount stays root-owned and writable; jobs must create their own private child.
    docker run --rm -i --network none --read-only --user 0:0 \
        --mount "type=volume,src=$volume,dst=/work" --entrypoint python3 "$backup" -c '
import os, pathlib, sys
root = pathlib.Path("/work")
root.chmod(0o777)
for name in ("source", "backups", "input", "remote", "bin"):
    path = root / name
    path.mkdir(mode=0o700)
    if name == "backups":
        path.chmod(0o2777)
    else:
        os.chown(path, int(sys.argv[1]), int(sys.argv[1]))
(root / "smoke.py").write_bytes(sys.stdin.buffer.read())
(root / "smoke.py").chmod(0o444)
' "$uid" < "$SCRIPT_DIR/k8s-image-smoke.py"
    name="ffs-smoke-$volume"
    containers+=("$name")
    docker run --name "$name" --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges --user "$uid:$uid" --pids-limit 96 --memory 512m --cpus 2 \
        --tmpfs /tmp:rw,noexec,nosuid,size=64m --mount "type=volume,src=$volume,dst=/work" \
        -e "SOURCE_SHA=$revision" -e "SMOKE_VERSION=$version" \
        -e "APP_IMAGE=synthetic.invalid/local-app@$app_id" \
        -e "BACKUP_IMAGE=synthetic.invalid/local-backup@$backup_id" \
        --entrypoint python3 "$backup" /work/smoke.py
    # Boot the APP image, rather than only its inherited backup-image binary, on
    # a separate restored copy. No live source is mounted at the app data path.
    docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
        --user "$uid:$uid" --mount "type=volume,src=$volume,dst=/work" \
        --entrypoint sh "$backup" -c 'mkdir /work/app; cp /work/restored/budget.db /work/app/budget.db'
    app_name="ffs-app-$volume"
    containers+=("$app_name")
    docker run -d --name "$app_name" --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges --user "$uid:$uid" --pids-limit 96 --memory 256m --cpus 2 \
        --tmpfs /tmp:rw,noexec,nosuid,size=32m --mount "type=volume,src=$volume,dst=/work" \
        -e DATABASE_PATH=/work/app/budget.db -e BACKUP_DIR=/work/app -e LOG_LEVEL=error "$app" >/dev/null
    docker run --rm --network "container:$app_name" --read-only --cap-drop ALL \
        --security-opt no-new-privileges --entrypoint python3 "$backup" -c '
import json, sys, time, urllib.request
for attempt in range(40):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=1) as response:
            value = json.load(response)
        assert value["setup_complete"] is True and value["version"] == sys.argv[1]
        break
    except OSError:
        time.sleep(0.25)
else:
    raise SystemExit("restored app health failed")
' "$version"
    docker stop --time 15 "$app_name" >/dev/null
    docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
        --user "$uid:$uid" --mount "type=volume,src=$volume,dst=/work" \
        --entrypoint python3 "$backup" /app/backup/sqlite-check.py compare \
        /work/reference.db /work/app/budget.db >/dev/null
    echo "FFS image smoke passed: UID $uid, WAL rows and restored app verified"
done
