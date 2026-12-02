"""Утилиты для анализа лог-фрагментов."""

import functools
import re
from collections.abc import Mapping
from typing import Any

# Заголовок секции, создаваемый LogExtractionService:
# --- [файл: name] ---
# --- [HTTP: name] ---
# --- [журнал: name] ---  (структурированные лог-журналы)
# Допускаем любой непустой токен типа секции — это позволяет добавлять новые
# AttachmentHandler-ы без правок этого regex.
_LOG_SECTION_RE = re.compile(
    r"^--- \[(?P<section_type>[^\]:\s][^\]:]*?): (?P<section_name>.+?)\] ---$",
    re.MULTILINE,
)

# Единый реестр correlation-ключей: новая запись lowercase -> display
# автоматически подхватывается regex-ами, JSON-recursion и сортировкой.
# При расширении списка проверьте также text_normalization.NON_CODE_PREFIXES (сигнатура),
# где похожие токены фильтруются для другой, независимой логики.
_CANONICAL_CORRELATION_KEYS = {
    "operuid": "operUID",
    "rquid": "rqUID",
    "requestid": "requestId",
    "request_id": "request_id",
    "correlationid": "correlationId",
    "corrid": "corrId",
    "corr": "corr",
    "traceid": "traceId",
    "trace_id": "trace_id",
    "traceparent": "traceparent",
}
_CORRELATION_KEY_PRIORITY = {
    key: index for index, key in enumerate(_CANONICAL_CORRELATION_KEYS)
}
_CORRELATION_KEYS_LOWER: frozenset[str] = frozenset(_CANONICAL_CORRELATION_KEYS)
# Ключи реестра (lowercase) — для других модулей: id операции не код ошибки (text_normalization).
CORRELATION_KEYS = _CORRELATION_KEYS_LOWER
_CORRELATION_VALUE_PATTERN = r"[A-Za-z0-9\-_.]{4,64}"
_SCALAR_TYPE_NAMES: tuple[str, ...] = (
    "string",
    "str",
    "integer",
    "int",
    "long",
    "uuid",
    "number",
    "biginteger",
    "char",
    "varchar",
    "text",
)
_PLACEHOLDER_VALUES: frozenset[str] = frozenset(
    {
        *_SCALAR_TYPE_NAMES,
        "boolean",
        "object",
        "double",
        "float",
        "short",
        "byte",
        "bigdecimal",
        "localdatetime",
        "localdate",
        "instant",
        "offsetdatetime",
        "zoneddatetime",
        "timestamp",
        "date",
        "time",
        "array",
        "list",
        "map",
        "set",
        "enum",
        "any",
        "null",
        "none",
        "undefined",
        "example",
        "value",
        "placeholder",
        "todo",
        "xxx",
    }
)
_KEY_ALTERNATION = "|".join(re.escape(key) for key in _CANONICAL_CORRELATION_KEYS)
# Имя типа между ключом и значением: ``Operuid: String "1234"``, ``Operuid: Long 123456``,
# ``Operuid: String("1234")``. Только горизонтальные пробелы, чтобы не склеивать со следующей строкой.
_SCALAR_TYPE_PREFIX = f"(?:{'|'.join(_SCALAR_TYPE_NAMES)})"


