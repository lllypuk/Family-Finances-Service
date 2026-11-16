# FFS single-instance SQLite stage: runbook T0059 → T0060

Это подготовленный кодовый контракт. Перенос, bootstrap, Secrets, маршруты и
runtime-проверки выполняет только DevOps T0060 по принятому change-set. Локальные
тесты не подтверждают доступность stage, сохранность реальной семьи или выполнение
ночного задания. Очередь runtime: hub-dev → fitness → DPP → hub-stage → FFS;
перед FFS нужны приёмка предыдущих переносов и свежая проверка capacity.
Owner выполняет merge и server tags. Этап 7 и удаление старого окружения сюда
не входят. [Завершённый кодовый план](../docs/plans/completed/20261116-ffs-stage-k8s-backups.md).

## Что разворачивается

Namespace `ffs`: один app, SQLite на `ffs-data`, snapshots/archive на
`ffs-backups`, Service 8080, Ingress фактического host. Deployment `Recreate`,
replicas 1 после restore; нет второго app, HPA, PostgreSQL, Garage, NodePort
или веб-интерфейса. Private metrics 9091 объявлены pod annotations, наружу
Service/Ingress их не выводят. Доступ внутри кластера ограничивается отдельно
согласованной сетевой политикой; annotations сами по себе не настраивают scrape.

Оба PVC local-path/RWO и все workloads привязаны к одному фактическому hostname.
Это не HA: потеря узла требует проверенного восстановления с offsite. Размеры
PVC, scratch, CPU/RAM и свободное место назначаются по новому preflight, а не по
историческим размерам из плана. Учитывать WAL, все старые backups, actual KEEP
поколений, временные копии, readback/restore, миграционную репетицию и headroom.
Weekly использует только backups PVC и SSH Secret; live data/runtime Secret/
source-config Secret в его pod отсутствуют. Архивные secret bytes weekly
скачивает в приватный scratch для проверки, не передаёт приложению.

UID/GID 1000, fsGroup 1000/OnRootMismatch, readonly rootfs, drop ALL,
no-new-privileges, без ServiceAccount token. Запись только PVC и ограниченные
emptyDir. DevOps готовит права томов; init не chmod-ит корень mount. App guard
из backup image проверяет existing nonempty SQLite/clean schema/одну семью
до автоматических миграций app. Guard не создаёт новую БД и не делает setup.
GET /health probes и graceful window 60 s не заменяют сверку данных.

## Delivery и право включить писателя

1. Owner merge → полностью зелёный main pipeline на точном full SOURCE_SHA.
   Main публикует app `main-<shortsha>`/`main` и backup в repository `/backup`
   с той же версией/SHA, без runtime deploy. Забрать `build/images.env` из
   успешного `release-image`, сохранить вместе с evidence вне Git.
2. Для первого restore использовать оба immutable registry `@sha256:` refs
   из этого artifact; проверить OCI revision/version обоих, совпадение полного
   SHA с принятым commit и `/app/build-info`. Сохранить обе принятые images
   и исходный source image с digest/labels (`docker image save` в приватный
   архив, SHA256 файла). Local config ID не является registry manifest digest.
3. DevOps выполняет isolated rehearsal, fenced final transfer и приёмку ниже.
   Ни merge, ни green main не разрешают ранний tag или first apply с app1.
4. Только после принятого восстановления/маршрута и backup proofs DevOps
   выставляет protected `FFS_STAGE_RESTORE_COMPLETE=true`. Protected file
   variables: `KUBECONFIG` с ffs-ci identity и `FFS_STAGE_CONFIG` с actual
   nonsecret JSON, attestations true. До этого обычный CI deploy закрыт.
5. Последующие выкаты — только protected push server `vX.Y.Z`, owner tags.
   CI берёт app/backup identity из artifact текущего SHA, проверяет normal
   render, apply → rollout deployment/ffs → public health с
   setup_complete=true и ожидаемой version, в resource_group `ffs-stage`.
   MR, main, app-v*, непротектед и нестандартные server tags runtime не меняют.

