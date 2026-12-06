"""Сервис кластеризации похожих ошибок тестов по корневой причине.

Алгоритм: message-first подход.
1. Для каждого падения строятся четыре канала текста:
   - message-document: status_message + category
   - trace-document: status_trace (с компактацией длинных трасс)
   - log-document: log_snippet (лог приложения, если прикреплён к тесту)
   - step-document: failed_step_path (хлебные крошки до упавшего шага)
2. Минимальная нормализация: замена волатильных данных (UUID, timestamps,
   длинные числа, IP) плейсхолдерами.
3. TF-IDF + cosine similarity по каждому каналу отдельно.
4. Gates (применяются в этом порядке, до взвешенного объединения):
   - assertion-actual gate: разные «but was» в assertion → не сливать.
   - step-path hard gate: если у обоих есть непустой step path и step
     similarity < `step_path_strict_threshold`, пара принудительно не
     сливается. Применяется ДО message/log, поэтому log override его не
     обходит. Лишнее дробление закрывает шаг `relate` скилла: после
     разбора модель объединяет проблемы с одной причиной.
   - log gate: у обоих в логе (секции «файл») есть ошибки, общей ошибки нет
     (ни одинакового блока, ни корневого класса исключения, ни кода) и TF-IDF
     похожесть (без кадров, времени, ID, потоков и цифр) ниже
     `log_split_threshold` — пара не сливается. Одинаковый симптом с разными
     ошибками сервиса (пул БД и NPE за одним 500) — разные проблемы.
5. Итоговая similarity для пары:
   - если message есть у обоих и message similarity ниже порога:
     * если у обоих есть лог и log similarity ≥ порога — log override:
       лог становится доминирующим каналом (0.6 log + 0.2 msg + 0.2 trace)
     * иначе пара не может быть склеена (message gate)
   - gate по ресурсам: хосты сетевой ошибки или локаторы UI одного вида у двух
     сообщений не пересекаются (`message_resources`) — сообщения считаются
     разными, как ниже порога; log override при этом работает
   - иначе взвешенная комбинация message/trace/log
   - если message у одного/обоих пустой, fallback на trace (+log)
   - если лога нет у одного/обоих тестов, его вес перераспределяется на message
   - мягкий step-path штраф работает только для пар выше strict threshold
     (или при отключённом gate) и даёт незначительную поправку.
6. Агломеративная кластеризация (complete linkage) по итоговой distance.
7. Счётчики gates (``ClusteringReport.gates``): сколько пар решил каждый gate и сколько
   пар gate по логу не разделил из-за общей ошибки — только числа, для эталона команды.
8. Близкие пары кластеров (``ClusteringReport.near_pairs``): кластеры с почти одинаковым
   текстом ошибки и правило, которое их развело. Кластеры не меняет.
"""

import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np
from scipy import sparse
from scipy.cluster.hierarchy import fcluster, linkage
from sklearn.feature_extraction.text import CountVectorizer
from sklearn.preprocessing import normalize

