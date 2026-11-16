# FFS single-instance SQLite stage в k3s — T0059

## Overview
Перенести кодовый контракт существующего FFS с mini в воспроизводимые k3s manifests,
CI и runbook, сохранив одну семью, SQLite, прежние backups, API/Android и действующую
политику хранения. Польза — перенос без потери семейных данных и проверяемая копия
после потери узла. Это подготовка MR, не запуск миграции.

Шесть естественных задач: после обязательного fresh reviewer один ralphex текущим
Codex/model/reasoning, локальные проверки, полный revmux pi-codex, push/MR/CI.
Owner merge/tags; DevOps T0060 единственный runtime executor. Ночное разрешение на
независимый кодовый пакет сообщено лиду 7BBAC71B. Пять готовых MR не менять.

## Context (from discovery)
- Checkout `/home/sasha/projects/shatrov.tech/Family-Finances-Service`, чистая ветка
  `feat/k8s-stage-backups` от exact primary `origin/main`
  `d553fa10b87d1ef82944081cdece9a538105ec8e`.
- PRIMARY `ssh://git@gitlab.shatrov.tech:2222/home/family-finances-service.git`, project6.
  GitHub `lllypuk/Family-Finances-Service` — read-only mirror; clone из него совпал с
  fetch primary. `origin` теперь primary, `github` mirror. MR только в GitLab.
- Обязательны `CLAUDE.md`, `deploy/CLAUDE.md`, `.claude/skills/gitlab-ci/SKILL.md`,
  root AGENTS/feature-cycle. Стиль комментариев/документов окружающего файла.
- mini `~/ffs`, container `family-budget-app`, отдельный SQLite продукт, НЕ
  family-money SaaS/Postgres. Историческая инвентаризация15.11: data8.6M,
  budget.db7249920B+WAL1676872B+SHM32768B, backups184M. НЕ текущий capacity/preflight.
  Новые live probes запрещены этой кодовой задачей; actual source image/digest,
  env/таймеры/BACKUP_KEEP/пути/UID/размеры/ресурсы — будущий DevOps preflight.
- `cmd/server/backup.go` уже вызывает `OpenDatabaseNoMigrate` и штатный
  `services.CreateBackup` (`VACUUM INTO`, temp+atomic hardlink, старые схемы допустимы).
  Применить его, не писать новый Go backup CLI/домен/SQL driver/PG/Garage.
- SQLite WAL, busy_timeout5000, synchronousNORMAL, MaxOpenConns1; обычный cp живого
  .db не переносит WAL и не является backup. Server автоматически мигрирует на старте.
- `BACKUP_KEEP` default30, actual override из source config; API и штатный CLI
  используют одну политику. В новой автоматизации явно требовать actual BACKUP_KEEP,
  использовать то же число завершённых поколений local/offsite, не копировать 7/30
  из соседних продуктов. Старые root backup_*.db и архивы не удалять новой уборкой;
  API/прежний backup retention семантически не менять. Штатный CLI по-прежнему
  чистит root backup_*.db по actual KEEP; новая archive уборка к ним не прикасается.
- Нет HTML/static/CORS: только `/health` и `/api/v1`, admin/user password+Bearer,
  одна семья; setup/reset-password не использовать при миграции существующих данных.
  FFS agent-browser не имеет login/card HTML; будущую приёмку описать честно:
  public health/API browser evidence и контролируемые API/существующий Android,
  без создания новой веб-морды/смены чужого доступа. Развилка передана лиду.
- Compose `deploy/docker-compose.yml`+proxied: UID1000/GID1000, /data и /backups,
  private metrics9091, TLS/Caddy/landing/APK остаются mini; TRUSTED_PROXIES в Docker
  edge нельзя буквально перенести на Traefik. Actual доверенные proxy CIDRs обязательны.
  LLM Yandex secret/параметры сохранить; платный recognize не smoke-тестировать.
- Current CI `.release-tags` публикует `main-<SHA>`/main и vX.Y.Z/latest, deploy по
  SSH на main И серверный тег. Android app-v*, APK/signature/publish и GitHub mirror
  отдельные действующие контракты, сохраняются. K3s main должен публиковать образы
  без auto deploy до восстановления; обычный stage deploy только protected vX.Y.Z.
