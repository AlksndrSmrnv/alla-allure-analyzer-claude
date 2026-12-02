---
paths:
  - "scripts/alla_core/clients/**"
  - "scripts/alla_core/config.py"
  - "scripts/alla_core/credentials.py"
  - "tests/test_core_credentials.py"
  - "scripts/alla_core/exceptions.py"
  - "scripts/alla_core/models/testops.py"
  - "tests/test_core_mcp_client.py"
  - "scripts/alla_skill_lib/projects.py"
---

# Ядро: клиент TestOps и настройки

## Клиент TestOps — MCP (`clients/mcp_client.py`)

REST API TestOps у пользователей закрыт (решение пользователя, 2026-11-02): читает скилл только
через встроенный MCP-сервер TestOps (`Settings.mcp_endpoint` — `ALLURE_MCP_URL` или
`<ALLURE_ENDPOINT>/api/mcp`, TestOps 26.2.1.8+). `TestOpsMcpClient` реализует
`TestResultsProvider` и `AttachmentProvider` (`clients/base.py`) — сервисы ядра его не отличают
от прежнего REST-клиента. Схемы инструментов Qameta не публикует; что известно — проверено
пользователем на настоящем TestOps:

- Один инструмент — `testops_find_testresults`, он ищет **в проекте**: настоящий TestOps
  требует `projectId` (пользователь, 2026-11-06). Проект — `TestOpsMcpClient(settings,
  project_id=…)` (выбирает `cli`/`projects.py` по `ALLURE_PROJECT_ID`, `skill-protocol-workspace.md`)
  и идёт в каждый вызов (`_arguments`): список прогона, полный результат, результат без expand.
  При нескольких кандидатах `find_launch_project(launch_id, project_ids)` в том же сеансе
  параллельно (с лимитом `detail_concurrency`) пробивает их лёгким запросом `aql: "launch = <id>"`,
  `page: 0`, `size: 1`: непустой ответ (`content` или `totalElements > 0`) устанавливает
  `self.project_id` и отменяет остальные запросы; фатальная ошибка прерывает поиск, единичная
  нефатальная ошибка одного кандидата не мешает проверить остальные (если упали все — ошибка
  пробрасывается). Имя параметра — из схемы (`projectId`/`project_id`/`project`; схемы нет — `projectId`); в
  схеме параметра нет — не шлётся (старый сервер, `find_launch_project` перебор не делает). Параметр в `required`, а проекта нет —
  `McpError(no_project)` при открытии сеанса (`prepare` спрашивает проект в чате с `--project <ID>`,
  `errors.fetch_error_hint` объясняет формат `ALLURE_PROJECT_ID` для `check`); `project_param`/`project_required` клиента читает `check`. Фейковый
  TestOps требует `projectId` так же, а на чужой проект отвечает пустой страницей. Список прогона — `aql: "launch = <id>"` со
  страницами, без expand. Полный результат — `aql: "id = <id>"` строго с **одним** id (со
  списком expand не работает) и `expand: ["scenario", "fixtures", "attachments"]`; ответ —
  результат с `scenario` (дерево шагов, вложения в `steps[]`), `fixtures` и словарём
  `attachments` `{"<id>": {..., "content", "contentLength"}}`: текст (`text/plain`,
  `text/html`) — строкой как есть, бинарное (`image/png`) — base64 в том же `content`,
  `contentLength` — размер исходника.
- Имена параметров (aql, страница, размер, expand) — из `inputSchema` (`_tool_params`,
  кандидаты `_PARAM_CANDIDATES`); схемы нет — `aql`/`page`/`size`/`expand`. Нет параметра
  страницы — одна страница, даже если ответ говорит о других (запрос без номера вернул бы ту
  же; ревью Codex). Страница ответа: `content`/`items`/`results`/`data` или список; размер
  страницы — `size` ответа, иначе запрошенный, а неполная страница при итоге больше
  полученного — урезанная сервером: дальше страницы считаются его размером
  (`_server_page_size`), иначе терялся хвост прогона (ревью Codex); итогов
  (`totalPages`/`totalElements`/`total`) нет — страницы, пока приходят новые id (пустая
  или повтор прежней — конец, повтор в результаты не идёт), `last_total_elements` тогда
  `None`: короткая страница без итогов ещё не конец, иначе выгрузка обрывалась на первой
  урезанной странице (ревью Grok). Есть только `totalPages` — листаем по нему, но
  `last_total_elements` тоже `None`: вычисленное число выдало бы ложную «потерю» (ревью Codex).
