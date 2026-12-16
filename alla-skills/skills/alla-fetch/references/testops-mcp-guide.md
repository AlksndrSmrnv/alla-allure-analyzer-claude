# Руководство по работе с MCP Allure TestOps

Этот справочник фиксирует проверенные особенности встроенного MCP-сервера Allure TestOps (26.2.1.8+) и защитные правила против переполнения контекста.

## 1. Инспекция схемы инструмента (ничего не угадывай)

`testops_find_testresults` — это ориентир (суффикс) имени инструмента; на реальном хосте вызываемое имя часто имеет префикс MCP-сервера (например, `mcp__testops-mcp-server__testops_find_testresults` или `mcp__allure-testops__testops_find_testresults`). Вызов по короткому имени без префикса отбивается мостом хоста — **всегда бери точное вызываемое имя из каталога инструментов / `tool_search` / `inputSchema`** и сохраняй его в `manifest.capabilities.mcp_search.tool_name`.

Имена параметров также могут отличаться между версиями TestOps. Перед первым вызовом проверь фактическую `inputSchema` инструмента и сопоставь роли параметров:

| Роль | Типичные кандидаты в `inputSchema` | Замечание |
|---|---|---|
| AQL-фильтр | `aql`, `query`, `rql`, `filter` | По умолчанию `aql` |
| Проект | `projectId`, `project_id`, `project` | Если в `required` — обязателен в **каждом** вызове |
| Номер страницы | `page`, `pageNumber` | Индексация с `0`; если параметра нет — сервер отдаёт только одну страницу |
| Размер страницы | `size`, `pageSize`, `limit` | Консервативно `10` на непроверенных хостах или `budgets.inventory_page_size` (20) |
| Расширение | `expand`, `expansion`, `expands` | Массив строк: `"scenario"`, `"fixtures"`, `"attachments"` |

Не выдумывай неподтверждённые параметры (фильтры размера вложений, выборку конкретных `attachment_id`, проекцию полей, byte-ranges). Используй только то, что реально объявлено в `inputSchema`.

### Примеры аргументов вызовов `testops_find_testresults`

```json
// Проба projectId (size=1, без expand)
{"projectId": 12, "aql": "launch = 8472", "page": 0, "size": 1}

// L0: страница полного инвентаря прогона (размер страницы фиксирован на весь проход!)
{"projectId": 12, "aql": "launch = 8472", "page": 0, "size": 20}

// L0 (крупный прогон): только падения + лёгкая проба passed (size=1 ради totalElements)
{"projectId": 12, "aql": "launch = 8472 and (status = \"failed\" or status = \"broken\")", "page": 0, "size": 20}
{"projectId": 12, "aql": "launch = 8472 and status = \"passed\" and hidden = false", "page": 0, "size": 1}

// L1: одиночный результат без expand (полный statusDetails + trace)
{"projectId": 12, "aql": "id = 18472"}

// L2 / L3: одиночный результат с expand (строго один id и только при подтверждённой защите контекста!)
{"projectId": 12, "aql": "id = 18472", "expand": ["scenario", "fixtures"]}
{"projectId": 12, "aql": "id = 18472", "expand": ["scenario", "fixtures", "attachments"]}
```

## 2. Определение `projectId`

Номер прогона (`launch_id`) сам по себе не определяет проект TestOps. Настоящий TestOps обычно требует `projectId`, а на чужой проект отвечает **пустой страницей** (не ошибкой 404).

Порядок определения:
1. Явный `project_id` из запроса пользователя или из URL вида `…/project/<ID>/launches/…`.
2. `testops.default_project_id` из доверенного конфига (`.alla/config.yaml` → `config/alla.yaml`).
3. Автоподбор среди `testops.candidate_project_ids`: лёгкие запросы `aql: "launch = <launch_id>"`, `page: 0`, `size: 1` без `expand`. Первый проект, вернувший непустой `content` или `totalElements > 0`, считается найденным.
4. Если параметр проекта обязателен в схеме, а кандидатов нет или все вернули пусто — **остановись и задай пользователю один короткий вопрос** (перечислив проверенные проекты). Не угадывай номер проекта и не считай прогон пустым/зелёным, пока не подтверждён проект.

## 3. Пагинация и 10 инвариантов леджера

