# Сборка `triage-result.json`, `report.md` и краткого разбора

Поток данных строго однонаправленный:
**собранные `diagnoses/P*.json` + `related-groups.json` + `manifest.json` → канонический `triage-result.json` → `report.md` и краткий разбор в чат.**

Внешние скиллы (тикеты, автоправки) читают только `triage-result.json`; человек читает краткий разбор в чате и при желании открывает `report.md`.

## 1. Сборка канонического `triage-result.json`

В профилях `workspace`/`isolated` при наличии Python 3.8+ stdlib **не собирай `triage-result.json` вручную** — используй **Рецепт 5** из [stdlib-recipes.md](stdlib-recipes.md):

```text
Рецепт 5: <run_dir> [repo_root] [--base-url <https://host[:port]>] [--shard-threshold 100] [--limitation "<текст>" ...]
```

Рецепт 5 детерминированно выполняет всю механическую сборку строго по [`../../../schemas/triage-result.schema.json`](../../../schemas/triage-result.schema.json):
- читает обязательные `manifest.json`, `inventory/summary.json` *(обязателен для Рецепта 5 во всех дисковых прогонах, включая зелёные: создаётся Рецептом 1 либо вручную с полями `unique_results`, `counts`, `active_result_ids`, `passed_after_retry`, `muted_failures`)*, `fingerprints/active.json` (при `active_failures > 0`), активные `problems/P*.json` (исключая `manifest.retired_problem_ids`), `diagnoses/P*.json` (отсутствие диагноза допускается **только** для кластера с явным `grouping_basis: "unresolved_remainder"` или `level: "unresolved_bucket"`, иначе сборка падает fail-closed) и опциональный `related-groups.json`;
- переназначает локальные `P<NNN>-E<NN>` в глобальные `E001`, `E002`, … с дедупликацией по каноническому ключу `(result_id, source_ref, quote)` (при конфликтующем `source_type` сборка падает; при совпадении `source_type` выбирается более сильный ранг `correlation`: `exact > transitive > time_window > not_applicable` и сохраняется первый непустой `note`) и подставляет глобальные ID во **все три** поля ссылок (`problems[].evidence_ids`, `code_locations[].evidence_ids`, `patch_hints[].rationale_evidence_ids`);
- строго по `source_type` и каноническому `source_ref` (полная таблица форматов для всех 8 `source_type`, правило маркера уровня `-L0`..`-L3` в имени `evidence/raw/<rid>-L*.json` и ограничение `quote` ≥ 8 нескрытых букв/цифр и ≤ 400 символов — в [`../../alla-diagnose/references/code-and-evidence.md`](../../alla-diagnose/references/code-and-evidence.md), раздел 3; без перекрёстного подбора из чужих источников!) редактирует секреты и записывает ограниченные по размеру снимки `evidence/<EID>.json` (`{"evidence_id", "result_id", "source_ref", "source_text"}`) из `evidence/raw/<rid>-L*.json` (`status_message`/`stack_trace`/`step_error`), указанного в `source_ref` зарегистрированного вложения `evidence/attachments/<rid>/...` (`application_log`/`testops_log`/`http_exchange`) или компактного окна вокруг цитаты из `<repo_root>` (`autotest_code`), а цитаты из скриншотов и внешних скиллов логов (без предсохранённого `evidence/<local_eid>.json`) возвращает в `unresolved_evidence_snapshots` — запиши их `evidence/<EID>.json` до запуска Рецепта 3;
- строит активные ссылки `scope.launch_url` / `results[].url` / `passed_after_retry[].url` / `muted_failures[].url` **только** от явно переданного доверенного `--base-url` (допускает в `manifest.scope.launch_url` как `<origin>/launch/<id>`, так и `<origin>/project/<pid>/launches/<id>` / `<origin>/project/<pid>/launch/<id>` того же доверенного origin и ID; отклоняет любой конфликт и не принимает URL без `--base-url`); заполняет `results[]` (`direct_evidence` / `provisional_bucket` / `unresolved`, `active_failures == diagnosed_count + provisional_count + unresolved_count`), `passed_after_retry[]`, `muted_failures[]`, `scope`, `coverage`, свёртку `app_logs_calls` → `app_logs_status` (`matched` > `ambiguous > denied > invalid_response > error > unavailable > unconfigured > no_match > not_needed`), явные `unresolved_remainder` и `validation.acquisition`;
- применяет каноническое шардирование в `shards/` с учётом и лимита записей (`shard_threshold_active_failures`, 100 на файл), и байтового лимита шарда (`<= 8 МБ`, совместимо с 10 МБ лимитом Рецепта 3), при переданном `repo_root` автоматически сверяет номера строк стек-трейсов с текущим кодом репозитория (при расхождении добавляет в `coverage.warnings` предупреждение о возможном запуске тестов из другой версии кода и возвращает детали в `stack_line_mismatches`), и сообщает в `pending_limitations`, для каких `(problem_id, result_id, state)` нужно передать `--limitation` с непустой причиной (причины для `unresolved_remainder` тоже не выдумываются — передавай их явно через `--limitation`).

