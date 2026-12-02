# Family Finances Service

## Где работать

Go-сервис для одной семьи с SQLite и Android-клиентом. Точка сборки сервера — `internal/run.go`. [Справочник сервера](docs/guides/server.md) описывает хранение, API и версии. [Карта документации](docs/README.md) ведёт к требованиям и сценариям.

## Правила работы

- Изменение схемы должно работать и на новой базе, и при обновлении установленной версии. Обновляй начальную схему и добавляй номерную миграцию по [правилам SQLite](migrations/README.md). `make db-reset` удаляет локальную базу разработки.
- Контракт Android — `docs/api/openapi.yaml`. После его правки выполни `make -C android api-gen` и включи сгенерированный код в изменение. Модули и правила версии описаны в [Android-клиенте](android/README.md) и [моделях API](android/core/api/README.md).
- На stage у SQLite один писатель. Резервное копирование, остановку записи, проверку восстановления и порядок переключения определяют [инструкция stage](k8s/README.md) и [инструкция резервного копирования](deploy/backup/README.md). Сохраняй оригиналы базы, WAL и копий.

Устройство стендов и границы доступа описаны в [схеме развёртывания](deploy/architecture.md).

## Проверки

Для изменений кода обязательны `make fmt`, `make test` и `make lint` с нулём замечаний. Android проверяй через `make -C android check`, свежесть генерации — `make -C android api-check`. Для Compose и Caddy используй `make compose-config` и `make caddy-validate`.