def _compile_operation_regexes(keys: str) -> tuple[re.Pattern[str], ...]:
    """Скомпилировать паттерны поиска пар (ключ, значение) для заданного набора ключей."""
    return (
        # JSON (в т.ч. экранированный внутри JSON-строки: ``\"Operuid\":\"1234\"``).
        # ``(?<!\\)`` исключает квадратичный откат на длинных цепочках обратных слешей.
        re.compile(
            rf"(?<!\\)(?P<esc>\\{{0,4}})\"(?P<key>{keys})(?P=esc)\"\s*:\s*"
            rf"(?P=esc)\"(?P<value>{_CORRELATION_VALUE_PATTERN})(?P=esc)\"",
            re.IGNORECASE,
        ),
        # Число без кавычек в JSON (``"operUID": 239482348`` и ``\"operUID\": 239482348``).
        re.compile(
            rf"(?<!\\)(?P<esc>\\{{0,4}})\"(?P<key>{keys})(?P=esc)\"\s*:\s*(?P<value>\d{{4,64}})\b",
            re.IGNORECASE,
        ),
        # Типизированное значение в кавычках (``Operuid: String "1234"``, ``Operuid: String(\"1234\")``).
        re.compile(
            rf"\b(?P<key>{keys})\b[ \t]*[=:][ \t]*{_SCALAR_TYPE_PREFIX}"
            rf"(?:[ \t]*\([ \t]*|[ \t]+(?:[=:][ \t]*)?)"
            rf"(?P<esc>\\{{0,4}})(?P<q>[\"'])(?P<value>{_CORRELATION_VALUE_PATTERN})(?P=esc)(?P=q)",
            re.IGNORECASE,
        ),
        # Типизированное значение в скобках без кавычек (``Operuid: String(op-1)``).
        re.compile(
            rf"\b(?P<key>{keys})\b[ \t]*[=:][ \t]*{_SCALAR_TYPE_PREFIX}"
            rf"[ \t]*\([ \t]*(?P<value>{_CORRELATION_VALUE_PATTERN})[ \t]*\)",
            re.IGNORECASE,
        ),
        # Типизированное значение без кавычек с цифрой (``Operuid: Long 123456``),
        # чтобы обычные фразы вроде ``Operuid: String required`` не ловились как id.
        re.compile(
            rf"\b(?P<key>{keys})\b[ \t]*[=:][ \t]*{_SCALAR_TYPE_PREFIX}"
            rf"[ \t]+(?:[=:][ \t]*)?(?=[A-Za-z0-9\-_.]*\d)"
            rf"(?P<value>{_CORRELATION_VALUE_PATTERN})(?![A-Za-z0-9\-_.]|[ \t]*[=:])",
            re.IGNORECASE,
        ),
        # Обычное key=value / key: value (в т.ч. в одинарных/двойных кавычках и MDC).
        re.compile(
            rf"\b(?P<key>{keys})\b\s*[=:]\s*[\"']?(?P<value>{_CORRELATION_VALUE_PATTERN})",
            re.IGNORECASE,
        ),
        # XML (в т.ч. с префиксом и атрибутами: ``<ns:rqUID xmlns:ns="...">1234</ns:rqUID>``).
        re.compile(
            rf"<(?P<ns>(?:[\w-]+:)?)(?P<key>{keys})(?:\s+[^<>]{{1,200}})?>"
            rf"(?P<value>{_CORRELATION_VALUE_PATTERN})"
            rf"</(?P=ns)(?P=key)>",
            re.IGNORECASE,
        ),
    )


_DEFAULT_OPERATION_REGEXES = _compile_operation_regexes(_KEY_ALTERNATION)
# Для extract_correlation_pairs_from_text: все текстовые форматы без голых JSON-чисел.
_TEXT_CORRELATION_REGEXES = (
    _DEFAULT_OPERATION_REGEXES[0],
    _DEFAULT_OPERATION_REGEXES[2],
    _DEFAULT_OPERATION_REGEXES[3],
    _DEFAULT_OPERATION_REGEXES[4],
    _DEFAULT_OPERATION_REGEXES[5],
    _DEFAULT_OPERATION_REGEXES[6],
)


def _is_placeholder_value(value: str) -> bool:
    return value.strip().lower() in _PLACEHOLDER_VALUES


def extract_correlation_pairs_from_text(text: str) -> dict[str, str]:
    """Извлечь correlation ID пары из произвольного текста.

    Применяет JSON (в т.ч. экранированный), типизированные KV, обычные KV и XML regex-ы.
    Ключи возвращаются как в исходном тексте; нормализация display-вида выполняется в
    ``format_correlation_pairs``. Первое встретившееся значение для ключа выигрывает.
    """
    if not text:
        return {}

    matches: list[tuple[int, int, str, str]] = []
    for order, regex in enumerate(_TEXT_CORRELATION_REGEXES):
        for match in regex.finditer(text):
            matches.append(
                (
                    match.start(),
                    order,
                    match.group("key"),
                    match.group("value"),
                )
            )

    pairs: dict[str, str] = {}
    seen_keys: set[str] = set()
    for _start, _order, raw_key, raw_value in sorted(matches):
        key_lower = raw_key.lower()
        if key_lower in seen_keys:
            continue
        value = raw_value.strip()
        if not value or _is_placeholder_value(value):
            continue
        pairs[raw_key] = value
        seen_keys.add(key_lower)
    return pairs


