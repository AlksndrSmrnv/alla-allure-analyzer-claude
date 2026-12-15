# Сборка `triage-result.json`, `report.md` и краткого разбора

Поток данных строго однонаправленный:
**собранные `diagnoses/P*.json` + `related-groups.json` + `manifest.json` → канонический `triage-result.json` → `report.md` и краткий разбор в чат.**

Внешние скиллы (тикеты, автоправки) читают только `triage-result.json`; человек читает краткий разбор в чате и при желании открывает `report.md`.

## 1. Сборка канонического `triage-result.json`

Строго соблюдай [`../../../schemas/triage-result.schema.json`](../../../schemas/triage-result.schema.json):
1. `schema_version: "1.0"`, `analysis_only: true`.
2. Перенеси `scope` (обязательно включая `repo_revision`, `repo_dirty`, `launch_revision`, `revision_match`), `coverage`, `passed_after_retry`, `muted_failures` из `manifest.json` и `inventory/summary.json`. Выведенные в `manifest.retired_problem_ids` родительские проблемы в финал **не включай**.
   - **Обязательная целостность `manifest.json` ([`../../../schemas/manifest.schema.json`](../../../schemas/manifest.schema.json), `additionalProperties: false`):** перед финалом убедись, что `manifest.json` не содержит лишних ключей и включает все 8 обязательных полей верхнего уровня (`schema_version: "1.0"`, `run_id`, `created_at`, `host_profile`, `capabilities` с обязательными `mcp_search`/`app_logs_skill` и 5 булевыми флагами, `scope` с `project_id`/`launch_id`/`collection_scope`, `pagination_ledger` с `pages_fetched`/`requested_page_size`/`unique_results`/`duplicate_ids_skipped`/`completeness`/`stopped_reason`, `warnings`). Рецепт 3 проверяет `manifest.json` автоматически рядом с `triage-result.json`.
3. Объедини активные `problems/P*.json` с `diagnoses/P*.json`:
   - если проблема не успела пройти `alla-diagnose` из-за бюджета — включи её с `category: "unknown"`, `grouping_basis: "unresolved_remainder"`, `consistency: "insufficient_evidence"`, `cause: null`, `confidence: "low"`, `evidence_ids: []` (не фабрикуй цитаты!), `app_logs_status: "not_needed"`, указав причину в `missing_evidence`;
   - **детерминированная свёртка `app_logs_calls[]` → `problems[].app_logs_status`:** если `app_logs_calls` отсутствует или пуст → `"not_needed"`; если хотя бы один вызов имеет `status == "matched"` → `"matched"`; иначе выбери наивысший приоритет из статусов в списке по порядку `ambiguous > denied > invalid_response > error > unavailable > unconfigured > no_match > not_needed`.