MR обязательно собирает app/backup и выполняет настоящий offline WAL/restore
smoke без publication. Android app-v*/подпись/APK через mini и GitHub mirror
сохраняются. FFS SSH deploy заменён, compose/install/release остались legacy
инструментами. [CI guidance](../.claude/skills/gitlab-ci/SKILL.md).

## Actual preflight: приватный receipt до любых изменений

Никакие live probes не выполнены кодовой задачей. Будущий DevOps фиксирует:

- Точный source container/image digest, source SHA/version (или доказуемое
  происхождение старого image), сохранённый image archive/checksum, compose
  layout, restart policy, UID/GID, фактические mounts/paths/owners/modes.
- SQLite path и текущую clean schema version, DB/WAL/SHM, все old backup
  files/archives, размеры и capacity источника/назначения/RAID. Не открывать
  live DB helper-ом immutable; он принимает только standalone snapshots.
- Полный effective env, включая compose environment overrides: SERVER_*,
  DATABASE_PATH, BACKUP_DIR, actual BACKUP_KEEP, LOG_*, ENVIRONMENT,
  TRUSTED_PROXIES, METRICS_ADDR, LLM_*. Сохранить raw config/secret bytes
  отдельно приватно, не выводить `docker inspect` env или `.env` в общий лог.
  Не менять Yandex key/model/folder/timeout; recognize — платный вызов.
- Все источники записи: app, Android/API clients, admin backup/API,
  host cron, systemd timers, внешние backup scripts и restart automation.
  Записать actual расписания, timezone, KEEP и процедуру остановки/возврата.
- Фактические host, node, StorageClass local-path, binding обоих PVC,
  capacities/resources/scratch, доступ mini Caddy → Traefik и proxy CIDRs.
  Docker edge subnet нельзя копировать как доверенную сеть Traefik.
- Scope SSH key/host pin, доступ к RAID `/mnt/storage/backups/ffs/k3s`,
  host rrsync/prune install plan, расписания nightly/weekly и host prune
  после nightly, мониторинг/алерты. Actual KEEP одинаков local/offsite.

Создать полный JSON по форме `tests/synthetic.json`, подставив только actual
nonsecret values; fixture с `.invalid` и выдуманными ресурсами не runtime config.
`DATABASE_PATH` — прямой файл `/data/<actual-name>.db`, BACKUP_DIR `/backups`,
8080/9091 — фиксированная listener topology. `config_snapshot_path` —
`/private/config`, где init материализует mounted source snapshot. Если actual
source layout не представим этим контрактом, сначала согласовать преобразование
и обновить snapshot/receipt, не угадывать значения. `secret_revision` меняется
при ротации вместе с raw snapshot. Nonsecret config hash меняет app rollout
и CronJob templates; snapshot обязан соответствовать применённому config.
Release ConfigMaps immutable с content-derived именами: ожидающие Jobs сохраняют
свою конфигурацию/identity. Не применять prune и не удалять старые карты, пока
существуют ссылающиеся на них Jobs/Pods.

DevOps отдельно применяет `bootstrap/namespace-rbac.yaml`, готовит read-only
registry pull credential и Secrets из `secret.example.yaml` (там нет значений).
Имена/ключи: `ffs-runtime/LLM_YANDEX_API_KEY` (также пустой при off),
`ffs-source-snapshot/{config.env,secrets.env}`, `ffs-offsite/{key,known_hosts}`,
`ffs-registry/.dockerconfigjson`. Raw bytes/ключи хранятся только в защищённых
внешних файлах и Secrets; не Git, render JSON, argv, CI artifacts или логи.
Init делает owned regular copies 0700/0600 из projected Secret, сохраняя bytes.
Каждая пара читается через одну pinned ревизию ..data; ротация во время копии
даёт ошибку вместо смешивания config/secrets или key/known_hosts.
Обычный CI не создаёт Secrets/RBAC/namespace, не делает exec/backup/restore.
RBAC не является защитой от вредоносного release CI: pod templates ему доверены.