@functools.lru_cache(maxsize=8)
def _operation_regexes(
    extra_keys: tuple[str, ...],
) -> tuple[dict[str, str], tuple[re.Pattern[str], ...]]:
    """Ключи показа и регекспы id операции: реестр и ключи проекта (``ALLURE_OPERATION_ID_KEYS``)."""
    if not extra_keys:
        return _CANONICAL_CORRELATION_KEYS, _DEFAULT_OPERATION_REGEXES
    display = dict(_CANONICAL_CORRELATION_KEYS)
    for key in extra_keys:
        display.setdefault(key.lower(), key)
    keys = "|".join(re.escape(key) for key in display)
    return display, _compile_operation_regexes(keys)


def operation_ids(text: str, extra_keys: tuple[str, ...] = ()) -> frozenset[tuple[str, str]]:
    """Все id операций в тексте: пары (каноничный ключ, значение), без плейсхолдеров.

    В отличие от :func:`extract_correlation_pairs_from_text` берёт **все** значения
    каждого ключа: в общем логе сервиса их много, и по ним блок лога сверяется с
    операцией теста (:func:`operation_values`). ``extra_keys`` — ключи проекта к реестру
    (``businessId``), показываются как написаны.
    """
    if not text:
        return frozenset()
    display, regexes = _operation_regexes(extra_keys)
    found: set[tuple[str, str]] = set()
    for regex in regexes:
        for match in regex.finditer(text):
            value = match.group("value").strip()
            if not value or _is_placeholder_value(value):
                continue
            key = display.get(match.group("key").lower(), match.group("key"))
            found.add((key, value))
    return frozenset(found)


def operation_values(pairs: frozenset[tuple[str, str]] | set[tuple[str, str]]) -> frozenset[str]:
    """Значения id для сверки: регистр не важен, ключ — нет (один id в разных полях)."""
    return frozenset(value.lower() for _key, value in pairs)


# Пороги для fallback-поиска значения id без имени ключа в тексте события лога.
# Короткие числа (1234, 8080, 20261014), даты/время и слова без цифр не ищутся без ключа,
# чтобы не цеплять чужие порты, годы, таймауты, timestamps, суммы и обычные слова.
_MIN_ALNUM_VALUE_LEN = 8
_MIN_DIGIT_VALUE_LEN = 10
_DATE_LIKE_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}(?:[tT_.-].*)?|\d{8}[tT]\d{2,6}(?:[.-]\d+)?)$"
)


def is_specific_operation_value(value: str) -> bool:
    """Достаточно ли уникально значение id, чтобы искать его в логе без имени ключа."""
    if not value or set(value) <= {"0", "-", "_", "."}:
        return False
    if _DATE_LIKE_RE.match(value):
        return False
    digits = sum(ch.isdigit() for ch in value)
    if digits == 0:
        return False
    if any(ch.isalpha() for ch in value):
        return len(value) >= _MIN_ALNUM_VALUE_LEN
    return digits >= _MIN_DIGIT_VALUE_LEN and "." not in value


@functools.lru_cache(maxsize=64)
def _value_fallback_regex(ids: frozenset[str]) -> re.Pattern[str] | None:
    specific = sorted(
        (value for value in ids if is_specific_operation_value(value)),
        key=len,
        reverse=True,
    )
    if not specific:
        return None
    alt = "|".join(re.escape(value) for value in specific)
    return re.compile(
        rf"(?<![A-Za-z0-9_.-])(?:{alt})(?![A-Za-z0-9_-]|\.[A-Za-z0-9])",
        re.IGNORECASE,
    )


def contains_operation_value(text: str, ids: frozenset[str]) -> bool:
    """В тексте встречается хотя бы одно достаточно уникальное значение из ``ids``
    по границам токена — независимо от имени ключа в логе."""
    if not text or not ids:
        return False
    regex = _value_fallback_regex(ids)
    return regex is not None and regex.search(text) is not None