- Два реальных образца механизмов: fitness-app и digital-property-passport
  `k8s/STAGE.md`, `deploy/backup/k8s-backup.sh`, image smoke, bootstrap/scopedCI.
  Заимствовать failclosed render/firstrestore0/private archive/flock/atomicLATEST,
  НЕ PostgreSQL/Garage/River/roles/конкретные чужие retention и stage pins.
- §6 Obsidian `01 — Проекты/Домашний сервер/Этап 6 — план миграции сервисов в k3s.md`:
  scoped backup на RAID /mnt/storage, manual+реальная ночь до финальной готовности,
  старые timers не выключать заранее. Новая isolated root
  `/mnt/storage/backups/ffs/k3s`, key scoped только к ней. Не добавлять cloud policy.
- Правая панель ранее receiver:none/exited: консультации не было. Нет новой
  бизнес-развилки, понятный кодовый пакет не блокировать. Plan reviewer обязателен.

## Development Approach
Regular: новые deployment-контракты проверять в той же задаче, только синтетические
temp SQLite/пароли/данные. Не читать реальные DB/.env/secrets. Go domain/API/schema,
Android, существующие compose/install/release для legacy сохраняются. Изменения
перехода CI явно документировать. Без новых Go dependencies или линтерных послаблений.
Каждую задачу закончить адресными проверками до следующей; сохранять exit codes.
План обновлять по факту; внешние операции только Post-Completion без чекбоксов.

## Testing Strategy
- Обязательные repo gates EXACT `make fmt`, `make test`, `make lint` (0issues),
  также текущие CI fmt--diff/test-coverage/build/compose/Caddy/shell/vuln проверки.
  Pinned golangci-lint2.15.0 локально есть в ~/go/bin; govulncheck локально1.7.0,
  CI требует1.9.0 — установить требуемую версию локально в .tools, не сменять pin.
- Нужные Python unittest/deployment contract tests разрешены этим планом: они
  меряют SQLite backup/restore/повреждение/WAL/fencing/render/CI, не зеркалят строки.
  Синтетические тесты не касаются реальных данных. Python sqlite3/yaml, Go1.27.3,
  Docker/kubectl/rsync локально доступны; shellcheck через имеющийся Docker image.
- Реальный app+backup build/smoke без publication, UID1000 и другой UID с подготовленными
  правами, readOnlyRootFilesystem/capdrop/networknone где возможно, owned subdir в
  root-owned writable PVC mount. Не chmod mount root/не расширять permissions secrets.
- Полный pi-codex ожидает4/4,degraded[], проверять findings/exactHEAD; не считать
  exit0 или окончание процесса доказательством качества/runtime readiness.

## Plan Review
Fresh reviewer `/root/ffs_stage_plan_review` (без истории, только чтение) выявил
два дефекта: private BACKUP_DIR ломал API-list/metrics freshness; GitLab lint API
оказался внешней операцией в checkbox. Оба исправлены до реализации: native CLI
пишет в actual /backups с actual KEEP + safe copy/race-failclosed, freshness/race tests;
внешний lint перенесён Post-Completion. Подтверждённых иных дефектов не предъявлено.

## Implementation Steps

### Task 1: SQLite snapshot verification и isolated restore helpers
- [x] Добавить минимальные `deploy/backup/sqlite-check.py` и тесты (stdlib sqlite3):
  только existing regular snapshot, read-only без создания БД, integrity_check,
  foreign_key_check, nonempty expected FFS schema/family/schema_migrations not dirty.
  Отчёт без содержимого: tables/counts/deterministic hashes+schema version/hash;
  корректно сравнивать все SQL types (NULL/BLOB/text/numeric), quoting identifiers.
- [x] Сверка снимков сравнивает rows/schema, не binary hash VACUUM-layout.
  Restore только в свежую отдельную цель без source/live mount, validate before copy,
  не удалять WAL/SHM работающей БД; защита от missing/empty/corrupt/symlink/unsafe paths.
- [x] Тестами доказать WAL-only committed rows сохранены штатным server backup
  (server binary собрать из cmd/server, синтетическая FFS DB), source schema/data
  не мигрируется/не очищается. Проверить mismatch/corrupt/dirty schema и missing failclosed.
- [x] Выполнить новые unittest и существующие backup Go tests; все exit0.