- Транспорт — свой Streamable HTTP на `httpx` (пакет `mcp` не берём: веб-сервер и десяток
  зависимостей в lock): JSON-RPC в POST, `Authorization: api-token <token>`,
  `Accept: application/json, text/event-stream`, `Mcp-Session-Id` из ответа `initialize`,
  `MCP-Protocol-Version` после него (заголовки — на каждую попытку). Ответ JSON читается
  целиком; поток SSE (`_read_sse`, `httpx.stream`) — по строкам (`aiter_lines` режет и по
  одиночному `\r`), до своего ответа, затем закрывается: сервер не обязан закрывать поток
  сам; запрос сервера в потоке (`ping`) получает ответ отдельным POST (`ping` — `{}`, прочее —
  -32601), иначе сервер, ждущий ответа на ping, держал бы `tools/call` до таймаута (ревью
  Grok). Версия из `initialize` — только `SUPPORTED_VERSIONS` (Streamable HTTP: 2025-03-26,
  2025-06-18, 2025-11-25), иначе `McpError(protocol)`. `initialize` → `notifications/initialized`
  → `tools/list` (с `nextCursor`) лениво, при первом вызове; `connect()` — то же явно
  (`check`). **Сеанс забыт** (404 при открытом сеансе): одно новое открытие на всех
  получивших 404 — по поколению сеанса (`_generation`) под `_init_lock`, остальные ждут и
  повторяют в новом; старый id заменяется только ответом нового `initialize` (параллельные
  запросы не уходят без `Mcp-Session-Id`), сбой открытия — `_params = None`, следующий вызов
  откроет заново (ревью Grok); 404 и после нового сеанса — `McpError(protocol)`, а не «нет
  сервера». Ошибки — `McpError(reason)`: `not_found` (404 без сеанса), `transport` (405:
  старый SSE-транспорт не поддерживается), `no_tool`, `no_project`, `tool` (`isError`,
  JSON-RPC error), `response` (оборванный SSE-поток или не-JSON/некорректный ответ
  отдельного вызова `tools/call`), `protocol` (системная ошибка протокола или сеанса);
  401/403 и прочие HTTP — `AllureApiError` со статусом (`errors.fetch_error_hint`
  различает их; сеть — подсказка про `mcp_endpoint` и `ALLURE_MCP_URL`, если он задан).
- **Повторы при временных сбоях.** Все вызовы MCP читают, поэтому повторяются как GET прежнего
  клиента: до `http_retries` раз при `RETRY_STATUSES` (429, 502, 503, 504) и
  `httpx.RequestError`; пауза — `Retry-After` в секундах, иначе 1, 2, 4… с, не больше 30 с
  (`clients/retry.py`). 500 не повторяется. Последний сбой сети — `AllureApiError(0, …)`.
  Причина: один 502 балансировщика при пагинации обрывал весь `prepare`. Тесты подменяют
  `_sleep` клиента.
- **Один запрос на результат.** Полный ответ кешируется (`_full`, блокировка на id):
  ответ принимается только с запрошенным `id`, даже когда сервер вернул одну строку;
  чужой или отсутствующий id — 404, такой ответ в кеш не попадает.
  `get_test_result_execution`, `get_test_result_detail`, `get_attachments_for_test_result` и
  `get_attachment_content` его переиспользуют. Шаги: `scenario` (`{steps}`, список,
  `{content}`; обёртка с любым полем шага — имя, статус, ошибка, вложения — сама корень,
  иначе failed-корень с passed-подшагами терял путь упавшего шага; только голая
  `{steps: [...]}` — контейнер, ревью Codex), фикстуры before — в начало дерева, after
  (`type`/ключ с `after`, `teardown`) — в конец; вложения шага (id или объект) — метаданными
  из словаря, без `content`. `message`/`trace` верхнего уровня без `statusDetails` — в
  `statusDetails` (`_result`). Без expand (`aql: id = N`) — `get_test_result_detail` для
  ошибок скрытых попыток, если полного ответа нет.
- **Содержимое вложений** (`_decode`): текстовый MIME — строка как есть, другой MIME — base64;
  без MIME — base64, только если раскодированное похоже на файл (сигнатура PNG/JPEG/GIF/RIFF/
  PDF/ZIP или нулевые байты): «test» — правильный base64, а лог без типа должен остаться
  логом. Хранится не больше `max(logs_max_attachment_bytes, images_max_bytes + 1)` байт, в
  пределах `content_budget` (128 МБ, LRU). Вложения без строкового `content` и исчезнувшие
  при повторном `_fetch_full` запоминаются в `_missing_content` (их старые байты удаляются
  из `_contents`) и сразу дают 404 без повторного `_fetch_full`; дубликаты id в ответе
  применяются в кеш только финальным значением. Вытесненное вложение загружается полным
  запросом результата под `_full_locks[owner]` (`_owner`: вложение → результат). После
  повторного запроса байты берутся из ответа, чтобы прочитать вложение даже при вытеснении
  в ходе загрузки. Неизвестное вложение даёт 404.