Контейнер ответа может называться `content`, `items`, `results`, `data` или прийти голым списком. Если пришёл словарь без известного списка — это **ошибка формата ответа**, а не пустая страница!

Веди явный `pagination_ledger` в `manifest.json` по 10 правилам:
1. **Дедупликация строго по `result.id`**, никогда не по имени теста или `testCaseId` (параметризованные тесты и повторы делят `testCaseId`; в незакрытом прогоне страницы сдвигаются и дают повторы ID). Если один `result.id` пришёл повторно с **другим** `status`/`hidden`/`muted` — фиксируй `conflicting_duplicates` и предупреждение о дрейфе!
2. **Не меняй `page_size` посреди обхода!** При нумерованной пагинации смена `size` с `20` на `50` между страницей `0` и страницей `1` молча пропустит записи с индексами `20..49`. Выбери безопасный `size` (`10–20`) и держи его постоянным до конца прогона (либо начни заново с `page=0`).
3. **Учитывай урезание страницы сервером**: если запросили `size=20`, а сервер сам урезал до `size=10` при `totalElements > 10`, фиксируй `effective_page_size = 10` и листай последовательно `page = 0, 1, 2, …` с тем же `requested_page_size`.
4. **Короткая страница без `totalElements`/`totalPages` — ещё не конец**: продолжай, пока приходят новые `result.id`.
5. **Различай `totalPages` и `totalElements`**: если сервер прислал только `totalPages` без `totalElements`, оставь `reported_total_elements: null` (вычисленное произведение дало бы ложную «потерю»).
6. **Сверяй остановку с итогами сервера!** При `empty_page` или `repeated_page_no_new_ids` остановись немедленно, НО сверь `unique_results` с `reported_total_elements` и `pages_fetched` с `reported_total_pages`: если получено меньше заявленного сервером — ставь **`completeness: "partial"`** (никогда не `"complete"`!).
7. **Преждевременный стоп = `partial`**: достижение `inventory_max_pages`, бюджета контекста или нефатальной ошибки на странице `k > 0` фиксируется как `completeness: "partial"` с конкретным `stopped_reason`.
8. **Незакрытый прогон (`launch.closed === false`)**: добавь предупреждение в `manifest.warnings` о возможном дрейфе результатов (если поле `closed` не пришло — `null`, идущим прогон не считай).
9. **Метаданные прогона (`launch_name`, `launch_closed`, `launch_created_at`, `launch_revision`):**
   - Сначала проверь каталог MCP-инструментов хоста (`tool_search`): если сервер предоставляет **read-only** инструмент чтения запуска (ориентир `testops.launch_tool_hint`, например `mcp__...__testops_get_launch` или `*find_launches*`; строго без мутирующих `close`/`reopen`/`update`/`delete`!), вызови его 1 раз для `launch_id` (передав `projectId`, если он в `required`), сохрани имя инструмента в `manifest.capabilities.mcp_search.launch_tool_name` и проверь подлинность ответа по единому правилу доверия ниже. Из подтверждённой записи извлеки `name`, `closed`, `createdDate` и ревизию сборки/коммита из `tags`/`labels`/`environment`/`commit`/`revision` (если явно присутствует).
   - **Попольный fallback к L0:** если отдельного read-only инструмента запуска на MCP-сервере нет (типично для встроенного MCP TestOps 26.2.1.8+), инструмент вернул ошибку/пустой/неоднозначный ответ либо не совпал `id == launch_id` (при отсутствии расхождения `projectId`), либо в его ответе отсутствуют отдельные поля — для каждого недостающего поля бери значение из `launch_metadata` в `inventory/summary.json` (передавай `--launch-id` и `--project-id` в Рецепт 1; он извлекает `launchName`/`launch.name`, `launch.closed`, явный `launch.createdDate` — с оценкой по раннему результату только при `full_launch`, а для `active_failures` `launch_created_at: null` — и ревизию с приоритетом полей `launch` над полями результатов). Если поле отсутствует в обоих источниках, возник конфликт ревизий (`launch_revision_conflict`) или конфликт идентичности `launch_id` (`launch_identity_conflict`) — честно оставляй `null` и `revision_match: "unknown"`.
   - **Единая граница доверия для `projectId` и `launch_id` (одинакова для инструмента запуска и L0-ответов):**
     - если в ответе MCP (или `launch_metadata.observed_project_ids` / `project_identity_mismatch: true` в L0) обнаружен `projectId`, не совпадающий с доверенным `project_id` из раздела 2, — **остановись и сообщи пользователю о несоответствии проекта** (никогда не подменяй доверенный `project_id` и не строй пути файлов из ответа TestOps!);
     - если `projectId` совпадает или отсутствует, но ответ инструмента запуска содержит ошибку, пустой/неоднозначный список или чужой `launch.id != launch_id` — отбрось этот ответ, добавь предупреждение в `manifest.warnings` и перейди к попольному fallback на проверенные L0 `launch_metadata` (если и в L0 `launch_identity_conflict: true` — отбрось метаданные L0 и оставь поля `null`).
