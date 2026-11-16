# Specs — аудит проекта, август 2026

Результаты сквозного аудита Family Finances Service перед self-hosted развёртыванием.

## Статус кодового среза на 16.11.2026 — T0059

Подготовлены k3s manifests/render/bootstrap для одной семьи и SQLite writer,
app/backup images одного SHA, native CLI snapshots с actual KEEP, scoped RAID
generations/readback/isolated restore, MR gates и protected server tag delivery.
Main только публикует пару immutable refs, без runtime deploy. Android APK/signing/
mini TLS/GitHub mirror сохранены. API/domain/schema этим срезом не меняются.
[Кодовый план](../plans/completed/20261116-ffs-stage-k8s-backups.md),
[миграция/rollback](../../k8s/README.md), [backup runbook](../../deploy/backup/README.md).

Это не подтверждение runtime readiness. Pending DevOps T0060: actual preflight,
owner merge/green-main refs, source fencing/final snapshot, standalone restore
и all-table diff0, accepted-image migration rehearsal, one-writer route switch,
observability, контролируемая Android/API приёмка, scoped offsite/manual backup,
реальная scheduled night и weekly isolated restore/retention evidence. Порядок:
hub-dev → fitness → DPP → hub-stage → FFS. Старые данные/volumes/images/backups
сохраняются; ранние tags, автоматический setup/reset-password и paid LLM smoke
не допускаются. Исторические live-аудиты ниже не являются evidence этого переноса.

| Документ | О чём |
|---|---|
| [001-project-assessment.md](001-project-assessment.md) | Общая оценка: архитектура, качество кода, тесты, что готово и что нет |
| [002-security-audit.md](002-security-audit.md) | Безопасность. **Содержит блокеры развёртывания** |
| ~~003-ui-ux-audit~~ | Аудит интерфейса — устарел, UI удалён планом 03; файл удалён, ссылки U-0x в 001/002/004 исторические |
| [004-deployment-readiness.md](004-deployment-readiness.md) | Готовность к деплою на домашний сервер |
| [005-api-only-redesign.md](005-api-only-redesign.md) | **Направление развития (сентябрь 2026):** API-only бэкенд для Android, bearer-аутентификация, решения A-01…A-14 и двенадцать планов |

## Как проводился аудит

- **Дата:** 16 августа 2026, коммит `995aebf` (ветка `main`, дерево чистое)
- **Тесты:** `go test ./...` — все пакеты зелёные; покрытие 61.9% по строкам
- **Runtime:** приложение запущено локально (`ENVIRONMENT=development`, SQLite `./data/budget.db`, порт 8090)
- **UI:** реальный Chrome через `agent-browser`, аудит доступности — axe-core 4.12.1
- **API:** проверки `curl` без сессии, с чистым cookie jar

Все находки ниже воспроизведены на живом экземпляре, а не выведены из чтения кода.
Команды воспроизведения приведены в каждом документе.

## Сводка

Проект технически крепкий: чистая слоёная архитектура, 75 тестовых файлов,
строгий линтер, продуманные скрипты развёртывания. Но **на момент аудита выставлять
его в интернет было нельзя** — REST API работал без аутентификации (проверено live:
чтение, создание и удаление чужих данных без единого пароля).

Порядок работ: сначала блокеры из 002, затем баги UI из 003, затем чистка деплоя из 004.

| Приоритет | Находка | Документ | Статус |
|---|---|---|---|
| P0 | `/api/v1/*` без аутентификации — полный CRUD анонимно | [002](002-security-audit.md#s-01) | ✅ закрыта |
| P0 | `docker-compose.yml` не стартует (нет `CSRF_SECRET`) | [004](004-deployment-readiness.md#d-01) | ✅ закрыта |
| P0 | Docker-образ не опубликован — все compose-файлы ссылаются на несуществующий тег | [004](004-deployment-readiness.md#d-02) | ✅ сборка из исходников |
| P1 | Страница первичной настройки грузится без CSS; `/health` отдаёт 302 | 003 U-01 | ✅ закрыта |
| P1 | Навигация пропадает на всех списках | 003 U-02 | ✅ закрыта |
| P1 | Нет защиты от перебора пароля на уровне приложения | [002](002-security-audit.md#s-03) | ✅ закрыта планом 03 (лимитер в `internal/auth`) |
| P2 | Мёртвый `layouts/base.html`, 20 копий вёрстки | 003 U-04 | — UI удалён |
| P2 | Английские заголовки, битые ссылки | 003 U-05 | ✅ закрыта |
| P2 | Контраст ниже WCAG AA | 003 U-06 | — UI удалён |

## Статус на 17.08.2026

План [20260816-deployment-blockers](../plans/completed/20260816-deployment-blockers.md)
(коммиты `077783b`..`63a4ea3`) закрыл **все P0** — блокеров развёртывания больше нет.
Проверено на живом сервере и на реальном `docker run`: `make test` зелёный,
`make lint` — 0 issues, покрытие 63.1% против исходных 61.9%.

Ревью фазы 1 закрыло сверх плана: `/budgets/alerts` (страница переписана под
реальную view-модель), `/users` и `/users/new` (рендерились по несуществующим
именам шаблонов), `/categories/:id` и `/categories/:id/edit`, перерисовку форм
после ошибок валидации, страницу приглашения и два HTMX-партиала категорий.
Все они отдавали 500 или обрезанный HTML, потому что рендерер писал прямо в
ответ и статус ошибки не выставлялся — теперь шаблон исполняется в буфер, а
страница ошибки уходит с настоящим кодом.

## Статус на 05.09.2026

План [03-bearer-auth-web-removal](../plans/completed/20260904-03-bearer-auth-web-removal.md) закрыл
S-03 и дал API-токены; веб-интерфейс удалён, поэтому U-03/U-04/U-06 сняты вместе с аудитом 003.

Открыто:

| Что | Почему отложено |
|---|---|
| Тег `v0.1.0` и публикация образа | Действие владельца репозитория; план 04 закрыт, контракт денег и дат совпадает с `openapi.yaml` |

## Статус на 06.09.2026

План [04-schema-and-money](../plans/completed/20260904-04-schema-and-money.md) переписал
`001_consolidated`: деньги — `amount_minor`/`spent_minor` (int64), даты операций и бюджетов —
календарные `TEXT`, у семьи появился `timezone`. Роль `child`, инвайты и `budget_alerts` удалены.
`POST` транзакции, бюджета и категории идемпотентен по клиентскому `id`. Покрытие
`docs/api/openapi.yaml` проверяется в обе стороны, поэтому спецификация и код совпадают.
