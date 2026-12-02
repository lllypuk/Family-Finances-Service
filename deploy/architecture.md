# deploy

**Stage deployment** is `k8s/`: one SQLite writer, fail-closed render and first apply
app0/jobs suspended. See `k8s/README.md` for actual preflight, fencing, final snapshot,
isolated restore/diff, migration rehearsal, route switch and rollback after writes.
DevOps alone bootstraps namespace/RBAC/Secrets and executes runtime; all real
manual/nightly/weekly/offsite proofs remain pending until documented evidence.

`deploy/backup/README.md` documents the same-source tooling image, native backup
in actual /backups with mandatory actual KEEP, private complete generations,
readback/isolated restore, scoped RAID root and separate host pruning. Raw secret
bytes never enter Git/CI logs/artifacts. Do not alter API/root backup retention,
chmod mount roots or delete old data/WAL/SHM/backups/images during migration.

CI publishes paired app/backup immutable refs on main without deploy. Ordinary
FFS deploy is only protected vX.Y.Z after FFS_STAGE_RESTORE_COMPLETE=true, using
scoped KUBECONFIG and nonsecret FFS_STAGE_CONFIG. No early server tag. Android
APK SSH publishing and GitHub mirror remain; FFS CI no longer invokes release.sh.

**Legacy deployment tools** remain in `deploy/`: `docker-compose.yml` (`app` pulled from `registry.gitlab.shatrov.tech` + Caddy),
`docker-compose.proxied.yml` (the overlay for mini-server, where 80/443 belong to the shatrov.tech Caddy: the
bundled Caddy goes into the `own-tls` profile and `app` joins the external network `edge` as `ffs`),
`caddy/Caddyfile`, `.env.example`, `release.sh` and the `install`/`uninstall`/`health-check` scripts — see
`deploy/README.md`. The `.env` on the server holds the machine's layout and `FFS_IMAGE`; a deploy rewrites that
one line when the legacy release script is used, so it never travels from the repository.
Legacy backups use the `backup` subcommand from host cron; restore is an operator
procedure with writer fencing and retained originals, not a live DB copy.
Prometheus `/metrics` is on a second listener: `METRICS_ADDR` and the `prometheus.io/*` labels live in
`docker-compose.yml` (topology, not `.env`), the port is not published, and the dev compose leaves it off.
Screenshot recognition: `LLM_*` are passed through `environment:` from `.env` (empty = off, `503`); on mini it is
`LLM_PROVIDER=yandex` (the key is the one secret in `.env`). The upload route needs its own body limit in the Caddy in
front — `caddy/Caddyfile` has it, the production vhost lives in the landing repository (`deploy/README.md`).
