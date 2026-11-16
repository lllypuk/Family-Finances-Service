# Контракт render/bootstrap (T0059)

Это кодовый пакет, не разрешение на apply. Runtime исполняет только DevOps T0060.
Полный перенос/откат и приёмка описаны в [runbook](README.md).

`python3 k8s/render.py --config /private/ffs-nonsecret.json --mode restore > /private/restore.yaml`
строит весь набор offline через `kubectl kustomize` в temp directory. Никаких
запросов в кластер, чтения `.env`, БД или секретов renderer не делает.
Перед будущим первым apply проверить файл той же командой с
`--check /private/restore.yaml`: Deployment уже имеет replicas=0, обе CronJob
уже suspended; оба PVC присутствуют. Промежуточного apply с писателями нет.
Обычный `kubectl kustomize k8s/overlays/prod` показывает безопасный скелет с
REQUIRED-маркерами и не является deploy artifact: использовать только renderer.

`k8s/tests/synthetic.json` — заведомо синтетический dry-render fixture. Все его
адреса, SHA, digests, размеры, время и retention непригодны для runtime. Внешний
JSON должен содержать полный набор фактических nonsecret env и параметров из
preflight: принятый full SOURCE_SHA и app/backup SHA из publishing artifacts,
оба immutable @sha256 refs, host, node, PVC/scratch capacities, CPU/RAM каждого
контейнера, actual KEEP, proxy CIDRs, расписания и IANA timezone. Переходные
DATABASE_PATH/BACKUP_DIR указывают на /data/<actual-name>.db и /backups;
listener topology фиксирована: 8080 и private 9091. Ключ LLM не входит в JSON.
Секреты и их сырые архивные bytes передаёт только DevOps через отдельные Secrets.
Renderer сверяет заявленную идентичность образов; OCI labels/digests должны быть
проверены publishing/preflight, локальная функция не подтверждает registry.

Normal render (`--mode normal`) допускает app=1 и unsuspend только при явных
`source_writers_fenced=true`, `restore_verified=true`. Это аттестации оператора,
не автоматическое доказательство отсутствия старых writers. До этого DevOps
останавливает source app, ВСЕ старые backup timers/cron/API writers и проверяет
финальный restore. До приёмки nightly старые timers сохраняются установленными,
но исключается их одновременная запись при финальном переносе. Setup и
reset-password не используются. Guard проверяет existing nonempty SQLite,
ожидаемые таблицы/колонки, clean migration и одну семью до запуска миграций;
он читает committed WAL через mode=ro, никогда через immutable. Guard не заменяет
полную сверку manifest и миграционную репетицию на изолированной копии.

Оба local-path PVC — RWO. Deployment и обе CronJob закреплены на одном
фактическом hostname: два тома обязаны provision/bind на этом узле. Это
одноузловый контракт, не HA; перенос на иной узел требует проверенного restore.
При app=0 и suspended jobs WaitForFirstConsumer PVC могут оставаться Pending,
пока DevOps не запустит отдельный restore consumer на том же node. Weekly
монтирует только backups PVC: ни live data, ни runtime/snapshot Secrets, ни
пользовательского токена. Обе jobs вызывают существующий k8s-backup.sh, который
держит общий flock внутри owned owner-only 0700 /backups/k3s-archive
(унаследованный setgid допускается без расширения доступа); nightly вызывает
штатный server backup в actual /backups с actual KEEP. Remote root и pruning
ограничены /mnt/storage/backups/ffs/k3s; установка host helper отдельно у DevOps.

Все workloads UID/GID1000, fsGroup1000/OnRootMismatch, readonly rootfs, drop ALL,
без Kubernetes token. Запись только в PVC и ограниченные emptyDir; volume root
не chmod-ится init-контейнером. Projected Secret symlinks читаются лишь helper
prepare-secrets в owned private children: bytes сохраняются, permissions0700/0600.
Startup guard работает из backup image того же SHA. Grace60s, GET /health probes;
metrics публикуются только pod annotations, Service/Ingress ведут лишь на8080.
TLS/Caddy/landing/APK остаются на mini; proxy/bodylimit и доступ к Traefik —
отдельная согласованная runtime настройка, здесь TLS/NodePort не добавляются.

Release ConfigMaps имеют content-derived имена и immutable:true; workload refs
фиксируют свои версии, старые карты НЕ удалять/prune до завершения всех Jobs/Pods,
которые на них ссылаются. Отложенная Job A не читает identity/config релиза B.
ConfigMap refs + pod `ffs/config-sha256` меняются вместе с nonsecret JSON;
config-only update запускает rollout и меняет CronJob pod template. При смене
секретов DevOps обновляет `secret_revision` (не секретное значение, например
resourceVersion/revision набора); init-копия фиксирует bytes на время job. Каждая пара Secret читается через
один pinned ..data descriptor; смена ревизии между чтениями завершает init ошибкой.
Snapshot Secret должен соответствовать принятой конфигурации, включая ротации.

`bootstrap/namespace-rbac.yaml` применяет только DevOps. Он создаёт namespace,
CI ServiceAccount и namespaced Role/Binding. Обычный deploy содержит только
nonsecret ConfigMaps, PVC, Deployment, CronJobs, Service и Ingress. Нет прав
Secrets/RBAC/ServiceAccounts/namespaces, pods/exec/log, jobs create, live-DB
команд или удаления PVC. Namespace GET не нужен: в apply нет Namespace object.
Kubernetes RBAC create не ограничивается resourceNames: этот namespace выделен
только FFS. Возможность менять pod templates означает доверие release CI как
исполнителю приложения; это не отдельная граница защиты от вредоносного CI.
KUBECONFIG и read-only registry pull Secret выдаёт DevOps вне обычной delivery.
`secret.example.yaml` перечисляет только имена и ключи, не содержит значений и
никогда не включается в kustomization.

Локальная проверка: `python3 -m unittest discover -s k8s/tests -v` и
`python3 k8s/render.py --config k8s/tests/synthetic.json --mode restore > /tmp/ffs-restore.yaml`.
Проверки синтетические; deployment, capacity, реальная ночь и weekly evidence
остаются будущей приёмкой DevOps.

## Delivery после first restore

Main только публикует app+backup из одного accepted full SHA; `build/images.env`
из release-image содержит immutable refs/digests и версии. MR обязательно собирает
backup image и выполняет реальный offline WAL/restore smoke без публикации.
Обычный deploy разрешён только protected server `vX.Y.Z` push и только после
`FFS_STAGE_RESTORE_COMPLETE=true` (protected variable, включает DevOps после приёмки).
Ранний server tag запрещён: merge/main не разрешают first writer. First restore
использует green-main refs и restore render с app0/jobs suspended отдельно от CI.

Protected file variables: KUBECONFIG со scoped ffs-ci и FFS_STAGE_CONFIG с actual
nonsecret JSON renderer. CI берёт identity текущей пары из dotenv, заменяет только
source/image поля JSON, проверяет normal attestations и полный apply set. Затем
apply namespace ffs, rollout deployment/ffs и public health setup_complete/version
в одной resource_group ffs-stage. Никаких Secrets/RBAC/exec/SSH/live-DB операций;
namespace/bootstrap/Secrets создаёт DevOps. Все старые compose/Android APK/mirror
инструменты сохранены; FFS SSH deploy больше не вызывается. Полный runbook и
runtime evidence описаны в [runbook](README.md), фактическая приёмка pending DevOps.