### Task 2: Штатный backup → проверенная complete generation → scoped offsite
- [x] Добавить `deploy/backup/k8s-backup.sh` nightly/restore-check и необходимые малые
  helpers/tests. Переиспользовать `/app/family-budget-service backup` с private
  BACKUP_DIR фактического /backups и actual BACKUP_KEEP; source DATABASE_PATH existing.
  Прежние API-list/metrics должны видеть nightly snapshot. Захватить stdout приватно,
  выбрать только anchored validated строку штатного CLI `backup <safe-filename> created`,
  скопировать regular non-symlink snapshot в private generation; при concurrent API/prune
  race failclosed/oldLATEST, без unsafe fallback. Не менять production backup_service/API.
- [x] Новый owned private archive под /backups (отдельный от старых backup_*.db),
  общий flock обеих jobs, umask077, private temp/cleanup/status/timeouts. Snapshot
  → проверка и реальная копия в isolated target → immutable generation manifest
  (DB checksum/schema/count hashes, accepted image+sourceSHA, raw actual config/secret)
  → rsync offsite → readback verify → complete marker → atomic LATEST последним.
- [x] Конфиги копировать как bytes из mounted snapshot, не source .env, без секретов
  argv/logs. SSH key+known_hosts Secret, StrictHostKeyChecking, scoped rrsync root,
  rsync безопасные args/no-delete/no arbitrary remote shell. Failure не двигает LATEST.
- [x] Retention принимает actual BACKUP_KEEP (mandatory positive int), одинаковое число
  COMPLETE generations local/offsite, LATEST сохраняется; original backups и неполные
  поколения не считать complete/не сносить старые каталоги. Если remote pruning требует
  отдельного host helper/unit, код ограничить только новой ffs/k3s root, ничего не ставить.
- [x] Weekly restore-check скачивает точное offsite LATEST+manifest+DB в изолированную
  цель и реально восстанавливает/проверяет их, НЕ stage DB; общий lock, bounded resources.
  Тесты две генерации, broken transfer/readback/corrupt DB/lock/retention/LATEST/path attacks;
  для SSH transport — локальный deterministic fake, SQLite restore обязательно настоящий.
  Отдельно API-list/metrics freshness после nightly и concurrent API/prune failure.
- [x] Выполнить unittest и shellcheck для новых scripts, exit0.

### Task 3: Backup tooling image и реальный end-to-end smoke
- [x] Добавить `deploy/backup/Dockerfile.k8s` из app image ТОГО ЖЕ source с существующим
  бинарём/migrations, добавить только необходимые sqlite3/python3/bash/flock/rsync/ssh
  инструменты. App+backup OCI labels revision/version, UID1000 без root capabilities.
  Base refs в release immutable; локальный MR smoke допускает только свой local app tag.
- [x] `deploy/backup/k8s-image-smoke.sh`: синтетический setup через stdin в новой DB,
  известные строки+активный WAL, штатный backup → inspect manifest → isolated restore
  → проверка равенства + запуск restored app/health setup_complete true на temp copies;
  не обещать /health200 доказательством сохранности строк. Negative corrupt/missing DB.
- [x] Проверить реальный запуск обеих scripts из образа, root-owned writable mount/
  private owned archive, повторный запуск, другой UID с подготовленными правами;
  networknone для snapshot/restore (transport stage тестируется отдельно), readonly rootfs.
- [x] Собрать app+backup образы без push, выполнить actual smoke и related tests exit0.

### Task 4: k3s manifests, firstapply0, внешняя конфигурация и минимальный bootstrap
- [x] Добавить k8s/base+overlays/prod (namespace ffs), PVC data+backups local-path RWO,
  Deployment app replicas1/Recreate, Service8080/Ingress actual host, metrics9091
  private only+scrape annotations. Нет PG/Garage/HPA/второго app/TLS/NodePort/extraUI.
- [x] Непривилегированный UID/GID1000, fsGroup/OnRootMismatch, readOnlyRootFilesystem,
  writable dirs onlyPVC/tmp, graceful shutdown/probesGET /health. Startup guard rejects
  absent/empty SQLite/schema before app migration; no automatic setup/new family.
  Backup containers co-locate RWO data/backups same node, document single node constraint.
- [x] Две CronJobs nightly/weekly как §6, native backup command; nightly dataRW для
  SQLite WAL+backups, weekly НЕ монтирует live data PVC и НЕ имеет app access secrets
  кроме архивных bytes. concurrencyForbid+sharedflock; deadlines/history/resources.
  Для manifest restore render FIRST app0 + обеjobs suspended ДО apply, PVC существуют.
