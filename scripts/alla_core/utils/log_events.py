"""События текстового лога: где запись начинается, где кончается и ошибка ли она.

Лог делится на события. Событие начинается строкой с признаком новой записи и
продолжается всеми строками без такого признака (кадры стека, ``Caused by``,
``... N more``, строки с отступом, многострочное сообщение). Поэтому соседняя
INFO-запись со своим временем не поглощается исключением.

Признаки начала записи:

* время в начале строки (возможно, в ``[]``): ISO с ``T`` или пробелом,
  ``dd.MM.yyyy``, ``yyyy/MM/dd``, ``HH:mm:ss.SSS``, syslog ``Oct 03 10:00:00``,
  JUL ``Oct 03, 2026 10:00:00 AM``; logfmt ``time=``/``ts=``;
* заголовок klog/glog ``E1003 10:00:00.123456 12 file.go:42]`` — уровень в первой
  букве (``I``/``W``/``E``/``F``);
* Ruby ``Logger`` ``E, [2026-10-04T11:00:00.126776 #52] ERROR -- : …`` — уровень словом
  после ``]``;
* .NET SimpleConsole ``fail: Category[1]`` строкой (``fail`` — ERROR, ``crit`` — CRITICAL,
  ``info``, ``warn``…), сообщение и исключение идут ниже с отступом — продолжение;
* Go ``panic: …`` и ``fatal error: …`` с начала строки (уровни ``PANIC`` и
  ``FATAL``): дамп goroutine, кадры и пустые строки — продолжение до следующей
  записи;
* Java ``Exception in thread "…" pkg.SomeException…`` — исключение без времени;
* JSON-запись строкой (NDJSON: zap, zerolog, slog, logrus, logstash-logback-encoder,
  ECS, JsonTemplateLayout), возможно с отступом, — объект с полем уровня ``level``/``lvl``/``severity``/
  ``log.level`` (или ``{"log": {"level": …}}``) или ошибка страницы ``{"type": "pageerror"}``
  (уровень ERROR); JSON без поля уровня (тело ответа после ERROR) остаётся продолжением.
  JSON-массив таких записей одним документом сам по себе не лог: его разворачивает в строки
  :func:`json_array_lines`;
* Python ``ERROR:root:…`` (``LEVEL:`` без пробела после двоеточия);
* ``Traceback (most recent call last):`` и строка исключения
  (``pkg.SomeException: …``), за которой идут кадры ``at …`` — если идущее
  событие не ошибка (иначе это продолжение её стека).

Вывод сборщика логов контейнера (``docker logs -t``, ``kubectl logs --timestamps``, файл
CRI) — время RFC3339 перед каждой строкой, в том числе перед кадрами стека. Признаки выше
ищутся в теле строки, без этого префикса: стек остаётся продолжением записи.

Уровень берётся только из позиции уровня: первые слова после времени
(``ERROR``, ``[ERROR]``, ``|ERROR|``, ``ERROR/Worker``…; в скобках регистр
любой, без скобок — только заглавные; группа в ``[]`` из нескольких слов, как
MDC ``[traceId=…, spanId=…]``, — одно место), ключ ``level=`` в logfmt или поле
уровня JSON (строка в любом регистре; целое под ``level`` от −1 до 5 — шкала
zerolog, 3 и выше — ошибка). Слово
``ERROR`` в тексте INFO-сообщения ошибкой не считается: первым найденный
уровень и решает. JUL склеивается: строка «дата + класс + метод» и следующая
``SEVERE: …`` — одно событие. Traceback Python заканчивается строкой
исключения.

Запись любого уровня с полями ошибки ответа — тоже ошибка (:func:`has_error_fields`):
``[INFO] … {"errorCode":6, "errorMessage":"счет закрыт"}``, ``errorCode=6``,
``<faultString>…</faultString>``. Поле — имя на ``error``/``err``/``fault`` + ``code``/``message``/
``msg``/``text``/``description``/``string`` (``bizErrorCode``, ``error_message``); значение «успеха»
(пусто, ``null``, ``0``, ``OK``…) ошибкой не делает. Продолжение стека решает по-прежнему
только уровень (:attr:`LogEvent.is_error`).

JSON-ошибка показывается строкой записи; многострочные поля стека (``stack_trace``,
``stacktrace``, ``error.stack_trace``, ``exception``…) вынимаются из неё и идут
строками ниже, а заголовком становится запись без них. Многострочное сообщение
остаётся в заголовке.
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from alla_core.utils.text_normalization import exact_repeat_key, repeat_key

ERROR_LEVELS = frozenset({
    "ERROR", "ERR", "FATAL", "SEVERE", "CRITICAL", "CRIT", "ALERT", "EMERG", "EMERGENCY",
    "PANIC", "DPANIC",  # logrus, zap, zerolog
    "FTL",  # Serilog
})
LEVELS = ERROR_LEVELS | frozenset({
    "WARN", "WARNING", "INFO", "INFORMATION", "DEBUG", "TRACE", "NOTICE",
    "FINE", "FINER", "FINEST", "CONFIG",
    "INF", "WRN", "DBG", "VRB",  # Serilog
})
_LEVEL_SCAN_TOKENS = 6
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_WEEKDAY = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_DATE_OR_TIME_BODY = (
    r"\d{4}[-/.]\d{2}[-/.]\d{2}[T ]\d{2}:\d{2}:\d{2}"          # ISO, nginx, ClickHouse
    r"|\d{2}\.\d{2}\.\d{4}[T ]\d{2}:\d{2}:\d{2}"              # 03.10.2026 10:00:00
    r"|\d{2}/\d{2}/\d{4}[T ,]+\d{1,2}:\d{2}:\d{2}"            # 10/14/2026 11:02:00, NestJS
    r"|\d{1,2}-" + _MONTH + r"-\d{4} \d{2}:\d{2}:\d{2}"       # PHP-FPM: 14-Oct-2026 10:09:13
    r"|" + _WEEKDAY + r" " + _MONTH + r"\s+\d{1,2} \d{2}:\d{2}:\d{2}(?:\.\d+)? \d{4}"  # Apache
    r"|" + _MONTH + r" \d{1,2}, \d{4} \d{1,2}:\d{2}:\d{2} [AP]M"  # JUL
    r"|" + _MONTH + r"\s+\d{1,2} \d{2}:\d{2}:\d{2}"            # syslog
    r"|\d{2}:\d{2}:\d{2}[.,]\d{3}"                            # logback: 10:00:00.123
)
_TIMESTAMP_RE = re.compile(
    r"^(?:\[[^\]\n]+\]\s+(?:\d+\s+-\s+)?)?\[?(?:"
    + _DATE_OR_TIME_BODY
    + r"|(?<=\[)\d{2}:\d{2}:\d{2}(?= )"                       # Serilog: [10:00:00 ERR]
    r")"
)
# Уровень перед временем: ``ERROR 2026-...``, ``ERROR [ReadStage-3] 2026-...``,
# ``[ERROR] [10/14/2026 ...]``.
_LEVEL_BEFORE_TS_RE = re.compile(
    r"^(?P<bracket>\[)?(?P<level>[A-Za-z]+)(?(bracket)\])"
    r"(?:\s+\[[^\]\n]+\])?\s+\[?(?:" + _DATE_OR_TIME_BODY + r")"
)
_WEBLOGIC_RE = re.compile(r"^####<[^>\n]+>\s+<(?P<level>[A-Za-z]+)>")
_PHP_LEVEL_RE = re.compile(
    r"^PHP (?P<level>Fatal error|Parse error|Recoverable fatal error|Core error|Compile error"
    r"|Warning|Notice|Deprecated):\s"
)
_PHP_LEVELS = {
    "Fatal error": "FATAL",
    "Parse error": "ERROR",
    "Recoverable fatal error": "ERROR",
    "Core error": "FATAL",
    "Compile error": "FATAL",
    "Warning": "WARNING",
    "Notice": "NOTICE",
    "Deprecated": "WARN",
}
_APACHE_MODULE_LEVEL_RE = re.compile(r"^\[[\w.-]+:(?P<level>[A-Za-z]+)\]$")
_PG_PID_TAG_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:\s+[A-Z]{2,5})?"
    r"\s+\[(?P<pid>\d+)\]\s+(?P<tag>[A-Z]+):\s"
)
_PG_CONT_TAGS = frozenset({"DETAIL", "HINT", "CONTEXT", "STATEMENT", "QUERY", "LOCATION"})
_BROWSER_NET_ERR_RE = re.compile(
    r"^(?:(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+https?://\S+"
    r"|Failed to load resource:|https?://\S+\s+\d+:\d+)\s+.*\bnet::ERR_[A-Z0-9_]+\b"
)
_BROWSER_UNCAUGHT_RE = re.compile(r"^Uncaught (?:\(in promise\) )?[\w$.]*Error(?::|\s|$)")
_KUBECTL_EVENT_RE = re.compile(
    r"^(?:\d+[smhd](?:\d+[smhd])*|<unknown>)\s+(?P<type>Normal|Warning)\s+"
    r"(?P<reason>[A-Z][A-Za-z0-9]+)\s+[a-z][a-z0-9.-]*/\S+\s+\S"
)
_KUBECTL_ERROR_REASONS = frozenset({
    "Failed", "FailedScheduling", "FailedMount", "FailedAttachVolume", "FailedCreate",
    "FailedSync", "FailedValidation", "FailedCreatePodSandBox", "FailedKillPod",
    "OOMKilling", "OOMKilled", "BackOff", "CrashLoopBackOff", "ErrImagePull",
    "ImagePullBackOff", "Evicted", "Unhealthy", "NodeNotReady",
})
_LOGFMT_START_RE = re.compile(r"^(?:time|ts|timestamp|t)=\S")
# Пара logfmt: значение в кавычках (с экранированием) читается целиком, поэтому
# «level=…» внутри msg="…" за поле уровня не принимается.
_LOGFMT_PAIR_RE = re.compile(r'(?:^|\s)(?P<key>[\w.-]+)=(?P<value>"(?:[^"\\]|\\.)*"|[^\s"]*)')
_LOGFMT_LEVEL_KEYS = frozenset({"level", "lvl", "severity"})
_KLOG_RE = re.compile(r"^(?P<level>[IWEF])\d{4} \d{2}:\d{2}:\d{2}\.\d{6}\s+\d+ [^\s\]]+:\d+\] ")
_KLOG_LEVELS = {"I": "INFO", "W": "WARNING", "E": "ERROR", "F": "FATAL"}
# Redis server log: ``1:M 14 Oct 2026 10:06:02.004 # Can't save in background: ...``.
# В Redis нет отдельного уровня ERROR — все ошибки и критические предупреждения пишутся с ``#``
# (кроме стартового баннера и явных строк ``WARNING ...``).
_REDIS_RE = re.compile(
    r"^\d+:[XCSM]\s+\d{1,2}\s+" + _MONTH + r"\s+\d{4}\s+\d{2}:\d{2}:\d{2}\.\d{3}"
    r"\s+(?P<sym>[.\-*#])\s+(?P<msg>.*)$"
)
_REDIS_STARTUP_RE = re.compile(
    r"^(?:oO0Oo|Redis version=|Configuration loaded|Warning: no config file specified)",
    re.IGNORECASE,
)
# IBM MQ error log (AMQERR01.LOG): код ``AMQ9777E: ...`` с суффиксом серьёзности I/W/E/S/T.
_AMQ_CODE_RE = re.compile(r"^AMQ\d{4}(?P<sev>[IWEST]):\s")
_AMQ_LEVELS = {"I": "INFO", "W": "WARNING", "E": "ERROR", "S": "SEVERE", "T": "FATAL"}
# Sidekiq логирует необработанные исключения джоб на уровне WARN:
# ``<ISO> pid=7 tid=3c0 WARN: {"context":"Job raised exception",...}`` + класс + стек Ruby.
_SIDEKIQ_WARN_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?"
    r"\s+pid=(?P<pid>\d+)\s+tid=(?P<tid>\S+)(?:\s+\S+=\S+)*\s+WARN:\s+(?P<body>.*)$"
)
_SIDEKIQ_EXC_BODY_RE = re.compile(r'^\{"context"\s*:\s*"Job raised exception"')
_RUBY_FRAME_RE = re.compile(r"^\s*\S+\.rb:\d+:in\s+")
# Ruby ``Logger`` (Rails): ``E, [2026-10-04T11:00:00.126776 #52] ERROR -- : …``.
_RUBY_RE = re.compile(r"^[DIWEFAU], \[\d{4}-\d{2}-\d{2}T[\d:.]+ #\d+\]\s+(?P<level>[A-Z]+) -- ")
# .NET ``Microsoft.Extensions.Logging`` SimpleConsole: ``fail: Category[EventId]`` строкой,
# сообщение и исключение — строками ниже с отступом.
_DOTNET_RE = re.compile(r"^(?P<level>trce|dbug|info|warn|fail|crit): [\w.`+<>]+\[\d+\]\s*$")
_DOTNET_LEVELS = {"trce": "TRACE", "dbug": "DEBUG", "info": "INFO", "warn": "WARN",
                  "fail": "ERROR", "crit": "CRITICAL"}
_GO_CRASH_RE = re.compile(r"^(?P<crash>panic|fatal error): \S")
_GO_CRASH_LEVELS = {"panic": "PANIC", "fatal error": "FATAL"}
_UNCAUGHT_RE = re.compile(r'^Exception in thread "[^"]*" [\w.$]+')
_JSON_LEVEL_KEYS = ("level", "lvl", "severity", "log.level")
_CLEF_LEVELS = {
    "VERBOSE": "TRACE",
    "DEBUG": "DEBUG",
    "INFORMATION": "INFO",
    "WARNING": "WARN",
    "ERROR": "ERROR",
    "FATAL": "FATAL",
}
_MONGO_LEVELS = {
    "F": "FATAL",
    "E": "ERROR",
    "W": "WARN",
    "I": "INFO",
    "D": "DEBUG",
    "D1": "DEBUG",
    "D2": "DEBUG",
    "D3": "DEBUG",
    "D4": "DEBUG",
    "D5": "DEBUG",
}
# Поля стека: последняя часть имени (``error.stack_trace`` → ``stack_trace``) или CLEF ``@x``.
# Многострочное значение такого поля идёт строками под записью; остальные (сообщение) остаются
# в заголовке.
_JSON_STACK_KEYS = frozenset({"stack_trace", "stacktrace", "stack", "exception",
                              "extendedstacktrace", "@x"})
# Число под ``level``: zerolog (-1…5) и pino (10…60) — диапазоны не пересекаются.
_NUMERIC_LEVELS = {-1: "TRACE", 0: "DEBUG", 1: "INFO", 2: "WARN", 3: "ERROR", 4: "FATAL",
                   5: "PANIC",
                   10: "TRACE", 20: "DEBUG", 30: "INFO", 40: "WARN", 50: "ERROR", 60: "FATAL"}
_PYTHON_LEVEL_RE = re.compile(r"^(?P<level>[A-Z]+):(?=\S)")
_JUL_LEVEL_RE = re.compile(r"^(?P<level>[A-Z]+): ")
_TRACEBACK_RE = re.compile(r"^Traceback \(most recent call last\):")
_EXCEPTION_RE = re.compile(r"^[\w.$]+(?:Exception|Error|Throwable)(?::\s.*)?$")
_FRAME_RE = re.compile(r"^\s*at\s+\S")
# Префикс сборщика логов контейнера перед каждой строкой вывода: время RFC3339 —
# ``docker logs -t`` (9 знаков долей), ``kubectl logs --timestamps`` (RFC3339Nano, без
# хвостовых нулей), файл CRI ``/var/log/containers`` (ещё поток и признак ``F``/``P``).
_COLLECTOR_PREFIX_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(?P<fraction>\d{1,9}))?(?:Z|[+-]\d{2}:\d{2})"
    r"(?: (?:(?:stdout|stderr) [FP](?: |$))?|$)")
# Время сборщика — наносекунды; приложение пишет миллисекунды или микросекунды (3 и 6 знаков),
# и его собственный лог со временем ISO у каждой записи за вывод сборщика не принимается.
_COLLECTOR_FRACTION = 7
_COLLECTOR_SHARE = 0.9  # доля непустых строк с префиксом: обрезанная первая строка вложения
_CONTINUATION_RE = re.compile(r"^(?:Caused by|Suppressed): |^\s*\.\.\. \d+ (?:more|common frames omitted)")
_TOKEN_STRIP = "[]|:,;()<>"
# Поля ошибки ответа: JSON (``"errorCode":6``), ``key=value`` и ``key: value``, XML.
_ERROR_FIELD_KEY = (r"[A-Za-z_]*?(?:error|err|fault)_?"
                    r"(?:code|message|msg|text|description|desc|string)")
_ERROR_FIELD_RE = re.compile(
    rf'(?<![\w$])"?(?P<key>{_ERROR_FIELD_KEY})"?\s*[:=]\s*'
    r'(?P<value>"(?:[^"\\]|\\.)*"|[^\s,;(){}\[\]"<]*)',
    re.IGNORECASE,
)
_ERROR_FIELD_XML_RE = re.compile(
    rf"<(?:[\w-]+:)?(?P<key>{_ERROR_FIELD_KEY})>(?P<value>[^<]*)</", re.IGNORECASE)
# Ответ внутри строкового поля JSON-записи: ``"message":"Response {\\"errorCode\\":6}"``.
# Снимается один уровень экранирования за раз (``\\"`` → ``"``, ``\\\\`` → ``\\``).
_ESCAPE_RE = re.compile(r'\\(["\\])')
_STRING_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_MAX_NESTING = 3
_SUCCESS_VALUES = frozenset({"", "null", "none", "nil", "ok", "success", "false"})
_ZEROS_RE = re.compile(r"0+(?:\.0+)?")


@dataclass
class LogEvent:
    """Событие лога; номера строк — с 1, по ``str.splitlines``."""

    first_line: int
    level: str | None
    kind: str  # level | traceback | exception | plain
    lines: list[str] = field(default_factory=list)
    closed: bool = False  # Traceback дошёл до строки исключения
    # Последняя строка заголовка записи в ``lines``: у JUL уровень во второй строке, у .NET
    # SimpleConsole сообщение — первая строка под ``fail: Category[1]``.
    level_line: int = 0
    # Показ первой строки, если он не дословный: JSON-запись со стеком — заголовок и
    # строки многострочных полей. Пометка строк у них — строка записи.
    rendered: list[str] = field(default_factory=list)

    @property
    def last_line(self) -> int:
        return self.first_line + len(self.lines) - 1

    @property
    def is_error(self) -> bool:
        return self.level in ERROR_LEVELS or self.kind in ("traceback", "exception")

    @property
    def reports_error(self) -> bool:
        """Событие-ошибка: уровень, Traceback, исключение или поля ошибки ответа."""
        return self.is_error or has_error_fields(self.text)

    @property
    def shown(self) -> list[str]:
        """Строки показа: ``lines``, где первая заменена на ``rendered``, если он есть."""
        return [*self.rendered, *self.lines[1:]] if self.rendered else self.lines

    @property
    def text(self) -> str:
        return "\n".join(self.shown)

    def source_offset(self, index: int) -> int:
        """Смещение в ``lines`` строки показа ``index``."""
        if not self.rendered:
            return index
        return max(0, index - len(self.rendered) + 1)


def _error_fields(text: str, depth: int = 0) -> Iterator[tuple[str, str]]:
    """Поля ошибки ответа ``(имя, значение)`` с непустым значением, а не «успехом».

    Ответ внутри строки JSON-записи экранирован (``"message":"Response {\\"errorCode\\":6}"``) и
    полем на этом уровне не читается: он читается в строковом значении, где снят один уровень
    экранирования, — и так до :data:`_MAX_NESTING` уровней. Вниз идёт только содержимое строк,
    а не весь текст: прочитанное поле этого уровня (``"errorCode":"RULE\\"6"``) второй раз, уже
    обрезанным на снятой кавычке, не читается.
    """
    lowered = text.lower()
    if "err" not in lowered and "fault" not in lowered:
        return
    for regex in (_ERROR_FIELD_RE, _ERROR_FIELD_XML_RE):
        for match in regex.finditer(text):
            value = match.group("value")
            if value.startswith('"'):
                value = _ESCAPE_RE.sub(r"\1", value[1:-1])
            value = value.strip()
            if value.lower() not in _SUCCESS_VALUES and not _ZEROS_RE.fullmatch(value):
                yield match.group("key"), value
    if depth == _MAX_NESTING or '\\"' not in text:
        return
    for string in _STRING_RE.finditer(text):
        inner = string.group(1)
        if '\\"' in inner:
            yield from _error_fields(_ESCAPE_RE.sub(r"\1", inner), depth + 1)


def has_error_fields(text: str) -> bool:
    """В тексте есть поле ошибки ответа с непустым значением, а не «успех».

    ``"errorCode":6``, ``errorMessage=счет закрыт``, ``<faultCode>SOAP-ENV:Server</faultCode>`` —
    да; ``"errorCode":0``, ``"errorMessage":null``, ``errorText=""``, ``errorCount=3`` — нет.
    """
    return next(_error_fields(text), None) is not None


def error_field_codes(text: str) -> list[str]:
    """Коды ошибки ответа по порядку, без повторов: ``errorcode=6``, ``faultcode=soap-env:server``.

    Только поля-коды (имя на ``code``), не сообщения: код называет ошибку, а в тексте
    сообщения бывают номера счетов и заказов. Имя — без регистра и ``_`` (``error_code`` и
    ``errorCode`` — одно поле), значение — без регистра. Короткие коды (``6``) тоже: в отличие
    от :func:`~alla_core.utils.text_normalization.numeric_codes`, имя поля уже говорит, что это
    код ошибки.
    """
    codes = [
        f"{key.casefold().replace('_', '')}={value.casefold()}"
        for key, value in _error_fields(text)
        if key.casefold().endswith("code")
    ]
    return list(dict.fromkeys(codes))


def _strip_ansi(line: str) -> str:
    """Снять ANSI CSI escape-последовательности (цвета), не тратя время без ESC."""
    return _ANSI_CSI_RE.sub("", line) if "\x1b[" in line else line


def _level_after_timestamp(rest: str) -> str | None:
    """Первый уровень среди первых слов после времени; дальше — уже сообщение.

    Группа в ``[]`` из нескольких слов (MDC, поток с пробелами) занимает одно место:
    проверяется её первое слово (``[INFO ]``), остальные пропускаются. Поддерживаются
    ``channel.LEVEL:`` (Monolog), ``[module:level]`` (Apache httpd), ``<Error>``
    (ClickHouse) и ``PHP Fatal error:``/``PHP Warning:``.
    """
    rest = _strip_ansi(rest)
    tokens = rest.split()
    places = 0
    in_group = False
    for index, token in enumerate(tokens):
        if in_group:
            in_group = not token.endswith("]")
            continue
        if places == _LEVEL_SCAN_TOKENS:
            break
        places += 1
        in_group = token.startswith("[") and "]" not in token
        if token == "PHP" and index + 1 < len(tokens):
            php_tail = " ".join(tokens[index : index + 4])
            php_match = _PHP_LEVEL_RE.match(php_tail + " ")
            if php_match:
                return _PHP_LEVELS[php_match.group("level")]
        apache = _APACHE_MODULE_LEVEL_RE.match(token)
        if apache:
            level = apache.group("level").upper()
            if level in LEVELS:
                return level
        decorated = token != token.strip(_TOKEN_STRIP) or "/" in token
        word = token.strip(_TOKEN_STRIP).split("/", 1)[0]
        if not word:
            continue
        if "." in word and token.endswith(":"):
            suffix = word.rsplit(".", 1)[1]
            if suffix.isupper() and suffix in LEVELS:
                return suffix
        if word.upper() in LEVELS and (decorated or word.isupper()):
            return word.upper()
    return None


def _logfmt_level(line: str) -> str | None:
    """Значение первого самостоятельного поля ``level``/``lvl``/``severity``."""
    for pair in _LOGFMT_PAIR_RE.finditer(line):
        if pair.group("key").lower() in _LOGFMT_LEVEL_KEYS:
            return pair.group("value").strip('"').upper() or None
    return None


def _json_level(record: dict[str, Any]) -> tuple[bool, str | None]:
    """Есть ли у JSON-объекта поле уровня и какой уровень (``None`` — неизвестный)."""
    nested = record.get("log")
    for key in _JSON_LEVEL_KEYS:
        if key in record:
            value = record[key]
            break
    else:
        if "@l" in record:
            raw_clef = record["@l"]
            if isinstance(raw_clef, str):
                upper = raw_clef.upper()
                mapped = _CLEF_LEVELS.get(upper, upper if upper in LEVELS else None)
                return True, mapped
            return True, None
        if "@t" in record and ("@mt" in record or "@m" in record):
            return True, "INFO"  # Serilog CLEF: записи Information опускают @l
        if (
            "s" in record
            and isinstance(record["s"], str)
            and record["s"] in _MONGO_LEVELS
            and "t" in record
            and "msg" in record
        ):
            return True, _MONGO_LEVELS[record["s"]]
        if record.get("type") == "pageerror":
            return True, "ERROR"  # Playwright, Puppeteer: необработанное исключение страницы
        if not isinstance(nested, dict) or "level" not in nested:
            return False, None
        key, value = "log.level", nested["level"]
    if isinstance(value, str):
        level = value.upper()
        return True, level if level in LEVELS else None
    if key == "level" and isinstance(value, int) and not isinstance(value, bool):
        return True, _NUMERIC_LEVELS.get(value)
    return True, None


def _without_stacks(record: dict[str, Any], blocks: list[str]) -> dict[str, Any]:
    """Запись без многострочных полей стека (на любой глубине); их значения — в ``blocks``.

    Многострочное сообщение остаётся в заголовке: оно называет ошибку, а строки под записью
    сигнатура берёт, только если в них есть признак ошибки.
    """
    kept: dict[str, Any] = {}
    for key, value in record.items():
        name = str(key).rsplit(".", 1)[-1].lower()
        if isinstance(value, str) and "\n" in value and name in _JSON_STACK_KEYS:
            blocks.append(value)
        elif isinstance(value, dict):
            kept[key] = _without_stacks(value, blocks)
        else:
            kept[key] = value
    return kept


def _json_record(line: str) -> tuple[str | None, list[str]] | None:
    """JSON-запись лога в строке: уровень и показ (пустой — строка дословно); иначе ``None``."""
    # Отступ перед записью бывает (вывод через префикс, выравнивание); показ — исходная строка.
    if not line.lstrip(" \t").startswith("{"):
        return None
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    has_level, level = _json_level(record)
    if not has_level:
        return None
    blocks: list[str] = []
    header = _without_stacks(record, blocks)
    if not blocks:
        return level, []
    rendered = [json.dumps(header, ensure_ascii=False)]
    rendered += [part.rstrip() for block in blocks for part in block.splitlines() if part.strip()]
    return level, rendered


def json_array_lines(text: str) -> str | None:
    """JSON-массив записей одним документом — те же записи строками (NDJSON); иначе ``None``.

    Массив — журнал, только если каждый его элемент — объект с полем уровня (или ошибка
    страницы ``{"type": "pageerror"}``): ответ API списком объектов логом не становится. Строка
    записи — её номер в массиве.
    """
    if not text.lstrip().startswith("["):
        return None
    try:
        items = json.loads(text)
    except ValueError:
        return None
    if not isinstance(items, list) or not items:
        return None
    if not all(isinstance(item, dict) and _json_level(item)[0] for item in items):
        return None
    return "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items)


def _start(line: str) -> tuple[str | None, str | None]:
    """Вид записи, которую начинает строка (``None`` — продолжение), и её уровень."""
    line = _strip_ansi(line)
    sidekiq = _SIDEKIQ_WARN_RE.match(line)
    if sidekiq and _SIDEKIQ_EXC_BODY_RE.match(sidekiq.group("body")):
        return "level", "ERROR"
    before_ts = _LEVEL_BEFORE_TS_RE.match(line)
    if before_ts:
        raw_level = before_ts.group("level")
        upper = raw_level.upper()
        if upper in LEVELS and (bool(before_ts.group("bracket")) or raw_level.isupper()):
            return "level", upper
    match = _TIMESTAMP_RE.match(line)
    if match:
        return "level", _level_after_timestamp(line[match.end():])
    redis = _REDIS_RE.match(line)
    if redis:
        sym = redis.group("sym")
        if sym in (".", "-"):
            return "level", "DEBUG"
        if sym == "*":
            return "level", "INFO"
        msg = redis.group("msg").strip()
        if _REDIS_STARTUP_RE.match(msg):
            return "level", "INFO"
        if msg.upper().startswith("WARNING"):
            return "level", "WARNING"
        return "level", "ERROR"
    amq = _AMQ_CODE_RE.match(line)
    if amq:
        return "level", _AMQ_LEVELS[amq.group("sev")]
    weblogic = _WEBLOGIC_RE.match(line)
    if weblogic:
        level = weblogic.group("level").upper()
        return "level", level if level in LEVELS else None
    php = _PHP_LEVEL_RE.match(line)
    if php:
        return "level", _PHP_LEVELS[php.group("level")]
    if _LOGFMT_START_RE.match(line):
        return "level", _logfmt_level(line)
    klog = _KLOG_RE.match(line)
    if klog:
        return "level", _KLOG_LEVELS[klog.group("level")]
    ruby = _RUBY_RE.match(line)
    if ruby:
        level = ruby.group("level")
        return "level", level if level in LEVELS else None
    dotnet = _DOTNET_RE.match(line)
    if dotnet:
        return "level", _DOTNET_LEVELS[dotnet.group("level")]
    crash = _GO_CRASH_RE.match(line)
    if crash:
        return "level", _GO_CRASH_LEVELS[crash.group("crash")]
    if _UNCAUGHT_RE.match(line) or _BROWSER_UNCAUGHT_RE.match(line):
        return "exception", None
    if _BROWSER_NET_ERR_RE.match(line):
        return "level", "ERROR"
    kubectl = _KUBECTL_EVENT_RE.match(line)
    if kubectl:
        ev_type = kubectl.group("type")
        if ev_type == "Warning":
            reason = kubectl.group("reason")
            return "level", "ERROR" if reason in _KUBECTL_ERROR_REASONS else "WARNING"
        return "level", "INFO"
    python = _PYTHON_LEVEL_RE.match(line)
    if python and python.group("level") in LEVELS:
        return "level", python.group("level")
    return None, None


def _collector_prefixes(lines: list[str]) -> list[int] | None:
    """Длина префикса сборщика у каждой строки; ``None`` — лог не из сборщика.

    Сборщик ставит время перед **каждой** строкой вывода, в том числе перед кадрами стека,
    а у лога приложения со своим временем ISO его нет у продолжений. Поэтому вывод сборщика —
    префикс почти у всех непустых строк и хотя бы у половины из них наносекунды.
    """
    matches = [_COLLECTOR_PREFIX_RE.match(line) for line in lines]
    filled = [match for line, match in zip(lines, matches) if line.strip()]
    prefixed = [match for match in filled if match]
    if not prefixed or len(prefixed) < _COLLECTOR_SHARE * len(filled):
        return None
    nanos = sum(1 for match in prefixed if len(match.group("fraction") or "") >= _COLLECTOR_FRACTION)
    if nanos * 2 < len(prefixed):
        return None
    return [match.end() if match else 0 for match in matches]


def _continues(rest: str) -> bool:
    """Строка вывода сборщика без своей записи продолжает идущую: пустая, с отступом (кадры
    ``at``, тело Traceback, дамп Go), ``Caused by:``, ``... N more``, строка исключения или
    Traceback (их дальше разбирает общий порядок). Отступ с уровнем первым словом — запись
    с выравниванием уровня (``  INFO …``)."""
    if not rest.strip():
        return True
    if rest[0].isspace():
        return _level_after_timestamp(rest) is None
    return bool(_CONTINUATION_RE.match(rest) or _EXCEPTION_RE.match(rest) or _TRACEBACK_RE.match(rest))


def _jul_level(current: LogEvent | None, line: str) -> str | None:
    """Уровень JUL, если ``line`` — вторая строка записи «дата класс метод» + ``SEVERE: …``."""
    jul = _JUL_LEVEL_RE.match(line)
    if (jul and jul.group("level") in LEVELS and current is not None and current.kind == "level"
            and current.level is None and len(current.lines) == 1
            and _TIMESTAMP_RE.match(current.lines[0])):
        return jul.group("level")
    return None


def _pg_continuation(current: LogEvent | None, line: str) -> bool:
    """Продолжение ошибки PostgreSQL: ``DETAIL:``/``HINT:``/``STATEMENT:`` с тем же ``[pid]``."""
    if current is None or not current.is_error or current.closed or not current.lines:
        return False
    cont = _PG_PID_TAG_RE.match(line)
    if cont is None or cont.group("tag") not in _PG_CONT_TAGS:
        return False
    head = _PG_PID_TAG_RE.match(current.lines[0])
    return head is not None and head.group("pid") == cont.group("pid")


def _amq_level(current: LogEvent | None, line: str) -> str | None:
    """Уровень IBM MQ (``AMQ9777E:``) внутри события с заголовком ``MM/DD/YYYY ... - Process(...)``."""
    if (
        current is None
        or current.kind != "level"
        or current.level is not None
        or not current.lines
        or not _TIMESTAMP_RE.match(current.lines[0])
    ):
        return None
    amq = _AMQ_CODE_RE.match(line)
    return _AMQ_LEVELS[amq.group("sev")] if amq else None


def _sidekiq_continuation(current: LogEvent | None, line: str) -> bool:
    """Продолжение исключения Sidekiq: класс и Ruby-стек с тем же ``pid`` и ``tid`` на ``WARN:``."""
    if current is None or not current.is_error or current.closed or not current.lines:
        return False
    head = _SIDEKIQ_WARN_RE.match(current.lines[0])
    if head is None or not _SIDEKIQ_EXC_BODY_RE.match(head.group("body")):
        return False
    cont = _SIDEKIQ_WARN_RE.match(line)
    if cont is None:
        return False
    if head.group("pid") != cont.group("pid") or head.group("tid") != cont.group("tid"):
        return False
    body = cont.group("body")
    if _SIDEKIQ_EXC_BODY_RE.match(body):
        return False
    return (
        len(current.lines) == 1
        or bool(_RUBY_FRAME_RE.match(body))
        or body.startswith((" ", "\t"))
        or bool(_CONTINUATION_RE.match(body))
    )


ATTACHMENT_GAP_MARKER_FMT = "[... вложение обрезано при скачивании: пропущено строк {lines} ...]"
ATTACHMENT_GAP_RE = re.compile(
    r"^\[\.\.\. вложение обрезано при скачивании: пропущено строк (?P<lines>\d+) \.\.\.\]$"
)


def iter_events(text: str) -> Iterator[LogEvent]:
    """События лога по порядку; каждая строка принадлежит ровно одному событию.

    Вывод сборщика логов контейнера (:func:`_collector_prefixes`) разбирается по телу строк,
    без префикса. Если у приложения свои записи (время, уровень, JSON…), префикс — лишнее
    время: лог разбирается и показывается как без сборщика; только строка вывода с уровнем в
    позиции уровня (``[worker-1] ERROR …`` соседнего процесса без своего времени), если она не
    продолжение (:func:`_continues`), всё равно начинает запись — как до сборщика. Своих
    записей нет — запись начинает каждая строка вывода, кроме продолжений. Запись, которую
    начало время сборщика, показывается с префиксом: другого времени у неё нет. Номера строк —
    прежние (при вставке маркера обрезки head+tail смещение учитывает пропущенные строки).
    """
    lines = text.splitlines()
    prefixes = _collector_prefixes(lines)
    body = lines if prefixes is None else [line[size:] for line, size in zip(lines, prefixes)]
    own = prefixes is None or any(
        _start(rest)[0] is not None or _json_record(rest) is not None for rest in body)
    current: LogEvent | None = None
    line_offset = 0
    for index, rest in enumerate(body):
        raw_stripped = lines[index].strip()
        gap_match = ATTACHMENT_GAP_RE.fullmatch(raw_stripped)
        if gap_match is not None:
            if current is not None:
                yield current
                current = None
            line_offset += max(0, int(gap_match.group("lines")) - 1)
            continue
        number = index + 1 + line_offset
        clean_rest = _strip_ansi(rest)
        line = _strip_ansi(rest if own else lines[index])
        if _pg_continuation(current, clean_rest) or _sidekiq_continuation(current, clean_rest):
            assert current is not None
            current.lines.append(line)
            continue
        amq = _amq_level(current, clean_rest)
        if amq is not None:
            assert current is not None
            current.level = amq
            current.level_line = len(current.lines)
            current.lines.append(line)
            continue
        started, level = _start(clean_rest)
        rendered: list[str] = []
        if started is None and (record := _json_record(clean_rest)) is not None:
            started = "level"
            level, rendered = record
        if started is None and prefixes is not None and not _jul_level(current, clean_rest):
            # Время сборщика — граница записи. Строка с уровнем в позиции уровня — запись, как
            # до сборщика, кроме продолжения стека идущей ошибки (``Caused by: … ERROR: …``);
            # без своих записей — и любая строка, которая не продолжение.
            level = _level_after_timestamp(clean_rest)
            continues = _continues(clean_rest)
            in_error = current is not None and current.is_error and not current.closed
            if (level is not None and not (continues and in_error)) or (not own and not continues):
                started, line = "level", _strip_ansi(lines[index])
        if started is not None:
            if current is not None:
                yield current
            current = LogEvent(number, level, started, [line], rendered=rendered)
            continue
        in_error = current is not None and current.is_error and not current.closed
        kind = None
        if not in_error and _TRACEBACK_RE.match(clean_rest):
            kind = "traceback"
        elif (not in_error and _EXCEPTION_RE.match(clean_rest)
                and index + 1 < len(body) and _FRAME_RE.match(_strip_ansi(body[index + 1]))):
            kind = "exception"
        elif current is None or current.closed:
            kind = "plain"
        if kind is not None:
            if current is not None:
                yield current
            current = LogEvent(number, None, kind, [line])
            continue
        assert current is not None
        jul = _jul_level(current, clean_rest)
        if jul:
            current.lines.append(line)  # JUL: «дата класс метод» + «SEVERE: …»
            current.level = jul
            current.level_line = 1
            continue
        if len(current.lines) == 1 and _DOTNET_RE.match(current.lines[0]):
            current.level_line = 1  # .NET: заголовок — категория, сообщение строкой ниже
        current.lines.append(line)
        if current.kind == "traceback" and clean_rest.strip() and not clean_rest[0].isspace():
            current.closed = True  # строка исключения завершает Traceback
    if current is not None:
        yield current


def error_events(text: str) -> Iterator[LogEvent]:
    """События-ошибки: уровень ошибки, Traceback, исключение со стеком или запись любого
    уровня с полями ошибки ответа (:func:`has_error_fields`)."""
    return (event for event in iter_events(text) if event.reports_error)


# ---------------------------------------------------------------------------
# Происхождение фрагментов: пометка строк первой строкой блока
# ---------------------------------------------------------------------------

MAX_LISTED_PLACES = 5
# «[строки 120–134]», «[строка 7]», с повторами — «[строки 3–5 · повторялось 7 раз: …]».
# Метаданные, а не лог: из материала сигнатуры, признака базы знаний и лог-канала
# кластеризации пометки вырезаются (strip_source_marks).
SOURCE_MARK_RE = re.compile(r"^\[строк[аи] \d+(?:–\d+)?(?: · повторял[а-я]* [^\]\n]*)?\]$",
                            re.MULTILINE)


def _span(first: int, last: int) -> str:
    return str(first) if first == last else f"{first}–{last}"


def _times(count: int) -> str:
    return "раза" if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14) else "раз"


def source_mark(lines: tuple[int, int], repeats: list[tuple[int, int]] | None = None) -> str:
    """Пометка источника: строки фрагмента и, если событие повторялось, места повторов."""
    first, last = lines
    mark = f"[{'строка' if first == last else 'строки'} {_span(first, last)}"
    if repeats and len(repeats) > 1:
        listed = ", ".join(_span(a, b) for a, b in repeats[:MAX_LISTED_PLACES])
        rest = len(repeats) - MAX_LISTED_PLACES
        mark += (f" · повторялось {len(repeats)} {_times(len(repeats))}: {listed}"
                 + (f" и ещё {rest}" if rest > 0 else ""))
    return mark + "]"


def strip_source_marks(text: str) -> str:
    """Убрать пометки строк вместе с их переводом строки."""
    if "[строк" not in text:
        return text
    return SOURCE_MARK_RE.sub("\x00", text).replace("\x00\n", "").replace("\x00", "")


def _is_blank(line: str) -> bool:
    # Как разделитель блоков в log_focus: пустая строка или только пробелы и табы.
    return not line.strip(" \t")


def _paragraphs(lines: list[str]) -> list[tuple[int, int]]:
    """Смещения непустых участков события: отбор лога делит блоки по пустым строкам."""
    result: list[tuple[int, int]] = []
    start: int | None = None
    for offset, line in enumerate(lines):
        if _is_blank(line):
            if start is not None:
                result.append((start, offset - 1))
                start = None
        elif start is None:
            start = offset
    if start is not None:
        result.append((start, len(lines) - 1))
    return result


def _event_span(event: LogEvent) -> tuple[int, int]:
    paragraphs = _paragraphs(event.lines)
    end = paragraphs[-1][1] if paragraphs else 0
    return event.first_line, event.first_line + end


def _marked_event(event: LogEvent, repeats: list[tuple[int, int]]) -> str:
    """Текст события; каждый его абзац начинается своей пометкой строк.

    У первого абзаца — ещё и места повторов. Блок, отобранный без соседних абзацев,
    так всё равно знает свои строки. Для обычных (не-ошибочных) событий внутренние
    пустые строки убираются, чтобы многоабзацная INFO-запись оставалась одним атомарным
    блоком со своим заголовком уровня и её продолжение не могло оторваться при обрезке.
    """
    shown = event.shown
    if not event.reports_error:
        body = [line for line in shown if not _is_blank(line)]
        if not body:
            return ""
        return f"{source_mark(_event_span(event), repeats)}\n" + "\n".join(body)
    starts = {start: (index, end) for index, (start, end) in enumerate(_paragraphs(shown))}
    out: list[str] = []
    for offset, line in enumerate(shown):
        if offset in starts:
            index, end = starts[offset]
            span = (event.first_line + event.source_offset(offset),
                    event.first_line + event.source_offset(end))
            out.append(source_mark(span, repeats if index == 0 else None))
        out.append(line)
    return "\n".join(out)


def is_log_text(text: str) -> bool:
    """Текст — лог: есть хоть одна запись, которую распознаёт :func:`iter_events` (время,
    уровень, klog…), Traceback или исключение со стеком — вывод stderr бывает без времени.

    Запрос и ответ HTTP, JSON-документ, XML — не лог: id операций в них — свои id теста.
    Проверка ленивая: останавливается на первой распознанной строке, не разбивая и не
    прогоняя ``_collector_prefixes`` по всему файлу без надобности.
    """
    if not text:
        return False
    prev_exception = False
    saw_collector_continuation = False
    for raw in io.StringIO(text):
        clean = _strip_ansi(raw.rstrip("\r\n"))
        if prev_exception and _FRAME_RE.match(clean):
            return True
        if not clean:
            prev_exception = False
            continue
        if clean[0] in (" ", "\t"):
            prev_exception = False
            if clean.lstrip(" \t").startswith("{") and _json_record(clean) is not None:
                return True
            continue
        collector = _COLLECTOR_PREFIX_RE.match(clean)
        if collector and len(collector.group("fraction") or "") >= _COLLECTOR_FRACTION:
            rest = _strip_ansi(clean[collector.end():])
            if (
                _start(rest)[0] is not None
                or _json_record(rest) is not None
                or _TRACEBACK_RE.match(rest)
                or not _continues(rest)
            ):
                return True
            saw_collector_continuation = True
            prev_exception = bool(_EXCEPTION_RE.match(rest))
            continue
        if (
            _start(clean)[0] is not None
            or _json_record(clean) is not None
            or _TRACEBACK_RE.match(clean)
        ):
            return True
        prev_exception = bool(_EXCEPTION_RE.match(clean))
    if saw_collector_continuation:
        return any(event.kind != "plain" for event in iter_events(text))
    return False


def render_error_blocks(text: str) -> str:
    """Ошибки лога блоками через пустую строку; каждый абзац — с пометкой строк.

    Точные повторы (одинаковые после замены чисел, времени, UUID, но с теми же
    кодами ошибок — :func:`numeric_codes`) сворачиваются в первое вхождение с
    перечнем мест.
    """
    return render_event_blocks(error_events(text))


def render_event_blocks(events: Iterable[LogEvent]) -> str:
    """Блоки :func:`render_error_blocks` из уже отобранных событий.

    Отбор по операции теста идёт **до** свёртки: ``repeat_key`` не различает id, и
    первым вхождением повтора иначе осталась бы запись чужой операции. Для обычных
    (не-ошибочных) записей используется :func:`exact_repeat_key`, чтобы не терять
    различающиеся бизнес-числа, суммы и id.
    """
    first_events: dict[str, LogEvent] = {}
    places: dict[str, list[tuple[int, int]]] = {}
    for event in events:
        if event.reports_error:
            # Коды ошибок различают события, хотя normalize_text сводит числа к <NUM>.
            key = "E\0" + repeat_key(event.text)
        else:
            key = "N\0" + exact_repeat_key(event.text)
        first_events.setdefault(key, event)
        places.setdefault(key, []).append(_event_span(event))
    return "\n\n".join(
        block for key, event in first_events.items()
        if (block := _marked_event(event, places[key]))
    )