from alla_core.models.clustering import (
    NEAR_REASONS,
    ClusterExample,
    ClusteringGateStats,
    ClusteringReport,
    ClusterSignature,
    FailureCluster,
    NearPair,
)
from alla_core.models.testops import FailedTestSummary
from alla_core.utils.log_events import (
    ERROR_LEVELS,
    error_field_codes,
    has_error_fields,
    iter_events,
    strip_source_marks,
)
from alla_core.utils.log_focus import (
    error_tokens,
    split_source_mark,
    strip_log_selection_metadata,
)
from alla_core.utils.message_resources import (
    MessageResources,
    message_resources,
    without_resolved_hosts,
)
from alla_core.utils.step_paths import normalize_step_path
from alla_core.utils.text_normalization import (
    normalize_text,
    normalize_text_for_llm,
    numeric_codes,
    replace_thread_names,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ClusteringConfig:
    """Параметры алгоритма кластеризации."""

    similarity_threshold: float = 0.60

    tfidf_max_features: int = 1000
    tfidf_ngram_range: tuple[int, int] = (1, 2)
    message_similarity_weight: float = 0.85
    trace_similarity_weight: float = 0.15
    log_similarity_weight: float = 0.0
    trace_compact_head_lines: int = 30
    trace_compact_tail_lines: int = 30
    log_compact_head_lines: int = 50
    log_compact_tail_lines: int = 50

    max_label_length: int = 120
    trace_snippet_lines: int = 5

    step_path_mismatch_penalty: float = 0.45
    step_path_log_reduction: float = 0.5
    # Hard gate: пара с обоюдно непустыми step paths и step_sim ниже порога
    # принудительно не сливается (final_sim=0). Применяется до message/log
    # gates и НЕ обходится log override. Значение 0.0 фактически отключает
    # gate (sim < 0.0 невозможно), 1.0 — любое отличие шага режет пару.
    step_path_strict_threshold: float = 0.95
    # Gate по логу (_LogErrorGate): у логов пары нет общей ошибки (блока, корневого класса,
    # кода) и они похожи меньше порога — пара не сливается. 0.30 —
    # половина порога «логи одинаковые» (log override, 0.60): ниже лог разделяет, от 0.60
    # объединяет, между ними решают веса. Разные ошибки корпуса — не выше 0.16, одна ошибка
    # с шумом (потоки, строки, ID, посторонние ошибки) — от 0.46. 0.0 отключает gate.
    log_split_threshold: float = 0.30
    # Gate по ресурсам: хосты или локаторы одного вида в сообщениях не пересекаются —
    # сообщения считаются разными (message gate), но одинаковый лог их ещё склеивает
    # (log override). Выключатель ALLURE_CLUSTERING_RESOURCE_GATE.
    resource_gate: bool = True

    @property
    def distance_threshold(self) -> float:
        """Перевод similarity_threshold в distance_threshold для scipy."""
        return 1.0 - self.similarity_threshold


# ---------------------------------------------------------------------------
# Извлечение actual-значения из assertion
# ---------------------------------------------------------------------------

# Матчит actual-значение в типовых assertion-форматах:
# - JUnit/AssertJ/Hamcrest/Kotest/NUnit: "but was: <Y>", "but was: [Y]", "but was: \"Y\"",
#   "но было: <Y>"
# - inline MSTest/NUnit: "Expected:<X>. Actual:<Y>."
# - Karate: "status code was: 503, expected: 200"
# - Vitest/Chai: "expected 'X' to be 'Y'", "expected 500 to equal 200"
# - Jest: "Expected: X\nReceived: Y"
# - Rust assert_eq! / Elixir ExUnit: "left: X\nright: Y"
# - многострочный Details/RSpec/xUnit: "Actual: Y" / "Фактическое: Y"
_ASSERTION_ACTUAL_RE = re.compile(
    r"(?:but\s+was|но\s+было)\s*:?\s*"
    r"(?:<([^>]+)>|\[([^\]]+)\]|\"([^\"]+)\")"
    r"|"
    r"\bexpected\s*:[^\n]*?\bactual\s*:\s*(?:<([^>]+)>|\[([^\]]+)\]|\"([^\"]+)\")"
    r"|"
    r"\bstatus\s+code\s+was\s*:\s*([^\s,;]+)(?=\s*,\s*expected\s*:)"
    r"|"
    r"\bexpected\s+(?:'([^'\n]+)'|\"([^\"\n]+)\"|(-?\d+(?:\.\d+)?|true|false|null|undefined))"
    r"\s+to\s+(?:(?:strictly|deeply)\s+)?(?:be|equal)\b"
    r"|"
    r"\bexpected\s*:[^\n]*?(?:\n+\s*|[,;]\s+)received\s*:\s*(.+?)\s*(?:\n|$)"
    r"|"
    r"(?:^|\n)\s*left\s*:\s*(?:`([^`\n]+)`|([^\n]+?))(?=,?\s*\n\s*right\s*:)"
    r"|"
    r"(?:^|\n)\s*(?:actual|фактическое)\s*:\s*(.+?)\s*(?:\n|$)",
    re.IGNORECASE,
)


def _extract_assertion_actual(message: str) -> str | None:
    """Извлечь «actual» значение из assertion-паттерна в сообщении об ошибке.

    Возвращает строку-значение или None если паттерн не найден.
    """
    m = _ASSERTION_ACTUAL_RE.search(message)
    if m is None:
        return None
    raw = next((group for group in m.groups() if group is not None), None)
    return " ".join(raw.split()) if raw else raw


# ---------------------------------------------------------------------------
# Фильтр HTTP-секций только с корреляционными ID
# ---------------------------------------------------------------------------

_LOG_SECTION_HEADER_RE = re.compile(
    r"^---\s*\[(?P<section_type>[^\]:\s][^\]:]*?):\s(?P<section_name>.+?)\]\s*---$", re.MULTILINE
)


def _strip_correlation_only_http_sections(log_snippet: str) -> str:
    """Убрать HTTP-секции, содержащие только корреляционные ID.

    Секция считается correlation-only если:
    - заголовок начинается с ``--- [HTTP:``
    - все непустые строки тела начинаются с ``Корреляция:``

    Секции ``--- [файл: ...]`` всегда сохраняются.
    Лог без секционных заголовков возвращается как есть.
    """
    headers = list(_LOG_SECTION_HEADER_RE.finditer(log_snippet))
    if not headers:
        return log_snippet

    kept_parts: list[str] = []
    for idx, match in enumerate(headers):
        header_line = match.group(0)
        body_start = match.end()
        body_end = headers[idx + 1].start() if idx + 1 < len(headers) else len(log_snippet)
        body = log_snippet[body_start:body_end].strip()

        if "[HTTP:" in header_line:
            # Проверить: все ли непустые строки тела — Корреляция:
            body_lines = [line for line in body.splitlines() if line.strip()]
            if body_lines and all(line.strip().startswith("Корреляция:") for line in body_lines):
                continue  # только корреляция → убрать

        kept_parts.append(f"{header_line}\n{body}")

    return "\n\n".join(kept_parts)


def _build_message_document(failure: FailedTestSummary, *, for_similarity: bool = False) -> str:
    """Собрать message-документ (message + category).

    Для похожести (``for_similarity``) у сбоя DNS — без имён хостов: резолвер отказывает всем
    хостам сразу. Примеры кластера сравнивают сообщения с хостами — другой хост остаётся
    отличием.
    """
    parts: list[str] = []

    if failure.status_message:
        parts.append(without_resolved_hosts(failure.status_message) if for_similarity
                     else failure.status_message)

    if failure.category:
        parts.append(failure.category)

    raw = "\n".join(parts)
    return normalize_text(raw) if raw else ""


def _build_step_document(failure: FailedTestSummary) -> str:
    """Собрать step-документ из breadcrumb упавшего шага."""
    return normalize_step_path(failure.failed_step_path)


def _compact_trace(trace: str, head_lines: int, tail_lines: int) -> str:
    """Сжать длинный stack trace: оставить head и tail непустых строк."""
    lines = [line for line in trace.splitlines() if line.strip()]
    if not lines:
        return ""

    head = max(head_lines, 0)
    tail = max(tail_lines, 0)
    if head == 0 and tail == 0:
        return ""

    if tail == 0:
        return "\n".join(lines[:head])
    if head == 0:
        return "\n".join(lines[-tail:])
    if len(lines) <= head + tail:
        return "\n".join(lines)
    return "\n".join(lines[:head] + lines[-tail:])


def _build_trace_document(
    failure: FailedTestSummary,
    *,
    head_lines: int,
    tail_lines: int,
) -> str:
    """Собрать trace-документ из status_trace с предварительной компактацией."""
    if not failure.status_trace:
        return ""
    compacted = _compact_trace(
        failure.status_trace,
        head_lines=head_lines,
        tail_lines=tail_lines,
    )
    return normalize_text(compacted) if compacted else ""


_JOURNAL_LEVEL_KEYS = frozenset({"level", "loglevel", "severity", "lvl", "log_level"})
_JOURNAL_NUMERIC_ERROR_LEVELS = frozenset({3, 4, 5, 50, 60})
_JOURNAL_EXCEPTION_KEYS = frozenset({"exception", "stacktrace", "stack_trace", "stack", "throwable"})
_JOURNAL_OK_VALUES = frozenset({"", "null", "none", "nil", "ok", "success", "false", "0"})
_JOURNAL_ENVELOPE_KEYS = frozenset({
    "deploymentunit", "tenantcode", "timestamp", "time", "ts", "@t",
    "level", "loglevel", "log_level", "severity", "lvl", "@l",
    "thread", "threadname", "logger", "loggername", "classname",
    "rquid", "operuid", "traceid", "trace_id", "spanid", "span_id",
    "requestid", "request_id", "correlationid", "corrid", "corr", "traceparent",
})


def _iter_journal_objects(body: str) -> list[dict[str, Any]]:
    """Разобрать JSON-записи секции ``журнал`` (массив или развёрнутые объекты через пустую строку)."""
    stripped = body.strip()
    if not stripped:
        return []
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
        if isinstance(parsed, dict):
            return [parsed]
    except ValueError:
        pass
    objs: list[dict[str, Any]] = []
    for chunk in re.split(r"\n[ \t]*\n", stripped):
        chunk = chunk.strip()
        if not chunk.startswith("{"):
            continue
        try:
            item = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(item, dict):
            objs.append(item)
    return objs


def _is_journal_error_entry(entry: dict[str, Any]) -> bool:
    """Является ли запись секции ``журнал`` ошибкой (уровень, поля ошибки или исключение)."""
    raw = json.dumps(entry, ensure_ascii=False)
    if has_error_fields(raw):
        return True
    for key, val in entry.items():
        kl = str(key).lower()
        if kl in _JOURNAL_LEVEL_KEYS:
            if isinstance(val, str) and val.strip().upper() in ERROR_LEVELS:
                return True
            if isinstance(val, int) and not isinstance(val, bool) and val in _JOURNAL_NUMERIC_ERROR_LEVELS:
                return True
        elif kl in _JOURNAL_EXCEPTION_KEYS and val is not None:
            if isinstance(val, str):
                if val.strip().lower() not in _JOURNAL_OK_VALUES:
                    return True
            elif val:
                return True
    return False


def _journal_error_blocks(body: str) -> list[str]:
    """Извлечь ошибочные записи секции ``журнал`` без общих метаданных сервиса для gate."""
    blocks: list[str] = []
    for entry in _iter_journal_objects(body):
        if not _is_journal_error_entry(entry):
            continue
        payload = {k: v for k, v in entry.items() if str(k).lower() not in _JOURNAL_ENVELOPE_KEYS}
        rendered = json.dumps(payload or entry, ensure_ascii=False)
        if rendered.strip():
            blocks.append(rendered)
    return blocks


_FALLBACK_FAILURE_WARN_RE = re.compile(
    r"\b(?:timed?\s*out|timeout|rejected|declined|denied|blocked|refused"
    r"|unauthorized|forbidden)\b",
    re.IGNORECASE,
)
_FALLBACK_TRANSIENT_WARN_RE = re.compile(
    r"\b(?:retrying|will\s+retry|retry\s+request|backing\s+off)\b",
    re.IGNORECASE,
)
_FALLBACK_GENERIC_ACTUALS = frozenset({
    "true", "false", "null", "none", "undefined", "empty", "zero",
})
_FALLBACK_STATUS_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{3,31}$")


def _fallback_actual_re(status_message: str | None) -> re.Pattern[str] | None:
    if not status_message:
        return None
    raw = _extract_assertion_actual(status_message)
    if not raw:
        return None
    word = raw.strip().strip("\"'")
    if not _FALLBACK_STATUS_WORD_RE.fullmatch(word) or word.lower() in _FALLBACK_GENERIC_ACTUALS:
        return None
    return re.compile(rf"(?<!\b0\s)(?<!\bno\s)\b{re.escape(word)}\b", re.IGNORECASE)


def _file_error_text(
    body: str,
    *,
    allow_fallback: bool = False,
    status_message: str | None = None,
) -> str:
    """Оставить в теле секции ``файл`` только события-ошибки (и нераспознанный текст).

    Для общего лога ``ErrorBlocksHandler`` включает и обычные записи операции теста
    (INFO/WARN/DEBUG). В кластеризацию они не входят: одинаковые ``INFO Request
    received`` разных операций иначе держали бы вместе разные ошибки в ``_LogErrorGate``
    и давали ложный log override.

    При ``allow_fallback=True`` (только для ``_LogErrorGate`` на не-общем логе без
    ``reports_error``) сохраняются только события с явным сигналом отказа (``WARN``
    отказа/таймаута или запись с фактическим статусом из assertion).
    """
    events = list(iter_events(body))
    kept = [
        "\n".join(event.lines).strip("\n")
        for event in events
        if event.kind != "level" or event.reports_error
    ]
    result = "\n\n".join(part for part in kept if part.strip())
    if result or not allow_fallback:
        return result
    actual_re = _fallback_actual_re(status_message)
    fallback: list[str] = []
    for event in events:
        if event.kind != "level":
            continue
        text = "\n".join(event.lines).strip("\n")
        if not text:
            continue
        level = (event.level or "").upper()
        if (
            level in ("WARN", "WARNING")
            and _FALLBACK_FAILURE_WARN_RE.search(text)
            and not _FALLBACK_TRANSIENT_WARN_RE.search(text)
        ):
            fallback.append(text)
        elif actual_re is not None and actual_re.search(text):
            fallback.append(text)
    return "\n\n".join(fallback)


def _filter_file_error_sections(log_snippet: str) -> str:
    """Убрать из секций ``файл`` обычные (не-ошибочные) записи лога операции.

    Если в секции ``файл`` не осталось ошибок, секция убирается целиком — пустой
    заголовок иначе дал бы непустой документ и ложную похожесть 1.0.
    """
    headers = list(_LOG_SECTION_HEADER_RE.finditer(log_snippet))
    if not headers:
        return _file_error_text(log_snippet)

    kept_parts: list[str] = []
    for idx, match in enumerate(headers):
        header_line = match.group(0)
        body_start = match.end()
        body_end = headers[idx + 1].start() if idx + 1 < len(headers) else len(log_snippet)
        body = log_snippet[body_start:body_end].strip()
        if match.group("section_type") == "файл":
            body = _file_error_text(body)
            if not body:
                continue
        kept_parts.append(f"{header_line}\n{body}")
    return "\n\n".join(kept_parts)


_REPEAT_MARK_RE = re.compile(r"^\[строк[аи]\s[^\]]*·\s*повторялось\b[^\]]*\]\s*$")


def _repeated_block_first_lines(raw_snippet: str) -> frozenset[str]:
    """Первые строки блоков, отмеченных ``ErrorBlocksHandler`` как повторяющиеся.

    Связываем признак повтора с конкретной строкой события, а не с голой меткой времени,
    чтобы отфильтрованный фоновый блок в ту же миллисекунду не помечал чужое событие.
    """
    first_lines: set[str] = set()
    lines = raw_snippet.splitlines()
    for idx, line in enumerate(lines):
        if _REPEAT_MARK_RE.match(line):
            for nxt in lines[idx + 1:]:
                stripped = nxt.strip()
                if stripped:
                    first_lines.add(stripped)
                    break
    return frozenset(first_lines)


@dataclass(frozen=True)
class _PreparedLog:
    """Кэш разбора секций ``log_snippet``: ``_file_error_text`` вызывается один раз."""

    filtered: str
    file_error_bodies: tuple[str, ...]
    http_error_bodies: tuple[str, ...] = ()
    repeated_first_lines: frozenset[str] = frozenset()


def _prepare_log(failure: FailedTestSummary) -> _PreparedLog:
    """Отфильтровать HTTP-корреляции и обычные INFO/WARN записи секций ``файл``.

    В ``file_error_bodies`` попадают ошибки секций ``файл``, ``журнал`` (только ошибочные
    записи JSON-массива), а в ``http_error_bodies`` — ошибки секций ``HTTP`` (без строк
    ``Корреляция:``), чтобы ``_LogErrorGate`` разделял разные API/JSON-ошибки за одним
    ассертом.
    """
    if not failure.log_snippet:
        return _PreparedLog("", ())
    repeated_first_lines = _repeated_block_first_lines(failure.log_snippet)
    snippet = strip_source_marks(failure.log_snippet)
    if failure.log_selection_truncated:
        snippet = strip_log_selection_metadata(snippet)
    allow_fallback = not bool(failure.operation_logs)

    headers = list(_LOG_SECTION_HEADER_RE.finditer(snippet))
    if not headers:
        strict_body = _file_error_text(snippet)
        gate_body = strict_body or (
            _file_error_text(snippet, allow_fallback=True, status_message=failure.status_message)
            if allow_fallback
            else ""
        )
        return _PreparedLog(
            strict_body,
            (gate_body,) if gate_body else (),
            repeated_first_lines=repeated_first_lines,
        )

    kept_parts: list[str] = []
    file_error_bodies: list[str] = []
    service_log_names: set[str] = set()
    http_candidates: list[tuple[str, list[str]]] = []
    for idx, match in enumerate(headers):
        header_line = match.group(0)
        section_type = match.group("section_type")
        section_name = match.group("section_name").strip()
        body_start = match.end()
        body_end = headers[idx + 1].start() if idx + 1 < len(headers) else len(snippet)
        body = snippet[body_start:body_end].strip()

        if "[HTTP:" in header_line:
            body_lines = [line for line in body.splitlines() if line.strip()]
            if body_lines and all(line.strip().startswith("Корреляция:") for line in body_lines):
                continue
            kept_parts.append(f"{header_line}\n{body}")
            http_err_lines = [
                line for line in body_lines if not line.strip().startswith("Корреляция:")
            ]
            if http_err_lines:
                http_candidates.append((section_name, http_err_lines))
        elif section_type == "файл":
            strict_body = _file_error_text(body)
            if strict_body:
                service_log_names.add(section_name)
                file_error_bodies.append(strict_body)
                kept_parts.append(f"{header_line}\n{strict_body}")
            elif allow_fallback:
                fb_body = _file_error_text(
                    body, allow_fallback=True, status_message=failure.status_message,
                )
                if fb_body:
                    service_log_names.add(section_name)
                    file_error_bodies.append(fb_body)
        elif section_type == "журнал":
            kept_parts.append(f"{header_line}\n{body}")
            journal_blocks = _journal_error_blocks(body)
            if journal_blocks:
                service_log_names.add(section_name)
                file_error_bodies.append("\n\n".join(journal_blocks))
        else:
            kept_parts.append(f"{header_line}\n{body}")

    # HTTP-секции входят в _LogErrorGate, если это самостоятельный HTTP-ответ (не дубль
    # секции ``файл``/``журнал`` того же вложения, где HttpSignalsHandler мог зацепить
    # фоновый INFO-текст или голый статус 500, создавая ложный SHARED-блок).
    http_error_bodies: list[str] = []
    for section_name, err_lines in http_candidates:
        if section_name in service_log_names:
            continue
        if file_error_bodies and all(
            line.strip().startswith("HTTP статус:") for line in err_lines
        ):
            continue
        http_error_bodies.append("\n".join(err_lines))

    return _PreparedLog(
        "\n\n".join(kept_parts),
        tuple(file_error_bodies),
        tuple(http_error_bodies),
        repeated_first_lines=repeated_first_lines,
    )


def _build_log_document(
    failure: FailedTestSummary,
    *,
    head_lines: int,
    tail_lines: int,
    _prepared: _PreparedLog | None = None,
    strip_background: bool = False,
) -> str:
    """Собрать log-документ из log_snippet с предварительной компактацией.

    Перед компактацией убираются HTTP-секции, содержащие только
    корреляционные ID, и обычные (не-ошибочные) записи секций ``файл`` —
    они одинаковы после нормализации и создают ложную схожесть между
    несвязанными тестами. При ``strip_background=True`` из ``файл``-секций
    убираются распознанные фоновые ошибки, если в том же логе есть прикладные.
    """
    prepared = _prepared if _prepared is not None else _prepare_log(failure)
    raw = prepared.filtered
    if not raw.strip():
        return ""
    if strip_background:
        raw = _strip_background_blocks_from_text(raw, failure)
    compacted = _compact_trace(
        raw,
        head_lines=head_lines,
        tail_lines=tail_lines,
    )
    return normalize_text(compacted) if compacted else ""


def _strip_background_blocks_from_text(filtered: str, failure: FailedTestSummary) -> str:
    """Убрать фоновые инфраструктурные блоки из текста для ``log_sim``, если есть основные."""
    if not _BACKGROUND_NOISE_RE.search(filtered):
        return filtered
    test_context = "\n".join(
        part for part in (failure.status_message, failure.failed_step_path) if part
    )
    test_tokens = frozenset(error_tokens(test_context)) - _GENERIC_ACTION_TOKENS
    headers = list(_LOG_SECTION_HEADER_RE.finditer(filtered))
    if not headers:
        chunks = [c for c in re.split(r"\n[ \t]*\n", filtered) if c.strip()]
        primary = [c for c in chunks if not _is_background_noise_block(c, test_tokens)]
        return "\n\n".join(primary) if primary else filtered
    out: list[str] = []
    for idx, match in enumerate(headers):
        header_line = match.group(0)
        section_type = match.group("section_type")
        body_start = match.end()
        body_end = headers[idx + 1].start() if idx + 1 < len(headers) else len(filtered)
        body = filtered[body_start:body_end].strip()
        if section_type == "файл" and body:
            chunks = [c for c in re.split(r"\n[ \t]*\n", body) if c.strip()]
            primary = [c for c in chunks if not _is_background_noise_block(c, test_tokens)]
            if primary:
                body = "\n\n".join(primary)
        out.append(f"{header_line}\n{body}")
    return "\n\n".join(out)


# Кадры стека Java и Python: у одной ошибки различаются путём вызова, у разных — совпадают
# пакетами, поэтому в документ ошибок лога не входят.
_STACK_FRAME_RE = re.compile(r"^\s*(?:at\s+\S|\.\.\.\s+\d+\s+more\b|File \".+\", line \d+)")
# Кадр Go — пара строк: функция и под ней с отступом файл «\t/app/x.go:42 +0x1c» (у рантайма
# и ассемблерный, «runtime/asm_amd64.s:1650 +0x1»); заголовок дампа «goroutine 54
# [running]:» — тоже не ошибка. Общие кадры (net/http, обработчик сервиса, runtime.goexit в
# отдельном блоке goroutine) держали вместе разные паники.
_GO_FRAME_FILE_RE = re.compile(r"^\s+\S+\.(?:go|s):\d+(?:\s+\+0x[0-9a-f]+)?\s*$")
_GOROUTINE_RE = re.compile(r"^goroutine \d+ \[[^\]]*\]:$")
_EXCEPTION_CLASS_RE = re.compile(
    r"\b(?:[A-Za-z_$][\w$]*\.)*([A-Z][\w$]*(?:Exception|Error|Throwable))\b")
# Как token_pattern TfidfVectorizer: документ без таких слов дал бы нулевой вектор.
_TOKEN_RE = re.compile(r"(?u)\b\w\w+\b")

# Шапка нормализованной строки лога: <TS>, уровень (ERROR/FATAL/…), пакет логгера в
# [...]/dotted.Class, пул потоков (default task-#), MDC [rqUID=<ID>, operUID=<ID>].
# Снимается перед векторизацией _LogErrorGate, чтобы на коротких однострочных ошибках
# одного сервиса обёртка логгера не поднимала TF-IDF cosine выше log_split_threshold.
_LOG_LEVEL_UPPER = (
    r"(?:ERROR|FATAL|CRITICAL|SEVERE|WARN(?:ING)?|INFO|DEBUG|TRACE|ERR|CRIT|EMERG|ALERT|NOTICE)"
)
_LOG_LEVEL_BRACKETED = (
    r"(?:\[(?i:" + _LOG_LEVEL_UPPER + r")\]|<(?i:" + _LOG_LEVEL_UPPER + r")>)"
)
_LOG_TS_TOKEN = r"\[?<TS>(?:\s+(?:<TS>|[+-](?:#|\d+)|##|\d{2,4}|AM|PM|UTC|GMT))?\]?"
_LOG_HEADER_META = (
    r"(?:"
    r"\[[^\]]+\]"
    r"|\((?!.*(?i:exception|error|throwable))[^)\n]+\)"
    r"|(?!(?:\w+\.)+\w*(?:Exception|Error|Throwable)\b)(?:\w+\.)+\w+(?::(?:#|\d+))?"
    r"|--\s*:"
    r")"
)
_LOG_ENVELOPE_RE = re.compile(
    r"^(?:"
    r"\[<TS>[^\]\n]*?\b" + _LOG_LEVEL_UPPER + r"\b[^\]\n]*\]\s*"
    r"|"
    r"(?:[A-Z],\s*|\[[^\]]+\]\s+)?"
    r"(?:"
    r"(?:" + _LOG_TS_TOKEN + r"\s+)+"
    r"(?:(?:\[(?:#|\d+)\]|\[\s*<NUM>\s*\]|<NUM>|#|\d+)\s+)*"
    r"(?:(?:" + _LOG_LEVEL_BRACKETED + r"|" + _LOG_LEVEL_UPPER + r"\b)\s*"
    r"(?:(?:<NUM>|#|\d+)\s+---\s+)?)?"
    r"|"
    r"(?:" + _LOG_LEVEL_BRACKETED + r"|" + _LOG_LEVEL_UPPER + r"\b)(?::|\s+)"
    r"(?:" + _LOG_TS_TOKEN + r"\s+)*"
    r"(?:(?:<NUM>|#|\d+)\s+---\s+)?"
    r")"
    r"(?:" + _LOG_HEADER_META + r"\s*)*"
    r"(?:[-:]\s+)?"
    r")"
)


# Шапка WebLogic: ``####<ts> <Error> <SubSystem> <Machine> <Server> <Thread> <<WLS Kernel>>
# <> <TxId> <RawTime> <[severity-value: ...]> <BEA-000000> <message>``.
# Нулевой код ``BEA-000000`` — заглушка для прикладных сообщений, снимается вместе с шапкой;
# ненулевой ``BEA-NNNNNN`` сохраняется как настоящий код ошибки.
_WEBLOGIC_ENVELOPE_RE = re.compile(
    r"^####<(?:[^<>]|<[^<>]*>)*>\s+<[^>\n]+>(?:\s+<(?:[^<>]|<[^<>]*>)*>)*?\s+"
    r"(?P<bea><BEA-(?P<bea_num>\d+|#|<NUM>)>)\s+<"
)
_ALL_ZERO_CODE_RE = re.compile(r"^[a-z0-9_-]*[-_]0+$", re.IGNORECASE)
# Общие исключения рантайма: сами по себе не доказывают общую причину, если тексты блоков
# непохожи (два разных NPE за одним ассертом — ``same_assertion_two_npes``).
_GENERIC_EXCEPTION_KEYS = frozenset({
    "NullPointerException",
    "IllegalArgumentException",
    "IllegalStateException",
    "RuntimeException",
    "Exception",
    "Error",
    "Throwable",
    "TypeError",
    "ValueError",
    "KeyError",
    "AttributeError",
    "IndexError",
    "AssertionError",
    "NullReferenceException",
    "InvalidOperationException",
    "ArgumentException",
    "ArgumentNullException",
})
# Общие глаголы шагов/сообщений, которые не считаются доменным совпадением с фоновым шумом.
_GENERIC_ACTION_TOKENS = frozenset({
    "send", "request", "requests", "response", "data", "call", "check", "create",
    "open", "start", "load", "save", "read", "write", "post", "list", "update",
    "delete", "submit", "execute", "verify", "confirm", "activate", "activates",
    "client", "server", "service", "internal",
})
# Только безусловные SDK телеметрии, feature-флагов и health-проб: при наличии в том же
# логе прикладной ошибки не должны склеивать разные проблемы (но сохраняются, если это
# единственные ошибки в логе или если совпадают с доменом сообщения/шага теста).
_BACKGROUND_NOISE_RE = re.compile(
    r"OpenTelemetry\.Exporter|Otlp(?:Trace|Metric|Log)Exporter|UnleashApiClient|LaunchDarkly"
    r"|Flagsmith|SplitClient"
    r"|HealthIndicator|\bhealth[-_\s]?check\b|\b(?:liveness|readiness)\s+probe\b"
    r"|\bmetrics[\s._-](?:push|export|flush|report)\b|\bpushgw\b|\bpushgateway\b|\bstatsd\b"
    r"|\b(?:jaeger|zipkin)\b",
    re.IGNORECASE,
)
# Субсекундная метка времени в первой строке блока (ISO, Akka, Logback, WildFly, Unix ms):
# совпадение до миллисекунды в двух разных тестах, у которых свои ошибки произошли в разное
# время, указывает на одноразовую фоновую ошибку из общего окна лога.
_SUBSECOND_TS_RE = re.compile(
    r"(?:(?:\d{4}[-/.]\d{2}[-/.]\d{2}|\d{2}[/.]\d{2}[/.]\d{4})[T ])?"
    r"\d{2}:\d{2}:\d{2}[.,]\d{3,9}"
    r'|"(?:time|ts|timestamp)"\s*:\s*(\d{13})\b'
)


def _extract_block_ts(raw: str) -> str | None:
    """Субсекундная метка времени первой непустой строки блока (или ``None``)."""
    for line in raw.splitlines():
        if line.strip():
            m = _SUBSECOND_TS_RE.search(line)
            if m is None:
                return None
            return m.group(1) if m.group(1) is not None else m.group(0)
    return None


def _strip_log_envelope(text: str) -> str:
    """Снять шапку лог-записи с каждой строки блока, не обнуляя строку без токенов."""
    out: list[str] = []
    for line in text.splitlines():
        wls = _WEBLOGIC_ENVELOPE_RE.match(line)
        if wls:
            bea_num = wls.group("bea_num")
            body = line[wls.end():].strip()
            if body.endswith(">"):
                body = body[:-1].strip()
            if bea_num.strip("0") and bea_num not in ("#", "<NUM>"):
                stripped = f"{wls.group('bea')} {body}".strip()
            else:
                stripped = body
        else:
            stripped = _LOG_ENVELOPE_RE.sub("", line, count=1).strip()
        out.append(stripped if stripped and _TOKEN_RE.search(stripped) else line)
    return "\n".join(out)


def _is_background_noise_block(raw_source: str, test_tokens: frozenset[str]) -> bool:
    """Является ли блок фоновой инфраструктурной ошибкой, не связанной с сообщением/шагом теста."""
    if not _BACKGROUND_NOISE_RE.search(raw_source):
        return False
    if test_tokens:
        block_words = set(error_tokens(raw_source))
        if block_words & test_tokens:
            return False
    return True


def _file_sections(snippet: str) -> list[str]:
    """Тела секций ``--- [файл: …] ---``; лог без заголовков — одна такая секция."""
    headers = list(_LOG_SECTION_HEADER_RE.finditer(snippet))
    if not headers:
        return [snippet]
    return [
        snippet[match.end():headers[idx + 1].start() if idx + 1 < len(headers) else len(snippet)]
        for idx, match in enumerate(headers)
        if match.group("section_type") == "файл"
    ]


@dataclass(frozen=True)
class _ErrorBlock:
    """Блок события-ошибки лога в сравнимом виде.

    ``text`` — строки без кадров стека, времени, ID, имён потоков и цифр: номера строк,
    потоков и заказов — не другая ошибка. ``keys`` — корневой класс исключения (последний в
    блоке, то есть самый глубокий ``Caused by``; обёртки не считаются), коды ошибок
    (``numeric_codes`` без нулевых заглушек вроде ``BEA-000000``) и ``codes``. ``codes`` —
    коды полей ошибки ответа (``error_field_codes``: ``"errorCode":6`` — ``errorcode=6``).
    ``http_statuses`` — HTTP-статусы из секции ``HTTP`` (разделяют разные статусы, но не
    удерживают разные ошибки с одним статусом 500). ``is_http`` отмечает блоки, пришедшие
    из секции ``HTTP`` (клиентский ответ, а не серверный лог ``файл``/``журнал``).
    """

    text: str
    keys: frozenset[str]
    lines: int
    codes: frozenset[str] = frozenset()
    http_statuses: frozenset[str] = frozenset()
    is_http: bool = False
    raw_tss: frozenset[str] = field(default=frozenset(), compare=False, hash=False)
    repeated: bool = field(default=False, compare=False, hash=False)


def _is_frame(lines: list[str], index: int) -> bool:
    """Строка ``index`` — кадр стека (Java, Python, Go) или заголовок дампа goroutine."""
    line = lines[index]
    return bool(_STACK_FRAME_RE.match(line) or _GO_FRAME_FILE_RE.match(line)
                or _GOROUTINE_RE.match(line)
                or (index + 1 < len(lines) and _GO_FRAME_FILE_RE.match(lines[index + 1])))


def _make_error_block(raw: str, *, is_http: bool, repeated: bool = False) -> _ErrorBlock | None:
    raw_lines = raw.splitlines()
    lines = [line for index, line in enumerate(raw_lines)
             if line.strip() and not _is_frame(raw_lines, index)]
    source = "\n".join(lines)
    normalized = _DIGITS_RE.sub("#", normalize_text(replace_thread_names(source)))
    text = _strip_log_envelope(normalized)
    if not _TOKEN_RE.search(text):
        return None
    classes = _EXCEPTION_CLASS_RE.findall(source)
    codes = frozenset(error_field_codes(source))
    code_source = _strip_log_envelope(
        normalize_text_for_llm(replace_thread_names(source))
    )
    num_codes = frozenset(
        code for code in numeric_codes(code_source) if not _ALL_ZERO_CODE_RE.fullmatch(code)
    )
    http_statuses = (
        frozenset("http=" + (a or b) for a, b in _HTTP_STATUS_RE.findall(source))
        if is_http
        else frozenset()
    )
    keys = frozenset(classes[-1:]) | num_codes | codes
    raw_ts = None if is_http else _extract_block_ts(raw)
    raw_tss = frozenset((raw_ts,)) if raw_ts is not None else frozenset()
    return _ErrorBlock(
        text, keys, len(lines), codes, http_statuses,
        is_http=is_http, raw_tss=raw_tss, repeated=repeated,
    )


def _first_nonempty_line(raw: str) -> str:
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _log_error_blocks(
    failure: FailedTestSummary,
    *,
    head_lines: int,
    tail_lines: int,
    _prepared: _PreparedLog | None = None,
) -> tuple[_ErrorBlock, ...]:
    """Блоки ошибок лога (``файл``, ``журнал``, ``HTTP``) для gate по логу."""
    prepared = _prepared if _prepared is not None else _prepare_log(failure)
    if not prepared.file_error_bodies and not prepared.http_error_bodies:
        return ()
    test_context = "\n".join(
        part for part in (failure.status_message, failure.failed_step_path) if part
    )
    test_tokens = frozenset(error_tokens(test_context)) - _GENERIC_ACTION_TOKENS
    primary_blocks: list[_ErrorBlock] = []
    background_blocks: list[_ErrorBlock] = []
    for err_body in prepared.file_error_bodies:
        # Блоки событий разделены пустыми строками (render_event_blocks); обычные записи
        # операции (INFO/WARN/DEBUG) уже отсеяны в _prepare_log.
        for raw in re.split(r"\n[ \t]*\n", err_body):
            is_rep = _first_nonempty_line(raw) in prepared.repeated_first_lines
            block = _make_error_block(raw, is_http=False, repeated=is_rep)
            if block is None:
                continue
            if _is_background_noise_block(raw, test_tokens):
                background_blocks.append(block)
            else:
                primary_blocks.append(block)
    if not primary_blocks and not background_blocks:
        for http_body in prepared.http_error_bodies:
            block = _make_error_block(http_body, is_http=True)
            if block is not None:
                primary_blocks.append(block)
    blocks = primary_blocks if primary_blocks else background_blocks
    merged_tss: dict[_ErrorBlock, set[str]] = {}
    merged_rep: dict[_ErrorBlock, bool] = {}
    for block in blocks:
        if block in merged_tss:
            merged_rep[block] = True
        else:
            merged_rep[block] = block.repeated
        merged_tss.setdefault(block, set()).update(block.raw_tss)
    deduped = [
        replace(block, raw_tss=frozenset(tss), repeated=merged_rep[block])
        if (tss or merged_rep[block])
        else block
        for block, tss in merged_tss.items()
    ]
    return _compact_blocks(deduped, head_lines, tail_lines)


def _compact_blocks(
    blocks: list[_ErrorBlock], head_lines: int, tail_lines: int,
) -> tuple[_ErrorBlock, ...]:
    """Как ``_compact_trace``, но целыми блоками: начало и конец до заданного числа строк."""
    if sum(block.lines for block in blocks) <= head_lines + tail_lines:
        return tuple(blocks)
    kept: set[int] = set()
    for order, budget in ((range(len(blocks)), head_lines),
                          (range(len(blocks) - 1, -1, -1), tail_lines)):
        used = 0
        for index in order:
            if used >= budget:
                break
            kept.add(index)
            used += blocks[index].lines
    return tuple(blocks[index] for index in sorted(kept))


class _LogErrorGate:
    """Gate по логу: ошибки в логах двух падений явно разные.

    Пара разная, только если у логов нет ни одного общего блока ошибки, ни общего ключа
    (корневой класс, код), а TF-IDF похожесть их блоков ниже порога — или у обоих есть коды
    ошибки ответа (``errorCode``, ``faultCode``…), а общего ключа нет: одинаковый ответ с
    разным кодом — разные бизнес-ошибки, как бы ни были похожи слова. Любая общая ошибка
    держит пару вместе: общий фон (health-check, Kafka) и общая ошибка падения по паре
    неотличимы, а «фоном» по прогону оказывается и причина с несколькими симптомами —
    удаление общей ошибки дробило бы настоящую проблему. Цена: одинаковая фоновая ошибка
    в обоих логах выключает gate для пары (различает модель по примерам).
    TF-IDF — по блокам (вектор лога — сумма счётчиков его блоков, idf по логам прогона), без
    обрезки словаря: у одинаковых документов, все слова которых выпали бы из
    ``max_features``, cosine был бы 0, и gate разделил бы их.

    ``verdict`` различает и пары, которые держит общая ошибка, — для счётчиков gates
    (``ClusteringGateStats``); решение gate от этого не меняется.
    """

    # Вердикты пары: gate не применим (ошибок нет у одного из логов), логи похожи, разные
    # ошибки — разделить, держит общий ключ, есть общий блок и у обоих логов свои ошибки
    # (держит ли он пару, решает held_by_shared).
    NOT_APPLICABLE, SIMILAR, SPLIT, HELD_BY_KEY, SHARED = range(5)
    # До этого числа уникальных наборов блоков кэшируем плотную U×U таблицу вердиктов;
    # выше — считаем косинусные произведения лениво по sparse CSR без N×N матрицы.
    _DENSE_UNIQUE_LIMIT = 512

    def __init__(
        self,
        blocks: list[tuple[_ErrorBlock, ...]],
        threshold: float,
        ngram_range: tuple[int, int],
    ) -> None:
        self._threshold = threshold
        index: dict[_ErrorBlock, int] = {}
        test_block_ts: list[dict[int, set[str]]] = []
        test_block_rep: list[frozenset[int]] = []
        for test_blocks in blocks:
            ts_map: dict[int, set[str]] = {}
            rep_ids: set[int] = set()
            for block in test_blocks:
                bid = index.setdefault(block, len(index))
                if block.raw_tss:
                    ts_map.setdefault(bid, set()).update(block.raw_tss)
                if block.repeated:
                    rep_ids.add(bid)
            test_block_ts.append(ts_map)
            test_block_rep.append(frozenset(rep_ids))
        self._test_block_ts: list[dict[int, frozenset[str]]] = [
            {bid: frozenset(ts_set) for bid, ts_set in ts_map.items()}
            for ts_map in test_block_ts
        ]
        self._test_block_rep = test_block_rep
        self._block_strong_keys = [block.keys - _GENERIC_EXCEPTION_KEYS for block in index]
        self._block_generic_keys = [block.keys & _GENERIC_EXCEPTION_KEYS for block in index]
        self._sets = [frozenset(index[block] for block in test_blocks)
                      for test_blocks in blocks]
        self._block_codes = [bool(block.codes) for block in index]
        self._block_http_statuses = [block.http_statuses for block in index]
        self._block_is_http = [block.is_http for block in index]

        unique_map: dict[frozenset[int], int] = {}
        unique_sets: list[frozenset[int]] = []
        set_counts: list[int] = []
        set_ids = np.full(len(blocks), -1, dtype=np.int32)
        for pos, members in enumerate(self._sets):
            if not members:
                continue
            uid = unique_map.get(members)
            if uid is None:
                uid = len(unique_sets)
                unique_map[members] = uid
                unique_sets.append(members)
                set_counts.append(1)
            else:
                set_counts[uid] += 1
            set_ids[pos] = uid

        self._unique_sets = unique_sets
        self._unique_counts = set_counts
        self._unique_strong_keys = [
            frozenset().union(*(self._block_strong_keys[b] for b in members))
            for members in unique_sets
        ]
        self._unique_generic_keys = [
            frozenset().union(*(self._block_generic_keys[b] for b in members))
            for members in unique_sets
        ]
        self._unique_codes = [
            any(self._block_codes[b] for b in members) for members in unique_sets
        ]
        self._unique_http_statuses = [
            frozenset().union(*(self._block_http_statuses[b] for b in members))
            for members in unique_sets
        ]
        self._unique_has_service = [
            any(not self._block_is_http[b] for b in members) for members in unique_sets
        ]
        self._unique_has_http = [
            any(self._block_is_http[b] for b in members) for members in unique_sets
        ]
        self._set_ids = set_ids
        self._weighted: sparse.csr_matrix | None = None
        self._block_vectors: sparse.csr_matrix | None = None
        self._unique_sim: np.ndarray | None = None
        self._unique_vectors: sparse.csr_matrix | None = None
        self._verdict_table: np.ndarray | None = None
        self._verdict_cache: dict[tuple[int, int], int] = {}
        self._rem_split_cache: dict[tuple[int, int], bool] = {}
        self._active = False
        self.has_blocks = np.zeros(len(blocks), dtype=bool)
        if not index or not unique_sets:
            return
        vectorizer = CountVectorizer(token_pattern=_TOKEN_RE.pattern, ngram_range=ngram_range,
                                     lowercase=True)
        try:
            counts = sparse.csr_matrix(vectorizer.fit_transform([b.text for b in index]))
        except ValueError:
            return
        unique_per_test = self._membership(unique_sets, len(index)) @ counts
        counts_arr = np.asarray(set_counts, dtype=np.float64)
        # Точный IDF по полному N (веса уникальных наборов = число падений с этим набором).
        documents = int(counts_arr.sum())
        frequency = np.asarray(counts_arr @ (unique_per_test > 0)).ravel()
        idf = np.log((1 + documents) / (1 + frequency)) + 1.0
        unique_vectors = normalize(sparse.csr_matrix(unique_per_test.multiply(idf)))
        # Взвешенные счётчики блоков: остаток лога без общих блоков — сумма своих строк.
        self._weighted = sparse.csr_matrix(counts.multiply(idf))
        self._block_vectors = normalize(self._weighted)
        self._active = True
        self.has_blocks = set_ids >= 0

        u_count = len(unique_sets)
        if u_count <= self._DENSE_UNIQUE_LIMIT:
            self._unique_sim = np.asarray((unique_vectors @ unique_vectors.T).todense())
            table = np.full((u_count, u_count), self.SIMILAR, dtype=np.int8)
            for u in range(u_count):
                for v in range(u + 1, u_count):
                    res = self._compute_unique_verdict(u, v, float(self._unique_sim[u, v]))
                    table[u, v] = res
                    table[v, u] = res
            self._verdict_table = table
        else:
            self._unique_vectors = unique_vectors

    def _shared_key_holds(self, u: int, v: int) -> bool:
        """Держит ли общий ключ пару ``(u, v)``.

        Специфичные классы исключений и коды ошибок держат пару напрямую. Общие
        исключения рантайма (``NullPointerException``, ``IllegalStateException``…)
        держат пару, только если хотя бы одна пара их блоков с этим ключом похожа сама
        по себе (защита от склейки разных NPE за одним ассертом при сохранении
        одной NPE среди посторонних ошибок).
        """
        if self._unique_strong_keys[u] & self._unique_strong_keys[v]:
            return True
        shared_generic = self._unique_generic_keys[u] & self._unique_generic_keys[v]
        if not shared_generic or self._block_vectors is None:
            return False
        u_blocks = [b for b in self._unique_sets[u] if self._block_generic_keys[b] & shared_generic]
        v_blocks = [b for b in self._unique_sets[v] if self._block_generic_keys[b] & shared_generic]
        if not u_blocks or not v_blocks:
            return False
        for a in u_blocks:
            a_keys = self._block_generic_keys[a]
            for b in v_blocks:
                if a_keys & self._block_generic_keys[b]:
                    sim = float(self._block_vectors[a].multiply(self._block_vectors[b]).sum())
                    if sim >= self._threshold:
                        return True
        return False

    def _comparable_layers(self, u: int, v: int) -> bool:
        """Есть ли у пары общий слой лога: оба имеют серверный лог (``файл``/``журнал``)
        или оба имеют клиентский ``HTTP``-ответ. Сравнение серверного лога с голым
        клиентским ``HTTP``-ответом не применяется (разные слои одной ошибки)."""
        return (
            (self._unique_has_service[u] and self._unique_has_service[v])
            or (self._unique_has_http[u] and self._unique_has_http[v])
        )

    def _shared_block_verdict(
        self,
        u: int,
        v: int,
        first: frozenset[int],
        second: frozenset[int],
    ) -> int:
        """Вердикт при наличии общих блоков: подмножество -> SIMILAR, конфликт HTTP-остатков -> SPLIT, иначе SHARED."""
        # Блоки одного лога целиком в другом — разделять нечем и без общих.
        if first <= second or second <= first:
            return self.SIMILAR
        # В чисто HTTP-слое проверяем различающиеся ответы на конфликт статусов (напр. 403 vs 404
        # при общем вторичном 502).
        if not (self._unique_has_service[u] and self._unique_has_service[v]):
            rem_u = first - second
            rem_v = second - first
            http_rem_u = frozenset().union(*(self._block_http_statuses[b] for b in rem_u))
            http_rem_v = frozenset().union(*(self._block_http_statuses[b] for b in rem_v))
            if http_rem_u and http_rem_v and not (http_rem_u & http_rem_v):
                return self.SPLIT
        return self.SHARED

    def _compute_unique_verdict(self, u: int, v: int, similarity: float | None) -> int:
        if not self._comparable_layers(u, v):
            return self.NOT_APPLICABLE
        first, second = self._unique_sets[u], self._unique_sets[v]
        if first & second:
            return self._shared_block_verdict(u, v, first, second)
        http_u, http_v = self._unique_http_statuses[u], self._unique_http_statuses[v]
        if http_u and http_v and not (http_u & http_v):
            return self.SPLIT  # разные HTTP-статусы в HTTP-секциях (напр. 401 vs 403)
        shared_strong = bool(self._unique_strong_keys[u] & self._unique_strong_keys[v])
        if self._unique_codes[u] and self._unique_codes[v] and not shared_strong:
            return self.SPLIT  # разные коды ошибки ответа: похожесть слов не решает
        if similarity is None:
            assert self._unique_vectors is not None
            similarity = float(self._unique_vectors[u].multiply(self._unique_vectors[v]).sum())
        if similarity >= self._threshold:
            return self.SIMILAR
        if self._shared_key_holds(u, v):
            return self.HELD_BY_KEY
        return self.SPLIT

    @staticmethod
    def _membership(sets: list[frozenset[int]], width: int) -> sparse.csr_matrix:
        rows = [row for row, members in enumerate(sets) for _ in members]
        columns = [column for members in sets for column in members]
        return sparse.csr_matrix(
            (np.ones(len(rows)), (rows, columns)), shape=(len(sets), width))

    # Потолок кэша пар для разреженного режима (u_count > _DENSE_UNIQUE_LIMIT): кэшируются
    # только пары, где хотя бы один набор блоков встречается >1 раза (уникальные пары в
    # верхнем треугольнике повторно не запрашиваются и не раздувают память квадратично).
    _MAX_VERDICT_CACHE = 16384

    def _cache_verdict(self, u: int, v: int, res: int) -> None:
        if (
            (self._unique_counts[u] > 1 or self._unique_counts[v] > 1)
            and len(self._verdict_cache) < self._MAX_VERDICT_CACHE
        ):
            pair = (u, v) if u < v else (v, u)
            self._verdict_cache[pair] = res

    def _generic_key_holds_blocks(self, first: frozenset[int], second: frozenset[int]) -> bool:
        """Общий шаблонный ключ (например ``NullPointerException``) удерживает два набора
        блоков только если хотя бы одна пара блоков с этим ключом близка по TF-IDF."""
        if self._block_vectors is None:
            return False
        gen_i = frozenset().union(*(self._block_generic_keys[b] for b in first))
        gen_j = frozenset().union(*(self._block_generic_keys[b] for b in second))
        shared_gen = gen_i & gen_j
        if not shared_gen:
            return False
        for a in first:
            a_keys = self._block_generic_keys[a] & shared_gen
            if not a_keys:
                continue
            for b in second:
                if a_keys & self._block_generic_keys[b]:
                    bsim = float(self._block_vectors[a].multiply(self._block_vectors[b]).sum())
                    if bsim >= self._threshold:
                        return True
        return False

    def _stale_shared_splits(self, i: int, j: int) -> bool:
        """Вернуть True, если все общие блоки пары ``SHARED`` имеют одну и ту же субсекундную
        метку времени (одноразовый фон из общего окна лога), а собственные остатки тестов
        произошли в разное время и сами по себе разделяются gate."""
        if self._weighted is None:
            return False
        first, second = self._sets[i], self._sets[j]
        shared = first & second
        if not shared:
            return False
        ts_i = self._test_block_ts[i]
        ts_j = self._test_block_ts[j]
        rep_i = self._test_block_rep[i]
        rep_j = self._test_block_rep[j]
        # Каждый общий блок должен быть одноразовым событием с одной и той же миллисекундной
        # меткой в обоих тестах (повтор того же блока в другое время — уже не разовый фон).
        for b in shared:
            if b in rep_i or b in rep_j:
                return False
            ti = ts_i.get(b)
            tj = ts_j.get(b)
            if not ti or not tj or ti != tj or len(ti) != 1:
                return False
        rem_i = first - second
        rem_j = second - first
        if not rem_i or not rem_j:
            return False
        # Остатки должны иметь собственные субсекундные метки, не совпадающие между собой
        # (тесты выполнялись в разное время и получили каждый свою ошибку).
        rem_ts_i = frozenset().union(*(ts_i.get(b, frozenset()) for b in rem_i))
        rem_ts_j = frozenset().union(*(ts_j.get(b, frozenset()) for b in rem_j))
        if not rem_ts_i or not rem_ts_j or (rem_ts_i & rem_ts_j):
            return False
        u, v = int(self._set_ids[i]), int(self._set_ids[j])
        pair = (u, v) if u < v else (v, u)
        cached = self._rem_split_cache.get(pair)
        if cached is not None:
            return cached
        res = self._remainder_splits(rem_i, rem_j)
        if len(self._rem_split_cache) < self._MAX_VERDICT_CACHE:
            self._rem_split_cache[pair] = res
        return res

    def _remainder_splits(self, rem_i: frozenset[int], rem_j: frozenset[int]) -> bool:
        assert self._weighted is not None
        strong_i = frozenset().union(*(self._block_strong_keys[b] for b in rem_i))
        strong_j = frozenset().union(*(self._block_strong_keys[b] for b in rem_j))
        if strong_i & strong_j:
            return False
        if (any(self._block_codes[b] for b in rem_i)
                and any(self._block_codes[b] for b in rem_j)):
            return True
        vec_i = normalize(sparse.csr_matrix(
            self._membership([rem_i], self._weighted.shape[0]) @ self._weighted
        ))
        vec_j = normalize(sparse.csr_matrix(
            self._membership([rem_j], self._weighted.shape[0]) @ self._weighted
        ))
        sim = float(vec_i.multiply(vec_j).sum())
        if sim >= self._threshold:
            return False
        return not self._generic_key_holds_blocks(rem_i, rem_j)

    def verdict(self, i: int, j: int) -> int:
        if not self._active:
            return self.NOT_APPLICABLE
        u, v = int(self._set_ids[i]), int(self._set_ids[j])
        if u < 0 or v < 0:
            return self.NOT_APPLICABLE
        if self._verdict_table is not None:
            res = int(self._verdict_table[u, v])
        elif u == v:
            res = self.SIMILAR
        else:
            pair = (u, v) if u < v else (v, u)
            cached = self._verdict_cache.get(pair)
            if cached is not None:
                res = cached
            else:
                res = self._compute_unique_verdict(u, v, None)
                self._cache_verdict(u, v, res)
        if res == self.SHARED and self._stale_shared_splits(i, j):
            return self.SPLIT
        return res

    def row_verdicts(self, i: int, js: np.ndarray) -> np.ndarray:
        """Вердикты пары ``(i, j)`` для вектора индексов ``js``."""
        out = np.full(len(js), self.NOT_APPLICABLE, dtype=np.int8)
        if not self._active or len(js) == 0:
            return out
        u = int(self._set_ids[i])
        if u < 0:
            return out
        vs = self._set_ids[js]
        valid = vs >= 0
        if not valid.any():
            return out
        if self._verdict_table is not None:
            out[valid] = self._verdict_table[u, vs[valid]]
            shared_pos = np.flatnonzero(out == self.SHARED)
            for idx_pos in shared_pos:
                if self._stale_shared_splits(i, int(js[idx_pos])):
                    out[idx_pos] = self.SPLIT
            return out

        assert self._unique_vectors is not None
        uniq_vs, inverse = np.unique(vs[valid], return_inverse=True)
        uniq_verdicts = np.empty(len(uniq_vs), dtype=np.int8)
        need_sim_pos: list[int] = []
        need_sim_vs: list[int] = []
        first = self._unique_sets[u]
        first_strong = self._unique_strong_keys[u]
        first_codes = self._unique_codes[u]
        first_http = self._unique_http_statuses[u]
        for pos, v_raw in enumerate(uniq_vs):
            v = int(v_raw)
            if u == v:
                uniq_verdicts[pos] = self.SIMILAR
                continue
            pair = (u, v) if u < v else (v, u)
            cached = self._verdict_cache.get(pair)
            if cached is not None:
                uniq_verdicts[pos] = cached
                continue
            second = self._unique_sets[v]
            if not self._comparable_layers(u, v):
                self._cache_verdict(u, v, self.NOT_APPLICABLE)
                uniq_verdicts[pos] = self.NOT_APPLICABLE
            elif first & second:
                res = self._shared_block_verdict(u, v, first, second)
                self._cache_verdict(u, v, res)
                uniq_verdicts[pos] = res
            elif first_http and self._unique_http_statuses[v] and not (first_http & self._unique_http_statuses[v]):
                self._cache_verdict(u, v, self.SPLIT)
                uniq_verdicts[pos] = self.SPLIT
            elif first_codes and self._unique_codes[v] and not (first_strong & self._unique_strong_keys[v]):
                self._cache_verdict(u, v, self.SPLIT)
                uniq_verdicts[pos] = self.SPLIT
            else:
                need_sim_pos.append(pos)
                need_sim_vs.append(v)

        if need_sim_vs:
            sims = np.asarray(
                (self._unique_vectors[need_sim_vs] @ self._unique_vectors[u].T).toarray(),
                dtype=np.float64,
            ).ravel()
            for pos, v, sim in zip(need_sim_pos, need_sim_vs, sims):
                if float(sim) >= self._threshold:
                    res = self.SIMILAR
                elif self._shared_key_holds(u, v):
                    res = self.HELD_BY_KEY
                else:
                    res = self.SPLIT
                self._cache_verdict(u, v, res)
                uniq_verdicts[pos] = res

        out[valid] = uniq_verdicts[inverse]
        shared_pos = np.flatnonzero(out == self.SHARED)
        for idx_pos in shared_pos:
            if self._stale_shared_splits(i, int(js[idx_pos])):
                out[idx_pos] = self.SPLIT
        return out

    # Пар остатков на одно поэлементное произведение: память — строки пакета, а не всех пар.
    PAIR_BATCH = 256

    def held_by_shared(self, pairs: list[tuple[int, int]]) -> list[bool]:
        """Разделил бы gate пары ``SHARED`` без их общих блоков.

        Остатки (свои блоки каждого лога) не должны делить ключ, а их похожесть — тем же
        TF-IDF, что у gate, — ниже порога, если коды ошибки ответа есть не у обоих (как в
        ``verdict``). Одинаковые пары остатков (общий фон, повторы
        ошибок) считаются один раз, произведения — пакетами по ``PAIR_BATCH``.
        """
        if not pairs or self._weighted is None:
            return [False] * len(pairs)
        held = [False] * len(pairs)
        remainders: dict[frozenset[int], int] = {}
        positions: dict[tuple[int, int], list[int]] = {}
        for position, (i, j) in enumerate(pairs):
            first = self._sets[i] - self._sets[j]
            second = self._sets[j] - self._sets[i]
            first_strong = frozenset().union(*(self._block_strong_keys[b] for b in first))
            second_strong = frozenset().union(*(self._block_strong_keys[b] for b in second))
            if first_strong & second_strong:
                continue
            if (any(self._block_codes[b] for b in first)
                    and any(self._block_codes[b] for b in second)):
                held[position] = True
                continue
            if self._generic_key_holds_blocks(first, second):
                continue
            rows = sorted((remainders.setdefault(first, len(remainders)),
                           remainders.setdefault(second, len(remainders))))
            positions.setdefault((rows[0], rows[1]), []).append(position)
        if not positions:
            return held
        vectors = normalize(sparse.csr_matrix(
            self._membership(list(remainders), self._weighted.shape[0]) @ self._weighted))
        unique = list(positions)
        for start in range(0, len(unique), self.PAIR_BATCH):
            batch = unique[start:start + self.PAIR_BATCH]
            similarity = np.asarray(vectors[[a for a, _ in batch]].multiply(
                vectors[[b for _, b in batch]]).sum(axis=1)).ravel()
            for pair, value in zip(batch, similarity):
                for position in positions[pair]:
                    held[position] = bool(value < self._threshold)
        return held


class _ChannelSimilarity:
    """Компактное представление попарной cosine similarity канала без N×N dense-матрицы.

    Сохраняет точную математику TF-IDF на полном ``N`` (``max_features`` по суммарной
    частоте в полном ``N`` и ``idf`` по документной частоте в полном ``N``), но хранит
    векторы только для уникальных непустых документов. При ``U <= _DENSE_UNIQUE_LIMIT``
    кэширует матрицу ``(U+1)×(U+1)`` (последняя строка/столбец — нули для пустых документов);
    при большем ``U`` считает косинусные произведения по требованию из sparse CSR.
    """

    _DENSE_UNIQUE_LIMIT = 512

    def __init__(
        self,
        documents: list[str],
        *,
        max_features: int | None,
        ngram_range: tuple[int, int],
    ) -> None:
        self._n = len(documents)
        self.shape = (self._n, self._n)
        self._doc_ids: np.ndarray | None = None
        self._unique_count = 0
        self._unique_sim: np.ndarray | None = None
        self._unique_vectors: sparse.csr_matrix | None = None
        self._nonzero: np.ndarray | None = None

        unique_map: dict[str, int] = {}
        unique_docs: list[str] = []
        counts_list: list[int] = []
        raw_ids = np.full(self._n, -1, dtype=np.int32)
        non_empty = 0
        for idx, doc in enumerate(documents):
            if not doc.strip():
                continue
            non_empty += 1
            uid = unique_map.get(doc)
            if uid is None:
                uid = len(unique_docs)
                unique_map[doc] = uid
                unique_docs.append(doc)
                counts_list.append(1)
            else:
                counts_list[uid] += 1
            raw_ids[idx] = uid

        if non_empty <= 1:
            return

        vectorizer = CountVectorizer(
            ngram_range=ngram_range,
            token_pattern=r"(?u)\b\w\w+\b",
            lowercase=True,
        )
        try:
            x_unique = sparse.csr_matrix(vectorizer.fit_transform(unique_docs))
        except ValueError:
            return

        counts_arr = np.asarray(counts_list, dtype=np.float64)
        if max_features is not None and x_unique.shape[1] > max_features:
            tf_total = np.asarray(counts_arr @ x_unique).ravel()
            # CountVectorizer сортирует словарь по алфавиту, поэтому stable argsort
            # воспроизводит tie-break sklearn.CountVectorizer(max_features=...).
            keep = np.sort(np.argsort(-tf_total, kind="stable")[:max_features])
            x_unique = x_unique[:, keep]

        df = np.asarray(counts_arr @ (x_unique > 0)).ravel()
        idf = np.log((1.0 + non_empty) / (1.0 + df)) + 1.0
        vectors = normalize(sparse.csr_matrix(x_unique.multiply(idf)), norm="l2", copy=False)
        nonzero = np.diff(vectors.indptr) > 0

        u_count = len(unique_docs)
        raw_ids[raw_ids < 0] = u_count
        self._doc_ids = raw_ids
        self._unique_count = u_count

        if u_count <= self._DENSE_UNIQUE_LIMIT:
            sim_u = np.zeros((u_count + 1, u_count + 1), dtype=np.float64)
            core = np.asarray((vectors @ vectors.T).toarray(), dtype=np.float64)
            np.clip(core, 0.0, 1.0, out=core)
            diag = np.arange(u_count)
            core[diag[nonzero], diag[nonzero]] = 1.0
            sim_u[:u_count, :u_count] = core
            self._unique_sim = sim_u
        else:
            self._unique_vectors = vectors
            self._nonzero = nonzero

    def row_after(self, i: int) -> np.ndarray:
        """Вернуть 1D-срез ``sim[i, i + 1 : n]`` без материализации N×N матрицы."""
        m = self._n - i - 1
        if m <= 0 or self._doc_ids is None:
            return np.zeros(max(m, 0), dtype=np.float64)
        u = int(self._doc_ids[i])
        if u == self._unique_count:
            return np.zeros(m, dtype=np.float64)
        if self._unique_sim is not None:
            return np.asarray(self._unique_sim[u, self._doc_ids[i + 1 :]], dtype=np.float64)
        return self.row_values(i, np.arange(i + 1, self._n, dtype=np.intp))

    def row_values(self, i: int, js: np.ndarray) -> np.ndarray:
        """Вернуть 1D-массив ``sim[i, js]`` (для ``js > i``)."""
        count = len(js)
        if count == 0 or self._doc_ids is None:
            return np.zeros(count, dtype=np.float64)
        u = int(self._doc_ids[i])
        if u == self._unique_count:
            return np.zeros(count, dtype=np.float64)
        if self._unique_sim is not None:
            return np.asarray(self._unique_sim[u, self._doc_ids[js]], dtype=np.float64)

        assert self._unique_vectors is not None and self._nonzero is not None
        if not self._nonzero[u]:
            return np.zeros(count, dtype=np.float64)
        u_js = self._doc_ids[js]
        valid = u_js < self._unique_count
        if not valid.any():
            return np.zeros(count, dtype=np.float64)
        uniq_targets, inverse = np.unique(u_js[valid], return_inverse=True)
        dots = np.asarray(
            (self._unique_vectors[uniq_targets] @ self._unique_vectors[u].T).toarray(),
            dtype=np.float64,
        ).ravel()
        np.clip(dots, 0.0, 1.0, out=dots)
        self_pos = np.searchsorted(uniq_targets, u)
        if self_pos < len(uniq_targets) and int(uniq_targets[self_pos]) == u:
            dots[self_pos] = 1.0
        out = np.zeros(count, dtype=np.float64)
        out[valid] = dots[inverse]
        return out

    def __getitem__(self, key: tuple[int, int]) -> float:
        i, j = key
        if i == j:
            return 1.0
        if self._doc_ids is None:
            return 0.0
        u, v = int(self._doc_ids[i]), int(self._doc_ids[j])
        if u == self._unique_count or v == self._unique_count:
            return 0.0
        if self._unique_sim is not None:
            return float(self._unique_sim[u, v])
        assert self._unique_vectors is not None and self._nonzero is not None
        if not self._nonzero[u] or not self._nonzero[v]:
            return 0.0
        if u == v:
            return 1.0
        val = float(self._unique_vectors[u].multiply(self._unique_vectors[v]).sum())
        return min(1.0, max(0.0, val))

    def stats(self) -> tuple[float, float, float]:
        """Min/avg/max по попарным similarity без диагонали и без N×N матрицы."""
        if self._n < 2:
            return 1.0, 1.0, 1.0
        total_pairs = self._n * (self._n - 1) // 2
        if self._doc_ids is None:
            return 0.0, 0.0, 0.0
        s_min, s_max, s_sum = 1.0, 0.0, 0.0
        for i in range(self._n - 1):
            row = self.row_after(i)
            s_min = min(s_min, float(row.min()))
            s_max = max(s_max, float(row.max()))
            s_sum += float(row.sum())
        return s_min, s_sum / total_pairs, s_max

    def __array__(self, dtype: object = None, copy: bool | None = None) -> np.ndarray:
        del copy
        if self._doc_ids is None:
            mat = np.eye(self._n, dtype=np.float64)
        elif self._unique_sim is not None:
            mat = np.asarray(self._unique_sim[np.ix_(self._doc_ids, self._doc_ids)], dtype=np.float64)
            np.fill_diagonal(mat, 1.0)
        else:
            mat = np.eye(self._n, dtype=np.float64)
            for i in range(self._n - 1):
                row = self.row_after(i)
                mat[i, i + 1 :] = row
                mat[i + 1 :, i] = row
        if dtype is not None:
            return mat.astype(dtype)  # type: ignore[call-overload,no-any-return]
        return mat


_SimilarityMatrix = _ChannelSimilarity | np.ndarray


def _row_after(sim: _SimilarityMatrix, i: int) -> np.ndarray:
    if isinstance(sim, _ChannelSimilarity):
        return sim.row_after(i)
    return np.asarray(sim[i, i + 1 :], dtype=np.float64)


def _row_values(sim: _SimilarityMatrix, i: int, js: np.ndarray) -> np.ndarray:
    if isinstance(sim, _ChannelSimilarity):
        return sim.row_values(i, js)
    return np.asarray(sim[i, js], dtype=np.float64)


def _select_cluster_correlation(
    representative: FailedTestSummary,
) -> tuple[str, int] | None:
    """Операция представителя кластера: его ``correlation_hint`` и id теста.

    Другого участника не подставляем: операция другого теста — не операция
    представителя, а его сообщение и трейс показываются под этой строкой.
    """
    if representative.correlation_hint:
        return representative.correlation_hint, representative.test_result_id
    return None


# ---------------------------------------------------------------------------
# Сервис ClusteringService
# ---------------------------------------------------------------------------

class ClusteringService:
    """Группирует похожие ошибки тестов в кластеры по корневой причине.

    Алгоритм: message-first трёхканальный TF-IDF + agglomerative clustering
    (complete linkage). Каналы: message, trace, log (лог участвует когда
    доступен). Универсальный — работает с любым языком и форматом.
    """

    def __init__(self, config: ClusteringConfig | None = None) -> None:
        self._config = config or ClusteringConfig()

    def cluster_failures(
        self,
        launch_id: int,
        failures: list[FailedTestSummary],
    ) -> ClusteringReport:
        """Кластеризовать список ошибок и вернуть ``ClusteringReport``."""
        self._last_condensed: np.ndarray | None = None
        self._last_gates = ClusteringGateStats()
        self._last_near: list[tuple[int, int, str, int]] = []
        if not failures:
            return ClusteringReport(
                launch_id=launch_id,
                total_failures=0,
                cluster_count=0,
            )

        # 1. Собрать документы по отдельным каналам без дублирующих проходов.
        # _build_message_document(..., for_similarity=True) отличается только для DNS-сбоев,
        # когда without_resolved_hosts реально меняет строку.
        message_documents: list[str] = []
        message_sim_documents: list[str] = []
        for f in failures:
            doc = _build_message_document(f)
            message_documents.append(doc)
            if f.status_message:
                masked = without_resolved_hosts(f.status_message)
                if masked != f.status_message:
                    sim_raw = f"{masked}\n{f.category}" if f.category else masked
                    message_sim_documents.append(normalize_text(sim_raw))
                    continue
            message_sim_documents.append(doc)

        trace_documents: list[str] = [
            _build_trace_document(
                f,
                head_lines=self._config.trace_compact_head_lines,
                tail_lines=self._config.trace_compact_tail_lines,
            )
            for f in failures
        ]

        # Кэш _prepare_log: _file_error_text выполняется один раз на падение
        # (вместо трёх вызовов в _build_log_document, _log_error_blocks и _log_codes).
        prepared_logs: list[_PreparedLog] = [_prepare_log(f) for f in failures]
        log_documents: list[str] = [
            _build_log_document(
                f,
                head_lines=self._config.log_compact_head_lines,
                tail_lines=self._config.log_compact_tail_lines,
                _prepared=prep,
                strip_background=True,
            )
            for f, prep in zip(failures, prepared_logs)
        ]
        log_errors = [
            _log_error_blocks(
                f,
                head_lines=self._config.log_compact_head_lines,
                tail_lines=self._config.log_compact_tail_lines,
                _prepared=prep,
            )
            for f, prep in zip(failures, prepared_logs)
        ]
        step_documents: list[str] = [_build_step_document(f) for f in failures]
        assertion_actuals: list[str | None] = [
            _extract_assertion_actual(f.status_message or "") for f in failures
        ]

        # 2. Разделить на тесты с текстом и без (в любом канале)
        # Лог считается «текстом» только когда log_weight > 0: при явном opt-out
        # (ALLURE_LOGS_CLUSTERING_WEIGHT=0) тест только с log становится singleton.
        log_weight_positive = self._config.log_similarity_weight > 0
        has_text_indices: list[int] = []
        empty_indices: list[int] = []
        for i, (message_doc, trace_doc) in enumerate(
            zip(message_documents, trace_documents)
        ):
            has_log = log_weight_positive and bool(log_documents[i].strip())
            if message_doc.strip() or trace_doc.strip() or has_log:
                has_text_indices.append(i)
            else:
                empty_indices.append(i)

        # 3. Кластеризация тестов с текстом
        cluster_groups: dict[int, list[int]] = {}  # label -> индексы падений

        if len(has_text_indices) == 0:
            pass
        elif len(has_text_indices) == 1:
            cluster_groups[0] = [has_text_indices[0]]
        else:
            message_docs = [message_sim_documents[i] for i in has_text_indices]
            trace_docs = [trace_documents[i] for i in has_text_indices]
            log_docs = [log_documents[i] for i in has_text_indices]
            step_docs = [step_documents[i] for i in has_text_indices]
            actuals = [assertion_actuals[i] for i in has_text_indices]
            errors = [log_errors[i] for i in has_text_indices]
            resources = (
                [message_resources(failures[i].status_message) for i in has_text_indices]
                if self._config.resource_gate else None
            )
            op_missing = [
                bool(failures[i].operation_logs)
                and bool(failures[i].correlation_hint)
                and not bool((failures[i].log_snippet or "").strip())
                for i in has_text_indices
            ]
            labels = self._cluster_texts(
                message_docs, trace_docs, log_docs if log_weight_positive else None, step_docs,
                assertion_actuals=actuals, log_errors=errors, resources=resources,
                op_log_missing=op_missing,
            )

            for idx, label in zip(has_text_indices, labels):
                cluster_groups.setdefault(label, []).append(idx)

        distance = _Distances(has_text_indices, self._last_condensed)
        # Пары счётчиков — индексы среди падений с текстом; для сверки с разметкой — id тестов.
        def test_ids(pairs: list[tuple[int, int]]) -> list[tuple[int, int]]:
            return [(failures[has_text_indices[i]].test_result_id,
                     failures[has_text_indices[j]].test_result_id) for i, j in pairs]
        gates = self._last_gates.model_copy(update={
            "held_test_pairs": test_ids(self._last_gates.held_test_pairs),
            "override_test_pairs": test_ids(self._last_gates.override_test_pairs),
        })
        example_logs: list[str] = [
            log_doc
            if log_doc.strip()
            else normalize_text(
                _compact_trace(
                    "\n\n".join(prep.file_error_bodies),
                    head_lines=self._config.log_compact_head_lines,
                    tail_lines=self._config.log_compact_tail_lines,
                )
            )
            if prep.file_error_bodies
            else ""
            for log_doc, prep in zip(log_documents, prepared_logs)
        ]
        documents = (message_documents, step_documents, example_logs)
        filtered_logs = [
            prep.filtered if prep.filtered.strip() else "\n\n".join(prep.file_error_bodies)
            for prep in prepared_logs
        ]

        # 4. Конвертация в выходные модели
        result_clusters: list[FailureCluster] = []
        label_ids: dict[int, str] = {}

        for label, group_indices in cluster_groups.items():
            cluster = self._build_cluster(group_indices, failures)
            cluster.examples = select_examples(
                group_indices, failures, distance, documents, _filtered_logs=filtered_logs,
            )
            result_clusters.append(cluster)
            label_ids[label] = cluster.cluster_id

        # Тесты без message/trace/log: одинаковый непустой step_path — один кластер,
        # совсем без шага — singleton.
        step_only_groups: dict[str, list[int]] = {}
        for idx in empty_indices:
            step_doc = step_documents[idx].strip()
            if step_doc:
                step_only_groups.setdefault(step_doc, []).append(idx)
            else:
                cluster = self._build_cluster([idx], failures)
                cluster.examples = select_examples(
                    [idx], failures, distance, documents, _filtered_logs=filtered_logs,
                )
                result_clusters.append(cluster)

        for group_indices in step_only_groups.values():
            cluster = self._build_cluster(group_indices, failures)
            cluster.examples = select_examples(
                group_indices, failures, distance, documents, _filtered_logs=filtered_logs,
            )
            result_clusters.append(cluster)

        # Сортировка: самые крупные кластеры первыми, при равенстве — по ID
        result_clusters.sort(key=lambda c: (-c.member_count, c.cluster_id))

        unclustered = sum(1 for c in result_clusters if c.member_count == 1)
        order = {cluster.cluster_id: position for position, cluster in enumerate(result_clusters)}
        near_pairs = []
        for la, lb, reason, pairs in self._last_near:
            a, b = sorted((label_ids[la], label_ids[lb]), key=order.__getitem__)
            near_pairs.append(NearPair(cluster_a=a, cluster_b=b, reason=reason, pairs=pairs))
        near_pairs.sort(key=lambda pair: (order[pair.cluster_a], order[pair.cluster_b]))

        logger.info(
            "Сгруппировано %d падений в %d кластеров (%d одиночных)",
            len(failures),
            len(result_clusters),
            unclustered,
        )

        return ClusteringReport(
            launch_id=launch_id,
            total_failures=len(failures),
            cluster_count=len(result_clusters),
            clusters=result_clusters,
            unclustered_count=unclustered,
            gates=gates,
            near_pairs=near_pairs[:MAX_NEAR_PAIRS],
        )

    # --- Кластеризация ---

    def _cluster_texts(
        self,
        message_documents: list[str],
        trace_documents: list[str],
        log_documents: list[str] | None = None,
        step_documents: list[str] | None = None,
        *,
        assertion_actuals: list[str | None] | None = None,
        log_errors: list[tuple[_ErrorBlock, ...]] | None = None,
        resources: list[MessageResources] | None = None,
        op_log_missing: list[bool] | None = None,
    ) -> list[int]:
        """Message-first TF-IDF + агломеративная кластеризация.

        Возвращает список меток кластеров (одна метка на документ).
        """
        n = len(message_documents)
        message_sim: _SimilarityMatrix = self._pairwise_similarity(message_documents)
        trace_sim: _SimilarityMatrix = self._pairwise_similarity(trace_documents)

        log_sim: _SimilarityMatrix | None = None
        if log_documents and self._config.log_similarity_weight > 0:
            log_sim = self._pairwise_similarity(log_documents)
        log_gate: _LogErrorGate | None = None
        if (log_errors is not None and log_sim is not None
                and self._config.log_split_threshold > 0):
            log_gate = _LogErrorGate(log_errors, self._config.log_split_threshold,
                                     self._config.tfidf_ngram_range)
        step_sim: _SimilarityMatrix | None = None
        if step_documents:
            step_sim = self._pairwise_similarity(step_documents)

        message_weight = self._config.message_similarity_weight
        trace_weight = self._config.trace_similarity_weight
        log_weight = (
            self._config.log_similarity_weight if log_sim is not None else 0.0
        )
        weight_sum = message_weight + trace_weight + log_weight
        if weight_sum > 0:
            message_weight /= weight_sum
            trace_weight /= weight_sum
            log_weight /= weight_sum
        else:
            message_weight = 1.0
            trace_weight = 0.0
            log_weight = 0.0

        condensed = np.ones(n * (n - 1) // 2, dtype=np.float64)
        # Чем решена пара (``NEAR_REASONS``): 0 — посчитана похожесть, иначе первый gate.
        reasons = np.zeros(len(condensed), dtype=np.int8)
        collect_stats = logger.isEnabledFor(logging.DEBUG)
        final_min, final_max, final_sum = 1.0, 0.0, 0.0
        has_message = np.asarray([bool(doc.strip()) for doc in message_documents], dtype=bool)
        has_trace = np.asarray([bool(doc.strip()) for doc in trace_documents], dtype=bool)
        has_log = np.asarray(
            [bool(doc.strip()) for doc in log_documents]
            if log_documents and log_weight > 0
            else [False] * n,
            dtype=bool,
        )
        has_step = np.asarray(
            [bool(doc.strip()) for doc in step_documents]
            if step_documents
            else [False] * n,
            dtype=bool,
        )
        op_missing_arr = np.asarray(
            op_log_missing
            if (op_log_missing is not None and log_weight > 0 and self._config.log_split_threshold > 0)
            else [False] * n,
            dtype=bool,
        )
        any_op_missing = bool(op_missing_arr.any())
        has_service_log = (
            np.asarray(
                [
                    (int(log_gate._set_ids[k]) >= 0
                     and log_gate._unique_has_service[int(log_gate._set_ids[k])])
                    for k in range(n)
                ],
                dtype=bool,
            )
            if (any_op_missing and log_gate is not None)
            else has_log
        )

        # Индексация assertion actuals и MessageResources для векторной проверки по строкам.
        actual_ids: np.ndarray | None = None
        if assertion_actuals is not None and any(a is not None for a in assertion_actuals):
            actual_map: dict[str, int] = {}
            actual_ids = np.full(n, -1, dtype=np.int32)
            for pos, val in enumerate(assertion_actuals):
                if val is not None:
                    actual_ids[pos] = actual_map.setdefault(val, len(actual_map))

        res_ids: np.ndarray | None = None
        res_differ_table: np.ndarray | None = None
        if resources is not None and any(r.hosts or r.locators for r in resources):
            res_map: dict[MessageResources, int] = {}
            unique_res: list[MessageResources] = []
            res_ids = np.full(n, -1, dtype=np.int32)
            for pos, res in enumerate(resources):
                if res.hosts or res.locators:
                    rid = res_map.get(res)
                    if rid is None:
                        rid = len(unique_res)
                        res_map[res] = rid
                        unique_res.append(res)
                    res_ids[pos] = rid
            r_count = len(unique_res)
            if r_count <= _ChannelSimilarity._DENSE_UNIQUE_LIMIT:
                table = np.zeros((r_count + 1, r_count + 1), dtype=bool)
                for a_idx in range(r_count):
                    for b_idx in range(a_idx + 1, r_count):
                        if unique_res[a_idx].differ(unique_res[b_idx]):
                            table[a_idx, b_idx] = True
                            table[b_idx, a_idx] = True
                res_ids[res_ids < 0] = r_count
                res_differ_table = table

        # Счётчики gates (ClusteringGateStats): пару засчитывает первый gate, который её решил.
        assertion_split = step_split = log_pairs = log_split = 0
        message_split = resource_split = override_resources = 0
        held_by_key: list[tuple[int, int]] = []
        shared: list[tuple[int, int]] = []
        overrides: list[tuple[int, int]] = []
        log_not_applicable, log_split_verdict = _LogErrorGate.NOT_APPLICABLE, _LogErrorGate.SPLIT
        log_held_by_key, log_shared = _LogErrorGate.HELD_BY_KEY, _LogErrorGate.SHARED
        sim_threshold = self._config.similarity_threshold
        strict_step_threshold = self._config.step_path_strict_threshold
        step_penalty_base = self._config.step_path_mismatch_penalty
        step_log_reduction = self._config.step_path_log_reduction
        trace_log_tw = (
            trace_weight / (trace_weight + log_weight)
            if (trace_weight + log_weight) > 0
            else 1.0
        )
        trace_log_lw = 1.0 - trace_log_tw

        offset = 0
        for i in range(n - 1):
            m = n - i - 1
            sl = slice(i + 1, n)
            row_condensed = condensed[offset : offset + m]
            row_reasons = reasons[offset : offset + m]
            offset += m

            active = np.ones(m, dtype=bool)
            any_gate_split = False

            # 1. Gate по actual-значению assertion: разные actual → разные корневые причины.
            if actual_ids is not None and actual_ids[i] >= 0:
                tail_actuals = actual_ids[sl]
                a_split = (tail_actuals >= 0) & (tail_actuals != actual_ids[i])
                if a_split.any():
                    assertion_split += int(a_split.sum())
                    row_reasons[a_split] = _REASON_ASSERTION
                    active &= ~a_split
                    any_gate_split = True

            # 2. Hard gate по step path: применяется ДО message/log (log override его не обходит).
            step_row: np.ndarray | None = None
            if step_sim is not None and has_step[i] and active.any():
                step_row = _row_after(step_sim, i)
                s_split = active & has_step[sl] & (step_row < strict_step_threshold)
                if s_split.any():
                    step_split += int(s_split.sum())
                    row_reasons[s_split] = _REASON_STEP
                    active &= ~s_split
                    any_gate_split = True

            # 3. Gate по логу: оцениваем только для пар, прошедших assertion и step gates.
            # Тест, у которого общий лог сервиса приложен, но своя операция не найдена
            # (op_log_missing), не сливается с тестом с найденным сервисным логом — иначе
            # падение без подтверждённой причины окажется скрыто чужим диагнозом.
            if any_op_missing and active.any():
                if op_missing_arr[i]:
                    m_split = active & has_service_log[sl]
                elif has_service_log[i]:
                    m_split = active & op_missing_arr[sl]
                else:
                    m_split = None
                if m_split is not None and m_split.any():
                    cnt = int(m_split.sum())
                    log_pairs += cnt
                    log_split += cnt
                    row_reasons[m_split] = _REASON_LOG
                    active &= ~m_split
                    any_gate_split = True

            if log_gate is not None and log_gate.has_blocks[i] and active.any():
                log_offsets = np.flatnonzero(active & log_gate.has_blocks[sl])
                if len(log_offsets) > 0:
                    log_js = log_offsets + (i + 1)
                    verdicts = log_gate.row_verdicts(i, log_js)
                    applicable = verdicts != log_not_applicable
                    if applicable.any():
                        log_pairs += int(applicable.sum())
                    l_split_mask = verdicts == log_split_verdict
                    if l_split_mask.any():
                        split_offsets = log_offsets[l_split_mask]
                        log_split += len(split_offsets)
                        row_reasons[split_offsets] = _REASON_LOG
                        active[split_offsets] = False
                        any_gate_split = True
                    hbk_mask = verdicts == log_held_by_key
                    if hbk_mask.any():
                        held_by_key.extend((i, int(j)) for j in log_js[hbk_mask])
                    sh_mask = verdicts == log_shared
                    if sh_mask.any():
                        shared.extend((i, int(j)) for j in log_js[sh_mask])

            if any_gate_split and collect_stats:
                final_min = 0.0

            act = np.flatnonzero(active)
            if len(act) == 0:
                continue

            js = act + (i + 1)
            both_msg = has_message[js] if has_message[i] else np.zeros(len(act), dtype=bool)
            both_trace = has_trace[js] if has_trace[i] else np.zeros(len(act), dtype=bool)
            both_log = (
                has_log[js]
                if (log_sim is not None and has_log[i])
                else np.zeros(len(act), dtype=bool)
            )
            pair_sim = np.empty(len(act), dtype=np.float64)

            has_any_msg_pair = bool(both_msg.any())
            has_any_fallback = not bool(both_msg.all())

            msg_vals = _row_values(message_sim, i, js) if has_any_msg_pair else None
            need_trace = has_any_fallback or bool((both_msg & both_trace).any())
            trace_vals = _row_values(trace_sim, i, js) if need_trace else None
            log_vals = (
                _row_values(log_sim, i, js)
                if (log_sim is not None and both_log.any())
                else None
            )

            if has_any_msg_pair:
                assert msg_vals is not None
                if res_differ_table is not None and res_ids is not None:
                    res_diff = res_differ_table[res_ids[i], res_ids[js]]
                elif resources is not None and (resources[i].hosts or resources[i].locators):
                    res_i = resources[i]
                    res_diff = np.asarray(
                        [res_i.differ(resources[int(j)]) for j in js], dtype=bool,
                    )
                else:
                    res_diff = np.zeros(len(act), dtype=bool)

                log_overrides = (
                    both_msg & both_log & (log_vals >= sim_threshold)
                    if (log_weight > 0 and log_vals is not None)
                    else np.zeros(len(act), dtype=bool)
                )
                msg_below = msg_vals < sim_threshold
                msg_differ = msg_below | res_diff

                # Ветка 1: сообщения разные и лог не override'ит → message / resource gate.
                split_gate = both_msg & msg_differ & ~log_overrides
                if split_gate.any():
                    m_split = split_gate & msg_below
                    r_split = split_gate & ~msg_below
                    if m_split.any():
                        message_split += int(m_split.sum())
                        row_reasons[act[m_split]] = _REASON_MESSAGE
                    if r_split.any():
                        resource_split += int(r_split.sum())
                        row_reasons[act[r_split]] = _REASON_RESOURCE
                    pair_sim[split_gate] = np.where(
                        res_diff[split_gate], 0.0, msg_vals[split_gate],
                    )

                # Ветка 2: log override (0.6 log + 0.2 msg + 0.2 trace/msg).
                ovr_mask = both_msg & msg_differ & log_overrides
                if ovr_mask.any():
                    assert log_vals is not None
                    overrides.extend((i, int(j)) for j in js[ovr_mask])
                    override_resources += int(res_diff[ovr_mask].sum())
                    ovr_trace = (
                        np.where(both_trace[ovr_mask], trace_vals[ovr_mask], msg_vals[ovr_mask])
                        if trace_vals is not None
                        else msg_vals[ovr_mask]
                    )
                    pair_sim[ovr_mask] = (
                        0.6 * log_vals[ovr_mask]
                        + 0.2 * msg_vals[ovr_mask]
                        + 0.2 * ovr_trace
                    )

                # Ветка 3: сообщения похожи (взвешенная комбинация каналов).
                same_msg = both_msg & ~msg_differ
                if same_msg.any():
                    msg_only = same_msg & ~both_trace & ~both_log
                    if msg_only.any():
                        pair_sim[msg_only] = msg_vals[msg_only]
                    weighted = same_msg & ~msg_only
                    if weighted.any():
                        w_msg = msg_vals[weighted]
                        w_sim = message_weight * w_msg
                        if trace_vals is not None:
                            w_sim = w_sim + trace_weight * np.where(
                                both_trace[weighted], trace_vals[weighted], w_msg,
                            )
                        else:
                            w_sim = w_sim + trace_weight * w_msg
                        if log_vals is not None:
                            w_sim = w_sim + log_weight * np.where(
                                both_log[weighted], log_vals[weighted], w_msg,
                            )
                        else:
                            w_sim = w_sim + log_weight * w_msg
                        pair_sim[weighted] = w_sim

            if has_any_fallback:
                assert trace_vals is not None
                fb = ~both_msg
                fb_sim = trace_vals[fb].copy()
                if log_weight > 0 and log_vals is not None:
                    fb_log = both_log[fb]
                    if fb_log.any():
                        fb_trace = both_trace[fb]
                        blended = np.where(
                            fb_trace,
                            trace_log_tw * trace_vals[fb] + trace_log_lw * log_vals[fb],
                            log_vals[fb],
                        )
                        fb_sim = np.where(fb_log, blended, fb_sim)
                pair_sim[fb] = fb_sim

            # Мягкий штраф за несовпадение step path (для пар, прошедших strict threshold).
            if step_row is not None:
                step_mask = has_step[js]
                if step_mask.any():
                    pen = np.where(
                        (log_weight > 0) & both_log[step_mask],
                        step_penalty_base * step_log_reduction,
                        step_penalty_base,
                    )
                    pair_sim[step_mask] = np.maximum(
                        0.0, pair_sim[step_mask] - pen * (1.0 - step_row[act[step_mask]]),
                    )

            row_condensed[act] = 1.0 - pair_sim
            if collect_stats:
                final_min = min(final_min, float(pair_sim.min()))
                final_max = max(final_max, float(pair_sim.max()))
                final_sum += float(pair_sim.sum())

        if collect_stats:
            final_stats = (final_min, final_sum / len(condensed), final_max)
            self._log_similarity_stats(message_sim, trace_sim, final_stats)
        np.clip(condensed, 0.0, 1.0, out=condensed)
        # Итоговые попарные расстояния нужны выбору примеров кластера (медоид и т. п.).
        self._last_condensed = condensed

        # Агломеративная кластеризация (complete linkage)
        linkage_matrix = linkage(condensed, method="complete")
        labels = fcluster(
            linkage_matrix,
            t=self._config.distance_threshold,
            criterion="distance",
        )
        result = [int(label) for label in labels.tolist()]
        self._last_near = self._near_pairs(message_sim, has_message, labels, condensed, reasons)

        held = held_by_key + (
            [pair for pair, kept in zip(shared, log_gate.held_by_shared(shared)) if kept]
            if log_gate is not None else [])
        self._last_gates = ClusteringGateStats(
            pairs=len(condensed),
            pairs_in_one_problem=sum(size * (size - 1) // 2 for size in Counter(result).values()),
            assertion_split=assertion_split,
            step_split=step_split,
            log_pairs=log_pairs,
            log_split=log_split,
            log_held_by_key=len(held_by_key),
            log_held_by_block=len(held) - len(held_by_key),
            log_held_merged=sum(result[i] == result[j] for i, j in held),
            message_split=message_split,
            resource_split=resource_split,
            log_override=len(overrides),
            log_override_resources=override_resources,
            log_override_merged=sum(result[i] == result[j] for i, j in overrides),
            held_test_pairs=held,
            override_test_pairs=overrides,
        )
        return result

    def _near_pairs(
        self,
        message_sim: _SimilarityMatrix,
        has_message: np.ndarray,
        labels: np.ndarray,
        condensed: np.ndarray,
        reasons: np.ndarray,
    ) -> list[tuple[int, int, str, int]]:
        """Пары кластеров с почти одинаковым текстом ошибки и что их развело.

        Близкие — хоть одна пара падений из двух кластеров с похожестью сообщений не ниже
        порога. Развело то правило, что чаще всего решило пары между кластерами с
        расстоянием выше порога (complete linkage: хватило бы одной такой пары).
        """
        n = len(labels)
        threshold = self._config.similarity_threshold
        counts: Counter[tuple[int, int]] = Counter()
        for i in range(n - 1):
            if not has_message[i]:
                continue
            la = int(labels[i])
            tail_labels = labels[i + 1 :]
            cand = has_message[i + 1 :] & (tail_labels != la)
            if not cand.any():
                continue
            offsets = np.flatnonzero(cand)
            sims = _row_values(message_sim, i, offsets + (i + 1))
            close_labels = tail_labels[offsets[sims >= threshold]]
            if len(close_labels) == 0:
                continue
            uniq_b, uniq_cnt = np.unique(close_labels, return_counts=True)
            for lb_raw, cnt in zip(uniq_b, uniq_cnt):
                lb = int(lb_raw)
                pair = (la, lb) if la < lb else (lb, la)
                counts[pair] += int(cnt)

        if not counts:
            return []
        members = {int(label): np.flatnonzero(labels == label) for label in np.unique(labels)}
        limit = self._config.distance_threshold
        result = []
        for (la, lb), pairs in sorted(counts.items()):
            a, b = np.meshgrid(members[la], members[lb], indexing="ij")
            lo, hi = np.minimum(a, b).ravel(), np.maximum(a, b).ravel()
            index = n * lo - lo * (lo + 1) // 2 + (hi - lo - 1)
            decided = Counter(int(code) for code in reasons[index][condensed[index] > limit])
            reason = min(decided, key=lambda code: (-decided[code], code)) if decided else 0
            result.append((la, lb, NEAR_REASONS[reason], pairs))
        return result

    def _pairwise_similarity(self, documents: list[str]) -> _SimilarityMatrix:
        """Компактная cosine similarity по списку документов (с точным IDF по полному N).

        Пустые документы не участвуют в векторизации и имеют similarity=0
        с любыми другими документами (кроме диагонали=1).
        """
        return _ChannelSimilarity(
            documents,
            max_features=self._config.tfidf_max_features,
            ngram_range=self._config.tfidf_ngram_range,
        )

    @staticmethod
    def _similarity_stats(matrix: _SimilarityMatrix) -> tuple[float, float, float]:
        """Вернуть min/avg/max по попарным similarity без диагонали."""
        if isinstance(matrix, _ChannelSimilarity):
            return matrix.stats()
        if matrix.shape[0] < 2:
            return 1.0, 1.0, 1.0

        values = matrix[np.triu_indices(matrix.shape[0], k=1)]
        if values.size == 0:
            return 1.0, 1.0, 1.0

        return float(values.min()), float(values.mean()), float(values.max())

    def _log_similarity_stats(
        self,
        message_sim: _SimilarityMatrix,
        trace_sim: _SimilarityMatrix,
        final_stats: tuple[float, float, float],
    ) -> None:
        """DEBUG-лог статистики similarity матриц для диагностики кластеризации."""
        if not logger.isEnabledFor(logging.DEBUG):
            return

        msg_min, msg_avg, msg_max = self._similarity_stats(message_sim)
        trace_min, trace_avg, trace_max = self._similarity_stats(trace_sim)
        final_min, final_avg, final_max = final_stats
        logger.debug(
            "Similarity stats: "
            "message(min=%.4f avg=%.4f max=%.4f), "
            "trace(min=%.4f avg=%.4f max=%.4f), "
            "final(min=%.4f avg=%.4f max=%.4f)",
            msg_min,
            msg_avg,
            msg_max,
            trace_min,
            trace_avg,
            trace_max,
            final_min,
            final_avg,
            final_max,
        )

    # --- Построение кластера ---

    def _build_cluster(
        self,
        indices: list[int],
        failures: list[FailedTestSummary],
    ) -> FailureCluster:
        """Создать FailureCluster из группы индексов."""
        group_failures = [failures[i] for i in indices]

        # Представитель: тест с самым длинным message; при равенстве — с явной ошибкой
        # в логе (чтобы fallback WARN/INFO без ERROR не заслонял тест с ERROR в сигнатуре),
        # затем меньший ID.
        representative = max(
            group_failures,
            key=lambda f: (
                len(f.status_message or ""),
                1 if _strict_error_events(f) > 0 else 0,
                -f.test_result_id,
            ),
        )

        member_ids = sorted(f.test_result_id for f in group_failures)

        # Сигнатура нужна для cluster_id; остальные поля модели не заполняются
        signature = ClusterSignature(
            message_pattern=(
                representative.status_message[:100]
                if representative.status_message
                else None
            ),
            category=representative.category,
        )

        label = self._generate_label(representative)
        correlation_selection = _select_cluster_correlation(representative)
        example_correlation: str | None = None
        example_correlation_test_id: int | None = None
        if correlation_selection is not None:
            example_correlation, example_correlation_test_id = correlation_selection

        return FailureCluster(
            cluster_id=self._generate_cluster_id(signature, member_ids),
            label=label,
            signature=signature,
            member_test_ids=member_ids,
            member_count=len(member_ids),
            representative_test_id=representative.test_result_id,
            example_message=representative.status_message,
            example_trace_snippet=_first_n_lines(
                representative.status_trace,
                self._config.trace_snippet_lines,
            ),
            example_step_path=representative.failed_step_path,
            example_correlation=example_correlation,
            example_correlation_test_id=example_correlation_test_id,
        )

    def _generate_label(self, representative: FailedTestSummary) -> str:
        """Сгенерировать метку кластера из представителя.

        Просто показываем текст ошибки — без парсинга exception type.
        """
        if representative.status_message:
            msg = representative.status_message.strip()
            if len(msg) > self._config.max_label_length:
                return msg[: self._config.max_label_length - 3] + "..."
            return msg

        if representative.status_trace:
            first_line = representative.status_trace.strip().split("\n", 1)[0]
            if len(first_line) > self._config.max_label_length:
                return first_line[: self._config.max_label_length - 3] + "..."
            return first_line

        if representative.category:
            return f"Категория: {representative.category}"

        # Имя, а не ID результата: метка попадает в сводку и отчёт, «Тест: 301» читателю
        # ничего не говорит (стенд Qwen, E03).
        return f"Тест: {representative.name or representative.test_result_id}"

    @staticmethod
    def _generate_cluster_id(
        signature: ClusterSignature,
        member_ids: list[int] | None = None,
    ) -> str:
        return generate_cluster_id(signature, member_ids)


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------


def generate_cluster_id(
    signature: ClusterSignature,
    member_ids: list[int] | None = None,
) -> str:
    """Детерминированный ID кластера на основе SHA-256 хеша сигнатуры.

    member_ids всегда включаются в хеш для гарантии уникальности,
    даже при совпадающих сигнатурах.
    """
    # Пустые слоты сохранены для стабильности cluster_id (раньше — exception_type и common_frames).
    components = [
        "",
        signature.category or "",
        "",
        signature.message_pattern or "",
    ]
    if member_ids:
        components.append("|".join(str(tid) for tid in sorted(member_ids)))
    raw = "\n".join(components)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# Код решения пары в ``_cluster_texts`` → причина в ``NearPair.reason``.
_REASON_ASSERTION, _REASON_STEP, _REASON_LOG, _REASON_MESSAGE, _REASON_RESOURCE = 1, 2, 3, 4, 5
# Близких пар в отчёте не больше: в run.json и в задания идёт только начало списка.
MAX_NEAR_PAIRS = 50


class _Distances:
    """Итоговое попарное расстояние двух падений из condensed-вектора кластеризации."""

    def __init__(self, indices: list[int], condensed: np.ndarray | None) -> None:
        self._position = {index: position for position, index in enumerate(indices)}
        self._n = len(indices)
        self._condensed = condensed

    def __call__(self, a: int, b: int) -> float:
        if a == b:
            return 0.0
        if self._condensed is None or a not in self._position or b not in self._position:
            return 1.0
        i, j = sorted((self._position[a], self._position[b]))
        return float(self._condensed[self._n * i - i * (i + 1) // 2 + (j - i - 1)])

    def row_sums(self, candidates: list[int], members: list[int]) -> dict[int, float]:
        """Векторная сумма расстояний от каждого ``candidate`` до всех ``members``."""
        if self._condensed is None:
            return {c: float(sum(1 for m in members if m != c)) for c in candidates}
        member_pos = np.asarray(
            [self._position.get(m, -1) for m in members], dtype=np.intp,
        )
        valid_members = member_pos >= 0
        valid_pos = member_pos[valid_members]
        invalid_count = int((~valid_members).sum())
        n = self._n
        condensed = self._condensed
        sums: dict[int, float] = {}
        for c in candidates:
            pos = self._position.get(c, -1)
            if pos < 0:
                sums[c] = float(sum(1 for m in members if m != c))
                continue
            other = valid_pos[valid_pos != pos]
            if len(other) == 0:
                sums[c] = float(invalid_count)
                continue
            lo = np.minimum(pos, other)
            hi = np.maximum(pos, other)
            flat = n * lo - lo * (lo + 1) // 2 + (hi - lo - 1)
            sums[c] = float(condensed[flat].sum()) + float(invalid_count)
        return sums


_DIGITS_RE = re.compile(r"\d+")
# HTTP-статус в логе: «HTTP 401», «HTTP/1.1 403», «HTTP статус: 401» (так пишет сам
# извлекатель), «status=401», «status="401"», «"status":401», «statusCode: 401»,
# «response_code=401», «POST /orders -> 401». За числом не должно идти буквы или дробной
# части: «response 401ms», «took 401.5s» — длительность, а не статус.
_HTTP_STATUS_RE = re.compile(
    r"\b(?:HTTP(?:/\d(?:\.\d)?)?(?:\s+(?:статус|status))?|статус|"
    r"(?:http[ _]?)?status(?:[ _]?code)?|response[ _]?code|code|returned|response)"
    r"[\"']?\s*[:=]?\s*[\"']?([1-5]\d\d)(?![\w]|\.\d)|->\s*([1-5]\d\d)(?![\w]|\.\d)",
    re.IGNORECASE,
)


def _log_codes(
    failure: FailedTestSummary,
    *,
    _filtered: str | None = None,
) -> tuple[str, ...]:
    """Коды ошибок из исходного лога: нормализованный уже заменил длинные числа на <NUM>."""
    if _filtered is not None:
        raw = _filtered
    else:
        raw = _prepare_log(failure).filtered
    http = {"http=" + (a or b) for a, b in _HTTP_STATUS_RE.findall(raw)}
    return tuple(sorted(set(numeric_codes(raw)) | set(error_field_codes(raw)) | http))


def _strict_error_events(failure: FailedTestSummary) -> int:
    """Сколько строгих событий-ошибок (``reports_error``) в секциях ``файл``/``журнал``."""
    return _count_error_events(failure, allow_fallback=False)


def _error_events(failure: FailedTestSummary) -> int:
    """Сколько событий-ошибок в логе теста (секции ``файл``, ``HTTP``, ``журнал``)."""
    return _count_error_events(failure, allow_fallback=not bool(failure.operation_logs))


def _count_error_events(failure: FailedTestSummary, *, allow_fallback: bool) -> int:
    if not failure.log_snippet:
        return 0
    snippet = failure.log_snippet
    if failure.log_selection_truncated:
        snippet = strip_log_selection_metadata(snippet)

    def _count_file_body(body: str) -> int:
        file_count = 0
        fallback_count = 0
        in_non_error = False
        actual_re = _fallback_actual_re(failure.status_message) if allow_fallback else None
        for raw in re.split(r"\n[ \t]*\n", body):
            mark, content = split_source_mark(raw.strip("\n"))
            if mark is None:
                continue
            events = list(iter_events(content))
            if any(event.kind != "plain" for event in events):
                non_error = all(
                    event.kind == "level" and not event.reports_error for event in events
                )
                in_non_error = events[-1].kind == "level" and not events[-1].reports_error
                if not non_error:
                    file_count += 1
                elif allow_fallback:
                    for ev in events:
                        lvl = (ev.level or "").upper()
                        txt = ev.text
                        if (
                            lvl in ("WARN", "WARNING")
                            and _FALLBACK_FAILURE_WARN_RE.search(txt)
                            and not _FALLBACK_TRANSIENT_WARN_RE.search(txt)
                        ) or (actual_re is not None and actual_re.search(txt)):
                            fallback_count += 1
                            break
            elif not in_non_error or has_error_fields(content):
                in_non_error = False
                file_count += 1
        if file_count == 0 and allow_fallback:
            return fallback_count
        return file_count

    headers = list(_LOG_SECTION_HEADER_RE.finditer(snippet))
    if not headers:
        return _count_file_body(snippet)

    count = 0
    for idx, match in enumerate(headers):
        section_type = match.group("section_type")
        body_start = match.end()
        body_end = headers[idx + 1].start() if idx + 1 < len(headers) else len(snippet)
        body = snippet[body_start:body_end].strip()
        if not body:
            continue
        if section_type == "файл":
            count += _count_file_body(body)
        elif section_type == "HTTP":
            body_lines = [line for line in body.splitlines() if line.strip()]
            if any(not line.strip().startswith("Корреляция:") for line in body_lines):
                count += 1
        elif section_type == "журнал":
            count += sum(1 for entry in _iter_journal_objects(body) if _is_journal_error_entry(entry))
    return count


def select_examples(
    indices: list[int],
    failures: list[FailedTestSummary],
    distance: Callable[[int, int], float],
    documents: tuple[list[str], list[str], list[str]],
    *,
    _filtered_logs: list[str] | None = None,
) -> list[ClusterExample]:
    """До трёх примеров кластера, детерминированно; ничья — меньший id теста.

    * ``typical`` — медоид (минимальная сумма расстояний до участников); если в кластере
      есть участники с непустым логом, медоид выбирается среди них, чтобы тест без лога
      не захватывал слот и не прятал отличие в логах;
    * ``different`` — самый далёкий от типичного среди тех, чьё сообщение, шаг или лог
      отличаются от всех уже выбранных после нормализации (логи — когда есть у обоих:
      нет лога — не отличие);
    * ``informative`` — среди остальных с событиями-ошибками и логом, отличным от всех
      уже выбранных, самый далёкий от выбранных примеров с логом (тайбрейк — больше
      событий-ошибок, затем меньший id).

    Кластер из одного теста или без различий — один пример.
    """
    def test_id(index: int) -> int:
        return failures[index].test_result_id

    if not indices:
        return []
    if len(indices) == 1:
        return [ClusterExample(role="typical", test_result_id=test_id(indices[0]))]

    messages, steps, raw_logs = documents
    has_log = {index: bool(raw_logs[index].strip()) for index in indices}
    # Номера строк, потоков, коротких id в логе (exec-1 / exec-7, Worker.java:40 / :41) — не
    # другая проблема: логи сравниваются без цифр, но с кодами ошибок (error_code=10001,
    # ORA-01017, HTTP 401) из исходного лога — разные коды остаются разными ошибками.
    logs = {
        index: (
            _DIGITS_RE.sub("#", raw_logs[index]),
            _log_codes(failures[index], _filtered=_filtered_logs[index])
            if _filtered_logs is not None
            else _log_codes(failures[index]),
        )
        for index in indices
    }
    with_logs = [i for i in indices if has_log[i]]
    typical_candidates = with_logs if with_logs else indices
    if isinstance(distance, _Distances):
        dist_sums = distance.row_sums(typical_candidates, indices)
        typical = min(typical_candidates, key=lambda i: (round(dist_sums[i], 12), test_id(i)))
    else:
        typical = min(
            typical_candidates,
            key=lambda i: (round(sum(distance(i, j) for j in indices), 12), test_id(i)),
        )
    chosen = [typical]
    examples = [ClusterExample(role="typical", test_result_id=test_id(typical))]

    def differs(a: int, b: int) -> bool:
        # Нет лога у одного из тестов — это не другая проблема: логи сравниваются, только
        # когда есть у обоих.
        both_logs = has_log[a] and has_log[b]
        return (messages[a] != messages[b] or steps[a] != steps[b]
                or (both_logs and logs[a] != logs[b]))

    # Самый далёкий среди отличающихся: по расстоянию отличие бывает не видно (сбой DNS
    # сравнивается без хостов), а другой хост — всё равно другой пример.
    rest = [i for i in indices if i not in chosen and all(differs(i, j) for j in chosen)]
    if rest:
        farthest = min(rest, key=lambda i: (-distance(typical, i), test_id(i)))
        chosen.append(farthest)
        examples.append(ClusterExample(role="different", test_result_id=test_id(farthest)))
    # Повторы уже выбранных логов исключаются до выбора: иначе дубликат с наибольшим числом
    # ошибок закрывал бы следующий, действительно другой лог.
    err_counts: dict[int, int] = {}
    others: list[int] = []
    for i in indices:
        if i in chosen or not all(logs[i] != logs[j] for j in chosen):
            continue
        count = _error_events(failures[i])
        if count > 0:
            err_counts[i] = count
            others.append(i)
    if others:
        chosen_with_logs = [j for j in chosen if has_log[j]] or chosen
        richest = min(
            others,
            key=lambda i: (
                -round(min(distance(i, j) for j in chosen_with_logs), 9),
                -err_counts[i],
                test_id(i),
            ),
        )
        examples.append(ClusterExample(role="informative", test_result_id=test_id(richest)))
    return examples


def _first_n_lines(text: str | None, n: int) -> str | None:
    """Вернуть первые n строк текста или None."""
    if not text:
        return None
    lines = text.strip().splitlines()[:n]
    return "\n".join(lines)