- [x] render/check helpers требуют app/backup @sha256 + same accepted fullSOURCE_SHA,
  actual nonsecret config/snapshotpath/host/TRUSTED_PROXIES/KEEP/storage/resources и
  schedules; no guessed source defaults/secret literals. Dry render fixtures заведомо
  synthetic. Config-only update rolls app; cronpod config hashes. Secret examples беззначений.
- [x] Bootstrap namespace/scopedCI SA+RBAC отдельно от обычного deploy; CI не управляет
  secrets/RBAC, не exec/live-DB. Приватные env/LLM/source snapshot монтируются Secret
  созданным только DevOps. Проверять namespace object narrow permissions если нужен.
- [x] Контрактные tests: restore0/suspend before firstapply, normal1/Recreate, noWriters
  guard/missingpins/wrongSHA/secretavoid/invalidpaths/proxyCIDRs/retention/rollout hashes,
  render same inputs stable, jobs correct mounts. Offline kubectl kustomize/check exit0.

### Task 5: CI delivery без раннего deploy и без потери Android/legacy контрактов
- [x] Сохранить pinned lint/shell/testcoverage/vuln/build/compose/Caddy/MRappsmoke и
  Android app-v*/APKsigning/publish+GitHubmirror. Добавить validate:k8s и mandatory
  backup image+actual smoke на MR, не публиковать MR runtime images.
- [x] Main/release publishing app+backup из ОДНОГО acceptedSHA/version, record immutable
  refs/digests/SOURCE_SHA dotenv artifacts и OCIlabels. Main публикует main-<SHA> refs
  БЕЗ runtime deploy; first restore использует их после ownermerge/fullgreenmain.
- [x] Обычный stage deploy только protected server vX.Y.Z (не app-v/неMR/main),
  namespace-scoped KUBECONFIG, resourcegroup/deps/app rollout check и внешний /health;
  запрет раннего tag явноrunbook. SSH deploy заменён для FFS, legacy script остаётся
  справкой; .deploy-ssh сохраняется для Android APK. Никаких реальных tag/deploy здесь.
- [x] Contract tests workflow/rules/order/SHA/pins/no main writer/Android preservation;
  локальная проверка CI rules/config и shellcheck exit0.

### Task 6: Runbook, полные гейты и статус кодового среза
- [x] Написать k8s/README.md и deploy/backup/README.md, обновить README/CLAUDE/
  deploy/CLAUDE/gitlab-ci skill/specstatus только о final contracts. Raw secret paths,
  никакой DB/env в Git. После завершения перенести plan в completed и исправить ссылки.
- [x] Runbook: future actualpreflight/sourceSHA+image save+config/UID/KEEP/schedules/
  backup/ресурсы; ownermerge→greenmain обаimmutablemain-refs→isolatedrehearsal;
  FIRSTapply app0/jobs suspended; остановить source app+ВСЕ backupcron/APIwriters;
  согласованный финальный snapshot штатнымCLI либо stopped WAL-aware backup method,
  сохранить original data+WAL+SHM+ALLoldbackups/config+checksums без удаления.
- [x] Restore offline newtarget, source snapshot manifest vs restored diff0 (schema/
  all table counts/hashes), oldbackup files bytes/permissions match; acceptedapp oncopy
  migration rehearsal до live; setup/reset-password запрещены. One writer: enableapp1,
  route Caddy via landing acceptedchange (TLS/bodylimits/APKstaymini), observability.
- [x] Beforewrites rollback route+oldsource only whileconsistent/no new writes;
  afterwrites stopbothsides→reverseconsistentSQLitetransfer+verify→route. Old containers
  onlystop/неdown/неdelete, tomes/dumps/imagesretain; no hidden cleanup/stage7.
- [x] §6 scopedkey/rrsync/remote retention manual+readback+restore и actual schedulednight+
  weeklyisolatedrestore evidence pending DevOps; старые timers не выключать до proof.
  UI/API honest limitation: noHTMLlogin/card, controlled account/write/read/logout only
  согласованныеточныеIDs через текущийклиент/API и agentbrowser publichealth; чужие
  данные/пароли/семью не менять, платныйLLM невызывать. Runtimequeue afterhubdev→fitness→dpp→hubstage.
- [x] Выполнить EXACT `make fmt`, `make test`, `make lint` (0issues), pinnedfmt--diff,
  `make test-coverage`, `make build`, `make compose-config`, `make caddy-validate`,
  shellcheck CIвсехизменённыхscripts, pinnedgovulncheck1.9.0 ./..., все новыеunittest/
  render/CIchecks и actualbackupimage smoke. Логи в .ralphex/ или /tmp внеGit,
  короткий отчёт скомандами/exitcodes/realfailures/непроверенным. Не выполнять db-reset
  против настоящих данных, не гонять неизменённый Android билд без причины.