10. **Никаких ложных зелёных прогонов:** 0 найденных активных падений считается зелёным прогоном **только** при `completeness == "complete"` и подтверждённом `projectId`.

### Стратегия для крупных прогонов (фильтр AQL)

> **Важно:** этот блок применяется **только** когда `totalElements` превышает бюджет полного сбора (`budgets.inventory_max_pages * effective_page_size`, по умолчанию `50 × 20 = 1000`) или не помещается в бюджет контекста (переход в `collection_scope: "active_failures"`). Пока прогон укладывается в бюджет полного сбора (`collection_scope: "full_launch"`), выгружай `aql: "launch = <id>"` целиком (чтобы сохранить точную статистику `passed_after_retry`) и **не выполняй** отдельные AQL-пробы по `hidden`/`muted`/`skipped`.

> **Критично про кавычки в AQL:** все **строковые** значения в AQL (прежде всего статусы: `status = "passed"`, `status = "failed"`, `status = "broken"`, `status = "skipped"`) **обязательно** бери в двойные кавычки (`"..."`). Без кавычек (`status = passed`) реальный Allure TestOps может молча проигнорировать условие фильтра и вернуть `totalElements` **всего проекта** (например, `27 202` вместо `470` в прогоне!). Числа (`launch = 8472`, `id = 18472`) и булевы (`hidden = false`, `muted = true`) пишутся без кавычек. **Обязательная проверка результата пробы:** если `totalElements` фильтрованной пробы оказался **больше** `reported_total_elements` прогона `launch = <id>` — проба сломана, не используй это число!

Если на странице `0` видно, что полный прогон не укладывается в бюджет (`totalElements > inventory_max_pages * effective_page_size` или ограничение контекста):
- Проверь поддержку фильтра `aql: "launch = <id> and (status = \"failed\" or status = \"broken\")"`.
- Если фильтр работает без ошибки AQL:
  - Зафиксируй `collection_scope: "active_failures"` в `manifest.json`.
  - Для общей статистики прогона допустимы сверхлёгкие `size=1` пробы по статусам (`totalElements`):
    - `passed`: `launch = <id> and status = "passed" and hidden = false`
    - `skipped`: `launch = <id> and status = "skipped" and hidden = false`
    - `muted` (именно замьюченные падения, не любые muted!): `launch = <id> and muted = true and hidden = false and (status = "failed" or status = "broken")`
    - `hidden`: `launch = <id> and hidden = true`
  - Если какая-то проба не поддерживается сервером или вернула `totalElements > reported_total_elements` прогона — ставь соответствующий счётчик `null` (а **не `0`**!) и добавь оговорку в `coverage.limitations`.
  - **Повторы (`passed_after_retry`):**
    - если `hidden`-проба поддерживается и вернула `totalElements == 0` (в пределах `reported_total_elements` прогона), скрытых попыток в прогоне нет — допустимо и точно ставить `hidden: 0` и `passed_after_retry_count: 0`;
    - если `hidden > 0` или `hidden`-проба не поддерживается — без полного сбора прогона (включая финальные `passed`) восстановить `passed_after_retry` нельзя: ставь `passed_after_retry_count: null` и фиксируй ограничение в `coverage.limitations`.
- Если AQL-фильтр не поддерживается — откатись к постраничному `launch = <id>` в пределах бюджета страниц и честно отметь `partial`, если бюджет исчерпан.

## 4. Лестница эскалации деталей (L0 → L1 → L2 → L3) и защита контекста

Запрашивай детали строго **по одному результату**: `aql: "id = <result_id>"` (список ID с `expand` в Allure TestOps не работает). После ответа **обязательно проверь**, что в вернувшейся записи `id == <запрошенный result_id>`; чужой ID не принимай.

