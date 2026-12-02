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
    "WARN", "WARNING", "INFO", "DEBUG", "TRACE", "NOTICE", "FINE", "FINER", "FINEST", "CONFIG",
    "INF", "WRN", "DBG", "VRB",  # Serilog
})
_LEVEL_SCAN_TOKENS = 6

_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_TIMESTAMP_RE = re.compile(
    r"^\[?(?:"
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"          # 2026-10-03T10:00:00, 2026-10-03 10:00:00
    r"|\d{2}\.\d{2}\.\d{4}[T ]\d{2}:\d{2}:\d{2}"      # 03.10.2026 10:00:00
    r"|\d{4}/\d{2}/\d{2}[T ]\d{2}:\d{2}:\d{2}"        # 2026/10/03 10:00:00 (nginx)
    r"|" + _MONTH + r" \d{1,2}, \d{4} \d{1,2}:\d{2}:\d{2} [AP]M"  # JUL
    r"|" + _MONTH + r"\s+\d{1,2} \d{2}:\d{2}:\d{2}"    # syslog
    r"|\d{2}:\d{2}:\d{2}[.,]\d{3}"                    # logback: 10:00:00.123
    r"|(?<=\[)\d{2}:\d{2}:\d{2}(?= )"                  # Serilog: [10:00:00 ERR]
    r")"
)
_LOGFMT_START_RE = re.compile(r"^(?:time|ts|timestamp|t)=\S")
# Пара logfmt: значение в кавычках (с экранированием) читается целиком, поэтому
# «level=…» внутри msg="…" за поле уровня не принимается.
_LOGFMT_PAIR_RE = re.compile(r'(?:^|\s)(?P<key>[\w.-]+)=(?P<value>"(?:[^"\\]|\\.)*"|[^\s"]*)')
_LOGFMT_LEVEL_KEYS = frozenset({"level", "lvl", "severity"})
_KLOG_RE = re.compile(r"^(?P<level>[IWEF])\d{4} \d{2}:\d{2}:\d{2}\.\d{6}\s+\d+ [^\s\]]+:\d+\] ")
_KLOG_LEVELS = {"I": "INFO", "W": "WARNING", "E": "ERROR", "F": "FATAL"}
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
# Поля стека: последняя часть имени (``error.stack_trace`` → ``stack_trace``). Многострочное
# значение такого поля идёт строками под записью; остальные (сообщение) остаются в заголовке.
_JSON_STACK_KEYS = frozenset({"stack_trace", "stacktrace", "stack", "exception",
                              "extendedstacktrace"})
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


def _level_after_timestamp(rest: str) -> str | None:
    """Первый уровень среди первых слов после времени; дальше — уже сообщение.

    Группа в ``[]`` из нескольких слов (MDC, поток с пробелами) занимает одно место:
    проверяется её первое слово (``[INFO ]``), остальные пропускаются.
    """
    places = 0
    in_group = False
    for token in rest.split():
        if in_group:
            in_group = not token.endswith("]")
            continue
        if places == _LEVEL_SCAN_TOKENS:
            break
        places += 1
        in_group = token.startswith("[") and "]" not in token
        decorated = token != token.strip(_TOKEN_STRIP) or "/" in token
        word = token.strip(_TOKEN_STRIP).split("/", 1)[0]
        if not word:
            continue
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
    match = _TIMESTAMP_RE.match(line)
    if match:
        return "level", _level_after_timestamp(line[match.end():])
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
    if _UNCAUGHT_RE.match(line):
        return "exception", None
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


def iter_events(text: str) -> Iterator[LogEvent]:
    """События лога по порядку; каждая строка принадлежит ровно одному событию.

    Вывод сборщика логов контейнера (:func:`_collector_prefixes`) разбирается по телу строк,
    без префикса. Если у приложения свои записи (время, уровень, JSON…), префикс — лишнее
    время: лог разбирается и показывается как без сборщика; только строка вывода с уровнем в
    позиции уровня (``[worker-1] ERROR …`` соседнего процесса без своего времени), если она не
    продолжение (:func:`_continues`), всё равно начинает запись — как до сборщика. Своих
    записей нет — запись начинает каждая строка вывода, кроме продолжений. Запись, которую
    начало время сборщика, показывается с префиксом: другого времени у неё нет. Номера строк —
    прежние.
    """
    lines = text.splitlines()
    prefixes = _collector_prefixes(lines)
    body = lines if prefixes is None else [line[size:] for line, size in zip(lines, prefixes)]
    own = prefixes is None or any(
        _start(rest)[0] is not None or _json_record(rest) is not None for rest in body)
    current: LogEvent | None = None
    for index, rest in enumerate(body):
        number = index + 1
        line = rest if own else lines[index]
        started, level = _start(rest)
        rendered: list[str] = []
        if started is None and (record := _json_record(rest)) is not None:
            started = "level"
            level, rendered = record
        if started is None and prefixes is not None and not _jul_level(current, rest):
            # Время сборщика — граница записи. Строка с уровнем в позиции уровня — запись, как
            # до сборщика, кроме продолжения стека идущей ошибки (``Caused by: … ERROR: …``);
            # без своих записей — и любая строка, которая не продолжение.
            level = _level_after_timestamp(rest)
            continues = _continues(rest)
            in_error = current is not None and current.is_error and not current.closed
            if (level is not None and not (continues and in_error)) or (not own and not continues):
                started, line = "level", lines[index]
        if started is not None:
            if current is not None:
                yield current
            current = LogEvent(number, level, started, [line], rendered=rendered)
            continue
        in_error = current is not None and current.is_error and not current.closed
        kind = None
        if not in_error and _TRACEBACK_RE.match(rest):
            kind = "traceback"
        elif (not in_error and _EXCEPTION_RE.match(rest)
                and index + 1 < len(body) and _FRAME_RE.match(body[index + 1])):
            kind = "exception"
        elif current is None or current.closed:
            kind = "plain"
        if kind is not None:
            if current is not None:
                yield current
            current = LogEvent(number, None, kind, [line])
            continue
        assert current is not None
        jul = _jul_level(current, rest)
        if jul:
            current.lines.append(line)  # JUL: «дата класс метод» + «SEVERE: …»
            current.level = jul
            current.level_line = 1
            continue
        if len(current.lines) == 1 and _DOTNET_RE.match(current.lines[0]):
            current.level_line = 1  # .NET: заголовок — категория, сообщение строкой ниже
        current.lines.append(line)
        if current.kind == "traceback" and rest.strip() and not rest[0].isspace():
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
    """
    return any(event.kind != "plain" for event in iter_events(text))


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
