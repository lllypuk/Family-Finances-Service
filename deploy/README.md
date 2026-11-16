# Deployment

Current stage contracts: [k3s migration/rollback runbook](../k8s/README.md) and
[backup/isolated restore runbook](backup/README.md). Runtime migration and real
manual/night/weekly proofs remain pending DevOps. The compose installation below
is a preserved legacy layout, not the first-restore procedure for an existing family.

One family per instance ([spec 005](../docs/specs/005-api-only-redesign.md)). The image is built by
GitLab CI and pulled from `registry.gitlab.shatrov.tech`; nothing is compiled on the server.

| File | Purpose |
|---|---|
| `docker-compose.yml` | `app` (image from the registry) + `caddy`, network `172.20.0.0/16` |
| `docker-compose.proxied.yml` | overlay for a host where 80/443 already belong to another Caddy |
| `caddy/Caddyfile` | TLS, security headers, JSON access log, `log_skip @health` |
| `.env.example` | template for `.env` — `FFS_IMAGE`, layout, `DOMAIN`, paths, `BACKUP_KEEP`, `LLM_*` |
| `release.sh` | host-side update: registry login, DB snapshot, image swap, `up --wait` |
| `scripts/install.sh` | first install: Docker, firewall, `.env`, pull, `up` |
| `scripts/uninstall.sh` | removal, `--keep-data` keeps the database and backups |
| `scripts/health-check.sh` | `GET /health` with retries, for monitoring |

There are **no secrets** apart from `LLM_YANDEX_API_KEY` (see "Screenshot recognition"): authentication is bearer tokens stored in the database.

## Two layouts

`.env` decides, through `COMPOSE_FILE`, which one the machine runs — the file set is the same.

**Own TLS** (default): compose starts Caddy, which obtains a Let's Encrypt certificate for `DOMAIN`
and proxies to `app:8080`. The host must own ports 80 and 443.

**Behind a shared terminator** (`COMPOSE_FILE=docker-compose.yml:docker-compose.proxied.yml`): the
bundled Caddy moves into the `own-tls` profile and never starts, and `app` joins the external docker
network `edge`, where the other Caddy reaches it as `ffs:8080`. This is how **mini-server** runs it —
80 and 443 there belong to the shatrov.tech landing. Two consequences:

- `TRUSTED_PROXIES` is overridden with `FFS_EDGE_SUBNET`, the subnet of `edge`. `X-Forwarded-For`
  arrives from a container outside `internal`, and without this the login limiter would treat both
  users as one client.
- The headers in `caddy/Caddyfile` are not read at all. HSTS and CSP have to travel with the site
  block in the shared Caddy:

  ```caddyfile
  ffs.{$DOMAIN} {
    encode zstd gzip
    @recognize path /api/v1/transactions/recognize
    request_body @recognize {
      max_size 11MiB
    }
    @json not path /api/v1/transactions/recognize
    request_body @json {
      max_size 1MB
    }
    reverse_proxy ffs:8080
    header {
      -Server
      Strict-Transport-Security "max-age=31536000; includeSubDomains"
      Content-Security-Policy "default-src 'none'; frame-ancestors 'none'"
      X-Content-Type-Options "nosniff"
      Referrer-Policy "no-referrer"
    }
  }
  ```

## Requirements

Ubuntu 22.04/24.04, Debian 11/12 or Rocky/AlmaLinux 9; outbound network access. 256MB RAM is enough —
the server only runs the image. The registry is private, so the host needs `docker login
registry.gitlab.shatrov.tech` once, with a personal or deploy token that can read packages.

## Install

1. Point an A record for your domain at the external IP. For the own-TLS layout forward 80 and 443 to
   the host: Caddy needs both reachable from the internet to obtain a certificate.
2. Clone and run the installer as root:

   ```bash
   git clone ssh://git@gitlab.shatrov.tech:2222/home/family-finances-service.git
   cd family-finances-service
   sudo ./deploy/scripts/install.sh --domain ffs.shatrov.tech --email you@example.com
   ```

   The compose files and the Caddyfile are taken from the checkout you run it in; nothing is cloned.
   `curl … | sudo bash` does not work: the script sources `lib/*.sh` from its own directory.
   `--image` overrides the image, `--dry-run` prints every mutating command instead of running it,
   `--reinstall` moves an existing `/opt/family-budget` aside — without it a repeated run keeps
   `data/`, `backups/` and `.env`.

3. Create the family and the first admin over ssh (there is no HTTP bootstrap):

   ```bash
   cd /opt/family-budget && printf 'YourPassword1!\n' | docker compose exec -T app \
       /app/family-budget-service setup --family 'Family' --currency RUB \
       --timezone Europe/Moscow --email you@example.com \
       --first-name Name --last-name Surname --password-stdin
   ```

   Until this runs, `POST /api/v1/auth/login` answers `409 SETUP_REQUIRED` and `/health` reports
   `setup_complete: false` while staying `200`.