| Уровень | Запрос MCP | Что даёт | Риск для контекста |
|---|---|---|---|
| **L0** | `aql: "launch = <id>"`, без `expand` | ID, имя, `fullName`, статус, `hidden`, `muted`, `createdDate`, часто `statusDetails.message` (обычно без `trace`) | Низкий–умеренный (большие сообщения даже на L0 могут быть тяжёлыми — держи малый `size`) |
| **L1** | `aql: "id = <id>"`, без `expand` | `trace` верхнего уровня и полный `statusDetails` | Низкий–умеренный (длинный стек-трейс возможен без лимита сервера) |
| **L2** | `aql: "id = <id>"`, `expand: ["scenario", "fixtures"]` | Дерево шагов (`failed_step_path`), фикстуры `before`/`after`, метаданные вложений. *Важно: поведение частичного `expand` не гарантировано на всех версиях TestOps — сервер может проигнорировать фильтр и вернуть тела вложений!* | **Высокий**, пока `partial_expand_verified != true` |
| **L3** | `aql: "id = <id>"`, `expand: ["scenario", "fixtures", "attachments"]` | Всё из L2 + словарь `attachments` с полным `content` (тексты логов как есть, бинарные скриншоты — в base64!) | **Критический** (1 PNG 5 МБ = ~6,7 МБ base64 прямо в контекст!) |

### Жёсткая политика безопасности до вызова `expand` (L2 и L3)

> **Никакой промпт не спасёт контекст после того, как хост уже вставил многомегабайтный ответ MCP в историю диалога.**

Перед **любым** вызовом с `expand` (и L3, и непроверенным L2!) проверь `manifest.capabilities`:
- **Разрешено вызывать `expand`**, только если выполняется хотя бы одно:
  1. Хост технически ограничивает размер ответа MCP или сбрасывает (spill) большой ответ в файл на диске с возможностью ограниченного чтения (`bounded_responses` или `spill_to_disk`); ИЛИ
  2. Вызов выполняется в изолированном одноразовом контексте, чей сбой не обрушит основной `alla-triage` (`isolated_workers`).
- **Запрещено вызывать L2/L3**, если ни одной защиты нет (незащищённый `Minimal` без лимитов ответов): оставайся на L0/L1, выставляй `acquisition_state: "skipped_unsafe"` и опирайся на сообщение, стек-трейс, код автотестов и внешний скилл логов приложения.
- Всегда вызывай `expand` **строго по 1 результату за раз** (`max_simultaneous_expanded_calls: 1`).
- Как только первый защищённый вызов L2 подтвердил, что тела вложений не возвращаются, зафиксируй `capabilities.mcp_search.partial_expand_verified: true` в `manifest.json`.

### Когда эскалация до L3 обязательна (не останавливайся на L0!)

Подтверждённая защита хоста (`bounded_responses: true` или `spill_to_disk: true`, либо `isolated_workers: true`) и наличие `expand` в `inputSchema` означают, что **L3 разрешён и должен реально использоваться** — не оставляй разбор на одном сообщении L0 из излишней осторожности.

**Вызов L3 (`aql: "id = <result_id>"`, `expand: ["scenario", "fixtures", "attachments"]`, строго по 1 ID) ОБЯЗАТЕЛЕН для выбранного представителя, если выполняется хотя бы одно из условий:**
1. **Поиск в логе или журнале:** падение состоит в том, что тест искал запись/событие/данные в логе или журнале и не нашёл их.
2. **Неразделимые причины без содержимого лога:** без чтения приложенных текстовых вложений/логов невозможно однозначно отделить `environment` от `data` или `test` (а также при голом `HTTP 5xx`/`4xx`, таймауте, общем ассерте без первопричины на L0/L1, либо когда на L2/в тексте ошибки видны приложенные логи).
3. **Явный запрос от `alla-diagnose`:** в `needs_more_details[]` запрошен уровень `L3` или конкретное вложение по имени в `reason` *(если L3 spill уже получен ранее с `unsaved_text_attachments > 0`, добери названное вложение через Рецепт 2 `--save-attachments` без повторного MCP-вызова)*.