4. **Единый реестр `evidence[]` и полный ремаппинг ссылок:**
   - Переназначь все воркер-локальные ID (`P001-E01`, `P002-E01`, …) в уникальные глобальные `E001`, `E002`, … (с дедупликацией только идентичных пар `(result_id, source_ref, quote)`).
   - **Обязательно обнови ссылки во ВСЕХ трёх местах:**
     1. `problems[].evidence_ids`
     2. `problems[].code_locations[].evidence_ids`
     3. `problems[].patch_hints[].rationale_evidence_ids`
   - **Обязательное сохранение первоисточника каждой цитаты внутри `<run_dir>`:** для **каждого** элемента `evidence[]` запиши `<run_dir>/evidence/<EID>.json` (`{"evidence_id": "E001", "result_id": "18472", "source_ref": "...", "source_text": "..."}`) **до запуска Рецепта 3** — каталог прогона должен быть полностью самодостаточным и не зависеть от временных host spill-файлов (в профилях `workspace`/`isolated` отсутствие любого `evidence/<EID>.json` вызывает ошибку валидации Рецепта 3!). Бери очищенный дословный `source_text` из уже сохранённых внутри `<run_dir>` файлов:
     - `evidence/raw/<result_id>-L0.json` (создаётся Рецептом 1 — полные очищенные `message` и `trace` L0, в т.ч. для `broken`-падений);
     - `evidence/raw/<result_id>-L1.json` / `-L2.json` / `-L3.json` (создаётся Рецептом 2 по уровню сбора, путь в `details_saved_to` — очищенные `message`, `trace`, `failed_step_*`, `secondary_failures` и приоритетный каталог вложений);
     - `evidence/attachments/<result_id>/...` (создаётся Рецептом 2 с приоритетом или вторым проходом `--save-attachments`, постоянный реестр сохранённых путей — в `evidence/raw/<result_id>-saved-pass-<N>.json`; проверяй `saved_to`, `saved_truncated` и отсутствие ошибки в `attachment_errors`, включая `refused_overwrite`; для приложенных текстовых логов/журналов приложения ставь `source_type: "application_log"`, для логов раннера/автотеста — `testops_log`, для HTTP-обмена — `http_exchange`; для JSON-массивов цитаты бери именно из сохранённого файла или среза `--attachment`, а не из переформатированного `log_extracts`);
     - прочитанный фрагмент файла автотеста (`autotest_code`) или очищённый ответ внешнего скилла логов приложения (`application_log`).
5. **Точная семантика `results[].assignment_basis` (взаимоисключающие правила):**
   - `direct_evidence` — тест входит в `member_result_ids` проблемы с `category != "unknown"`;
   - `provisional_bucket` — тест входит в `provisional_result_ids` (детали не проверялись, отнесён по общему симптому);
   - `unresolved` — тест входит в `member_result_ids` проблемы с `category == "unknown"` (проверен, но причина не установлена, либо неразобранный остаток).
   - Подсчитай `diagnosed_count` (`direct_evidence`), `provisional_count` (`provisional_bucket`), `unresolved_count` (`unresolved`) и проверь `active_failures == diagnosed_count + provisional_count + unresolved_count`.
6. Выстави `coverage.details` и `validation.acquisition` честно: `coverage.details` может быть `"complete"` **только** если детали всех представителей (включая обязательный L3 для проблем, где тест искал данные в логе/журнале либо без лога нельзя отделить `environment` от `data`/`test`) реально собраны без отказов `skipped_budget`/`skipped_unsafe`, без технических сбоев `unavailable`/`spilled_inaccessible`/`truncated`, без неполного L3 (`partial`), без `unresolved_remainder` и без невыполненных `needs_more_details[]`. Для **каждого** затронутого результата с таким отказом/сбоем обязательно добавь **отдельную** строку в `coverage.limitations` вида `<problem_id> (result <result_id>): <skipped_budget|skipped_unsafe|...> — <содержательная причина по сути статуса и вложение/уровень>` (для `unresolved_remainder` — `<problem_id>: unresolved_remainder — <причина лимита/бюджета>`), поставь `coverage.details: "partial"` (или `"unavailable"`), и выстави `validation.acquisition` равным наихудшему статусу из `coverage.inventory` и `coverage.details` (`unavailable` < `partial` < `complete` — при отказе L3 он **не** может быть `"complete"`!).

### Каноническое шардирование для крупных прогонов (`active_failures > workspace.shard_threshold_active_failures`)