4. The second user is created by the admin over the API — `POST /api/v1/users`, no invites.

5. Add the daily backup to the host crontab:

   ```cron
   0 3 * * * cd /opt/family-budget && docker compose run --rm --no-deps -T app backup
   ```

   `run` starts a throwaway container, so the job works whether `app` is up, down or unhealthy.

## Layout on the server

```
/opt/family-budget/          # mini-server: /home/sasha/ffs
├── docker-compose.yml       # from deploy/, replaced by every deploy
├── docker-compose.proxied.yml
├── caddy/Caddyfile
├── release.sh
├── .env                     # stays on the server; CI rewrites one line, FFS_IMAGE
├── data/budget.db           # SQLite, mounted at /data
├── backups/                 # backup_<date>_<time>.db, mounted at /backups
└── logs/caddy/access.log    # own-TLS layout only, JSON, rolled at 100MB × 5
```

`data/`, `backups/` and `logs/` belong to `1000:1000` — the UID the image runs as. Docker creates a
missing bind-mount directory as root, and SQLite then cannot open the database.

`TRUSTED_PROXIES` is set in `environment:`, not in `.env` (`environment` overrides `env_file`, so a
copy under that name would be dead). In the own-TLS layout it is `FFS_INTERNAL_SUBNET`, the same
value the network is created with; in the proxied layout the overlay replaces it with
`FFS_EDGE_SUBNET`, the subnet of `edge`.

## Deploy

GitLab now publishes an app/backup pair on `main` (`main-<sha>` and `main`) without
runtime deployment. Both images carry the same full source SHA/version; the backup
image inherits the published app digest. The `release-image` artifact `build/images.env`
records immutable `APP_IMAGE`, `BACKUP_IMAGE`, their digests, `SOURCE_SHA`, both image
source SHAs and `RELEASE_VERSION` only after the actual WAL/restore image smoke passes.
MRs build and smoke both images without publishing them. Existing lint, coverage,
vulnerability, compose/Caddy, Android signing/APK delivery and GitHub mirror remain.

Ordinary FFS delivery is now k3s namespace `ffs`, only from a protected server tag
`vX.Y.Z`, using the protected file variables `KUBECONFIG` (the scoped CI identity from
`k8s/bootstrap/namespace-rbac.yaml`) and `FFS_STAGE_CONFIG` (actual nonsecret renderer
JSON, never source `.env`). DevOps creates Secrets/bootstrap separately. CI replaces
only the image identities in this JSON with this pipeline's publishing artifact,
checks normal-mode fencing/restore attestations, applies the nonsecret set, waits for
`deployment/ffs` rollout, and requires public `/health` to report `setup_complete: true`
and the release version. Apply, rollout and health share resource group `ffs-stage`.

Do not cut an early server tag. First restore uses immutable green-main image refs
with app replicas 0 and both CronJobs suspended, as described in [the runbook](../k8s/README.md)
and [render contract](../k8s/CONTRACT.md). Owner merge or a green main is not permission to start
a writer. Only after DevOps accepts the isolated rehearsal, final restore, source
writer fencing, route change and manual/night/weekly backup proofs may the protected variable
`FFS_STAGE_RESTORE_COMPLETE=true` enable ordinary tag delivery. Until then no CI
server deploy job runs. Neither `main`, MRs nor `app-v*` deploy the FFS runtime.

`release.sh` and compose/install files remain legacy reference tools; CI no longer
copies or invokes them for FFS. The `.deploy-ssh` template still publishes Android
APKs through the existing mini/Caddy path. The commands below describe legacy compose
rollback only; k3s migration rollback requires the separate DevOps runbook and a
consistent SQLite transfer after any new writes.

For a compatible unchanged legacy schema, rollback selects a retained previous image:

```bash
cd /home/sasha/ffs
grep FFS_IMAGE .env                      # what is running now
sed -i 's|^FFS_IMAGE=.*|FFS_IMAGE=registry.gitlab.shatrov.tech/home/family-finances-service:main-1a2b3c4d|' .env
docker compose up -d --wait
```

If the newer release migrated the database, restore the snapshot it took first — see below. Image
tags may be removed by registry cleanup. Save accepted source and target images before
migration; rebuilding an old commit does not preserve its original image digest.

### Rolling back across a migration

The old image refuses to start on a schema version it has no file for (`no migration found for
version 4`), so the schema is stepped down **before** `FFS_IMAGE` is swapped — with the image that
is still deployed:

```bash
cd /home/sasha/ffs
docker compose run --rm --no-deps -T app migrate             # current version
docker compose stop app                                      # иначе рестарт вернёт 004 своим Up()
docker compose run --rm --no-deps -T app migrate --to 2      # v0.3.0 (версия 4) → схема v0.2.0
```

The running container is stopped first on purpose: it migrated at startup and would not notice the
step down, but any restart of it before `FFS_IMAGE` is swapped re-applies `004` silently.

`003` only drops the unused `reports` table, so stepping back over it loses nothing. `004` is the
opposite case: it drops `budgets.recurring` and `budgets.series_id`, so every recurring budget
becomes an ordinary one and the link between the instances of a series is gone for good. If series
already exist, the rollback is a snapshot restore, not `migrate --to 2`.

`005` (v0.6.0) is the same kind: `migrate --to 4` drops `accounts`, `account_reconciliations` and every
`transactions.account_id`. Once accounts are in use, roll back by snapshot restore.

`006` (v0.7.0): `migrate --to 5` drops `holdings` and `holding_values` with the whole snapshot history.
Once holdings are in use, roll back by snapshot restore.

`007` (v0.8.0): `migrate --to 6` drops `holding_plans` — every holding's monthly plan is lost, holdings
and snapshots stay.

`008` (v0.9.0): `migrate --to 7` drops `account_balances` — every entered month-end balance is lost — and
recreates `account_reconciliations` empty (the bank figures were already dropped on the way up).

`009`: `migrate --to 8` changes nothing — the old image rewrites `expires_at` on a session's next touch.

## Backups

`family-budget-service backup` runs `VACUUM INTO` against the live database and keeps the newest
`BACKUP_KEEP` (default 30) files in `/backups`. The same retention applies to `POST /api/v1/backups`.
Off-site copies: `GET /api/v1/backups/{name}/download` from the phone, or `scp`.
Each successful copy logs `backup created` with `duration_ms` and `size` — `docker compose logs app |
grep 'backup created'` shows how long `VACUUM INTO` takes on this database (the API route runs inside
`SERVER_WRITE_TIMEOUT`, 15 s).

