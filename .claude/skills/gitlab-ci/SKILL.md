---
name: gitlab-ci
description: GitLab CI pipeline, runner, GitHub mirror and pinned tool/image versions — read before editing .gitlab-ci.yml, docker/Dockerfile digests or deploy/docker-compose.yml
---

# CI

**CI is GitLab (`.gitlab-ci.yml`), the repository lives on `gitlab.shatrov.tech`**; GitHub is a read-only
mirror with no workflows, pushed by the `mirror:github` job over a GitHub deploy key (the native GitLab push
mirror hands out its public key only in the UI, which no script can pick up). The push is deliberately not
forced: a divergence means somebody wrote to the mirror by hand, and that should turn a job red rather than
disappear. The pipeline runs golangci-lint (`fmt --diff` + `run`), `shellcheck -e SC1091`
over `deploy/**` (SC1091 is off: the libs are sourced through a computed path), `make test-coverage`,
`govulncheck`, `make build`, `docker compose config` for all three layouts and `caddy validate`. `gosec` is
part of golangci-lint here, not a separate job: run standalone it ignores the `//nolint:gosec` suppressions and
the `.golangci.yml` exclusions, and fails on lines the linter deliberately passes.
On an MR it builds the app and backup images without publication, curls app `/health`
and runs the mandatory real offline WAL/restore smoke with both images, including
UID1000/23456 and missing/corrupt negatives. `validate:backup` runs synthetic native
CLI/SQLite/rsync contracts; `validate:k8s` runs render and CI rules/delivery tests.
On main and protected server vX.Y.Z pushes, `release-image` publishes both images
from the same full accepted SOURCE_SHA/version. The backup inherits the app registry
digest, checks build-info/labels and passes actual smoke before paired dotenv
`build/images.env` is produced. Both immutable refs/digests/source SHAs and version
are in that artifact; moving main/latest tags are not deployment pins.

Main never deploys runtime. First restore is a separate DevOps procedure on green-main
immutable refs, app0 and both jobs suspended BEFORE first apply. No early server tag.
Only a protected server vX.Y.Z push with FFS_STAGE_RESTORE_COMPLETE=true can run the
ordinary deploy. Protected file variables KUBECONFIG (ffs-ci scope) and FFS_STAGE_CONFIG
(actual nonsecret renderer JSON with fencing/restore attestations) are supplied by
DevOps. The job replaces only paired image identity, renders/checks, applies the
nonsecret namespace ffs set, waits rollout and checks public health setup/version,
all in resource_group ffs-stage. No Secrets/RBAC/exec/SSH/live-DB operations in that
delivery. Runtime bootstrap/Secrets, first restore, routes and scheduled backup
evidence belong to DevOps; see [runbook](../../../k8s/README.md).

FFS SSH deploy is replaced; deploy/release.sh and compose/install stay legacy tools.
The .deploy-ssh template is still used by Android APK publication. app-v* signing,
APK/signature atomic delivery on mini, and GitHub mirror remain unchanged.
Both tag patterns (`.release-tags`, `.android-rules`) are exact on purpose: the Android client shares this
repository (decision A-13 in `docs/specs/005-api-only-redesign.md`) and releases under its own tag namespace,
which must not build or deploy the server — and a tag with a slash could not name a Docker image anyway.

The runner is a single instance-wide docker executor on home-server: `privileged = true`, `/certs/client`
(dind) and `/home/sasha/ci-cache:/ci-cache` (Go caches, hence `GOCACHE`/`GOMODCACHE` pointing there instead of
the `cache:` mechanism). Jobs carry no tags.

**Tool versions in CI are pinned exactly** (`GOLANGCI_LINT_VERSION`, `GOVULNCHECK_VERSION`),
never `@latest`; both `FROM` lines in `docker/Dockerfile` and the `caddy` image in `deploy/docker-compose.yml`
are pinned by digest, and `make caddy-validate` reads that digest back out of the compose file. Dependabot went
away with GitHub, so these digests are now bumped by hand — nothing watches them.