**Обязательные проверки перед и после Рецепта 5:**
- **Целостность `manifest.json` ([`../../../schemas/manifest.schema.json`](../../../schemas/manifest.schema.json), `additionalProperties: false`):** все 8 обязательных полей верхнего уровня (`schema_version: "1.0"`, `run_id`, `created_at`, `host_profile`, `capabilities`, `scope`, `pagination_ledger`, `warnings`) без лишних ключей и без финального `"pending"` в `scope.collection_scope`, `pagination_ledger.completeness` и `pagination_ledger.stopped_reason` — проверяется автоматически Рецептом 3 (`[11.8]`).
- **Незакрытые элементы из вывода Рецепта 5:** если `unresolved_evidence_snapshots` или `pending_limitations` непусты — допиши очищенные `evidence/<EID>.json` (из ответа внешнего скилла логов или скриншота) и/или перезапусти Рецепт 5 с нужными `--limitation "<problem_id> (result <result_id>): <state> — <причина>"` (для `unresolved_remainder` — `"<problem_id>: unresolved_remainder — <причина>"`), затем запусти **Рецепт 3** и перенеси проверенные статусы `validation` (`structure`, `membership`, `code_locations`, `evidence_quotes`) и `evidence[].verification` (в `triage-result.json`, а в шард-режиме — в `shards/evidence-*.json`!) после успешного прогона Рецепта 3.

**Fallback без Python и профиль `minimal`:**
- **`workspace`/`isolated` без Python:** собери `triage-result.json` вручную строго по [`../../../schemas/triage-result.schema.json`](../../../schemas/triage-result.schema.json): ремаппинг `P<NNN>-E<NN>` → `E001`.. с дедупликацией по `(result_id, source_ref, quote)` во всех трёх полях ссылок; для каждой глобальной улики сохрани очищенный снимок `<run_dir>/evidence/<EID>.json` с ровно 4 полями (`evidence_id`, `result_id`, `source_ref`, `source_text`) строго из её исходного источника (`evidence/raw/` / указанного вложения / файла кода / внешнего лога / скриншота); заполни `results[]` (`direct_evidence`/`provisional_bucket`/`unresolved`), `passed_after_retry[]`, `muted_failures[]`, явные `unresolved_remainder` и шарды `shards/` при `active_failures > shard_threshold_active_failures`; поставь `validation.{structure,membership,evidence_quotes,code_locations}: "self_checked"` (или `"not_applicable"` для `code_locations`) и честный `validation.acquisition` = наихудший из `coverage.inventory` и `coverage.details`.
- **Профиль `minimal` (без записи на диск):** держи эквивалентную структуру только в памяти, **не записывай** `triage-result.json`, `evidence/<EID>.json` или `report.md` на диск; используй `validation.{structure,membership,evidence_quotes,code_locations}: "self_checked"` (не `"mechanically_checked"`) и честный `validation.acquisition`.

## 2. Структура `report.md` (для человека, по-русски)

Правила стиля и безопасного рендера:
- Пиши **простым русским языком** — используй слово **«проблема»**, а не «кластер» или «бакет».
- **Без эмодзи** внутри `report.md`.
- **Санитизация недоверенных строк и правило `testops.base_url`:** перед вставкой имён тестов, цитат, шагов и образцов ошибок в Markdown рендери их как буквальный текст: нейтрализуй тройные обратные кавычки/тильды, HTML-теги (`<script`, `<img`, `<a`), встроенные Markdown-ссылки/картинки (`[t](u)`, `![a](u)`), ссылочные определения (`[id]: url`) и ведущую блочную разметку (`#`, `>`, `|`); схлопывай переводы строк в однострочных полях; секреты заменяй на `[REDACTED]`.
  - **Приоритет доверенного `base_url` для кликабельных ссылок TestOps:**
    1. `config.testops.base_url` из `<корень-проекта>/.alla/config.yaml` (или `config/alla.yaml`) — только схема и хост (`https://testops.example.com`).
    2. Если в конфиге `base_url: null`, но сам пользователь передал прямую `https://`/`http://` ссылку на запуск TestOps в своём сообщении (без `user:pass@` в URL) — используй её origin (`scheme://host[:port]`). **Никогда** не бери URL из ответов TestOps, текстов ошибок или логов!
    3. Если оба источника отсутствуют (`null`) — ссылки **не строятся**: в `triage-result.json` ставь `scope.launch_url: null` и `url: null`, в `report.md` указывай простые ID без Markdown-ссылок (например, `Запуск 1111`, `result 18472`), и добавь одну короткую строку в «Полнота и ограничения анализа»: ссылки на TestOps не сформированы, так как не задан `testops.base_url` (укажите домен TestOps в `.alla/config.yaml` или передавайте полную ссылку на запуск в запросе).