Чтобы внешний LLM-скилл не переполнил контекст на крупном прогоне, используй строго единую схему шардирования по настраиваемому порогу `workspace.shard_threshold_active_failures` (по умолчанию `100`):
- **Inline-режим (`active_failures <= shard_threshold_active_failures`):** `shards: null`; все `results[]`, `evidence[]`, `problems[].member_result_ids` и `provisional_result_ids` лежат внутри `triage-result.json`; у каждой проблемы `members_ref: null`.
- **Шард-режим (`active_failures > shard_threshold_active_failures`):**
  - `shards: { "results_files": ["shards/results-001.json", ...], "evidence_files": ["shards/evidence-001.json", ...] }` (каждый файл — JSON-массив тех же объектов `results[]` / `evidence[]`, по ~100 записей на файл).
  - В корневом `triage-result.json`: `results: []`, `evidence: []`.
  - В каждой проблеме `problems[]`: `member_result_ids: []`, `provisional_result_ids: []`, `representative_result_ids: [...]` (остаётся inline!), `total_affected_count: <полное число>`, и **`members_ref: "shards/members-P001.json"`**.
  - Формат файла `shards/members-P<NNN>.json`:
    ```json
    {
      "problem_id": "P001",
      "member_result_ids": ["18472", "18473"],
      "provisional_result_ids": ["18501", "18502"]
    }
    ```
  - Все пути шардов строго относительные вида `shards/<safe-name>.json` (без `..` и симлинков). Рецепт 3 проверяет inline- и шард-режим по **абсолютно одинаковым** инвариантам!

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

1. **Шапка прогона:** номер/название запуска, проект, ссылка на TestOps *(если определён доверенный `base_url` из конфига или прямой ссылки на запуск от пользователя; иначе — только ID без ссылки)*, время запуска, статус закрытия, ревизия автотестов (`repo_revision`, `repo_dirty`, `revision_match`), счётчики (если счётчик `null` — пиши «не собиралось», а не `0`!), число проблем (до и после `relate`).
2. **Коротко (2–4 абзаца обычного текста без списков и заголовков):** масштаб, 1–3 главные проблемы, с чего начать.
3. **Полнота и ограничения анализа:** ограничения сбора/деталей/диагностики, числа `подтверждено / предварительно по симптому / не разобрано`, предупреждения `warnings`.
4. **Разделы проблем по приоритету действий** (пустые разделы пропускай):
   - `## Требуют внимания` — `application`, `unknown` и любые `mixed_problems` (ошибки приложения первыми).
   - `## Дефекты автотестов` — `test` (с `code_locations` и кратким намерением `patch_hints`).
   - `## Стенд и тестовые данные` — `environment` и `data`.
   У проблем из `related_groups` ставь пометку «Связана с `P…` общей причиной (`RG…`): …».
5. **Карточка проблемы:** заголовок (`### P001 — <название> (<N> тестов[, из них <K> предварительно по симптому])`), *Что случилось*, *Причина (`категория`, уверенность)*, *Наблюдения*, *Где в коде автотестов*, *Подсказка для правки*, *Не хватает*, *Что делать*, *Затронутые тесты* (до 50, далее ссылка на `triage-result.json`).
6. **`## Прошли после повтора (N)`** и **`## Замьюченные падения (N)`** (если >0).
7. **`## Передача в смежные скиллы (Handoff)`:** путь к `triage-result.json`, `schema_version: 1.0`, статусы `validation`, сводка `suggested_next_action` и напоминание `analysis_only: true`.

### Зелёный прогон vs неполный сбор

- Зелёный отчёт («Активных падений нет») выпускай **только** при `active_failures == 0` **И** `coverage.inventory == "complete"` (и подтверждённом `project_id`).
- Если `active_failures == 0`, но `coverage.inventory != "complete"` — выпусти отчёт «Прогон разобран неполностью (нельзя считать зелёным)» с описанием причины остановки.

## 3. Краткий разбор в чате

Выведи пользователю лаконичную сводку прямо в ответ:
- строка статуса прогона (счётчики + сколько проблем + пометка `(!)` при любой неполноте или `repo_dirty: true`);
- блок «Коротко» (2–3 коротких абзаца);
- компактные карточки проблем (до 8 подробно; при >8 — компактный список);
- пути к файлам **`report.md`** и **`triage-result.json`**.
- В профиле `minimal` (без записи на диск) честно укажи: «Файлы на диск не сохранялись (профиль minimal); ниже приведён ограниченный разбор в чате» и приложи компактный JSON-блок ключевых проблем.