## Local validation receipt — Task 6, 2026-11-16

All commands below exited 0; logs `/tmp/ffs-task6-*.log` remain outside Git.
- EXACT `make fmt`, `make test`, `make lint` (0 issues); golangci-lint v2.15.0 `fmt --diff`.
- `make test-coverage`, `make build`, `make compose-config`, `make caddy-validate`.
- CI ShellCheck: `shellcheck -e SC1091 deploy/scripts/*.sh deploy/scripts/lib/*.sh deploy/release.sh deploy/backup/*.sh deploy/ci/*.sh` in koalaman/shellcheck-alpine:stable.
- Pinned `.tools/govulncheck` v1.9.0 `./...`: 0 reachable vulnerabilities, 0 in imported packages; one advisory in a required module outside imported packages (exit 0).
- `python3 -m unittest discover -s deploy/backup -v` (28 tests), `-s k8s/tests -v` (14), `-s deploy/ci/tests -v` (9). Includes executable documented render/restore recipes, corrupt-source refusal and existing-target preservation.
- `kubectl kustomize k8s/overlays/prod`; synthetic restore render and saved-file `--check`.
- Local app and backup Docker builds (same SOURCE_SHA/version, unpublished LOCAL_SMOKE parent), actual `bash deploy/backup/k8s-image-smoke.sh ffs-local-app:task6 ffs-local-backup:task6`: UID1000 and UID23456, WAL/rows, nightly/weekly, restored app, corrupt/missing negatives all pass.

No failed gates in this task. No live DB/env/secrets, deployment, publication,
source probes, timers or unchanged Android build were used. External GitLab lint,
full review/MR/CI and all actual runtime/manual/night/weekly proofs remain pending
as described below; code-ready does not mean runtime-ready.

## Post-review CI correction — job 8828

Full pi-codex review02 completed4/4/degraded[]/major0; its only documentation
minor was corrected in215ea715. CI1340 then passed lint/shell/test/validatebackup
but govulncheck1.9.0 ./... was killed137. DevOps kernel proves CONSTRAINT_MEMCG
at01:42:53UTC in the exact8828 build cgroup, usage=limit1400MiB, govulncheck
PID231449; this was not a VM-wide OOM. Read-only evidence is outside Git at
/home/sasha/backups/ci/T0060-job8828; removed-container peak/events unavailable.

Addressed locally by job-scoped GOMEMLIMIT900MiB/GOGC50/GOMAXPROCS2, preserving
full symbol analysis ./..., scanner1.9.0, failure semantics and all other jobs.
No runner/VM/cgroup resources change. Exact CI Go1.27.4 image digest local
1400MiB disposable-container experiment with those settings: exit0, 0reachable/
imported vulnerabilities, 1unused-module advisory. Peak1468014592 vs max1468006400,
eventsmax695/oom0/oomkill0: NO HEADROOM established. Log outside Git at
/tmp/t0059-ffs-vuln-memory-experiment.log. This experiment is not green CI.
Targeted fresh read-only reviewer ffs_ci_memory_review: NO ISSUES; existing CI
contract tests9/9 exit0 and external CI lint validtrue/errors[]/warnings[]. These
checks precede newSHA/push/newpipeline. No retry of old8828 YAML; actual fullgreenCI still required.

## Post-Completion (external, no implementation checkboxes)
- GitLab CI lint metadata API после кода (внешняя проверка без tag/deploy); затем
  Fresh reviewer plan → one ralphex → gates → fullpi-codex4/4 → address findings →
  push primary branch, GitLab DraftMR до exactfullgreenCI; затем ready ownerreview.
- Runbook передать DevOps ДОruntime. Ownermerge публикует main refs/digests, не
  считать merge автоматическим разрешением раннегоtag/firstapplywriter. Теги owner.
- Runtime FFS только после hubdev/fitness/DPP/hubstage acceptance+freshcapacity,
  snapshot/rehearsal/restore/singlewriter/routes/UI/API/manual/nightproofs DevOps.
- По сдаче board/handoff exactHEAD/base/review/MR/CI/rights/processes/nextstep →
  Lead → nativecompact наidle, безreset/правойпанели. Code-ready не runtime-ready.