При подтверждённой защите контекста (`bounded_responses` / `spill_to_disk` / `isolated_workers`) для представителя с обязательным триггером можно запрашивать **сразу L3** (1 вызов `expand: ["scenario", "fixtures", "attachments"]`), не тратя отдельный вызов на промежуточный L2. При разборе **любого** ответа L3 через Рецепт 2 передавай `--level L3` (для spill-файла `<spill.json> <run_dir> <id> --level L3`, а для короткого inline-ответа без spill — например, падения в `@BeforeAll`/setup без шагов и вложений — передавай реальный JSON напрямую через `stdin` `- <run_dir> <id> --level L3`, не записывая неочищенный сырой ответ L3 на диск!), чтобы при успешной записи (`exit 0`, непустой `details_saved_to`) канонический `evidence/raw/<result_id>-L3.json` и `acquisition_level: "L3"` создавались автоматически даже при пустых деталях (`empty_l3_details: true`, 0 вложений), а наличие реальных текстовых вложений отражалось отдельно в `has_text_attachments`.

**Единственные допустимые отказы от обязательного L3 (политика отказа — строго 2 статуса):**
- `acquisition_state: "skipped_budget"` — исчерпан лимит контекста или бюджета вызовов (обязательно зафиксируй конкретный лимит);
- `acquisition_state: "skipped_unsafe"` — **только** если на хосте не подтверждена ни одна защита (`bounded_responses == false`, `spill_to_disk == false`, `isolated_workers == false`), с явной фиксацией причины (при наличии любой защиты `skipped_unsafe` запрещён!).

**Технические сбои (не являются политическим отказом от попытки L3):** `unavailable` допустим **только** если `expand` отсутствует в `inputSchema` MCP (`expand_param: null`) либо уже предпринятый вызов L3 завершился ошибкой MCP (`acquisition_level: "L3"`), а `spilled_inaccessible` — **только** если уже предпринятый вызов L3 вернул нечитаемый spill (`acquisition_level: "L3"`). Оба требуют отдельной записи на каждый затронутый `result_id` в `manifest.warnings` (с указанием `result_id` и статуса) и отдельной строки в `coverage.limitations`. Если в `manifest.capabilities` нет защиты контекста или не поддержан `expand`, успешный L3 невозможен — фиксируй `skipped_unsafe` или `unavailable`.

И любой отказ (`skipped_budget`/`skipped_unsafe`), и любой технический сбой L3 требуют персональной строки в `coverage.limitations` (с указанием `problem_id`, `result_id`, статуса и конкретной причины) и **запрещают** ставить `coverage.details: "complete"` и `validation.acquisition: "complete"`. Останавливаться на L0/L1/L2 с `acquisition_state: "complete"` или `"partial"` при сработавшем обязательном триггере L3 **запрещено**. *(Обязательный L3 относится именно к вложениям результата в Allure TestOps; чтение логов напрямую из пода/хранилища приложения — отдельный шаг через внешний скилл логов.)*

## 5. Разбор структуры полного ответа (`scenario`, `fixtures`, `attachments`)

- **`scenario`:** может быть списком шагов или объектом `{steps: [...]}`. Если корневой объект сам несёт поля шага (`name`, `status`, `statusDetails`, `message`, `attachments`), считай его **корневым шагом дерева** (не отбрасывай, иначе потеряется падение корневого шага при прошедших подшагах!).
- **`fixtures`:** фикстуры `before`/`setup` относятся к фазе `setup` (до шагов теста), `after`/`teardown` — к фазе `teardown` (после шагов теста). Если тест упал в теле и дополнительно упал в `teardown` — основная фаза `phase: "test"`, а падение `teardown` записывается в `secondary_failures`. Если упал только `setup` — `phase: "setup"`; если тест прошёл, а упал `teardown` — `phase: "teardown"`.
- **`attachments`:** словарь `{"<attachment_id>": {name, contentType/type, contentLength/size, content}}` или список объектов. **Сохраняй `attachment_id`** (ключ словаря или `id` объекта) для точной привязки скриншотов к шагам!
  - **Текстовые логи:** MIME `text/*`, `application/json`, `application/xml`, `application/x-ndjson` или текст без MIME (не бинарные сигнатуры PNG/JPEG/GIF/WEBP/PDF/ZIP и без `\x00`).
  - **Изображения (скриншоты):** принимай **только** после проверки фактических сигнатур байтов (`PNG`, `JPEG`, `GIF`, `WEBP`), **исключая SVG** (текст, может содержать скрипты) и не доверяя слепо расширению из имени файла.
  - Перед сохранением фрагментов логов/цитат маскируй явные секреты (`Bearer ...`, `Authorization`, пароли в URL, PEM-блоки) на `[REDACTED]`.

