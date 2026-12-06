"""Pluggable обработчики содержимого вложений.

Каждый handler решает, может ли он распознать содержимое конкретного
вложения, и возвращает готовую секцию для ``log_snippet`` кластера.
Регистрация — через ``DEFAULT_ATTACHMENT_HANDLERS`` или кастомный список,
переданный в ``LogExtractionService``.

Базовое поведение (text → события-ошибки, JSON/XML/text → HTTP-сигналы)
реализовано как два встроенных handler-а, чтобы расширение новыми
типами логов не трогало core-сервис.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Protocol, runtime_checkable

import ijson

from alla_core.models.testops import AttachmentMeta
from alla_core.utils.log_events import (
    LEVELS,
    LogEvent,
    is_log_text,
    iter_events,
    json_array_lines,
    render_event_blocks,
)
from alla_core.utils.log_utils import (
    contains_operation_value,
    extract_correlation_pairs_from_json,
    format_correlation_pairs,
    operation_ids,
    operation_values,
)

logger = logging.getLogger(__name__)

_JSON_ARRAY_TEXT_START_RE = re.compile(
    r'\[\s*(?:[{\["\]]|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\s*[,\]]|true\b|false\b|null\b)'
)
_JSON_ARRAY_BYTES_START_RE = re.compile(
    rb'\[\s*(?:[{\["\]]|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\s*[,\]]|true\b|false\b|null\b)'
)


@dataclass
class AttachmentContext:
    """Окружение, в котором handler принимает решение о вложении."""

    att: AttachmentMeta
    content: bytes
    detected_type: str
    decoded_text: str | None = None
    # Значения id операции теста (``operation_values``): вложение — общий лог с id
    # операций, из него берутся только записи этой операции. ``None`` — не отбирать.
    operation_ids: frozenset[str] | None = None
    # Ключи id операции проекта (``ALLURE_OPERATION_ID_KEYS``) к реестру ``log_utils``.
    operation_keys: tuple[str, ...] = ()
    # Сообщение ошибки теста (для fallback-отбора бизнес-отказов в не-общем логе без ERROR).
    status_message: str | None = None
    # Кэш распарсенных событий и событий своей операции в рамках одного прохода по handlers.
    parsed_events: list[LogEvent] | None = None
    own_events: list[LogEvent] | None = None
    foreign_events: int = 0
    _journal_checked: bool = False
    _journal_items: list[Any] | None = None


@dataclass
class HandlerResult:
    """Результат работы handler-а для одного вложения."""

    section: str
    label: str
    correlation_hint: str | None = None
    consumed: bool = True
    # Сколько записей других операций отброшено отбором по ``operation_ids``.
    foreign: int = 0


@runtime_checkable
class AttachmentHandler(Protocol):
    name: str
    priority: int

    def handle(self, ctx: AttachmentContext) -> HandlerResult | None: ...


# ---------------------------------------------------------------------------
# StructuredErrorLogHandler
# ---------------------------------------------------------------------------

# =====================================================================
# КОНФИГУРАЦИЯ РАСПОЗНАВАНИЯ ЖУРНАЛА — РЕДАКТИРУЙТЕ ЗДЕСЬ
# =====================================================================
# Чтобы handler признал JSON-массив структурированным журналом ошибок,
# в каждой записи (точнее — в большинстве записей, см.
# ``_STRUCTURED_LOG_MATCH_RATIO``) должны присутствовать ВСЕ ключи из
# набора ниже. Сравнение регистронезависимое — указывайте ключи в
# lower-case.
#
# Чтобы добавить или убрать обязательные поля сигнатуры — отредактируйте
# этот frozenset. Больше ничего менять не нужно: алгоритм автоматически
# подхватит новый набор.
_STRUCTURED_LOG_REQUIRED_KEYS: frozenset[str] = frozenset({
    "deploymentunit",
    "tenantcode",
})

# Минимальная доля объектов массива, в которых должны присутствовать ВСЕ
# обязательные ключи, чтобы файл был признан структурированным журналом.
_STRUCTURED_LOG_MATCH_RATIO = 0.6
# =====================================================================

# Максимальная глубина обхода JSON при поиске вложенного массива-журнала.
_STRUCTURED_LOG_SEARCH_MAX_DEPTH = 10


def _starts_like_json(content: bytes, decoded_text: str | None) -> bool:
    """Быстрая проверка: начинается ли тело как JSON-объект или JSON-массив."""
    if decoded_text is not None:
        head = decoded_text[:200].lstrip()
        if head.startswith("{"):
            return True
        return bool(_JSON_ARRAY_TEXT_START_RE.match(head))
    stripped = content[:200].lstrip()
    if stripped.startswith(b"{"):
        return True
    return bool(_JSON_ARRAY_BYTES_START_RE.match(stripped))


def _parse_any_json(content: bytes, decoded_text: str | None) -> Any:
    """Распарсить тело как любой JSON (dict / list / scalar). None — не JSON."""
    if not _starts_like_json(content, decoded_text):
        return None
    if decoded_text is not None:
        try:
            return json.loads(decoded_text)
        except ValueError:
            pass
    # Fallback: ijson.items с пустым префиксом отдаёт значение целиком.
    try:
        for obj in ijson.items(BytesIO(content), "", multiple_values=True):
            return obj
    except Exception:
        return None
    return None


def _get_journal_array(ctx: AttachmentContext) -> list[Any] | None:
    """Найти массив структурированного журнала с кэшированием на ``ctx``."""
    if ctx._journal_checked:
        return ctx._journal_items
    ctx._journal_checked = True
    if ctx.detected_type != "json" and not _starts_like_json(ctx.content, ctx.decoded_text):
        ctx._journal_items = None
        return None
    ctx._journal_items = _find_journal_array(ctx.content, ctx.decoded_text)
    return ctx._journal_items


def _iter_candidate_arrays(obj: Any, depth: int = 0) -> Iterator[list[Any]]:
    """Обойти JSON и вернуть все list-узлы (включая корневой).

    Используется для поиска массива-журнала, который может лежать как на
    верхнем уровне, так и быть вложенным внутрь произвольных объектов
    (например ``{"data": [...]}`` или ``{"response": {"items": [...]}}``).
    """
    if depth > _STRUCTURED_LOG_SEARCH_MAX_DEPTH:
        return
    if isinstance(obj, list):
        yield obj
        for item in obj:
            yield from _iter_candidate_arrays(item, depth + 1)
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _iter_candidate_arrays(value, depth + 1)


def _find_journal_array(content: bytes, decoded_text: str | None) -> list[Any] | None:
    """Найти первый JSON-массив (на любой глубине), похожий на журнал."""
    parsed = _parse_any_json(content, decoded_text)
    if parsed is None:
        return None
    for candidate in _iter_candidate_arrays(parsed):
        if _looks_like_structured_log(candidate):
            return candidate
    return None


def _looks_like_structured_log(items: list[Any]) -> bool:
    """Эвристика: похож ли список на журнал структурированных лог-записей.

    Объект считается лог-записью, если содержит **все** ключи из
    ``_STRUCTURED_LOG_REQUIRED_KEYS``. Файл признаётся журналом, если
    таких объектов хотя бы ``_STRUCTURED_LOG_MATCH_RATIO`` от общего числа.
    """
    if not items:
        return False
    if not _STRUCTURED_LOG_REQUIRED_KEYS:
        # Пустая сигнатура запретит детект — на всякий случай.
        return False

    matched = 0
    for entry in items:
        if not isinstance(entry, dict):
            continue
        keys_lower = {str(k).lower() for k in entry}
        if keys_lower.issuperset(_STRUCTURED_LOG_REQUIRED_KEYS):
            matched += 1

    return matched / len(items) >= _STRUCTURED_LOG_MATCH_RATIO


def _extract_structured_correlation(items: list[Any]) -> str | None:
    """Найти первый объект с correlation-полями (любой вложенности).

    Соответствует поведению `_scan_json_for_http_signals` в общем сканере:
    correlation IDs ищутся рекурсивно во всех вложенных dict/list.
    """
    for entry in items:
        if not isinstance(entry, dict):
            continue
        pairs = extract_correlation_pairs_from_json(entry)
        formatted = format_correlation_pairs(pairs)
        if formatted is not None:
            return formatted
    return None


@dataclass
class StructuredErrorLogHandler:
    """Распознаёт JSON-массив структурированных лог-записей."""

    name: str = "structured-error-log"
    priority: int = 10
    label: str = "журнал"

    def handle(self, ctx: AttachmentContext) -> HandlerResult | None:
        if ctx.detected_type not in {"json", "text"}:
            return None

        items = _get_journal_array(ctx)
        if items is None:
            return None
        foreign = 0
        if ctx.operation_ids is not None:
            own = [entry for entry in items
                   if belongs_to_operation(_entry_text(entry), ctx.operation_ids, ctx.operation_keys)]
            foreign = len(items) - len(own)
            if not own:
                # Журнал разобран, но своих записей нет: другие handler-ы не должны
                # читать его целиком.
                return HandlerResult(section="", label=self.label, consumed=True, foreign=foreign)
            items = own

        # Содержимое отдаём как pretty-printed JSON: структура и порядок полей
        # сохраняются как в исходном файле, читать и парсить (в т.ч. LLM)
        # такой формат проще, чем плоские key/value.
        try:
            section = json.dumps(items, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            # Фолбэк на исходный текст, если в JSON попал не-сериализуемый объект.
            section = ctx.decoded_text or ""
        if not section.strip():
            return None

        correlation_hint = _extract_structured_correlation(items)
        return HandlerResult(
            section=section,
            label=self.label,
            correlation_hint=correlation_hint,
            consumed=True,
            foreign=foreign,
        )


# ---------------------------------------------------------------------------
# ErrorBlocksHandler — обёртка над error_events для text и json
# ---------------------------------------------------------------------------


_WARN_LEVELS = frozenset({"WARN", "WARNING"})
_PRE_ERROR_WARN_CONTEXT = 3
_FAILURE_WARN_RE = re.compile(
    r"\b(?:timed?\s*out|timeout|rejected|declined|denied|blocked|refused"
    r"|unauthorized|forbidden)\b",
    re.IGNORECASE,
)
_TRANSIENT_WARN_RE = re.compile(
    r"\b(?:retrying|will\s+retry|retry\s+request|backing\s+off)\b",
    re.IGNORECASE,
)
_FALLBACK_ACTUAL_RE = re.compile(
    r"(?:but\s+was|но\s+было)\s*:?\s*(?:<([^>]+)>|\[([^\]]+)\]|\"([^\"]+)\")"
    r"|\bexpected\s*:[^\n]*?\bactual\s*:\s*(?:<([^>]+)>|\[([^\]]+)\]|\"([^\"]+)\")"
    r"|\bexpected\s+(?:'([^'\n]+)'|\"([^\"\n]+)\")\s+to\s+(?:(?:strictly|deeply)\s+)?(?:be|equal)\b"
    r"|\bexpected\s*:[^\n]*?(?:\n+\s*|[,;]\s+)received\s*:\s*(.+?)\s*(?:\n|$)"
    r"|(?:^|\n)\s*(?:actual|фактическое)\s*:\s*(.+?)\s*(?:\n|$)",
    re.IGNORECASE,
)
_GENERIC_ACTUAL_WORDS = frozenset({
    "true", "false", "null", "none", "undefined", "empty", "zero",
})
_STATUS_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{3,31}$")
_THREAD_BRACKET_RE = re.compile(r"\[([^\[\]=\n]{2,80})\]")
_THREAD_NAME_HINT_RE = re.compile(r"(?:thread|worker|exec|pool|task|nio|grpc|kafka|http|reactor)", re.IGNORECASE)
# Только явные поля id/корреляции (отдельные id/uid/trace/corr, snake_case *_id и camelCase *Id/*Uid),
# без ложного срабатывания на обычные слова вроде «invalid:», «valid=false», «paid=true».
_ANY_ID_FIELD_RE = re.compile(
    r"(?:"
    r"\b(?:[a-zA-Z0-9_]*_(?:u?id|trace|corr)|(?:u?id|trace|corr))\b"
    r"|\b[a-z][a-z0-9]*(?:UID|Uid|ID|Id|Trace|Corr)\b"
    r")\s*[:=]"
)


def _event_thread_token(event: LogEvent) -> str | None:
    """Конкретное имя потока из первой строки записи (``[http-nio-8080-exec-7]``, ``[exec-1]``…).

    Требует цифру и поток-подсказку, исключая общие имена логгеров вроде ``[worker]``/``[gw]``,
    уровни логирования и MDC (содержит ``=``). Используется только для спасения без-MDC
    ``ERROR``, идущего сразу за своей записью в том же потоке.
    """
    if not event.lines:
        return None
    head = event.lines[0][:240]
    for match in _THREAD_BRACKET_RE.finditer(head):
        token = match.group(1).strip()
        if not token or token.upper() in LEVELS or " " in token:
            continue
        if any(ch.isdigit() for ch in token) and _THREAD_NAME_HINT_RE.search(token):
            return token
    return None


def _get_parsed_events(ctx: AttachmentContext) -> list[LogEvent]:
    """События лога с кэшированием на ``ctx`` в рамках одного прохода."""
    if ctx.parsed_events is None:
        log_text = _log_text(ctx.decoded_text or "")
        ctx.parsed_events = list(iter_events(log_text))
    return ctx.parsed_events


def _get_own_events(ctx: AttachmentContext) -> tuple[list[LogEvent], int]:
    """События своей операции и число чужих (кэшируются на ``ctx``).

    Если за записью своей операции в том же потоке в пределах 2 событий идёт ``ERROR``/стек
    без MDC и без чужих id операций — он тоже включается в события своей операции.
    """
    if ctx.own_events is None:
        ids = ctx.operation_ids or frozenset()
        own: list[LogEvent] = []
        foreign = 0
        last_own_thread: str | None = None
        since_own = 0
        for event in _get_parsed_events(ctx):
            if not event.text.strip():
                continue
            if belongs_to_operation(event.text, ids, ctx.operation_keys):
                own.append(event)
                last_own_thread = _event_thread_token(event)
                since_own = 0
            else:
                ev_thread = _event_thread_token(event)
                if (
                    event.reports_error
                    and last_own_thread is not None
                    and since_own < 2
                    and ev_thread == last_own_thread
                    and not operation_ids(event.text, ctx.operation_keys)
                    and not _ANY_ID_FIELD_RE.search(event.text)
                ):
                    own.append(event)
                    since_own += 1
                    continue
                if ev_thread is not None and ev_thread == last_own_thread:
                    if operation_ids(event.text, ctx.operation_keys) or _ANY_ID_FIELD_RE.search(event.text):
                        last_own_thread = None
                    else:
                        since_own += 1
                foreign += 1
        ctx.own_events = own
        ctx.foreign_events = foreign
    return ctx.own_events, ctx.foreign_events


def _assertion_actual_word(status_message: str | None) -> str | None:
    """Значимое слово-статус из actual-части assertion (``DECLINED``, ``REJECTED``…)."""
    if not status_message:
        return None
    match = _FALLBACK_ACTUAL_RE.search(status_message)
    if match is None:
        return None
    raw = next((group for group in match.groups() if group is not None), None)
    if not raw:
        return None
    word = raw.strip().strip("\"'")
    if not _STATUS_WORD_RE.fullmatch(word) or word.lower() in _GENERIC_ACTUAL_WORDS:
        return None
    return word


def _fallback_failure_events(
    parsed: list[LogEvent],
    status_message: str | None,
) -> list[LogEvent]:
    """Fallback для не-общего лога без ``ERROR``: ``WARN`` с явным отказом/таймаутом
    или записи, содержащие фактический статус-отказ из assertion теста (например ``DECLINED``).

    Обычный лог без признаков отказа (``INFO Request received``, ``WARN Slow query``)
    по-прежнему возвращает пустой список.
    """
    actual_word = _assertion_actual_word(status_message)
    actual_re = (
        re.compile(rf"(?<!\b0\s)(?<!\bno\s)\b{re.escape(actual_word)}\b", re.IGNORECASE)
        if actual_word is not None
        else None
    )
    selected: list[LogEvent] = []
    for event in parsed:
        if event.kind != "level":
            continue
        text = event.text
        level = (event.level or "").upper()
        if (
            level in _WARN_LEVELS
            and _FAILURE_WARN_RE.search(text)
            and not _TRANSIENT_WARN_RE.search(text)
        ):
            selected.append(event)
        elif actual_re is not None and actual_re.search(text):
            selected.append(event)
    return selected


def _error_events_with_warn_context(
    parsed: list[LogEvent],
    *,
    status_message: str | None = None,
) -> list[LogEvent]:
    """События-ошибки плюс до ``_PRE_ERROR_WARN_CONTEXT`` предшествующих ``WARN`` перед ошибкой.

    Если в логе нет ни одного ``reports_error``, пробует :func:`_fallback_failure_events`
    (``WARN`` с отказом/таймаутом и записи с фактическим статусом из assertion).
    """
    error_indices = [idx for idx, event in enumerate(parsed) if event.reports_error]
    if not error_indices:
        return _fallback_failure_events(parsed, status_message)
    keep: set[int] = set(error_indices)
    for idx in error_indices:
        warn_added = 0
        for prev in range(idx - 1, max(-1, idx - _PRE_ERROR_WARN_CONTEXT - 2), -1):
            candidate = parsed[prev]
            if candidate.reports_error:
                break
            if candidate.kind == "level" and (candidate.level or "").upper() in _WARN_LEVELS:
                keep.add(prev)
                warn_added += 1
                if warn_added >= _PRE_ERROR_WARN_CONTEXT:
                    break
    return [parsed[idx] for idx in sorted(keep)]


@dataclass
class ErrorBlocksHandler:
    """Извлекает события из текстовых вложений, JSON-логов строками и массивом.

    Из обычного лога (без id операций) берутся события-ошибки (:func:`error_events`) и
    ближайшие предшествующие ``WARN`` перед ними (если ошибки есть).
    Из общего лога сервиса (``ctx.operation_ids is not None``) берутся записи операции теста
    любого уровня (только по своим id; при переполнении лимита :mod:`alla_core.utils.log_focus`
    держит приоритет ошибок). Каждый блок начинается пометкой строк источника
    (``[строки 120–134]``), точные повторы свёрнуты в первое вхождение
    (:func:`render_event_blocks`).
    """

    name: str = "error-blocks"
    priority: int = 50
    label: str = "файл"

    def handle(self, ctx: AttachmentContext) -> HandlerResult | None:
        # NDJSON-лог (zap, logstash-logback-encoder…) начинается с «{» и определяется как json.
        if ctx.detected_type not in ("text", "json"):
            return None
        if ctx.decoded_text is None:
            return None
        foreign = 0
        if ctx.operation_ids is not None:
            events, foreign = _get_own_events(ctx)
        else:
            events = _error_events_with_warn_context(
                _get_parsed_events(ctx),
                status_message=ctx.status_message,
            )
        blocks = render_event_blocks(events)
        if not blocks.strip():
            if foreign:
                return HandlerResult(section="", label=self.label, consumed=False, foreign=foreign)
            return None
        return HandlerResult(
            section=blocks,
            label=self.label,
            correlation_hint=None,
            consumed=False,
            foreign=foreign,
        )


# ---------------------------------------------------------------------------
# HttpSignalsHandler — обёртка над _extract_http_artifacts
# ---------------------------------------------------------------------------


@dataclass
class HttpSignalsHandler:
    """Извлекает HTTP-сигналы (correlation/status/error) из любого текстового вложения."""

    name: str = "http-signals"
    priority: int = 60
    label: str = "HTTP"

    def handle(self, ctx: AttachmentContext) -> HandlerResult | None:
        if ctx.detected_type == "binary":
            return None
        from alla_core.services.log_extraction_service import _extract_http_artifacts

        if ctx.operation_ids is not None:
            # Общий лог: HTTP-сигналы только из записей своей операции (любого уровня),
            # иначе «Корреляция» и поля ошибки пришли бы из чужого запроса.
            own_events, _ = _get_own_events(ctx)
            text = "\n".join(event.text for event in own_events)
            http_info, correlation_hint = _extract_http_artifacts(
                text.encode("utf-8"), "text", text=text)
        else:
            http_info, correlation_hint = _extract_http_artifacts(
                ctx.content,
                ctx.detected_type,
                text=ctx.decoded_text,
            )
        if not http_info.strip():
            # Корреляция могла остаться даже если HTTP-секция пустая —
            # сервис её подхватит из correlation_hint всё равно.
            if correlation_hint is None:
                return None
            return HandlerResult(
                section="",
                label=self.label,
                correlation_hint=correlation_hint,
                consumed=False,
            )
        return HandlerResult(
            section=http_info,
            label=self.label,
            correlation_hint=correlation_hint,
            consumed=False,
        )


# ---------------------------------------------------------------------------
# Операция теста
# ---------------------------------------------------------------------------


def belongs_to_operation(text: str, ids: frozenset[str], keys: tuple[str, ...] = ()) -> bool:
    """Запись лога — операции теста: совпало значение по ключу (реестр + ``keys``) или
    достаточно уникальное значение id встретилось по границам токена в произвольном формате."""
    if not ids or not text:
        return False
    text_lower = text.lower()
    if not any(value in text_lower for value in ids):
        return False
    if operation_values(operation_ids(text, keys)) & ids:
        return True
    return contains_operation_value(text, ids)


def _entry_text(entry: Any) -> str:
    try:
        return json.dumps(entry, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(entry)


def log_operation_ids(ctx: AttachmentContext) -> frozenset[tuple[str, str]] | None:
    """id операций в логе-вложении; ``None`` — вложение не лог (запрос, ответ, документ).

    Лог — журнал структурированных записей или текст, где распознаётся хоть одна запись
    (:func:`is_log_text`; журнал JSON-массивом — по записям, :func:`_log_text`). Пустое множество — лог без id операций: сверить его не с чем,
    он остаётся как есть.
    """
    if ctx.detected_type == "binary" or ctx.decoded_text is None:
        return None
    if ctx.detected_type == "json" or _starts_like_json(ctx.content, ctx.decoded_text):
        items = _get_journal_array(ctx)
        if items is not None:
            return operation_ids(ctx.decoded_text, ctx.operation_keys)
    if not is_log_text(_log_text(ctx.decoded_text)):
        return None
    return operation_ids(ctx.decoded_text, ctx.operation_keys)


def _log_text(text: str) -> str:
    """Текст для разбора на события: журнал массивом (ошибки страницы браузера, выгрузка
    записей) — записи строками (:func:`json_array_lines`), иначе как есть. Один вид и для
    событий-ошибок, и для решения «лог ли это» (отбор по операции): иначе массив с id
    чужих операций отдавал бы их ошибки без отбора (ревью Codex)."""
    return json_array_lines(text) or text


# ---------------------------------------------------------------------------
# Реестр по умолчанию
# ---------------------------------------------------------------------------


def default_handlers() -> list[AttachmentHandler]:
    """Default-список обработчиков, упорядоченный по priority."""
    handlers: list[AttachmentHandler] = [
        StructuredErrorLogHandler(),
        ErrorBlocksHandler(),
        HttpSignalsHandler(),
    ]
    handlers.sort(key=lambda h: h.priority)
    return handlers
