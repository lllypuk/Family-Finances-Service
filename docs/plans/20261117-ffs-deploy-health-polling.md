# FFS deploy CI: bounded post-rollout health polling

## Статус

РЕАЛИЗОВАНО: Task1-3 закрыты; 30 unittest зелёные (виртуальное время), make fmt/test/lint чисто; test_delivery identity-подтесты на HEALTH_BUDGET_SECONDS=0.5 с реальным чтением ответа. Post-review (Root gap): явный статус-гард — успех только HTTP 200; 201/202/204 fail closed http:<code>; getcode/status-фолбэк в тестах реалистичен. Семантика финала — по консультации: primary = последний содержательный класс; elapsed/attempts несут факт исчерпания бюджета; "budget" — только когда ни одной попытки не было.

Plan-review `e8690ee3` и консультация Codex (`/tmp/ffs-post-rollout-health-consultation.md`) учтены до кода.

## Причина (по trace Root `/tmp/devlead-ffs1393-deploy9273-failed.log`)

Rollout успешен (16:53:40.350), единственный `urlopen("/health", timeout=20)` упал через ~0.1 с; `except (OSError, …)` печатает только generic-строку — класс отказа (HTTP/transport/TLS/JSON/identity) и фактический ответ неизвестны. Повторов нет. Гипотеза гонки со старой версией не доказана и не опровергнута — фикс делает диагноз видимым и добавляет корректный ограниченный повтор.

## Границы (Root scope)

Только post-rollout health-этап `deploy/ci/deploy-stage.py`. Не трогать: apply/rollout, prepare/identity-гарды, протокол/app/DB/RBAC/render/ресурсы/API-контракты, TLS-политику (строгая проверка по умолчанию, без downgrade). Fail-closed: успех — только HTTP 200 + JSON `version == RELEASE_VERSION` (exact) + `setup_complete is True`; старая/ложная версия — никогда не успех.

## Решение

1. Polling-цикл: monotonic-бюджет 90 с (константа) стартует ПОСЛЕ rollout; per-request timeout min(20 с, remaining) — сохраняет сегодняшние 20 с и зелёность существующего теста (P1-1); фиксированный backoff 2 с (инжект sleep; в unit-тестах без реального сна). Apply/rollout никогда не повторяются.
2. Классификация (по Codex-консультации). Transport-whitelist явно (P2-2): errno ECONNREFUSED/ECONNRESET/ECONNABORTED/ENETUNREACH/EHOSTUNREACH, socket.gaierror EAI_AGAIN, TimeoutError/socket.timeout, http.client.RemoteDisconnected/IncompleteRead (в т.ч. на read-фазе ПОСЛЕ успешного urlopen — P2-1); неизвестные OSError → sanitized `transport_unknown`/RED; TLS fatal проверяется РАНЬШЕ общего OSError, timeout, HTTP ровно {408, 429, 500, 502, 503, 504} (501/505 и прочие — permanent fail-fast, несовместимый HTTP/протокольный контракт), JSON/schema mismatch, identity (wrong version/setup false). Немедленный RED: TLS cert/hostname verification error и известные TLS config errors, HTTP 401/403/404 и прочие permanent 4xx. SSLError не ретраить целиком: certfail — fatal; SSLEOF классифицировать transient. HTTPError ловить ДО URLError, обязательно close, тело не парсить как успех. Неизвестные исключения — безопасный label без str(exc)/traceback.
3. Диагностика sanitized: attempt/elapsed_s/class/status/version_match/setup bool|unknown/action; финал — deadline+last_class+attempts. Без URL/body/headers/actual version/exception text.
4. Redirect: urllib следует автоматически — health-only opener без редиректов ЛИБО exact final-URL check без печати (иначе чужой endpoint с тем же тегом даст ложный PASS).
5. Bounded read 64KiB+1 вместо unlimited json.load.
6. Не заявлять логический polling-бюджет как доказанный hard wall-clock: urllib timeout не обрывает зависший fetch; late-PASS исключён post-read проверками, hard cap не требуется (CI-джоба сама ограничена).

## Задачи (3 natural ⇒ self Pi)

- **Task 1**: RED unit-тесты (runner: `python3 -m unittest discover -s deploy/ci/tests -v`, как в CI job validate:k8s — P1-3) в `deploy/ci/tests/test_delivery.py` (моки urlopen side_effect, виртуальное время): stale-version → затем correct → PASS с числом попыток; permanent wrong version до дедлайна → FAIL c `identity`; conn refused N раз → затем успех; HTTP 502→503→200; TLS cert-ошибка → немедленный FAIL; SSLEOF → transient retry; HTTP 401/403/404 → немедленный FAIL; 408/429/{500,502,503,504} → retry; 501/505 → fail-fast; transport_unknown → RED; redirect на чужой URL → не PASS (opener-политика/финал-URL); read >64KiB → json-класс отказ; budget exhaustion → FAIL `budget`; все тесты без реальных sleep (мок sleep); существующие тесты identity/rollout-failure сохраняются зелёными (timeout урlopen по-прежнему 20).
- **Task 2**: GREEN — рефактор health-этапа `deliver()` на `_await_public_health(...)` с бюджетом/классификацией/sleep-инжектом; generic-хендлер main() не глотает новую typed-ошибку.
- **Task 3**: docs — строка в k8s/README и k8s/CONTRACT: health-этап теперь опрашивает ≤90 с (P2-3).

## Non-goals

Re-apply, rollout-повторы, изменения протокола/app, runtime-действия, retry deploy-джобы.