def format_operation_ids(pairs: frozenset[tuple[str, str]] | set[tuple[str, str]]) -> str | None:
    """Строка ``operUID=a, operUID=b, rqUID=c`` — все id операции теста для показа."""
    if not pairs:
        return None
    ordered = sorted(pairs, key=lambda pair: (
        _CORRELATION_KEY_PRIORITY.get(pair[0].lower(), 100), pair[0].lower(), pair[1]))
    return ", ".join(f"{key}={value}" for key, value in ordered)


def extract_correlation_pairs_from_json(
    obj: Any,
    *,
    max_depth: int = 10,
) -> dict[str, str]:
    """Рекурсивно собрать correlation ID пары из JSON-like объекта.

    Обходит dict/list до ``max_depth`` включительно. Учитываются только scalar
    values ``str``/``int``; значения обрезаются до 64 символов. Ключи
    возвращаются как в исходном объекте.
    """
    pairs: dict[str, str] = {}
    seen_keys: set[str] = set()

    def visit(value: Any, depth: int) -> None:
        if depth > max_depth:
            return
        if isinstance(value, dict):
            for raw_key, raw_value in value.items():
                key = str(raw_key)
                key_lower = key.lower()
                if (
                    key_lower in _CORRELATION_KEYS_LOWER
                    and isinstance(raw_value, (str, int))
                ):
                    normalized_value = str(raw_value).strip()
                    if (
                        normalized_value
                        and not _is_placeholder_value(normalized_value)
                        and key_lower not in seen_keys
                    ):
                        pairs[key] = normalized_value[:64]
                        seen_keys.add(key_lower)
                    continue
                visit(raw_value, depth + 1)
        elif isinstance(value, list):
            for item in value:
                visit(item, depth + 1)

    visit(obj, 0)
    return pairs


def format_correlation_pairs(pairs: Mapping[str, str]) -> str | None:
    """Сформировать каноничную строку ``key=value, ...`` для correlation IDs."""
    normalized: dict[str, str] = {}
    for raw_key, raw_value in pairs.items():
        key = str(raw_key).strip()
        value = str(raw_value).strip()
        if not key or not value:
            continue
        display_key = _CANONICAL_CORRELATION_KEYS.get(key.lower(), key)
        normalized.setdefault(display_key, value)

    if not normalized:
        return None

    ordered_keys = sorted(
        normalized,
        key=lambda key: (_CORRELATION_KEY_PRIORITY.get(key.lower(), 100), key.lower()),
    )
    return ", ".join(f"{key}={normalized[key]}" for key in ordered_keys)


def parse_log_sections(
    log_snippet: str,
    *,
    include_http: bool = True,
) -> list[tuple[str, str]]:
    """Разбить log_snippet на секции [(label, content), ...].

    LogExtractionService объединяет ERROR-блоки из нескольких файлов в одну
    строку с разделителями вида ``--- [файл: name.log] ---`` или
    ``--- [HTTP: response.json] ---``. Эта функция разбивает строку обратно
    на именованные секции.

    Для HTTP-секций label возвращается как ``HTTP: <name>``, чтобы downstream
    consumers могли отобразить их отдельно от обычных лог-файлов.

    Если заголовков не найдено (например, старый формат или один файл без
    заголовка) — возвращает ``[("", log_snippet.strip())]``.
    """
    matches = list(_LOG_SECTION_RE.finditer(log_snippet))
    if not matches:
        return [("", log_snippet.strip())]

    sections: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        section_type = match.group("section_type")
        if section_type == "HTTP" and not include_http:
            continue

        name = match.group("section_name").strip()
        body_start = match.end()
        body_end = (
            matches[index + 1].start() if index + 1 < len(matches) else len(log_snippet)
        )
        body = log_snippet[body_start:body_end].strip()
        if body:
            # Секция `файл` остаётся без префикса; остальные типы
            # (HTTP, журнал, …) получают префикс ``<тип>: ``.
            label = name if section_type == "файл" else f"{section_type}: {name}"
            sections.append((label, body))
    return sections

