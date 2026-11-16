#!/usr/bin/env bash
# Publish one accepted source as an app/backup pair; no cluster or SSH access.
set -euo pipefail
: "${CI_COMMIT_SHA:?full source SHA required}"
: "${CI_REGISTRY_IMAGE:?registry repository required}"
: "${FFS_VERSION_TAG:?version required}"
: "${FFS_MOVING_TAG:?moving tag required}"
[[ $CI_COMMIT_SHA =~ ^[0-9a-f]{40}$ ]]
[[ $(git rev-parse HEAD) == "$CI_COMMIT_SHA" ]]
[[ $FFS_VERSION_TAG =~ ^(main-[0-9a-f]{7,40}|v[0-9]+\.[0-9]+\.[0-9]+)$ ]]
[[ $FFS_MOVING_TAG == main || $FFS_MOVING_TAG == latest ]]

# Docker obtains RepoDigests from the push/pull, never from the local config ID.
immutable_ref() {
    local repository=$1 version=$2 ref
    docker pull "$repository:$version" >&2 || return 1
    ref=$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$repository:$version" \
        | awk -v prefix="$repository@sha256:" 'index($0, prefix) == 1 {print; exit}') || return 1
    [[ $ref == "$repository@sha256:"* && ${ref##*@sha256:} =~ ^[0-9a-f]{64}$ ]] || return 1
    printf '%s' "$ref"
}

verify_labels() {
    local image=$1
    [[ $(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image") == "$CI_COMMIT_SHA" ]]
    [[ $(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$image") == "$FFS_VERSION_TAG" ]]
}

docker build --pull --provenance=false -f docker/Dockerfile \
    --build-arg "VERSION=$FFS_VERSION_TAG" --build-arg "SOURCE_SHA=$CI_COMMIT_SHA" \
    -t "$CI_REGISTRY_IMAGE:$FFS_VERSION_TAG" .
verify_labels "$CI_REGISTRY_IMAGE:$FFS_VERSION_TAG"
docker push "$CI_REGISTRY_IMAGE:$FFS_VERSION_TAG"
app=$(immutable_ref "$CI_REGISTRY_IMAGE" "$FFS_VERSION_TAG")
verify_labels "$app"
backup_repository=$CI_REGISTRY_IMAGE/backup
docker build --pull --provenance=false -f deploy/backup/Dockerfile.k8s \
    --build-arg "APP_IMAGE=$app" --build-arg "SOURCE_SHA=$CI_COMMIT_SHA" \
    --build-arg "VERSION=$FFS_VERSION_TAG" -t "$backup_repository:$FFS_VERSION_TAG" .
verify_labels "$backup_repository:$FFS_VERSION_TAG"
bash deploy/backup/k8s-image-smoke.sh "$app" "$backup_repository:$FFS_VERSION_TAG"
docker push "$backup_repository:$FFS_VERSION_TAG"
backup=$(immutable_ref "$backup_repository" "$FFS_VERSION_TAG")
verify_labels "$backup"
for repository in "$CI_REGISTRY_IMAGE" "$backup_repository"; do
    docker tag "$repository:$FFS_VERSION_TAG" "$repository:$FFS_MOVING_TAG"
    docker push "$repository:$FFS_MOVING_TAG"
done

# Only a fully verified pair produces the downstream deploy contract.
mkdir -p build
temporary=$(mktemp build/images.env.XXXXXX)
trap 'rm -f "$temporary"' EXIT
printf 'SOURCE_SHA=%s\nAPP_SOURCE_SHA=%s\nBACKUP_SOURCE_SHA=%s\nAPP_IMAGE=%s\nBACKUP_IMAGE=%s\nAPP_DIGEST=%s\nBACKUP_DIGEST=%s\nRELEASE_VERSION=%s\n' \
    "$CI_COMMIT_SHA" "$CI_COMMIT_SHA" "$CI_COMMIT_SHA" "$app" "$backup" \
    "${app##*@}" "${backup##*@}" "$FFS_VERSION_TAG" > "$temporary"
mv "$temporary" build/images.env
