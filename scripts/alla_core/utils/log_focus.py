"""Отбор логов при выгрузке и под лимит задания по связи с ошибкой.

``log_snippet`` теста — секции ``--- [<тип>: <имя>] ---`` из разных вложений;
внутри секции блоки разделены пустой строкой (``[ERROR]``-строка вместе со
своим стек-трейсом, HTTP-сигналы, JSON-журнал). Если всё не помещается в
лимит, лог не режется по началу: блоки ранжируются по пересечению с текстом
ошибки (ID запросов весят больше слов), а оставшееся место занимают самые
ранние блоки — первопричина часто не имеет общих слов с assertion. Порядок
событий сохраняется, пропуски и не вошедшие вложения помечаются.
"""

from __future__ import annotations

import heapq
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from alla_core.utils.log_events import (
    ERROR_LEVELS,
    SOURCE_MARK_RE,
    LogEvent,
    has_error_fields,
    iter_events,
)

FOCUS_NOTE = "[лог сокращён: отобраны блоки по связи с ошибкой, пропуски помечены]"
CONTEXT_LINES = 4
ID_WEIGHT = 3.0
ERROR_HINT_BONUS = 0.5
MIN_FRAGMENT_CHARS = 80
LINE_HEAD_CHARS = 120

PRIORITY_LOW = 0    # обычные записи лога (INFO/DEBUG/TRACE/NOTICE) и их продолжения
PRIORITY_WARN = 1   # предупреждения (WARN/WARNING/WRN) и их продолжения
PRIORITY_HIGH = 2   # события-ошибки, поля ошибки и прочие секции (HTTP, не-лог)

_WARN_LEVELS = frozenset({"WARN", "WARNING", "WRN"})
_JSON_LEVEL_KEYS = frozenset({"level", "loglevel", "severity", "lvl", "log_level"})
_JSON_LOW_LEVELS = frozenset({
    "INFO", "INFORMATION", "INF", "DEBUG", "DBG", "TRACE", "NOTICE",
    "FINE", "FINER", "FINEST", "CONFIG", "VERBOSE", "VRB",
})
_JSON_NUMERIC_ERROR_LEVELS = frozenset({3, 4, 5, 50, 60})
_JSON_NUMERIC_WARN_LEVELS = frozenset({2, 40})
_JSON_NUMERIC_LOW_LEVELS = frozenset({-1, 0, 1, 10, 20, 30})
_JSON_EXCEPTION_KEYS = frozenset({"exception", "stacktrace", "stack_trace", "stack", "throwable"})
_JSON_OK_VALUES = frozenset({"", "null", "none", "nil", "ok", "success", "false", "0"})

_SECTION_HEADER_RE = re.compile(r"^--- \[[^\]:\s][^\]:]*?: .+?\] ---$", re.MULTILINE)
_BLOCK_SPLIT_RE = re.compile(r"\n[ \t]*\n")
_EXTRACTION_MARKER_RE = re.compile(
    r"^\[\.\.\. обрезано: было \d+ символов, оставлено \d+ \.\.\.\]$"
)
_SKIPPED_MARKER_RE = re.compile(r"^\[… пропущено блоков: (?:\d+|\?), строк: (?:\d+|\?) …\]$")
_ERROR_HINT_RE = re.compile(
    r"\b(?:ERROR|FATAL|SEVERE|CRITICAL)\b|\w(?:Exception|Error)\b|Caused by|Traceback"
    r"|\bfail(?:ed|ure)\b",
    re.IGNORECASE,
)
_ERROR_FIELD_ANCHOR_RE = re.compile(
    r"[A-Za-z0-9_]*(?:error|err|fault)_?(?:code|message|msg|text|description|desc|string)"
    r"[\"']?\s*[:=>]",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"\b[^\W\d_]\w{2,}\b")
_ID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
    r"|\b[0-9a-f]{16,}\b"
    r"|\b[a-z]{1,8}(?:-[a-z]{1,8})*-\d{1,8}\b"
    r"|\b\d{5,}\b",
    re.IGNORECASE,
)
_STOP_WORDS = frozenset({
    "error", "errors", "exception", "failed", "failure", "fail", "expected",
    "actual", "assert", "assertion", "assertionerror", "java", "lang", "null",
    "true", "false", "with", "from", "that", "this", "test", "tests", "caused",
    "info", "warn", "warning", "debug", "trace", "http", "https", "status",
    "code", "message", "value", "while", "when", "then", "none", "unknown",
    "the", "and", "for", "not", "but", "are", "was", "has", "had", "can",
    "may", "all", "any", "one", "two", "get", "got", "put", "run", "set",
    "new", "old", "out", "off", "too", "use", "via", "per", "its", "our",
    "you", "see", "end", "try", "now", "log", "org", "com", "net", "src",
    "ошибка", "ошибки", "ошибку", "было", "была", "ожидалось", "получено",
    "или", "для", "при", "под", "над", "без", "про", "как", "что", "это",
    "все", "всё", "его", "она", "оно", "они", "был", "нет", "уже", "ещё",
    "еще", "так", "там", "тут", "вот", "раз",
})