## Проверка render без кластера

Следующий пример только синтетический и ничего не применяет. Из repo root
при установленных Python3/PyYAML/kubectl:

<!-- executable-example: offline-render -->
```bash
set -euo pipefail
umask 077
ffs_render_dir=$(mktemp -d)
trap 'rm -rf -- "$ffs_render_dir"' EXIT
python3 k8s/render.py --config k8s/tests/synthetic.json --mode restore > "$ffs_render_dir/restore.yaml"
python3 k8s/render.py --config k8s/tests/synthetic.json --mode restore --check "$ffs_render_dir/restore.yaml"
```

Для будущего runtime заменить config path на приватный actual JSON, сохранить
render в приватный файл, повторить `--check` именно сохранённого файла и
проверить identity/namespace. Первый apply ТОЛЬКО restore render: Deployment
replicas=0, обе CronJob suspend=true, оба PVC существуют. Не apply обычного
скелета `kubectl kustomize overlays/prod` с REQUIRED markers, не apply app1
с последующим scale-to-zero. Bootstrap не входит в обычный render.

DevOps применяет проверенный restore artifact, подтверждает отсутствие app
pods и активных jobs. Suspend не останавливает уже запущенные jobs — их
надо остановить и дождаться завершения процессов/освобождения volumes.
WaitForFirstConsumer PVC могут оставаться Pending: отдельный offline restore
consumer должен иметь тот же nodeSelector и ресурсы; это DevOps operation,
не CI. Он не запускает server и не имеет source/live data mount одновременно
с restore target. Не очищать существующий PVC при повторном apply.

## Репетиция, остановка источника и final snapshot

Сначала rehearsе на синтетике и отдельной копии согласованного source snapshot,
с принятыми main images и полным restore/diff ниже. До final stop старые
backup timers остаются действующими: новая автоматизация ещё не доказана.
Сохранить images/config/checksums и определить rollback route до переключения.

В согласованное окно закрыть внешний доступ для writes (включая Android),
остановить source app и все backup cron/timers/API writers/restart automation.
Остановить/дождаться уже работающих backup процессов и контейнеров; доказать
отсутствие писателей, а не только disabled schedule. Stage app=0, jobs suspended,
нет активных pods/jobs, release CI gate закрыт. Не запускать обе стороны вместе.

После fencing, ДО команды с retention, сохранить original data directory со
всеми DB/WAL/SHM, ALL old backups и архивами, raw config/секретами и image archives
в новый приватный immutable rollback bundle. Зафиксировать относительные имена,
размеры, SHA256, UID/GID/modes (включая отсутствие sidecars), проверить копии.
Не `down`, `down -v`, uninstall, db-reset, prune, rm или очистка старых файлов.
Даже если старый snapshot не учитывает новые правила retention, он сохраняется.

Один явно контролируемый процесс штатного SOURCE binary `backup`
(`OpenDatabaseNoMigrate`, фактические DATABASE_PATH/BACKUP_DIR/BACKUP_KEEP)
делает final `VACUUM INTO` snapshot, в том числе committed WAL. Запуск из `/app`
в source image, без обычного server entrypoint/setup/migrations. Root backups
перед этим уже сохранены: штатный CLI вправе применить старую retention.
Проверить exit 0 и точное имя из anchored success line, закрепить regular copy
в rollback bundle, снять schema/count/hash report и checksum. Затем снова
подтвердить отсутствие backup процесса. Не считать `cp` живого `.db` snapshot.

Альтернатива при невозможности штатного CLI: после доказанного stop всех
писателей скопировать ВМЕСТЕ DB+WAL+SHM в отдельное isolated scratch, сохранив
оригиналы; SQLite backup API на этой копии делает standalone snapshot с WAL.
Зафиксировать метод и сравнить логическое содержимое copied source с snapshot
до дальнейшего restore. Не удалять sidecars источника, не открывать live DB
как immutable. Выбранный метод и evidence принимает DevOps до переключения.