- `get_attachment_content(id, max_bytes=None)` — потолок по умолчанию
  `logs_max_attachment_bytes`; скриншоты скилл берёт со своим (`images_max_bytes` + 1 байт:
  длиннее потолка — обрезан, пропускается). Протокол `AttachmentProvider` параметра не
  требует: фейковые провайдеры логов его не знают.
- **Прогон** (`get_launch`): инструмента нет — из первой страницы результатов (кешируется для
  `get_all_test_results_for_launch`): имя — `launchName` или `launch.name`, проект —
  `projectId` (иначе проект клиента), `closed` — `launch.closed`, если сервер их прислал; иначе `None`. Время прогона
  `None` — триаж берёт самый ранний `createdDate` результатов (`_earliest_created`). Пустой и
  несуществующий прогон не различить: `prepare` говорит «нет ни одного результата».
- API-модели принимают неизвестные поля (`extra="allow"`) и оба стиля имён
  (`populate_by_name=True`): payloads TestOps плавают.
- Не проверено на настоящем TestOps (данных нет): имена параметров страниц, форма страницы и
  `fixtures`, входят ли hidden-попытки в `launch = <id>`, транспорт сервера. Проверка —
  `check` и `prepare` у пользователя.

## Настройки (`config.py`)

`Settings` читает несекретные параметры из `<project>/.qwen/alla.env`, `<QWEN_HOME или ~/.qwen>/alla.env`
и переменных окружения (`environ` > `.qwen/alla.env` > `<QWEN_HOME>/alla.env`), чужие ключи игнорирует.
Адрес TestOps (`ALLURE_ENDPOINT`, `ALLURE_MCP_URL`) читается **только из файлов**:
`<project>/.qwen/alla.env` > `[testops]` в `<project>/alla-extensions/config.toml` (`endpoint`, `mcp_url`) >
`<QWEN_HOME или ~/.qwen>/alla.env` — переменные окружения для адреса игнорируются.
Непустой `ALLURE_TOKEN` в `.env`, `.qwen/.env`, `.qwen/alla.env`, `$QWEN_HOME/.env` и `alla.env` запрещён.
Переменная окружения `ALLURE_TOKEN` игнорируется: токен берётся **только** из
системного хранилища ключей ОС через `keyring` (область `workspace` важнее `user`), и только после
проверки адреса и политики `allowed_origins`.
Границы значений — `BOUNDS` (ge/le). `load(require_testops=False)` — для команд без TestOps
(`rerun`): адрес, `config.toml` и токен не требуются, хранилище не читается; запрет открытого токена
в `.env` остаётся.

`credentials.py` хранит и читает `ALLURE_TOKEN` через Python-библиотеку `keyring`
(сервис `alla-allure-testops`, аккаунт `workspace:<sha256[:24]>` или `user`). Импорт `keyring`
ленивый, чтобы команды разбора (`next`, `verify`, `apply`) не обращались к D-Bus/Keychain.
Допускаются **только** точные классы встроенных системных бэкендов ОС (`_allowed_backend_types`:
`SecretService.Keyring`, `libsecret.Keyring`, `kwallet.DBusKeyring`, `kwallet.DBusKeyringKWallet4`,
`macOS.Keyring`, `Windows.WinVaultKeyring`): `fail.Keyring`, `null.Keyring`, сторонние и
файловые бэкенды (`keyrings.alt.*`, `keyringrc.cfg`, `PYTHON_KEYRING_BACKEND`), а также подклассы
системных бэкендов отклоняются с `ConfigurationError`. `ChainerBackend` распаковывается и
фильтруется до обращения к методам хранилища, а вызовы идут напрямую к проверенным бэкендам
(без fallback в файловые звенья). Токен без `\r`, `\n`, `\x00` и непустой; значение токена и
сырые ошибки бэкенда не попадают в сообщения и логи. Проверка
raw деклараций не даёт скрыть токен пустым повтором ключа. Загрузчик `.env` вообще не добавляет
`ALLURE_TOKEN` в результат. В `child_env.py` `PYTHON_KEYRING_BACKEND` исключается из
наследуемого окружения дочерних процессов.