@dataclass
class _Block:
    section: int
    position: int
    text: str
    score: float
    lines: int | None
    gap: bool = False
    header: str | None = None
    source_position: int = 0
    source_total: int = 0
    # 2 — события-ошибки и прочие секции (HTTP, не-лог); 1 — WARN; 0 — INFO/DEBUG.
    priority: int = PRIORITY_HIGH

    @property
    def cost(self) -> int:
        return len(self.text) + 2  # блоки разделяются пустой строкой


def error_tokens(text: str) -> dict[str, float]:
    """Токены текста ошибки с весами: ID запросов ×3, значимые слова ×1."""
    tokens: dict[str, float] = {}
    for word in _WORD_RE.findall(text.lower()):
        if word not in _STOP_WORDS:
            tokens[word] = 1.0
    for identifier in _ID_RE.findall(text.lower()):
        tokens[identifier] = ID_WEIGHT
    return tokens


_TRACE_CAUSE_LINE_RE = re.compile(
    r"^\s*(?:Caused by:|E\s+\S|[A-Za-z_][\w.]*(?:Exception|Error|Throwable)\b(?::|\s|$))",
)


def selection_error_text(message: str | None, trace: str | None, correlation: str | None) -> str:
    """Общий контекст отбора: сообщение, первые 20 строк трейса + глубокие ``Caused by``/исключения, корреляция."""
    trace_lines = (trace or "").splitlines()
    picked: list[str] = list(trace_lines[:20])
    extra_causes = [
        line for line in trace_lines[20:]
        if _TRACE_CAUSE_LINE_RE.match(line)
    ]
    picked.extend(extra_causes[-10:])
    parts = [message or "", "\n".join(picked), correlation or ""]
    return "\n".join(part for part in parts if part)


def _is_gap_marker(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped == "[…]" or _SKIPPED_MARKER_RE.fullmatch(stripped))


def _take_extraction_footer(snippet: str) -> tuple[str, str | None]:
    """Только последняя непустая строка может быть итоговой пометкой ядра."""
    lines = snippet.splitlines(keepends=True)
    index = len(lines) - 1
    while index >= 0 and not lines[index].strip():
        index -= 1
    if index >= 0 and _EXTRACTION_MARKER_RE.fullmatch(lines[index].strip()):
        footer = lines.pop(index).strip()
        return "".join(lines), footer
    return snippet, None


def strip_log_selection_metadata(snippet: str) -> str:
    """Убрать standalone-пометки только из заведомо сокращённого ядром лога."""
    snippet, _footer = _take_extraction_footer(snippet)
    return "".join(line for line in snippet.splitlines(keepends=True) if not _is_gap_marker(line))


def _order_by_priority(blocks: list[_Block]) -> list[_Block]:
    """Упорядочить блоки по ``(-priority, -score)``; внутри ничьей чередовать голову и хвост
    (``0, n-1, 1, n-2, …``), чтобы без пересечения с ошибкой сохранялись и первые блоки
    (первопричина), и хвост лога в момент падения."""
    groups: dict[tuple[int, float], list[_Block]] = {}
    for block in blocks:
        if not block.gap:
            groups.setdefault((block.priority, block.score), []).append(block)
    ordered: list[_Block] = []
    for key in sorted(groups, key=lambda item: (-item[0], -item[1])):
        group = groups[key]
        left, right = 0, len(group) - 1
        while left <= right:
            ordered.append(group[left])
            if left != right:
                ordered.append(group[right])
            left += 1
            right -= 1
    return ordered


def _rendered_lines(text: str) -> int:
    """Сколько строк займёт блок в ``clusters/NN.md`` (с учётом пустой строки-разделителя)."""
    mark, _ = _split_source_mark(text)
    base = text.count("\n") + 1
    return base if mark is not None else base + 1