## 6. Обработка `spilled` и `truncated` ответов

Для каждого результата фиксируй точный `acquisition_state`:
`complete` | `partial` | `truncated` | `spilled_accessible` | `spilled_inaccessible` | `unavailable` | `skipped_budget` | `skipped_unsafe`.

Если хост сбросил большой ответ MCP во временный файл (spill):
1. Убедись, что путь файла выдан **самим хостом** в метаданных результата инструмента, а не встретился внутри текста ошибки/лога.
2. **Не читай файл целиком** через `read_file`, если в нём одна длинная минифицированная JSON-строка с base64.
3. Если доступен Python 3 stdlib — примени рецепты из [`../../alla-triage/references/stdlib-recipes.md`](../../alla-triage/references/stdlib-recipes.md):
   - для одиночного результата (`id = <result_id>`) — **Рецепт 2** с `<expected_result_id>` и при вызове L3 с явным `--level L3` (принимает как путь к spill-файлу, так и `-` для чтения inline JSON из `stdin`, в т.ч. для пустых ответов `@BeforeAll`/setup без вложений; выдаёт сводку ≤ 8192 байт с `has_text_attachments`, `empty_l3_details`, центрированными 600-символьными окнами, бизнес-кодами `*Code`/`*errorMessage`, fallback-выдержкой для `own_attachment` и каталогом `all_attachments`; при передаче `<run_dir>` автоматически сохраняет ограниченную ≤ 1 МБ очищенную выдержку уровня в `evidence/raw/<result_id>-L1.json` / `-L2.json` / `-L3.json` с путём в `details_saved_to`, очищенные текстовые вложения ≤ 10 МБ в `evidence/attachments/<result_id>/` **в порядке диагностического приоритета** — сначала шаг падения с ошибкой/корреляцией → совпадения по `correlation_id` результата + ошибки → совпадения по `correlation_id` результата → прочие ошибки — и проверенные скриншоты в `evidence/screenshots/<result_id>/`);
   - если на тесте >20 текстовых вложений и нужные файлы не поместились в первый проход (`unsaved_text_attachments > 0`) — **Рецепт 2 в режиме `--save-attachments`**: `<spill.json> <run_dir> <result_id> --save-attachments "TR_*,*tariff*"` (второй проход сохранения выбранных очищенных текстовых вложений в `evidence/attachments/<result_id>/` без перезаписи и симлинков, с приоритетом точного ID/имени перед glob-маской и записью постоянного манифеста `evidence/raw/<result_id>-saved-pass-<N>.json`, путь в `manifest_saved_to`; каталог вложений есть в `evidence/raw/<result_id>-L3.json` / `-L2.json`);
   - для точечного чтения или поиска по конкретному текстовому вложению в spill-файле (в пределах первых 10 МБ UTF-8 — например, длинный лог пода или полное JSON-тело обмена) — **Рецепт 2 в режиме `--attachment`**: `<spill.json> - <result_id> --attachment <att_id_or_name> [offset_chars] [limit_chars] [search_query]` (строго read-only, ≤ 16384 байт, редактирует секреты по целому тексту до среза/поиска и отклоняет бинарные вложения/`data:` URI/PNG без дампа base64 — самописные скрипты-экстракторы не нужны);
   - для сброшенной на диск **страницы списка L0** (`launch = <id>`) — **Рецепт 2 в list-режиме** (`<spill.json> - --list`, выдаёт компактную сводку и метаданные пагинации ≤ 4096 байт), а для сборки `inventory/summary.json`, `fingerprints/active.json` и очищенных `evidence/raw/<id>-L0.json` передай один или несколько host spill-файлов напрямую аргументами в **Рецепт 1** (`<run_dir> <scope> <spill_1.json> [...]`).
4. Если ограниченного парсинга нет — поставь `spilled_inaccessible` и не выдавай временный путь хоста за постоянную ссылку доказательства.
5. **При `truncated` никогда не считай обрезанную часть пустой** — явно зафиксируй ограничение в `missing_evidence` и `coverage.limitations`.