| Переменная | Обязательная | По умолчанию | Описание |
|---|:---:|---|---|
| `ALLURE_ENDPOINT` | да | — | URL Allure TestOps без `/api`; только из `alla.env` или `[testops].endpoint` в `config.toml` (env игнорируется) |
| `ALLURE_TOKEN` | да | системное хранилище (`keyring`) | API token; только системное хранилище ОС (`keyring`), в `.env` запрещён, env игнорируется |
| `ALLURE_MCP_URL` | нет | `""` | Адрес MCP-сервера TestOps; пусто — `<ALLURE_ENDPOINT>/api/mcp`; иначе `http(s)://`; только из `alla.env` или `[testops].mcp_url` в `config.toml` |
| `ALLURE_PROJECT_ID` | нет | `""` | Проект TestOps поиска результатов: `5`, список номеров для автоопределения `5,7,12` или по модулям `orders=5,payments/api=7` (`Settings.projects` → `ProjectRef`; номер > 0, модуль — папка без `..`, `\` → `/`, не повторяется; смешение чисел и пар — `ConfigurationError`) |
| `ALLURE_REQUEST_TIMEOUT` | нет | `30` | HTTP timeout к TestOps |
| `ALLURE_HTTP_RETRIES` | нет | `3` | Повторы вызовов MCP при 429/502/503/504 и сбоях сети (0–10) |
| `ALLURE_PAGE_SIZE` | нет | `100` | Размер страницы TestOps API |
| `ALLURE_MAX_PAGES` | нет | `200` | Защита пагинации; больше страниц — `PaginationLimitError` сразу после первой страницы |
| `ALLURE_DETAIL_CONCURRENCY` | нет | `10` | Параллелизм запросов результатов (полный expand) |
| `ALLURE_LOGS_CONCURRENCY` | нет | `5` | Параллелизм скачивания attachments |
| `ALLURE_LOGS_MAX_ATTACHMENT_BYTES` | нет | `10485760` | Максимум байт из одного вложения (обрезка после ответа MCP) |
| `ALLURE_LOGS_MAX_SNIPPET_CHARS` | нет | `131072` | Максимум символов финального `log_snippet` одного теста |
| `ALLURE_CLUSTERING_THRESHOLD` | нет | `0.60` | Порог similarity; ниже — агрессивнее объединение |
| `ALLURE_CLUSTERING_STEP_STRICT_THRESHOLD` | нет | `0.95` | Hard gate по step path (см. `core-clustering.md`); `0.0` отключает, `1.0` режет при любом отличии |
| `ALLURE_LOGS_CLUSTERING_WEIGHT` | нет | `0.15` | Вес log channel в кластеризации |
| `ALLURE_CLUSTERING_LOG_SPLIT_THRESHOLD` | нет | `0.30` | Gate по ошибкам лога (см. `core-clustering.md`, «Кластеризация»); `0.0` отключает |
| `ALLURE_CLUSTERING_RESOURCE_GATE` | нет | `true` | Gate по хостам и локаторам сообщения (см. `core-clustering.md`, «Кластеризация») |
| `ALLURE_LLM_PROMPT_MESSAGE_MAX_CHARS` | нет | `0` | `0` сохраняет `statusDetails.message` целиком, `> 0` задаёт лимит в задании |
| `ALLURE_LLM_PROMPT_TRACE_MAX_CHARS` | нет | `2000` | Лимит trace в задании |
| `ALLURE_LLM_PROMPT_LOG_MAX_CHARS` | нет | `20000` | Лимит log в задании |
| `ALLURE_RETRY_MAX_DETAIL_REQUESTS` | нет | `200` | Потолок запросов результата по id (без expand) за ошибками попыток на прогон; `0` — не запрашивать |
| `ALLURE_IMAGES_PER_PROBLEM` | нет | `3` | Скриншотов на проблему в задании (0–3); `0` — не скачивать |
| `ALLURE_IMAGES_MAX_BYTES` | нет | `5242880` | Потолок одного скриншота (64 КБ – 20 МБ) |
| `ALLURE_RERUN_ATTEMPTS` | нет | `3` | Перезапуск тестов (`skill-rerun-worker.md`): запусков до первого успеха (1–5) |
| `ALLURE_RERUN_MAX_TESTS` | нет | `20` | Тестов за раз (0–100); `0` выключает перезапуск |
| `ALLURE_RERUN_TIMEOUT` | нет | `1800` | Общий потолок времени перезапуска, с (60–14400) |
| `ALLURE_RERUN_MAVEN_ARGS` | нет | `""` | Свои аргументы Maven (`shlex`), значения не печатаются |
| `ALLURE_OPERATION_ID_KEYS` | нет | `""` | Ключи id операции проекта через запятую (`businessId`), к реестру; имя — `[A-Za-z][A-Za-z0-9_.-]{0,63}`, иначе `ConfigurationError` |

## Политика адресов TestOps

`Settings.load(project_root=...)` читает `[testops]` (`allowed_origins`, опционально `endpoint`,
`mcp_url`) только из проектного `alla-extensions/config.toml`. Exact scheme+IDNA/lowercase
host+effective port; IP canonical. Missing/empty/malformed deny. Env не задаёт адрес и не
расширяет policy. REST/MCP/auth проверяют origin на границе клиента даже для direct Settings,
follow_redirects=False, 3xx — ошибка. `require_testops=False` (локальный rerun) policy не требует.
Расширения сохраняют [testops] при изменении enabled. Recorder принимает --project-root для той же политики.