Restore is an operator procedure; there is no restore API or server subcommand.
Use the [standalone verification/restore recipe](backup/README.md#standalone-restore-recipe)
in a new isolated target, after fencing all app/API/cron/timer writers. Preserve
original DB/WAL/SHM, all old backups, config and images with checksums/permissions;
stop containers without down/delete. Verify snapshot vs restore schema and every
table count/hash before migration rehearsal and starting one writer. Never copy a
live .db alone or remove its sidecars. Stage rollback after new writes needs the
[reverse-transfer procedure](../k8s/README.md#rollback-точка-зависит-от-новых-writes).

For k3s nightly/weekly, native snapshots remain in actual /backups with actual
KEEP, while verified generations live in a private k3s-archive child and the scoped
RAID root. API/root retention semantics remain unchanged; new archive cleanup
does not remove legacy backups. See [backup protocol](backup/PROTOCOL.md).

## Monitoring

`METRICS_ADDR=0.0.0.0:9091` is set in `docker-compose.yml`, not in `.env`: the port belongs to the
topology. It is never published to the host — the scraper reaches it over the Docker network, which the
`prometheus.io/scrape` / `prometheus.io/port` labels on `app` announce. An empty `METRICS_ADDR` (the
default, and the local/dev layout) starts no listener at all.

`/metrics` is a plain `net/http` listener with no authentication, and it is not part of `/api/v1` — on the
API port `GET /metrics` stays a `404`. "Not published" means not reachable from the host or the internet, not
unreachable: the listener binds every interface of the container, so any container sharing a network with `app`
can read it. In the proxied layout that includes `edge`, which is shared with the landing-page stack — the
scrape exposes the version, user/session/transaction counts and the DB size to anything already on that
network. From the host:

```bash
docker exec family-budget-app wget -qO- http://127.0.0.1:9091/metrics | head
```

Besides HTTP, login and API-backup counters, the scrape reads the current state out of the database
(`ffs_db_size_bytes`, `ffs_sessions_active`, `ffs_users`, `ffs_transactions`, `ffs_setup_complete`) and
the backup directory. The cron backup runs in a separate `compose run` container and writes no counters —
it is visible only through `ffs_backup_latest_file_timestamp_seconds`, the mtime of the newest file, which
is what the "copy older than 26 h" alert is built on.

Screenshot recognition adds `ffs_recognitions_total{outcome=ok|empty|failed|unavailable}` and
`ffs_recognition_duration_seconds`, written per `POST /api/v1/transactions/recognize` (the `recognize`
subcommand writes none). `failed` is a `502` or a `500`, `unavailable` a `503`, recognition switched off
included.

## Screenshot recognition

`POST /api/v1/transactions/recognize` sends screenshots to a model through an Ollama daemon and
returns candidate transactions; nothing is written until the client posts them. The daemon is
configured in `.env` (see `.env.example`):

- `LLM_OLLAMA_HOST` — empty by default, which switches recognition off: the route answers
  `503 RECOGNITION_UNAVAILABLE` and the rest of the API is unaffected. On **mini-server** the daemon
  runs on the host itself, `LLM_OLLAMA_HOST=http://192.168.1.10:11434` — `localhost` inside the
  container is the container. The daemon has to listen on that address, and the host firewall has
  to let the compose subnet reach port 11434.
- `LLM_MODEL` (default `gemma4:31b-cloud`) and `LLM_TIMEOUT` (per attempt, default and maximum `60s`).
- `LLM_PROVIDER=yandex` sends the call to Yandex AI Studio instead (OpenAI-compatible
  `chat/completions`, request logging off): `LLM_YANDEX_FOLDER` and `LLM_YANDEX_API_KEY` are required,
  the model defaults to `qwen3.6-35b-a3b` — the only Yandex model that takes images. **mini-server**
  runs this, with the folder and key of the Digital Property Passport stands.

With Ollama the ollama.com key belongs to the daemon (`ollama signin` on the host); with Yandex the
API key is the one secret in `.env`.

A `503` means the model could not be asked: host not set, daemon unreachable, the daemon not signed
in or the model missing (`needs_configuration`), or the call timed out after its two attempts.
`Retry-After` is set only when the provider named a delay. A `502 RECOGNITION_FAILED` means the model
answered and the answer did not parse — that call was paid for, and the server does not retry it.
Every call logs one `llm recognize call` line with `outcome`, `class`, `attempts`, `latency` and the
token counts; neither images nor the answer text are logged.

A request can run for up to 205 s (60 s upload, 130 s for the model with both attempts, 15 s to
write the answer); the route sets its own deadlines past `SERVER_WRITE_TIMEOUT`. Whatever proxies it
must not cut the request earlier — Caddy's `reverse_proxy` has no response timeout by default.

**Before enabling it in production, change the vhost in the landing repository**
(`shatrov.tech/landing`, `deploy/Caddyfile.prod`, then its `deploy:prod` job): the body limits from
the block above. The app accepts up to five images of 2 MiB each (`RecognizeBodyLimit`, 11 000 000 bytes; Caddy's
`11MiB` is slightly looser, so the JSON `413` comes from the app); a 1 MB
limit on the whole site turns every upload into Caddy's `413`, and no limit at all lets an
unauthenticated client push an unbounded body at `/api/v1/auth/login`. The own-TLS layout already
carries both rules in `caddy/Caddyfile`.

To try real screenshots on the host without the app (it reads the categories from the database and
never migrates it):

```bash
cd /home/sasha/ffs
docker compose run --rm --no-deps -T -v "$PWD/shots:/shots:ro" app recognize /shots/a.png /shots/b.jpg
```

The result goes to stdout as JSON, the call report to stderr; with recognition off the command
exits with code 2.

## Operations

```bash
cd /opt/family-budget
docker compose ps
docker compose logs -f app            # application, JSON slog
tail -f logs/caddy/access.log         # own-TLS layout; otherwise the shared Caddy has them
docker compose restart app
curl -s https://ffs.shatrov.tech/health
```

Removal: `sudo ./uninstall.sh --keep-data` stops and deletes the containers, images and networks but
leaves the installation directory and the Caddy volumes; without the flag everything goes.

## Troubleshooting

- **`pull access denied` / `unauthorized`** — the registry is private. `docker login
  registry.gitlab.shatrov.tech` on the host; in CI the job token does it.
- **`up` fails with "Pool overlaps with other one"** — the internal subnet is taken on this host.
  `docker network ls` and `docker network inspect` show by whom; put a free range into
  `FFS_INTERNAL_SUBNET` in `.env` (it feeds both the network and `TRUSTED_PROXIES`). A leftover
  network from an older installation is removed by `install.sh`, or by hand with
  `docker network rm <name>`.
- **`network edge not found`** — the proxied layout expects it to exist:
  `docker network create edge`.
- **No certificate** (own-TLS layout) — 80 and 443 must reach the server from the internet, and the A
  record must already resolve. `docker compose logs caddy` shows the ACME error.
- **`app` unhealthy, "unable to open database file"** — ownership of `data/`:
  `sudo chown -R 1000:1000 data backups logs`.
- **A `500` with no detail in the response** — the message is only in the log
  (`internal/application/error_handler.go`); read `docker compose logs app`.