## Offline restore и доказательство сохранности

[Backup runbook](../deploy/backup/README.md) содержит команды inspect/restore/
compare для standalone snapshot. Перед restore сверить transfer checksums
snapshot/config/секретов/old backup files и, для complete generation, COMPLETE,
manifest и все перечисленные payload hashes. Unverified LATEST не является
backup. Сохранить source snapshot manifest/report, schema version/hash и
counts/hashes ВСЕХ таблиц, не только transactions/family.

Restore делает новую отдельную цель без source/live mount; helper создаёт
её эксклюзивно, не перезаписывает существующую БД. `compare` source snapshot
vs restored snapshot должен exit 0, diff reports = 0 по schema и каждой таблице.
Binary SHA256 VACUUM-layout может отличаться; row/schema hashes сравнимы.
Убедиться в clean migrations, одной существующей семье, пользователях/сессиях/
категориях/операциях/бюджетах/остатках/holdings, не раскрывая значений в evidence.

Перенести ALL old backup files/archives отдельной точной копией: имена, bytes,
checksum, owners/modes совпадают с receipt; не поглощать их новым retention
archive, не удалять оригиналы. Если файлы должны сменить владельца из-за actual
UID, сохранить original metadata и согласовать mapping явно. Root backup_*.db
по-прежнему видны API и metrics; новая уборка касается только k3s-archive.

Прежде live запуска accepted app выполнить migration rehearsal на ЕЩЁ ОДНОЙ
копии restored DB без source/live mounts и public route. Startup app автоматически
мигрирует: записать до/после schema, проверить integrity/FK, ожидаемые изменения
всех таблиц и API совместимость. При schema change требовать diff к ожидаемому
rehearsed результату, не притворяться, что старый и новый schema hash равны.
Не применять setup/reset-password и не менять существующие пароли/семью.
`/health` 200/setup_complete=true доказывает readiness, но не равенство строк.

На stage PVC подготовить отдельную новую target directory/file; helper всегда
создаёт `budget.db`, DevOps переносит проверенный файл под actual basename из
DATABASE_PATH при app0 и отсутствии jobs, без перезаписи существующего target.
Подготовить права UID/GID1000, повторить standalone comparison на конечном
файле до запуска. Сохранить rollback bundle и отчёты вне target.

## Включение одной стороны, Caddy и приёмка

После final restore/diff и rehearsal DevOps фиксирует
`source_writers_fenced=true`, `restore_verified=true` в actual config. Это
аттестации исполнителя, не автоматический detector writers. Проверить normal
render сохранённого файла: app1/Recreate, jobs unsuspended. Применение включает
новую автоматизацию только при сохранённом fencing старой; не возвращать старые
timers на source DB. Дождаться rollout/guard/health принятой версии. Если нужен
контролируемый запуск до расписания, выбрать согласованное окно и явно учесть
возможный старт CronJobs; неизвестные active jobs запрещают перенос файлов.

Маршрут mini Caddy → Traefik/Ingress меняется принятым change-set в landing repo.
TLS, APK/signature/download URLs остаются на mini. Сохранить точный прежний
upstream/route для rollback, проверить Host/forwarded IP/trusted CIDRs, общую
JSON body limit 1 MB и recognize body limit 11 MiB, а также read timeout >205 s
(Android 210 s). Это проверка конфигурации, не платный recognition call.
Не публиковать metrics9091, не добавлять TLS/NodePort в FFS manifests.
Подключить observability scrape/dashboards/alerts, проверить freshness newest
root snapshot; API-only backup counters не учитывают отдельный cron process.

Браузерная приёмка честная: у FFS нет HTML login или card, `/` не UI. Agent-browser
даёт public `/health`/public API evidence. Login/read/write/read/logout выполняет
DevOps через существующий Android или контролируемый API с согласованным аккаунтом
и точными IDs. Уточнить IDs до writes, сохранить evidence без токенов/значений
семейных данных. Не создавать новую семью/веб-морду, не менять чужие пароли или
records; cleanup только собственных согласованных test IDs. Учесть, что GET
budgets/summary может материализовать recurring budgets и уже считается write.
Не использовать paid LLM как smoke. Logout отзывает только тестовую сессию.