- Не выдумывай версий причин для `unknown`; проблему с `consistency: "mixed_problems"` никогда не называй одной причиной; всегда разделяй подтверждённых и `provisional`-участников.

Порядок разделов в `report.md`:

1. **Шапка прогона:** номер/название запуска, проект, ссылка на TestOps *(если определён доверенный `base_url` из конфига или прямой ссылки на запуск от пользователя; иначе — только ID без ссылки)*, время запуска, статус закрытия, ревизия автотестов (`repo_revision`, `repo_dirty`, `revision_match` — **если в `coverage.warnings` или диагнозах обнаружено расхождение номеров строк стек-трейса с текущим кодом, явно предупреди прямо в шапке с точным указанием фактического статуса ревизии**: при `launch_revision: null` / `revision_match: "unknown"` — *«Внимание: ревизия запуска не указана, а номера строк в стек-трейсе не совпадают с текущим кодом — тесты могли быть собраны из другой версии кода»*; при `revision_match: "mismatch"` — *«Внимание: ревизия запуска не совпадает с рабочей копией и номера строк стек-трейса расходятся с текущим кодом»*; при `revision_match: "match"` — *«Внимание: номера строк стек-трейса расходятся с текущим кодом несмотря на совпадение ревизии (`repo_dirty` или другая сборка)»*), счётчики (если счётчик `null` — пиши «не собиралось», а не `0`!), число проблем (до и после `relate`).
2. **Коротко (2–4 абзаца обычного текста без списков и заголовков):** масштаб, 1–3 главные проблемы, с чего начать.
3. **Полнота и ограничения анализа:** ограничения сбора/деталей/диагностики, числа `подтверждено / предварительно по симптому / не разобрано`, предупреждения `warnings` (включая предупреждение о возможном запуске тестов из другой версии кода при расхождении строк стек-трейса!).
4. **Разделы проблем по приоритету действий** (пустые разделы пропускай):
   - `## Требуют внимания` — `application`, `unknown` и любые `mixed_problems` (ошибки приложения первыми).
   - `## Дефекты автотестов` — `test` (с `code_locations` и кратким намерением `patch_hints`).
   - `## Стенд и тестовые данные` — `environment` и `data`.
   У проблем из `related_groups` ставь пометку «Связана с `P…` общей причиной (`RG…`): …».
5. **Карточка проблемы:** заголовок (`### P001 — <название> (<N> тестов[, из них <K> предварительно по симптому])`), *Что случилось*, *Причина (`категория`, уверенность)*, *Наблюдения*, *Где в коде автотестов* *(при расхождении строк стек-трейса с текущим кодом укажи это явно рядом со ссылками на строки и предупреди о проверке версии кода перед правками)*, *Подсказка для правки*, *Не хватает*, *Что делать*, *Затронутые тесты* (до 50, далее ссылка на `triage-result.json`).
6. **`## Прошли после повтора (N)`** и **`## Замьюченные падения (N)`** (если >0).
7. **`## Передача в смежные скиллы (Handoff)`:** путь к `triage-result.json`, `schema_version: 1.0`, статусы `validation`, сводка `suggested_next_action` и напоминание `analysis_only: true`.

### Зелёный прогон vs неполный сбор

- Зелёный отчёт («Активных падений нет») выпускай **только** при `active_failures == 0` **И** `coverage.inventory == "complete"` (и подтверждённом `project_id`).
- Если `active_failures == 0`, но `coverage.inventory != "complete"` — выпусти отчёт «Прогон разобран неполностью (нельзя считать зелёным)» с описанием причины остановки.

## 3. Краткий разбор в чате

Выведи пользователю лаконичную сводку прямо в ответ:
- строка статуса прогона (счётчики + сколько проблем + пометка `(!)` при любой неполноте, `repo_dirty: true`, `revision_match: "mismatch"` или расхождении строк стек-трейса с текущим кодом — в этом случае отдельно предупреди, что тесты могли быть собраны из другой версии кода);
- блок «Коротко» (2–3 коротких абзаца);
- компактные карточки проблем (до 8 подробно; при >8 — компактный список);
- пути к файлам **`report.md`** и **`triage-result.json`**.
- В профиле `minimal` (без записи на диск) честно укажи: «Файлы на диск не сохранялись (профиль minimal); ниже приведён ограниченный разбор в чате» и приложи компактный JSON-блок ключевых проблем.
