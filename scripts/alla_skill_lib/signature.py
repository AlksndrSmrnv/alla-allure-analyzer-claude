"""Стабильная сигнатура проблемы ``v<версия>:<hash>``: точное узнавание и повторы.

Сигнатура держится на том, что называет причину падения, и различает то, что различают
gates кластеризации по логу и по ресурсам:

* трейс есть и ошибка сама называет причину (исключение не-ассерт, ``Caused by``) —
  сообщение и якорь трейса, лог не входит;
* трейс есть, а ошибка — симптом (:func:`log_names_cause`: общий ассерт
  :data:`GENERIC_ASSERTION_RE` без ``Caused by`` или корневое исключение из
  :data:`SYMPTOM_EXCEPTION_RE` — таймаут, обрыв соединения, ошибка статуса HTTP-клиента) — к
  сообщению и трейсу добавляются строки-ошибки лога и строки HTTP-ответа (без корреляции): у
  ``expected: <200> but was: <500>`` и у голого ``SocketTimeoutException`` причину называет
  только лог или ответ сервиса. Лог из одних обычных строк (INFO) не добавляется — шум сделал
  бы сигнатуру разной от прогона к прогону;
* трейса нет — сообщение, якорь лога (если ошибок нет — первые обычные строки) и строки
  HTTP-ответа;
* всегда — хосты и локаторы сообщения в виде gate по ресурсам (``message_resources``):
  порт в длинном сообщении и регистр локатора нормализация сообщения стирает.

Время, UUID, длинные числа и имена потоков в материал не входят, коды ошибок
(``numeric_codes``) — входят. В строках лога длинное число в кавычках — тоже ID (номер
счёта в JSON), а не значение ассерта; числовые коды полей ошибки ответа
(``error_field_codes``) — входят.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from alla_core.models.clustering import FailureCluster
from alla_core.models.testops import FailedTestSummary
from alla_core.utils.log_events import (
    ERROR_LEVELS,
    LEVELS,
    error_field_codes,
    has_error_fields,
    iter_events,
    strip_source_marks,
)
from alla_core.utils.log_focus import strip_log_selection_metadata
from alla_core.utils.log_utils import parse_log_sections
from alla_core.utils.message_resources import message_resources
from alla_core.utils.text_normalization import (
    NON_CODE_PREFIXES,
    normalize_text,
    normalize_text_for_llm,
    numeric_codes,
    replace_thread_names,
)

# Префикс версии не даёт старому хэшу совпасть с новым при смене материала.
SIGNATURE_VERSION = 13

# Признаки общего ассерта: ошибка проверки, которая не называет причину. Проверяются по
# строкам сообщения и трейса (без кадров и префикса pytest «E »); Hamcrest — через строку.
GENERIC_ASSERTION_RE = re.compile(
    r"^(?:"
    r"(?:java\.lang\.|kotlin\.)?AssertionError\b"
    r"|org\.opentest4j\.AssertionFailedError\b"
    r"|org\.junit\.ComparisonFailure\b"
    r"|junit\.framework\.(?:AssertionFailedError|ComparisonFailure)\b"
    r"|org\.assertj\.[\w.$]+"
    r"|assert\s"
    r"|Expected:.*\n\s*but:"
    r"|.*\bexpected\b.*\bbut (?:was|found)\b"
    r")",
    re.IGNORECASE | re.MULTILINE,
)

# Исключения-симптомы: клиент не дождался ответа или соединение оборвалось — причину
# называет лог сервиса, а не класс. Решает класс корневого исключения, а не текст; UI-ожидания
# (Selenium ``TimeoutException``, «Timeout: 4 s.» Selenide) — не симптом: их различает
# локатор. ``ConnectException`` называет хост — тоже не симптом. Голый ``TimeoutError`` —
# Python; у Playwright JS то же имя, лог тогда тоже входит, локатор различает и так. Ошибка
# статуса HTTP-клиента (``httpx.HTTPStatusError``, ``requests.exceptions.HTTPError``, у Spring —
# ``HttpServerErrorException$InternalServerError`` и родня RestTemplate, ``WebClientResponseException``)
# — тот же симптом, что ``expected 200 but was 500``: что сломалось в сервисе, говорит его лог
# (v12: пул БД и NPE за одним ``500 … "order submit failed"`` давали одну сигнатуру, dev
# ``same_exception_split_log_causes``).
SYMPTOM_EXCEPTION_RE = re.compile(
    r"^(?:"
    r"java\.net\.(?:SocketTimeoutException|SocketException|http\.HttpTimeoutException)"
    r"|java\.util\.concurrent\.TimeoutException"
    r"|(?:requests\.exceptions|httpx)\.(?:ReadTimeout|ConnectTimeout|Timeout)"
    r"|urllib3\.exceptions\.(?:ReadTimeoutError|ConnectTimeoutError)"
    r"|httpx\.HTTPStatusError|requests\.exceptions\.HTTPError"
    r"|org\.springframework\.web\.client\.(?:HttpServerErrorException|HttpClientErrorException"
    r"|HttpStatusCodeException|UnknownHttpStatusCodeException|RestClientResponseException)"
    r"(?:\$\w+)?"
    r"|org\.springframework\.web\.reactive\.function\.client\.WebClientResponseException"
    r"(?:\$\w+)?"
    r"|aiohttp\.client_exceptions\.ServerDisconnectedError"
    r"|httpx\.RemoteProtocolError|http\.client\.RemoteDisconnected"
    r"|socket\.timeout|TimeoutError|ConnectionResetError"
    r")(?![\w$.])",
)

_MAX_MESSAGE_WORDS = 10
_MAX_MESSAGE_CHARS = 120
_MAX_TRACE_LINES = 4
_MAX_LOG_ERROR_LINES = 6
_MAX_LOG_PLAIN_LINES = 3
_MAX_CODES = 4

_STACK_FRAME_RE = re.compile(r"^\s*(?:at\s+\S+\(|\.\.\.\s+\d+\s+more\b|File \".+\", line \d+)")
_PYTEST_PREFIX_RE = re.compile(r"^E\s+")
_CAUSED_BY_PREFIX_RE = re.compile(r"^Caused by:\s*")
_SUPPRESSED_RE = re.compile(r"^Suppressed:")
_EXCEPTION_LINE_RE = re.compile(r"^[\w$]+(?:\.[\w$]+)*(?:Exception|Error|Throwable)\b")
_CAUSE_HINT_RE = re.compile(
    r"(?:Caused by|Traceback)\b|\b[\w.$]+(?:Exception|Error)\b", re.IGNORECASE)
# Слова ошибки в тексте строки; уровень записи (``[alert]``, ``level=crit``…) читает разбор
# событий лога (``iter_events``) — по позиции уровня, как при извлечении лога.
_ERROR_HINT_RE = re.compile(r"\b(?:error|fatal|severe|critical|failed)\b", re.IGNORECASE)
# Секция-журнал (``StructuredErrorLogHandler``): JSON с отступами, поле на строке.
_JSON_START_RE = re.compile(r'\s*[\[{]\s*[\[{"]')
_JSON_PAIR_RE = re.compile(r'^\s*"(?P<key>(?:[^"\\]|\\.)*)"\s*:\s*(?P<value>"(?:[^"\\]|\\.)*"|[-\w.]+)')
_JSON_LEVEL_KEYS = ("level", "loglevel", "log.level", "levelname", "lvl", "severity")
_JSON_TEXT_KEYS = ("message", "msg", "errormessage", "error", "exception")
# Поля-коды пишутся с именем (``error_code=10001``): голое число ушло бы в ``<NUM>``, а с
# именем его сохраняет отпечаток кодов (``numeric_codes``).
_JSON_CODE_KEYS = {"errorcode": "error_code", "error_code": "error_code", "code": "code",
                   "statuscode": "status_code", "status_code": "status_code",
                   "status": "status"}
# Слово начинается с буквы любого алфавита: только латиница отбрасывала русские строки
# ERROR («Пул соединений исчерпан»), и разные ошибки за одним ассертом давали одну
# сигнатуру (ревью Codex, v11).
_WORD_RE = re.compile(r"[^\W\d_][\w$.:-]*")
# Длинное число, оставшееся после normalize_text, — у кавычки или скобки: её защита — для
# значений ассерта (``expected:<10001>``, ``"-1001"``). В строке лога кавычки — синтаксис
# JSON и ``key="…"``: ``"account":"40817810000000000301"`` — ID, как ``account=4081…``.
# Скобки защищают и в логе (``[10001]``, ``<10001>``).
_LOG_QUOTED_NUMBER_RE = re.compile(r"(?<![<\[])\b\d{4,}\b(?![>\]])")
# Номер процесса в заголовке записи — сразу после времени: Ruby ``Logger``
# ``E, [<TS> #54321]``, журнал PostgreSQL ``<TS> UTC [2231]`` (пояс — не уровень лога,
# :func:`_without_pid`). Скобки защитили бы его как
# значение, а после перезапуска сервиса он другой (ревью Codex).
_LOG_PID_RE = re.compile(r"^((?:[DIWEFAU], \[)?<TS>(?: #| (?P<zone>[A-Z]{3,4}) \[))\d+\]")
# Строка корреляции секции HTTP (``_format_http_info`` ядра): id запроса свой у каждого прогона.
_HTTP_CORRELATION_PREFIX = "Корреляция:"
# Код поля ошибки ответа, который мягкий вид стирает: в нём есть число из 4+ цифр, как у
# numeric_codes, — и целиком (``10001``), и частью составного (``10001.1``, ``ERR-10001``).
_LONG_CODE_VALUE_RE = re.compile(r"\d{4,}")


# ---------------------------------------------------------------------------
# Источники
# ---------------------------------------------------------------------------


def _log_evidence(summary: FailedTestSummary) -> str:
    """Лог как материал признаков: без пометок отбора и строк источника."""
    snippet = strip_source_marks(summary.log_snippet or "")
    if summary.log_selection_truncated:
        snippet = strip_log_selection_metadata(snippet)
    return snippet.strip()


def log_error_lines(summary: FailedTestSummary) -> frozenset[str]:
    """Строки-ошибки собственного лога теста (:func:`_diagnostic_lines`); пусто — своего лога
    или ошибок в нём нет.

    Сигнатура ошибки, которая сама называет причину, лог не берёт: две проблемы за одним
    исключением клиента и с разными ошибками сервиса в логе получают одну сигнатуру. Примеры
    кластера с разными строками-ошибками своего лога сравнивает модель, а не запись базы
    знаний (``known_issues.auto_resolution``).
    """
    log = _log_evidence(summary)
    return _diagnostic_lines(log) if log else frozenset()


def _diagnostic_lines(log: str) -> frozenset[str]:
    """Строки-ошибки лога в виде якоря сигнатуры и строки секций HTTP (:func:`_http_lines`).

    Сигнатура ошибки, которая сама называет причину, ни лог, ни HTTP-ответ не берёт, а
    причину они называют: у одного исключения клиента пул БД и NPE в логе сервиса (ревью
    Codex); разбор без модели требует ещё и тех же строк (``known_issues``).
    """
    anchor = _log_anchor(log)
    return frozenset([*anchor.causes, *anchor.errors, *_http_lines(log)])


def _http_lines(log: str) -> list[str]:
    """Строки секций HTTP (статус, поля ошибки и сообщения ответа) в мягком виде строки лога,
    без корреляции: id запроса свой у каждого прогона."""
    lines = [line for label, body in parse_log_sections(log) if label.startswith("HTTP: ")
             for line in body.splitlines()
             if line.strip() and not line.startswith(_HTTP_CORRELATION_PREFIX)]
    return _unique(lines, _soft_log)


def _cluster_logs(
    cluster: FailureCluster,
    tests_by_id: dict[int, FailedTestSummary],
) -> list[str]:
    """Логи кластера: представитель первым, затем остальные участники."""
    ids = [cluster.representative_test_id] if cluster.representative_test_id is not None else []
    logs: list[str] = []
    for test_id in dict.fromkeys([*ids, *cluster.member_test_ids]):
        test = tests_by_id.get(test_id)
        log = _log_evidence(test) if test else ""
        if log:
            logs.append(log)
    return logs


def cluster_sources(
    cluster: FailureCluster,
    tests_by_id: dict[int, FailedTestSummary],
) -> tuple[str, str, str]:
    """Сообщение, трейс и лог представителя — материал сигнатуры и признака базы знаний."""
    representative = (tests_by_id.get(cluster.representative_test_id)
                      if cluster.representative_test_id is not None else None)
    message = (representative.status_message if representative and representative.status_message
               else cluster.example_message) or ""
    trace = (representative.status_trace if representative and representative.status_trace
             else cluster.example_trace_snippet) or ""
    logs = _cluster_logs(cluster, tests_by_id)
    return message, trace, logs[0] if logs else ""


# ---------------------------------------------------------------------------
# Общий ассерт
# ---------------------------------------------------------------------------


def _error_lines(text: str) -> list[str]:
    """Непустые строки без кадров стека и префикса pytest «E »."""
    lines = (_PYTEST_PREFIX_RE.sub("", line.strip()) for line in text.splitlines())
    return [line for line in lines if line and not _STACK_FRAME_RE.match(line)]


def _main_chain(trace: str) -> list[str]:
    """Строки трейса без кадров и без веток ``Suppressed`` — основная цепочка причин.

    JVM печатает подавленное исключение строкой ``Suppressed:`` с отступом, его кадры и
    ``Caused by`` — внутри ветки (отступ не меньше), а ``Caused by`` основной цепочки —
    левее. Ветка кончается на такой строке; без отступов ветку не отличить, и всё после
    ``Suppressed:`` в цепочку не входит.
    """
    lines: list[str] = []
    branch: int | None = None  # отступ строки Suppressed: открытой ветки
    for raw in trace.splitlines():
        line = _PYTEST_PREFIX_RE.sub("", raw.strip())
        if not line or _STACK_FRAME_RE.match(line):
            continue
        indent = len(raw) - len(raw.lstrip())
        if branch is not None:
            if not (_CAUSED_BY_PREFIX_RE.match(line) and indent < branch):
                continue
            branch = None
        if _SUPPRESSED_RE.match(line):
            branch = indent
            continue
        lines.append(line)
    return lines


def is_generic_assertion(message: str, trace: str) -> bool:
    """Ошибка — общий ассерт без ``Caused by``: причину называет не она, а лог.

    Нужен признак из :data:`GENERIC_ASSERTION_RE` и ни одной строки с классом
    исключения не из этого списка (``ConnectionError`` внутри ``assert …`` — не ассерт).
    ``Caused by`` и исключения веток ``Suppressed`` не в счёт (:func:`_main_chain`).
    """
    chain = _main_chain(trace)
    if any(_CAUSED_BY_PREFIX_RE.match(line) for line in chain):
        return False
    lines = _error_lines(message) + chain
    if not GENERIC_ASSERTION_RE.search("\n".join(lines)):
        return False
    return not any(_EXCEPTION_LINE_RE.match(line) and not GENERIC_ASSERTION_RE.match(line)
                   for line in lines)


def _root_exception(trace: str) -> str | None:
    """Корневое исключение трейса: последняя строка исключения основной цепочки — самый
    глубокий ``Caused by`` у Java (ветки ``Suppressed`` не в счёт), последнее исключение у
    Python."""
    lines = (_CAUSED_BY_PREFIX_RE.sub("", line) for line in _main_chain(trace))
    roots = [line for line in lines
             if _EXCEPTION_LINE_RE.match(line) or SYMPTOM_EXCEPTION_RE.match(line)]
    return roots[-1] if roots else None


def is_symptom_exception(trace: str) -> bool:
    """Корневое исключение — симптом (:data:`SYMPTOM_EXCEPTION_RE`): таймаут, обрыв."""
    root = _root_exception(trace)
    return root is not None and bool(SYMPTOM_EXCEPTION_RE.match(root))


def log_names_cause(message: str, trace: str) -> bool:
    """Причину называет не ошибка, а лог: общий ассерт или исключение-симптом."""
    return is_generic_assertion(message, trace) or is_symptom_exception(trace)


# ---------------------------------------------------------------------------
# Нормализация и якоря
# ---------------------------------------------------------------------------


def _collapse(text: str) -> str:
    return " ".join(text.split()).casefold()


def _strict(text: str) -> str:
    """Строгий вид: без времени, UUID и потоков, числа остаются (короткое сообщение)."""
    return _collapse(normalize_text_for_llm(replace_thread_names(text)))


def _soft(text: str) -> str:
    """Мягкий вид: ещё и без длинных чисел (ID), но с кодами ошибок отдельным отпечатком."""
    return _with_codes(_collapse(normalize_text(replace_thread_names(text))), numeric_codes(text))


def _soft_log(line: str) -> str:
    """Мягкий вид строки лога: ещё и без длинных чисел в кавычках (:data:`_LOG_QUOTED_NUMBER_RE`)
    и без номера процесса в заголовке записи (:data:`_LOG_PID_RE`).

    Код в кавычках (``"errorCode":"10001"``) так тоже уходит в ``<NUM>`` — его держит отпечаток:
    к ``numeric_codes`` добавляются коды полей ошибки ответа, где есть число из 4+ цифр —
    и составные: ``10001.1`` и ``10002.1`` иначе оба стали бы ``<NUM>.1``
    (``error_field_codes``: имени ``errorcode`` у ``numeric_codes`` нет). Короткий код
    (``"errorCode":6``) остаётся в тексте строки, и отпечаток его не повторяет.
    """
    normalized = _LOG_PID_RE.sub(_without_pid, normalize_text(replace_thread_names(line)))
    normalized = _LOG_QUOTED_NUMBER_RE.sub("<NUM>", normalized)
    field_codes = [code for code in error_field_codes(line)
                   if _LONG_CODE_VALUE_RE.search(code.partition("=")[2])]
    codes = list(dict.fromkeys(numeric_codes(line) + field_codes))
    return _with_codes(_collapse(normalized), codes)


def _without_pid(match: re.Match[str]) -> str:
    """Номер процесса — ``<PID>``; слово перед скобкой — пояс, а не уровень (``FINE [12]``,
    ``ERROR [12]`` — значение после уровня, оно остаётся)."""
    if match.group("zone") in LEVELS:
        return match.group(0)
    return match.group(1) + "<PID>]"


def _with_codes(normalized: str, codes: list[str]) -> str:
    if not codes:
        return normalized
    return f"{normalized} <codes:{'|'.join(sorted(codes[:_MAX_CODES]))}>"


def _has_signal_words(text: str) -> bool:
    words = (word.casefold() for word in _WORD_RE.findall(_collapse(normalize_text(text))))
    return sum(word not in NON_CODE_PREFIXES for word in words) >= 2


def _unique(lines: list[str], view: Callable[[str], str] = _soft) -> list[str]:
    """Строки в виде сигнатуры: без повторов и по порядку — не зависят от числа повторов."""
    return sorted({view(line) for line in lines} - {""})


def _message_part(message: str) -> str:
    strict = _strict(message)
    short = len(strict.split()) <= _MAX_MESSAGE_WORDS and len(strict) <= _MAX_MESSAGE_CHARS
    return strict if short else _soft(message)


def _resources_part(message: str) -> list[str]:
    """Хосты и локаторы сообщения в виде gate по ресурсам: что разделяет он, разделяет и
    сигнатура (порт длинного сообщения уходит в ``<NUM>``, регистр локатора — в нижний)."""
    resources = message_resources(message)
    return ([f"host:{host}" for host in sorted(resources.hosts)]
            + [f"locator:{locator}" for locator in sorted(resources.locators)])


def _trace_part(trace: str) -> list[str]:
    """Первая строка ошибки и строки причин (``Caused by``) основной цепочки — без кадров
    стека и веток ``Suppressed`` (:func:`_main_chain`): ошибка закрытия ресурса — не причина
    и не должна менять сигнатуру или вытеснять причины из якоря."""
    lines = _main_chain(trace)
    if not lines:
        return []
    head, rest = _soft(lines[0]), [line for line in lines[1:] if _CAUSE_HINT_RE.search(line)]
    return [head, *[line for line in _unique(rest) if line != head][:_MAX_TRACE_LINES - 1]]


@dataclass(frozen=True)
class _LogAnchor:
    causes: list[str]  # строки с исключением, Caused by, Traceback
    errors: list[str]  # ERROR/FATAL/FAILED со смыслом
    plain: list[str]   # остальное

    def error_lines(self) -> list[str]:
        """Первая причина, первая ошибка, затем остальные причины и ошибки."""
        selected = self.causes[:1] + self.errors[:1]
        selected += self.causes[1:1 + _MAX_LOG_ERROR_LINES - len(selected)]
        selected += self.errors[1:1 + _MAX_LOG_ERROR_LINES - len(selected)]
        return selected

    def lines(self, *, with_plain: bool) -> list[str]:
        errors = self.error_lines()
        if errors or not with_plain:
            return errors
        return self.plain[:_MAX_LOG_PLAIN_LINES]

    def rank(self) -> tuple[bool, bool, list[str]]:
        return not self.causes, not self.errors, self.lines(with_plain=True)


def _json_records(body: str) -> list[dict[str, str]] | None:
    """Записи JSON-журнала: строковые и числовые поля каждой записи; не JSON — None.

    Журнал приходит с отступами (поле на строке), а отбор лога оставляет окна вокруг
    ошибок и может срезать скобки записи. Поэтому записи разделяются не скобками, а
    строками полей: поле записи — на наименьшем отступе среди полей; запись кончается
    строкой короче этого отступа (скобка, пропуск) или повтором уже прочитанного поля.
    Вложенные поля дополняют запись, но не заменяют её собственные.
    """
    if not _JSON_START_RE.match(body):
        return None
    lines = body.splitlines()
    pairs = [_JSON_PAIR_RE.match(line) for line in lines]
    if not any(pairs):
        return None  # JSON строкой, а не журнал с полем на строке
    indents = [len(line) - len(line.lstrip()) for line in lines]
    field_indent = min((indent for indent, pair in zip(indents, pairs, strict=True) if pair),
                       default=0)
    records: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    own: set[str] = set()
    for line, pair, indent in zip(lines, pairs, indents, strict=True):
        if pair is None:
            if line.strip() and indent < field_indent and current is not None:
                records.append(current)
                current = None
            continue
        key, value = pair.group("key").casefold(), pair.group("value")
        with contextlib.suppress(ValueError):
            value = str(json.loads(value)) if value.startswith('"') else value
        if current is None or (indent == field_indent and key in own):
            if current is not None:
                records.append(current)
            current, own = {}, set()
        if indent == field_indent:
            current[key] = value
            own.add(key)
        else:
            current.setdefault(key, value)
    if current is not None:
        records.append(current)
    return records


def _record_line(record: dict[str, str]) -> tuple[str | None, str]:
    """Уровень записи журнала и её текст: сообщение, ошибка, коды с именами полей."""
    level = next((record[key].upper() for key in _JSON_LEVEL_KEYS if record.get(key)), None)
    parts = [record[key] for key in _JSON_TEXT_KEYS if record.get(key)]
    parts += [f"{name}={record[key]}" for key, name in _JSON_CODE_KEYS.items() if record.get(key)]
    return level, " ".join(dict.fromkeys(parts))


def _log_anchor(log: str) -> _LogAnchor:
    causes: list[str] = []
    errors: list[str] = []
    plain: list[str] = []
    for label, body in parse_log_sections(log, include_http=False):
        # Журнал — только секция «журнал» (или лог без заголовков); JSON-записи в секции
        # файла — события, их разбирает iter_events.
        records = _json_records(body) if not label or label.startswith("журнал: ") else None
        if records is not None:
            for record in records:
                level, text = _record_line(record)
                if text:
                    line = f"[{level}] {text}" if level else text
                    failed = level in ERROR_LEVELS or has_error_fields(
                        json.dumps(record, ensure_ascii=False))
                    (errors if failed else plain).append(line)
            continue
        for event in iter_events(body):
            # Обычные (не-ошибочные) записи лога уровня INFO/WARN/DEBUG не становятся
            # строками-ошибками сигнатуры, даже если в их тексте есть слово «error» или «failed».
            if event.kind == "level" and not event.reports_error:
                plain.extend(_error_lines(event.text))
                continue
            # Строки заголовка записи: у JUL причина — во второй строке («ALERT: database
            # unavailable»), под «дата класс метод»; у .NET — сообщение под «fail: Category[1]».
            # Ошибка у записи любого уровня — и строки с полями ошибки ответа: «error» внутри
            # имени поля _ERROR_HINT_RE не видит, а двух слов в них может не быть
            # (``"errorCode": 6`` тела ответа, ``"errorMessage": "счет закрыт"``); у
            # ERROR-записи тело ответа бывает строкой ниже заголовка (ревью Codex).
            heading: set[str] = set()
            if event.level in ERROR_LEVELS:
                heading = set(_error_lines("\n".join(event.lines[:event.level_line + 1])))
            fields = {line for line in _error_lines(event.text) if has_error_fields(line)}
            for line in _error_lines(event.text):
                if _CAUSE_HINT_RE.search(line):
                    causes.append(line)
                elif line in fields or ((line in heading or _ERROR_HINT_RE.search(line))
                                        and _has_signal_words(line)):
                    errors.append(line)
                else:
                    plain.append(line)
    return _LogAnchor(_unique(causes, _soft_log), _unique(errors, _soft_log),
                      _unique(plain, _soft_log))


NO_LOG_ERRORS = "none"


def cluster_log_errors(
    cluster: FailureCluster,
    tests_by_id: dict[int, FailedTestSummary],
) -> frozenset[str]:
    """Строки-ошибки лога, который берёт сигнатура кластера (:func:`_signature_log`,
    :func:`_diagnostic_lines`)."""
    log = _signature_log(cluster, tests_by_id)
    return _diagnostic_lines(log) if log else frozenset()


def _signature_log(
    cluster: FailureCluster,
    tests_by_id: dict[int, FailedTestSummary],
) -> str:
    """Лог, который берёт сигнатура: представителя; без его лога — самый содержательный у
    участников (по якорю), а без строк якоря у всех — первый (лог признака,
    ``cluster_sources``)."""
    representative = (tests_by_id.get(cluster.representative_test_id)
                      if cluster.representative_test_id is not None else None)
    log = _log_evidence(representative) if representative else ""
    if log:
        return log
    logs = _cluster_logs(cluster, tests_by_id)
    ranked = [(anchor, log) for log in logs
              if (anchor := _log_anchor(log)).lines(with_plain=True)]
    if ranked:
        return min(ranked, key=lambda item: item[0].rank())[1]
    return logs[0] if logs else ""


def as_representatives(
    cluster: FailureCluster,
    tests_by_id: dict[int, FailedTestSummary],
) -> Iterator[FailureCluster]:
    """Кластер с каждым тестом группы во главе: те же признак, сигнатура и лог, что у всей
    группы с ним во главе, но только с участниками, чьи логи они берут, — со своим логом теста,
    а без него — с первым логом группы (``cluster_sources``) и самым содержательным
    (``_log_part``).

    Проверка каждого теста группы (``known_issues.auto_resolution``) так не очищает логи всех
    участников для каждого (ревью Codex: 600 тестов — 3 с на кластер); логи группы для теста
    без своего ищутся один раз и только если такой тест есть.
    """
    shared: list[int] | None = None
    for test_id in dict.fromkeys(cluster.member_test_ids):
        test = tests_by_id.get(test_id)
        if test is not None and _log_evidence(test):
            members = [test_id]
        else:
            if shared is None:
                shared = _shared_log_ids(cluster, tests_by_id)
            members = list(dict.fromkeys([test_id, *shared]))
        yield cluster.model_copy(update={"representative_test_id": test_id,
                                         "member_test_ids": members})


def _shared_log_ids(
    cluster: FailureCluster,
    tests_by_id: dict[int, FailedTestSummary],
) -> list[int]:
    """Участники, чьи логи берёт тест без своего во главе группы: первый с логом и самый
    содержательный, в порядке группы."""
    logs = [(test_id, log) for test_id in dict.fromkeys(cluster.member_test_ids)
            if (test := tests_by_id.get(test_id)) is not None and (log := _log_evidence(test))]
    if not logs:
        return []
    ranked = [(anchor, test_id) for test_id, log in logs
              if (anchor := _log_anchor(log)).lines(with_plain=True)]
    richest = [min(ranked, key=lambda item: item[0].rank())[1]] if ranked else []
    return list(dict.fromkeys([logs[0][0], *richest]))


def log_errors_digest(lines: frozenset[str]) -> str:
    """Отпечаток строк-ошибок лога (``none`` — их нет): какой лог видел инженер, подтверждая
    запись базы знаний. Сигнатура ошибки, которая сама называет причину, лог не берёт, и NPE
    за тем же исключением клиента, что у подтверждённого пула БД, узнавалась бы «точно»
    (ревью Codex); разбор без модели требует ещё и тот же лог (``known_issues``)."""
    if not lines:
        return NO_LOG_ERRORS
    return "log:" + hashlib.sha256("\n".join(sorted(lines)).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Сигнатура
# ---------------------------------------------------------------------------


def signature_material(
    cluster: FailureCluster,
    tests_by_id: dict[int, FailedTestSummary],
) -> str | None:
    """Нормализованный материал сигнатуры: основа (``message+trace+resources+log``…) и части."""
    message, trace, _ = cluster_sources(cluster, tests_by_id)
    parts: dict[str, str] = {}
    if message.strip():
        parts["message"] = _message_part(message)
    trace_lines = _trace_part(trace)
    if trace_lines:
        parts["trace"] = "\n".join(trace_lines)
    resources = _resources_part(message)
    if resources:
        parts["resources"] = "\n".join(resources)
    # Лог входит, когда причину называет он, а не ошибка: симптом или трейса нет.
    from_log = not trace_lines or log_names_cause(message, trace)
    log = _signature_log(cluster, tests_by_id) if from_log else ""
    log_lines = _log_anchor(log).lines(with_plain=not trace_lines) if log else []
    if log_lines:
        parts["log"] = "\n".join(log_lines)
    # HTTP-ответ у симптома — тоже: ответ SOAP «счёт закрыт» и «не хватает средств» за одним
    # ``expected 200 but was 500`` без лога давали одну сигнатуру (v12, dev
    # ``same_assert_http_causes``). Gate кластеризации его не берёт — кластеры разводит шаг.
    http = _http_lines(log) if log else []
    if http:
        parts["http"] = "\n".join(http)
    if not parts:
        return None
    return "+".join(parts) + "\n" + "\n---\n".join(parts.values())


def cluster_signature(
    cluster: FailureCluster,
    tests_by_id: dict[int, FailedTestSummary],
) -> str | None:
    """Стабильная сигнатура кластера ``v<версия>:<hash>`` (или None без данных)."""
    material = signature_material(cluster, tests_by_id)
    if material is None:
        return None
    digest = hashlib.sha256(f"v{SIGNATURE_VERSION}\n{material}".encode()).hexdigest()
    return f"v{SIGNATURE_VERSION}:{digest}"