Для готовности §6 нужны отдельные evidence:

- manual nightly: scoped SSH transfer, readback всех bytes, COMPLETE/LATEST и
  настоящий isolated restore; native root snapshot виден API/freshness;
- actual scheduled night: Job timestamps/exit/status, complete generation,
  offsite readback/restore и отсутствие concurrent writers/lock failures;
- weekly isolated restore: actual scheduled execution с точным remote LATEST,
  manifest/DB/config verification, без live data PVC/app runtime credentials;
- host prune под actual KEEP: local/offsite complete count, LATEST сохранён,
  legacy backups не тронуты; scope key не выходит из `/mnt/storage/backups/ffs/k3s`.

Всё это pending DevOps; Docker smoke/fake SSH тесты не заменяют реальную ночь.
Старые timers сохранять установленными и их конфигурацию удерживать до proof;
во время cutover они остановлены для single writer. Окончательно отключать их
только после приёмки новой схемы, не удаляя старые данные/volumes/images.
Третья cloud copy/policy этим пакетом не вводится. Code-ready ≠ runtime-ready.

## Rollback: точка зависит от новых writes

До любых новых writes/migrations на stage, пока источник и target согласованы:
закрыть входящий доступ, suspend обе jobs, остановить app и дождаться ВСЕХ
подов/jobs/процессов; вернуть принятый Caddy route к прежнему upstream, поднять
сохранённый original source image/data/config единственным писателем. Проверить
checksums/schema/health/read и только после этого открыть доступ/старые timers.
Не направлять пользователей на ещё не готовый source. Решение должно учитывать
даже GET recurring budgets, login/session touches, backup и auto migrations.

После новых writes или при сомнении простой возврат route к старому DB теряет
данные. Закрыть доступ, остановить ОБЕ стороны и все jobs/timers/automation,
дождаться завершения. Сохранить отдельные forensic DB/WAL/SHM/config/images обоих
состояний без overwrite. Сделать согласованный WAL-aware snapshot последнего
stage, reverse transfer в НОВУЮ isolated source target, проверить transfer
checksums, integrity/FK, schema и все table counts/hashes diff0. Репетировать
совместимость выбранного source image на копии; если старая schema несовместима,
остановиться и согласовать обратимое преобразование/совместимый image. Blind
down migrations могут удалить данные. Лишь после проверки переключить source
target, включить один writer, route и согласованные backup timers. Старые
контейнеры только stop, не down/delete; volumes/dumps/backups/images удержать.

## Локальные гейты и передача

`make fmt`, `make test`, `make lint` (0 issues), golangci-lint v2.15.0
`fmt --diff`, `make test-coverage`, `make build`, `make compose-config`,
`make caddy-validate`, CI ShellCheck с `-e SC1091` по всем deploy shell scripts,
govulncheck v1.9.0 `./...`, unittest из `deploy/backup`, `k8s/tests`,
`deploy/ci/tests`, offline kustomize/render/check и actual paired image smoke.
Все fixtures/temp DB/пароли синтетические; не db-reset настоящих данных.
Логи/exit codes — `.ralphex/` или `/tmp` вне Git. Неизменённый Android build
не требуется. Внешние GitLab CI lint, full review 4/4/degraded[], push/MR/CI
и owner review отдельно от локального кода; runtime proofs отдельно от CI.

Передача: exact HEAD/base, local gate commands/exit codes/logs, review findings,
MR/CI links/status, accepted SHA/image digests, права/Secrets без значений,
processes/timers/fencing, final snapshot/report hashes, route и rollback point,
manual/night/weekly evidence и оставшийся следующий шаг. Не объявлять перенос
выполненным по факту commit, health200 или завершения локального процесса.