def _cap_block_lines(text: str, max_lines: int) -> str:
    """Урезать одиночный крупный низкоприоритетный блок по числу строк, сохранив голову, хвост и пометку."""
    if max_lines <= 0 or _rendered_lines(text) <= max_lines:
        return text
    mark, body = _split_source_mark(text)
    body_lines = body.split("\n")
    allowed = max(3, max_lines - 1)
    if len(body_lines) <= allowed:
        return text
    head_n = max(1, (allowed - 1) // 2)
    tail_n = max(1, allowed - 1 - head_n)
    trimmed = "\n".join([*body_lines[:head_n], "[…]", *body_lines[-tail_n:]])
    return f"{mark}\n{trimmed}" if mark is not None else trimmed


def focus_log(
    snippet: str,
    error_text: str,
    budget: int,
    *,
    log_selection_truncated: bool = False,
    block_overhead: int = 0,
    low_priority_budget: int | None = None,
    low_priority_max_lines: int | None = None,
) -> str:
    """Вернуть лог не длиннее ``budget`` символов (короткий — без изменений).

    ``block_overhead`` — стоимость заголовка одного куска (например, ``--- [S99 · …] ---``),
    чтобы вызывающий (``cluster_task.fit_log``) уложился в бюджет за один проход: итог
    выдерживает ``len(result) + число_выбранных_блоков * block_overhead <= budget``.

    ``low_priority_budget`` / ``low_priority_max_lines`` — отдельный потолок для чистых
    низкоприоритетных блоков (``INFO``/``DEBUG``, ``priority == PRIORITY_LOW``): события
    ``ERROR`` и ``WARN`` сохраняют полный ``budget``, а повторяющийся ``INFO``-шум не
    раздувает ``clusters/NN.md`` за пределы одного ``read_file``.
    """
    extra = max(0, block_overhead)
    if (
        extra == 0
        and len(snippet) <= budget
        and (low_priority_budget is None or len(snippet) <= low_priority_budget)
        and (low_priority_max_lines is None or snippet.count("\n") + 2 <= low_priority_max_lines)
    ):
        return snippet
    tokens = error_tokens(error_text)
    raw_snippet = snippet
    footer = None
    if log_selection_truncated:
        snippet, footer = _take_extraction_footer(snippet)
        snippet = snippet.rstrip("\n")
    sections = _split_sections(snippet)
    blocks: list[_Block] = []
    originals: dict[int, str] = {}
    half_budget = max(MIN_FRAGMENT_CHARS, (budget - extra) // 2) if extra else budget // 2
    for section_index, (_header, texts) in enumerate(sections):
        continuation_priority: int | None = None
        for original in texts:
            # Старые пропуски — метаданные, а не важные блоки. Они объединяются
            # с новыми пропусками при render; единственная закрепляемая пометка — footer.
            if log_selection_truncated:
                pieces = re.split(r"(?m)^(\[…\]|\[… пропущено блоков: (?:\d+|\?), строк: (?:\d+|\?) …\])[ \t]*$", original)
            else:
                pieces = [original]
            for piece in pieces:
                if not piece.strip():
                    continue
                position = len(blocks)
                if log_selection_truncated and _is_gap_marker(piece):
                    # Внутрисобытийный «[…]» из _shrink_lines не меняет принадлежность
                    # продолжения к текущей обычной записи; сбрасывают только межблочные
                    # пропуски («[… пропущено блоков: …]» или самостоятельный блок «[…]»).
                    if piece.strip() != "[…]" or original.strip() == "[…]":
                        continuation_priority = None
                    blocks.append(_Block(section_index, position, "", 0.0, None, gap=True))
                    continue
                block_priority, continuation_priority = _classify_block(
                    piece, continuation_priority=continuation_priority,
                )
                originals[position] = piece
                text = piece.strip("\n")
                blocks.append(_Block(
                    section_index, position, text,
                    _block_score(piece, tokens, priority=block_priority),
                    piece.count("\n") + 1, priority=block_priority,
                ))

    non_gap_count = sum(1 for b in blocks if not b.gap)
    low_blocks = [b for b in blocks if not b.gap and b.priority == PRIORITY_LOW]
    low_over_budget = (
        low_priority_budget is not None
        and sum(b.cost + extra for b in low_blocks) > low_priority_budget
    )
    low_over_lines = (
        low_priority_max_lines is not None
        and sum(_rendered_lines(b.text) for b in low_blocks) > low_priority_max_lines
    )
    if (
        len(raw_snippet) + non_gap_count * extra <= budget
        and not low_over_budget
        and not low_over_lines
    ):
        return raw_snippet

    base_overhead = _overhead(sections) + (len(footer) + 2 if footer else 0)
    max_single = max(MIN_FRAGMENT_CHARS, budget - base_overhead - extra - 2)
    capped_costs = {
        b.position: min(len(b.text), half_budget) + 2 + extra
        for b in blocks if not b.gap
    }
    low_max_single = (
        max(MIN_FRAGMENT_CHARS, low_priority_budget - extra - 2)
        if low_priority_budget is not None
        else None
    )
    low_half = (
        max(MIN_FRAGMENT_CHARS, (low_priority_budget - extra) // 2)
        if low_priority_budget is not None
        else None
    )
    low_capped_costs = (
        {b.position: min(len(b.text), low_half) + 2 + extra for b in low_blocks}
        if low_half is not None
        else {}
    )
    for block in blocks:
        if block.gap:
            continue
        # Считаем конкуренцию только с блоками не ниже нашего приоритета, чтобы пачка INFO
        # (priority=0) не урезала единственный крупный ERROR/WARN-блок до half_budget.
        other_cost = sum(
            capped_costs[other.position]
            for other in blocks
            if not other.gap and other.position != block.position and other.priority >= block.priority
        )
        block_limit = min(max_single, max(half_budget, budget - base_overhead - extra - 2 - other_cost))
        if (
            block.priority == PRIORITY_LOW
            and low_priority_budget is not None
            and low_max_single is not None
            and low_half is not None
        ):
            other_low_cost = sum(
                low_capped_costs[other.position]
                for other in low_blocks
                if other.position != block.position
            )
            low_limit = min(
                low_max_single,
                max(low_half, low_priority_budget - extra - 2 - other_low_cost),
            )
            block_limit = min(block_limit, low_limit)
        if len(block.text) > block_limit:
            block.text = _shrink_block(block.text, tokens, block_limit)
        if (
            block.priority == PRIORITY_LOW
            and low_priority_max_lines is not None
            and _rendered_lines(block.text) > low_priority_max_lines
        ):
            block.text = _cap_block_lines(block.text, low_priority_max_lines)

    priority = _order_by_priority(blocks)
    chosen: list[_Block] = []
    available = budget - _overhead(sections) - (len(footer) + 2 if footer else 0)
    low_available = (
        min(available, low_priority_budget)
        if low_priority_budget is not None
        else None
    )
    low_lines_left = low_priority_max_lines
    for block in priority:
        block_cost = block.cost + extra
        if block_cost > available:
            continue
        if block.priority == PRIORITY_LOW:
            if low_available is not None and block_cost > low_available:
                continue
            block_lines = _rendered_lines(block.text)
            if low_lines_left is not None and block_lines > low_lines_left:
                continue
            if low_available is not None:
                low_available -= block_cost
            if low_lines_left is not None:
                low_lines_left -= block_lines
        chosen.append(block)
        available -= block_cost

    result = _render(sections, blocks, {b.position for b in chosen}, footer=footer)
    while len(result) + len(chosen) * extra > budget and chosen:
        chosen.pop()  # сначала уходят наименее важные
        result = _render(sections, blocks, {b.position for b in chosen}, footer=footer)
    if not chosen and priority:
        # Лимит меньше заголовков и маркеров: лучше фрагмент самого важного
        # блока (из исходного текста), чем одни пометки о пропусках. Если
        # пояснение съест почти весь лимит — без него: обрезку и так видно по «…».
        best = originals[priority[0].position].strip("\n")
        effective_budget = budget
        if priority[0].priority == PRIORITY_LOW and low_priority_budget is not None:
            effective_budget = min(budget, max(MIN_FRAGMENT_CHARS, low_priority_budget))
        # Footer не должен вытеснить весь полезный текст. Tiny-budget fallback
        # может опустить заголовки промпта, но всегда выбирает настоящий блок.
        footer_suffix = f"\n\n{footer}" if footer else ""
        fallback_budget = (
            effective_budget - extra
            if extra and effective_budget - extra >= MIN_FRAGMENT_CHARS
            else effective_budget
        )
        room = fallback_budget - len(FOCUS_NOTE) - 2 - len(footer_suffix)
        if room >= MIN_FRAGMENT_CHARS:
            return f"{FOCUS_NOTE}\n\n{_marked_fragment(best, tokens, room)}{footer_suffix}"
        room = fallback_budget - len(footer_suffix)
        if footer and room >= MIN_FRAGMENT_CHARS:
            return _marked_fragment(best, tokens, room) + footer_suffix
        return _marked_fragment(best, tokens, fallback_budget)
    return result if len(result) <= budget else result[: budget - 1] + "…"


_NOT_SELECTED_RE = re.compile(r"^\[вложение не вошло в лимит задания: (?:\d+|\?) строк\]$")


@dataclass(frozen=True)
class LogPiece:
    """Блок отобранного лога по порядку: заголовок секции и текст блока.

    ``meta`` — служебная пометка отбора (пропуски, «не вошло», пояснение и итог
    обрезки), а не текст лога.
    """

    header: str | None
    text: str
    meta: bool


def is_selection_note(block: str) -> bool:
    """Блок — служебная пометка отбора, а не строки лога."""
    stripped = block.strip()
    return (stripped == FOCUS_NOTE or _is_gap_marker(stripped)
            or bool(_NOT_SELECTED_RE.fullmatch(stripped))
            or bool(_EXTRACTION_MARKER_RE.fullmatch(stripped)))


def log_pieces(snippet: str) -> list[LogPiece]:
    """Блоки лога (результат :func:`focus_log` или ``log_snippet``) с их секциями."""
    return [
        LogPiece(header, block, is_selection_note(block))
        for header, blocks in _split_sections(snippet)
        for block in blocks
    ]


def split_source_mark(text: str) -> tuple[str | None, str]:
    """Пометка строк источника в начале блока и остальной текст."""
    return _split_source_mark(text)


def _split_sections(snippet: str) -> list[tuple[str | None, list[str]]]:
    matches = list(_SECTION_HEADER_RE.finditer(snippet))
    if not matches:
        return [(None, _split_blocks(snippet))]
    sections: list[tuple[str | None, list[str]]] = []
    preamble = snippet[: matches[0].start()]
    if preamble.strip():
        sections.append((None, _split_blocks(preamble)))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(snippet)
        sections.append((match.group(0), _split_blocks(snippet[match.end():end])))
    return sections


def _expand_json_array_block(block: str) -> list[str]:
    """Развернуть многострочный JSON-массив объектов (например, секцию ``журнал``) в
    отдельные JSON-объекты, чтобы отбор не резал одну запись пополам построчно."""
    stripped = block.strip()
    if "\n" not in stripped or not (stripped.startswith("[") and stripped.endswith("]")):
        return [block]
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return [block]
    if not isinstance(parsed, list) or len(parsed) < 2 or not all(isinstance(x, dict) for x in parsed):
        return [block]
    return [json.dumps(item, ensure_ascii=False, indent=2) for item in parsed]


def _split_blocks(body: str) -> list[str]:
    blocks: list[str] = []
    for raw in _BLOCK_SPLIT_RE.split(body):
        if not raw.strip():
            continue
        blocks.extend(_expand_json_array_block(raw.strip("\n")))
    return blocks


def _score(text: str, tokens: dict[str, float]) -> float:
    if not tokens:
        return 0.0
    present = set(_WORD_RE.findall(text.lower())) | set(_ID_RE.findall(text.lower()))
    return sum(weight for token, weight in tokens.items() if token in present)


def _classify_json_object(body: str) -> int | None:
    """Приоритет многострочного JSON-объекта журнала: 2 — ошибка/поля ошибки, 1 — WARN, 0 — INFO/DEBUG."""
    stripped = body.strip()
    if "\n" not in stripped or not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        obj = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    if has_error_fields(stripped):
        return PRIORITY_HIGH
    found_warn_level = False
    found_low_level = False
    for key, val in obj.items():
        kl = str(key).lower()
        if kl in _JSON_LEVEL_KEYS:
            if isinstance(val, str):
                upper = val.strip().upper()
                if upper in ERROR_LEVELS:
                    return PRIORITY_HIGH
                if upper in _WARN_LEVELS:
                    found_warn_level = True
                elif upper in _JSON_LOW_LEVELS:
                    found_low_level = True
            elif isinstance(val, int) and not isinstance(val, bool):
                if val in _JSON_NUMERIC_ERROR_LEVELS:
                    return PRIORITY_HIGH
                if val in _JSON_NUMERIC_WARN_LEVELS:
                    found_warn_level = True
                elif val in _JSON_NUMERIC_LOW_LEVELS:
                    found_low_level = True
        elif kl in _JSON_EXCEPTION_KEYS and val is not None:
            if isinstance(val, str):
                if val.strip().lower() not in _JSON_OK_VALUES:
                    return PRIORITY_HIGH
            elif val:
                return PRIORITY_HIGH
    if found_warn_level:
        return PRIORITY_WARN
    if found_low_level:
        return PRIORITY_LOW
    return None


def _event_priority(event: LogEvent) -> int:
    if event.kind != "level" or event.reports_error:
        return PRIORITY_HIGH
    if event.level and event.level.upper() in _WARN_LEVELS:
        return PRIORITY_WARN
    return PRIORITY_LOW


def _classify_block(text: str, *, continuation_priority: int | None) -> tuple[int, int | None]:
    """Приоритет блока (2 — ошибка или не-лог, 1 — WARN, 0 — INFO/DEBUG) и приоритет
    продолжения для следующего абзаца той же секции.

    Ошибки лога (уровень ошибки, Traceback, исключение, поля ошибки ответа) всегда идут
    выше WARN, а WARN — выше обычных записей (INFO/DEBUG), даже если в INFO больше общих
    слов с текстом ошибки теста.
    """
    _, body = _split_source_mark(text)
    events = list(iter_events(body))
    if any(event.kind != "plain" for event in events):
        block_priority = max(_event_priority(event) for event in events)
        last = events[-1]
        tail_cont: int | None = None
        if last.kind == "level" and not last.reports_error:
            tail_cont = (
                PRIORITY_WARN
                if last.level and last.level.upper() in _WARN_LEVELS
                else PRIORITY_LOW
            )
        return block_priority, tail_cont
    json_priority = _classify_json_object(body)
    if json_priority is not None:
        return json_priority, None
    if continuation_priority is not None and not has_error_fields(body):
        return continuation_priority, continuation_priority
    return PRIORITY_HIGH, None


def _block_score(text: str, tokens: dict[str, float], *, priority: int = PRIORITY_HIGH) -> float:
    """Пересечение с ошибкой + небольшой бонус блокам с явной ошибкой приложения.

    Бонус меньше одного совпавшего слова: он лишь поднимает ERROR-блоки над
    «шумом» (HTTP-сигналы, INFO-журнал), когда пересечения нет ни у кого. Поля ошибки
    ответа (``"errorCode":6``) — та же явная ошибка, хоть запись и INFO. Для обычных
    записей лога (``priority == PRIORITY_LOW``) бонус не ставится, чтобы слово ``error``
    в тексте INFO не поднимало его над более ранними записями.
    """
    bonus = ERROR_HINT_BONUS if priority > PRIORITY_LOW and _has_error_hint(text) else 0.0
    return _score(text, tokens) + bonus


def _has_error_hint(text: str) -> bool:
    return bool(_ERROR_HINT_RE.search(text)) or has_error_fields(text)


def _split_source_mark(text: str) -> tuple[str | None, str]:
    """Пометка строк источника в начале блока и остальной текст."""
    first, newline, rest = text.partition("\n")
    if newline and SOURCE_MARK_RE.fullmatch(first):
        return first, rest
    return None, text


def _with_mark(text: str, limit: int, shrink: Callable[[str, int], str]) -> str:
    """Сократить блок, сохранив пометку источника целиком или не оставив от неё ничего.

    Обрезанная пометка перестаёт распознаваться и попала бы в материал сигнатуры и
    признак базы знаний как строка лога.
    """
    mark, body = _split_source_mark(text)
    if mark is None:
        return shrink(text, limit)
    room = limit - len(mark) - 1
    if room < MIN_FRAGMENT_CHARS:
        return shrink(body, limit)
    return f"{mark}\n{shrink(body, room)}"


def _shrink_block(text: str, tokens: dict[str, float], limit: int) -> str:
    """Сократить огромный блок; пометка источника сохраняется целиком (или убирается)."""
    return _with_mark(text, limit, lambda body, room: _shrink_lines(body, tokens, room))


def _marked_fragment(text: str, tokens: dict[str, float], room: int) -> str:
    return _with_mark(text, room, lambda body, size: _fragment(body, tokens, size))


def _shrink_lines(text: str, tokens: dict[str, float], limit: int) -> str:
    """Сократить огромный блок до значимых строк и их контекста.

    Значимые строки — совпадающие с текстом ошибки; если таких нет (assertion
    не пересекается с логом) — строки с явными ошибками приложения; если нет
    и их — начало блока, сколько поместится.
    """
    if limit <= 4:
        return text[:max(0, limit - 1)] + ("…" if limit > 0 else "")
    lines = text.split("\n")
    error_anchors = [i for i, line in enumerate(lines) if _has_error_hint(line)]
    token_anchors = [i for i, line in enumerate(lines) if _score(line, tokens) > 0]
    if error_anchors:
        # Внутри большого блока (например, JSON-журнала) строки с явной ошибкой имеют
        # приоритет над обычными совпадениями по словам ассерта: сначала гарантируем окна
        # вокруг ошибок, а остальные совпадения добавляем только если хватает лимита.
        anchors = list(error_anchors)
        error_set = set(error_anchors)
        extra = [i for i in token_anchors if i not in error_set]
        keep: set[int] = {0}
        for index in anchors:
            keep.update(range(max(0, index - CONTEXT_LINES),
                              min(len(lines), index + CONTEXT_LINES + 1)))
        used = sum(
            min(len(lines[i]), LINE_HEAD_CHARS if i < anchors[0] else len(lines[i])) + 5
            for i in keep
        )
        for index in extra:
            window = [
                i for i in range(max(0, index - CONTEXT_LINES),
                                 min(len(lines), index + CONTEXT_LINES + 1))
                if i not in keep
            ]
            added = sum(len(lines[i]) + 5 for i in window)
            if used + added <= limit - 20:
                keep.update(window)
                anchors.append(index)
                used += added
        anchors.sort()
    else:
        anchors = token_anchors
        keep = {0}
        for index in anchors:
            keep.update(range(max(0, index - CONTEXT_LINES),
                              min(len(lines), index + CONTEXT_LINES + 1)))
    signaled = bool(anchors)
    if not anchors:
        anchors = list(range(len(lines)))  # начало блока, дальше отрежет лимит
        keep = set(anchors)
    # Последующие signal lines получают место даже когда первая строка сама
    # является anchor с огромным payload. Для длинных строк резервируем fragment.
    signal_costs = [0] * (len(anchors) + 1) if signaled else []
    if signaled:
        for offset in range(len(anchors) - 1, -1, -1):
            signal_costs[offset] = min(limit // 2, signal_costs[offset + 1]
                                       + min(len(lines[anchors[offset]]), MIN_FRAGMENT_CHARS) + 6)
    anchor_cursor = 0
    kept: list[str] = []
    previous = -1
    size = 0
    for index in sorted(i for i in keep if 0 <= i < len(lines)):
        while anchor_cursor < len(anchors) and anchors[anchor_cursor] <= index:
            anchor_cursor += 1
        prefix = "[…]\n" if index != previous + 1 else ""
        piece = lines[index]
        room = limit - 4 - size - len(prefix) - 1
        later_signal = signaled and anchor_cursor < len(anchors)
        # Один доступный бюджет и для full append, и для fragment: даже короткий
        # context не может потратить зарезервированное место следующих anchors.
        reserve = signal_costs[anchor_cursor] + 7 if later_signal else 0
        fragment_room = max(0, room - reserve)
        before_first = signaled and index < anchors[0]
        if before_first:
            fragment_room = min(LINE_HEAD_CHARS, fragment_room)
        if len(piece) > fragment_room:
            # Строка целиком не помещается (например, [ERROR] с огромным
            # payload) — оставляем её значимый фрагмент, а не теряем совсем.
            # Первую значимую строку сохраняем при любом месте, остальные —
            # только если фрагмент выйдет осмысленной длины.
            if (fragment_room >= MIN_FRAGMENT_CHARS
                    or ((not kept or before_first) and fragment_room > 0)):
                fragment = _fragment(piece, tokens, fragment_room)
                kept.append(prefix + fragment)
                size += len(prefix) + len(fragment) + 1
                previous = index
            if later_signal:
                continue
            break
        kept.append(prefix + piece)
        size += len(prefix) + len(piece) + 1
        previous = index
    if previous < len(lines) - 1:
        kept.append("[…]")
    return "\n".join(kept)


def _fragment(text: str, tokens: dict[str, float], room: int) -> str:
    """Фрагмент длинного текста не длиннее ``room`` с пометками обрезки «…».

    Начало строки — время, уровень, логгер — сохраняется всегда (``head``); окно строится
    вокруг первого значимого совпадения **после** ``head`` (приоритет у слов ошибки и
    ``_ERROR_HINT_RE`` над корреляционными ID, которые обычно стоят в начале строки).
    """
    if room <= 0:
        return ""
    if len(text) <= room:
        return text
    if room <= 4:
        return text[:room - 1] + "…"
    width = room - 1  # место под «…» в конце
    head = min(LINE_HEAD_CHARS, width // 4)
    lowered = text.lower()
    word_hits: list[int] = []
    id_hits: list[int] = []
    for token, weight in tokens.items():
        pos = lowered.find(token, head)
        if pos >= 0:
            (id_hits if weight >= ID_WEIGHT else word_hits).append(pos)
    hint = _ERROR_HINT_RE.search(text, head)
    field_hint = _ERROR_FIELD_ANCHOR_RE.search(text, head)
    # Приоритет якоря после head: слова ошибки теста > поля ошибки ответа > общий маркер
    # уровня/исключения > корреляционный ID (он обычно уже есть в префиксе head).
    if word_hits:
        anchor = min(word_hits)
    elif field_hint is not None:
        anchor = field_hint.start()
    elif hint is not None:
        anchor = hint.start()
    elif id_hits:
        anchor = min(id_hits)
    else:
        # Фолбэк: совпадения в пределах префикса уже видны в ``head``.
        anchor = 0
    start = max(0, anchor - width // 4)
    if start <= head:
        return text[:width] + "…"
    body = width - head - 3  # « … » между началом и окном
    start = min(start, len(text) - body)
    end = start + body
    return text[:head] + " … " + text[start:end] + ("…" if end < len(text) else "")


def _overhead(sections: list[tuple[str | None, list[str]]]) -> int:
    headers = sum(len(header) + 2 for header, _ in sections if header)
    return len(FOCUS_NOTE) + 2 + headers + 60 * len(sections)


def _render(
    sections: list[tuple[str | None, list[str]]],
    blocks: list[_Block],
    chosen: set[int],
    *,
    show_note: bool = True,
    footer: str | None = None,
) -> str:
    parts = [FOCUS_NOTE] if show_note else []
    by_section: dict[int, list[_Block]] = {}
    for block in blocks:
        by_section.setdefault(block.section, []).append(block)
    for section_index, (header, _texts) in enumerate(sections):
        own = by_section.get(section_index, [])
        lines: list[str] = [header] if header else []
        if not any(block.position in chosen for block in own):
            total = "?" if any(block.lines is None for block in own) else sum(block.lines or 0 for block in own)
            lines.append(f"[вложение не вошло в лимит задания: {total} строк]")
            parts.append("\n".join(lines))
            continue
        body: list[str] = []
        skipped: list[_Block] = []
        for block in own:
            if block.position in chosen:
                if skipped:
                    body.append(_skipped_marker(skipped))
                    skipped = []
                body.append(block.text)
            else:
                skipped.append(block)
        if skipped:
            body.append(_skipped_marker(skipped))
        lines.append("\n\n".join(body))
        parts.append("\n".join(lines))
    if footer:
        parts.append(footer)
    return "\n\n".join(parts)


def _skipped_marker(skipped: list[_Block]) -> str:
    unknown = any(block.gap for block in skipped)
    lines = "?" if unknown else sum(block.lines or 0 for block in skipped)
    count = "?" if unknown else len(skipped)
    return f"[… пропущено блоков: {count}, строк: {lines} …]"


@dataclass
class _RetainedSource:
    header: str
    total: int
    positions: set[int] = field(default_factory=set)
    text_chars: int = 0
    gaps: int = 1  # изначально пропущена вся секция

    @property
    def size(self) -> int:
        units = len(self.positions) + self.gaps
        return (len(self.header) + 1 + self.text_chars
                + self.gaps * len("[… пропущено блоков: ?, строк: ? …]") + 2 * (units - 1))

    def update(self, block: _Block, *, add: bool) -> None:
        position = block.source_position
        left = position == 0 or position - 1 in self.positions
        right = position == self.total - 1 or position + 1 in self.positions
        gap_delta = -1 if left and right else (1 if not left and not right else 0)
        if add:
            self.positions.add(position)
            self.text_chars += len(block.text)
            self.gaps += gap_delta
        else:
            self.positions.remove(position)
            self.text_chars -= len(block.text)
            self.gaps -= gap_delta


class StreamingLogSelector:
    """Общий bounded бюджет вложений; до первого overflow — буквальная склейка.

    После overflow сохраняются только display-блоки, исходные score и ordinal.
    Отброшенные блоки не возвращаются: это потоковый отбор, не offline optimum.
    """

    def __init__(self, error_text: str, budget: int | None) -> None:
        self.budget = budget
        self.tokens = error_tokens(error_text)
        self.truncated = False
        self._literal: list[tuple[str, str]] = []
        self._literal_chars = 0
        self._blocks: dict[int, _Block] = {}
        self._priority: list[tuple[int, float, int, int]] = []
        self._sources: dict[int, _RetainedSource] = {}
        self._body_chars = 0
        self._section = 0
        self._position = 0
        self.original_chars = 0

    @property
    def retained_chars(self) -> int:
        if not self.truncated:
            return self._literal_chars
        return sum(source.text_chars + len(source.header) for source in self._sources.values())

    def add_section(self, header: str, body: str) -> None:
        size = len(header) + 1 + len(body)
        sep = 2 if self._section else 0
        self.original_chars += sep + size
        source = self._section
        self._section += 1
        if not self.truncated and (self.budget is None or self._literal_chars + sep + size <= self.budget):
            self._literal.append((header, body))
            self._literal_chars += sep + size
            return
        if not self.truncated:
            self.truncated = True
            previous = self._literal
            self._literal = []
            self._literal_chars = 0
            for index, (old_header, old_body) in enumerate(previous):
                self._offer_section(index, old_header, old_body)
        self._offer_section(source, header, body)

    def _offer_section(self, source: int, header: str, body: str) -> None:
        assert self.budget is not None
        texts = _split_blocks(body)
        continuation_priority: int | None = None
        for source_position, raw in enumerate(texts):
            block_priority, continuation_priority = _classify_block(
                raw, continuation_priority=continuation_priority,
            )
            text = _shrink_block(raw, self.tokens, self.budget // 2) if len(raw) > self.budget // 2 else raw
            block = _Block(
                source, self._position, text,
                _block_score(raw, self.tokens, priority=block_priority),
                raw.count("\n") + 1, header=header,
                source_position=source_position, source_total=len(texts),
                priority=block_priority,
            )
            self._position += 1
            self._blocks[block.position] = block
            edge_dist = min(source_position, len(texts) - 1 - source_position)
            heapq.heappush(
                self._priority, (block.priority, block.score, -edge_dist, -block.position)
            )
            self._update_source(block, add=True)
            while self._blocks and self._render_size() > self.budget:
                _priority, _score, _neg_edge, negative_position = heapq.heappop(self._priority)
                removed = self._blocks.pop(-negative_position)
                self._update_source(removed, add=False)

    def _update_source(self, block: _Block, *, add: bool) -> None:
        source = self._sources.get(block.section)
        if source is None:
            assert add and block.header is not None
            source = _RetainedSource(block.header, block.source_total)
            self._sources[block.section] = source
        else:
            self._body_chars -= source.size
        source.update(block, add=add)
        if source.positions:
            self._body_chars += source.size
        else:
            del self._sources[block.section]

    def _render_size(self) -> int:
        if not self._blocks:
            return 0
        return self._body_chars + 2 * (len(self._sources) - 1) + 2 + len(self._footer())

    def _footer(self) -> str:
        return f"[... обрезано: было {self.original_chars} символов, оставлено {self.budget} ...]"

    def _render_retained(self) -> str:
        if not self._blocks:
            return ""
        sections: list[tuple[str | None, list[str]]] = []
        display: list[_Block] = []
        own: dict[int, list[_Block]] = {}
        for block in sorted(self._blocks.values(), key=lambda b: b.position):
            own.setdefault(block.section, []).append(block)
        for blocks in own.values():
            section_index = len(sections)
            sections.append((blocks[0].header, []))
            previous = -1
            for block in blocks:
                if block.source_position != previous + 1:
                    display.append(_Block(section_index, -1, "", 0, None, gap=True))
                display.append(replace(block, section=section_index))
                previous = block.source_position
            if previous < blocks[-1].source_total - 1:
                display.append(_Block(section_index, -1, "", 0, None, gap=True))
        return _render(sections, display, set(self._blocks),
                       show_note=False, footer=self._footer())

    def render(self) -> str:
        if not self.truncated:
            return "\n\n".join(f"{header}\n{body}" for header, body in self._literal)
        return self._render_retained()
