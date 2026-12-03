"""Сборка блоков «Данные» для заданий агенту: кластер и итог прогона.

Только данные. Правила и «Задание» (что и в каком формате писать) принадлежат
скиллу: ``alla_skill_lib.cluster_task`` (``clusters/NN.md``) и
``alla_skill_lib.report`` (``summary_task.md``).

Основные функции:

* :func:`build_cluster_analysis_prompt` — данные одного кластера.
* :func:`build_launch_summary_prompt` — данные для итога по прогону.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from alla_core.models.clustering import ClusteringReport, FailureCluster
from alla_core.models.testops import TriageReport
from alla_core.utils.log_focus import log_pieces, split_source_mark
from alla_core.utils.text_normalization import normalize_text_for_llm

__all__ = [
    "ClusterAnalysisPrompt",
    "PromptExample",
    "PromptSource",
    "allocate_budgets",
    "build_cluster_examples_prompt",
    "distinct_trace_flags",
    "example_shares",
    "log_header_overhead",
    "redistributed_shares",
    "LaunchSummaryPrompt",
    "build_cluster_analysis_prompt",
    "build_launch_summary_prompt",
    "COALESCE_MAX_CHARS",
    "DEFAULT_MESSAGE_MAX_CHARS",
    "SAFETY_MESSAGE_MAX_CHARS",
    "MAX_OPERATION_IDS",
    "DEFAULT_TRACE_MAX_CHARS",
    "DEFAULT_LOG_MAX_CHARS",
    "DEFAULT_LOW_PRIORITY_LOG_MAX_CHARS",
    "DEFAULT_LOW_PRIORITY_LOG_MAX_LINES",
]

DEFAULT_MESSAGE_MAX_CHARS: int = 0
SAFETY_MESSAGE_MAX_CHARS: int = 24_000
MAX_OPERATION_IDS: int = 8
DEFAULT_TRACE_MAX_CHARS: int = 2000
DEFAULT_LOG_MAX_CHARS = 20_000
# Потолок для чистых низкоприоритетных блоков (INFO/DEBUG) внутри задания clusters/NN.md:
# ERROR/WARN сохраняют полный DEFAULT_LOG_MAX_CHARS, а повторяющийся INFO-шум не раздувает
# файл за порог одного read_file (~24 КБ / ~200 строк); вытесненное доступно через `log`.
DEFAULT_LOW_PRIORITY_LOG_MAX_CHARS: int = 4_800
DEFAULT_LOW_PRIORITY_LOG_MAX_LINES: int = 72
COALESCE_MAX_CHARS = 2500

DATA_HEADING = "## Данные"
OPERATION_LABEL = "Операция теста"
_TRUNCATION_SUFFIX = "...[обрезано]"


_SECTION_HEADER_RE = re.compile(r"^--- \[(?P<kind>[^\]:\s][^\]:]*?): (?P<name>.+?)\] ---$")
_SIMPLE_SPAN_RE = re.compile(r"^строк[аи] (?P<start>\d+)(?:–(?P<end>\d+))?$")
_LOG_KIND_LABELS = {"файл": "лог", "HTTP": "HTTP", "журнал": "журнал"}


@dataclass(frozen=True)
class PromptSource:
    """Кусок данных задания под своим id (``S1``, ``S2``…): ровно тот текст, что видит модель.

    ``kind`` — ``message`` | ``trace`` | ``log``; у фрагмента лога — вложение
    (``attachment``, имя из заголовка секции, и ``section`` — её вид: лог, HTTP, журнал)
    и строки источника (``lines``: «строки 120–134 · повторялось …», если блок помечен).
    """

    id: str
    kind: str
    text: str
    test_name: str | None = None
    section: str | None = None
    attachment: str | None = None
    lines: str | None = None
    test_result_id: int | None = None

    def header(self, block_test: str | None = None) -> str:
        """Заголовок куска; имя теста — только если кусок не от теста, названного у блока."""
        what = {"message": "сообщение об ошибке", "trace": "стек-трейс"}.get(self.kind)
        if what is None:
            name = _clip_label(self.attachment) if self.attachment else None
            what = f"{self.section} {name}" if name else (self.section or "лог")
        test = (f"тест {_clip_label(self.test_name)}"
                if self.test_name and self.test_name != block_test else None)
        parts = [self.id, what, self.lines, test]
        return "--- [" + " · ".join(part for part in parts if part) + "] ---"


MAX_HEADER_LABEL_CHARS = 60  # имя вложения или теста в заголовке куска


def _clip_label(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_HEADER_LABEL_CHARS else text[:MAX_HEADER_LABEL_CHARS - 1] + "…"


@dataclass
class _CoalescedPiece:
    meta: bool
    header: str | None
    kind: str
    attachment: str | None
    lines: str | None
    body: str


def _parse_simple_span(lines_label: str | None) -> tuple[int, int] | None:
    if not lines_label:
        return None
    match = _SIMPLE_SPAN_RE.fullmatch(lines_label)
    if match is None:
        return None
    start = int(match.group("start"))
    end = int(match.group("end") or start)
    return start, end


def _coalesced_log_pieces(log_text: str) -> list[_CoalescedPiece]:
    """Склеить подряд идущие куски одного вложения без пропусков между ними (до
    ``COALESCE_MAX_CHARS`` на кусок ``S_k``), чтобы не тратить бюджет на шапки ``--- [S_k] ---``.

    Блоки с пометкой повторов (``повторялось …``) и служебные пометки ``meta`` не склеиваются.
    """
    result: list[_CoalescedPiece] = []
    pending: _CoalescedPiece | None = None
    pending_span: tuple[int, int] | None = None
    pending_has_lines: bool = False

    def flush() -> None:
        nonlocal pending, pending_span, pending_has_lines
        if pending is not None:
            result.append(pending)
            pending = None
            pending_span = None
            pending_has_lines = False

    for piece in log_pieces(log_text):
        if piece.meta:
            flush()
            result.append(_CoalescedPiece(
                meta=True, header=piece.header, kind="", attachment=None,
                lines=None, body=piece.text,
            ))
            continue
        mark, body = split_source_mark(piece.text)
        lines_label = mark[1:-1] if mark else None
        header_match = _SECTION_HEADER_RE.match(piece.header or "")
        raw_kind = header_match.group("kind") if header_match else "файл"
        section = _LOG_KIND_LABELS.get(raw_kind, raw_kind)
        attachment = header_match.group("name") if header_match else None
        span = _parse_simple_span(lines_label)
        has_repeat = bool(lines_label and "повторял" in lines_label)

        can_merge = (
            pending is not None
            and not has_repeat
            and pending.header == piece.header
            and len(pending.body) + 2 + len(body) <= COALESCE_MAX_CHARS
            and (
                (pending_span is not None and span is not None and span[0] >= pending_span[1])
                or (not pending_has_lines and lines_label is None)
            )
        )
        if can_merge and pending is not None:
            pending.body = f"{pending.body}\n\n{body}"
            if pending_span is not None and span is not None:
                merged_end = max(pending_span[1], span[1])
                pending_span = (pending_span[0], merged_end)
                pending.lines = (
                    f"строка {pending_span[0]}"
                    if pending_span[0] == merged_end
                    else f"строки {pending_span[0]}–{merged_end}"
                )
            continue

        flush()
        item = _CoalescedPiece(
            meta=False, header=piece.header, kind=section, attachment=attachment,
            lines=lines_label, body=body,
        )
        if has_repeat or (lines_label is not None and span is None):
            result.append(item)
        else:
            pending = item
            pending_span = span
            pending_has_lines = lines_label is not None
    flush()
    return result


def log_header_overhead(log_text: str, test_label: str = "") -> int:
    """Сколько символов добавят заголовки кусков лога (``S…``, вложение, строки) после склейки.

    Нужен, чтобы отбирать лог под бюджет задания с учётом заголовков: на логе из
    сотни коротких ошибок они иначе в разы превышают лимит.
    """
    total = 0
    for item in _coalesced_log_pieces(log_text):
        if item.meta:
            continue
        name = _clip_label(item.attachment) if item.attachment else ""
        total += len("--- [S99 · журнал  · ] ---") + len(name) + 2
        if test_label:  # лог не того теста, что назван у блока: «· тест …» в каждом заголовке
            total += len(" · тест ") + len(_clip_label(test_label))
    return total


@dataclass(frozen=True)
class ClusterAnalysisPrompt:
    """Данные одного кластера для задания агенту.

    Атрибуты:
        user_prompt: блок «Данные» (заголовок, кластер, ошибка, трейс, лог).
        message_chars: фактическая длина сообщения после truncation.
        trace_chars: фактическая длина трейса после truncation.
        log_chars: фактическая длина лога после truncation.
    """

    user_prompt: str
    message_chars: int
    trace_chars: int
    log_chars: int
    sources: tuple[PromptSource, ...] = ()

    @property
    def has_symptom(self) -> bool:
        """Есть сообщение об ошибке или стек-трейс (то, что увидел тест)."""
        return self.message_chars > 0 or self.trace_chars > 0

    @property
    def has_log(self) -> bool:
        """Есть фрагмент лога приложения."""
        return self.log_chars > 0


@dataclass(frozen=True)
class LaunchSummaryPrompt:
    """Данные для итогового отчёта по прогону."""

    user_prompt: str
    cluster_count: int


# ---------------------------------------------------------------------------
# Cluster data
# ---------------------------------------------------------------------------


def build_cluster_analysis_prompt(
    cluster: FailureCluster,
    log_snippet: str | None = None,
    full_trace: str | None = None,
    *,
    message_max_chars: int | None = DEFAULT_MESSAGE_MAX_CHARS,
    trace_max_chars: int = DEFAULT_TRACE_MAX_CHARS,
    log_max_chars: int = DEFAULT_LOG_MAX_CHARS,
    normalize_evidence: bool = True,
    source_ids: bool = False,
    message_test: str | None = None,
    log_test: str | None = None,
    message_test_id: int | None = None,
    log_test_id: int | None = None,
    operation: str | None = None,
    log_note: str | None = None,
    short_trace: str | None = None,
) -> ClusterAnalysisPrompt:
    """Собрать данные одного кластера.

    ``normalize_evidence=False`` оставляет в трейсе и логе ID, время и IP как
    есть (без ``<ID>``/``<TS>``/``<IP>``): по ним агент связывает падение
    с конкретной операцией и восстанавливает порядок событий.

    ``source_ids=True`` — каждый кусок данных идёт под своим id: ``S1`` сообщение,
    ``S2`` трейс, дальше фрагменты лога (блоки отбора) с вложением и строками
    источника; ``message_test`` / ``log_test`` — чьи это данные. Куски возвращаются
    в ``sources`` ровно с тем текстом, что попал в задание.

    ``operation`` — id операции теста (строка «Операция теста»); ``log_note`` — лог
    операции не найден (HTTP-ответ его не заменяет), идёт после лога без id куска.
    ``short_trace`` — сжатый трейс (исключение, ``Caused by`` и кадры проекта),
    используется вместо полного, если полный длиннее ``trace_max_chars``.
    """
    parts: list[str] = [
        DATA_HEADING,
        "",
        f"Кластер: {cluster.label}",
        f"Затронуто тестов: {cluster.member_count}",
    ]
    if cluster.example_step_path:
        parts.append(f"Шаг теста: {cluster.example_step_path}")
    sources: list[PromptSource] = []

    block_test = message_test or log_test
    if source_ids and block_test:
        parts.append(f"Данные теста: {block_test}")
    if operation:
        parts.append(f"{OPERATION_LABEL}: {_limit_operation(operation)}")

    def add_source(kind: str, text: str, test: str | None, **where: str | None) -> None:
        test_id = log_test_id if kind == "log" else message_test_id
        source = PromptSource(f"S{len(sources) + 1}", kind, text, test,
                              test_result_id=test_id, **where)
        sources.append(source)
        parts.append(f"\n{source.header(block_test)}\n{text}")

    message_chars = 0
    if cluster.example_message:
        msg = _truncate_message_text(cluster.example_message, message_max_chars)
        message_chars = len(msg)
        if source_ids:
            add_source("message", msg, message_test)
        else:
            parts.append(f"\n--- Сообщение об ошибке ---\n{msg}")

    trace_text = full_trace or cluster.example_trace_snippet
    trace_chars = 0
    if trace_text:
        if normalize_evidence:
            trace_text = normalize_text_for_llm(trace_text)
        if trace_max_chars > 0 and len(trace_text) > trace_max_chars and short_trace:
            trace_text = normalize_text_for_llm(short_trace) if normalize_evidence else short_trace
        trace_text = _truncate_prompt_text(trace_text, trace_max_chars)
        trace_chars = len(trace_text)
        if source_ids:
            add_source("trace", trace_text, message_test)
        else:
            parts.append(f"\n--- Стек-трейс ---\n{trace_text}")

    log_chars = 0
    if log_snippet:
        log_text = normalize_text_for_llm(log_snippet) if normalize_evidence else log_snippet
        log_text = _truncate_prompt_text(log_text, log_max_chars)
        log_chars = len(log_text)
        if source_ids:
            for item in _coalesced_log_pieces(log_text):
                if item.meta:
                    parts.append(f"\n{item.body}")
                    continue
                add_source(
                    "log", item.body, log_test,
                    section=item.kind,
                    attachment=item.attachment,
                    lines=item.lines,
                )
        else:
            parts.append(f"\n--- Фрагмент лога ---\n{log_text}")
    if log_note:  # и после HTTP-секций: ответ сервиса не его лог
        parts.append(f"\n{log_note}")

    return ClusterAnalysisPrompt(
        user_prompt="\n".join(parts),
        message_chars=message_chars,
        trace_chars=trace_chars,
        log_chars=log_chars,
        sources=tuple(sources),
    )


@dataclass(frozen=True)
class PromptExample:
    """Пример кластера для задания: тест и его данные (лог уже отобран под свой лимит)."""

    role: str  # подпись для модели: «типичный», «наиболее отличающийся»…
    test_result_id: int
    test_name: str
    step: str | None
    message: str | None
    trace: str | None
    log: str | None
    # Трейс без кадров JDK и фреймворков — вместо полного, если тот не влезает в долю
    # лимита: обрезка с начала оставляла строку исключения и кадры JUnit без кадра теста.
    short_trace: str | None = None
    operation: str | None = None  # id операции теста: строка «Операция теста»
    log_note: str | None = None  # лог операции не найден (и когда есть только HTTP-ответ)


def build_cluster_examples_prompt(
    cluster: FailureCluster,
    examples: list[PromptExample],
    *,
    message_max_chars: int | None = DEFAULT_MESSAGE_MAX_CHARS,
    trace_max_chars: int = DEFAULT_TRACE_MAX_CHARS,
    log_max_chars: int = DEFAULT_LOG_MAX_CHARS,
) -> ClusterAnalysisPrompt:
    """Данные кластера по примерам: у каждого свой блок, id кусков общие (S1, S2…).

    Один пример — тот же вид, что у :func:`build_cluster_analysis_prompt`. Несколько —
    лимиты трейса, лога и явно заданный положительный лимит сообщения делятся:
    первому (типичному) половина, остальным поровну из остатка (:func:`example_shares`).
    По умолчанию сообщения передаются целиком. Сообщение и трейс, совпадающие с
    первым примером, не повторяются. Лог примера ожидается уже отобранным под его долю;
    трейс, не влезающий в долю, заменяется ``short_trace`` (если он есть).
    """
    parts: list[str] = [
        DATA_HEADING,
        "",
        f"Кластер: {cluster.label}",
        f"Затронуто тестов: {cluster.member_count}",
    ]
    multi = len(examples) > 1
    if not multi and examples and examples[0].step:
        parts.append(f"Шаг теста: {examples[0].step}")
    if not multi and examples:
        parts.append(f"Данные теста: {examples[0].test_name}")
        if examples[0].operation:
            parts.append(f"{OPERATION_LABEL}: {_limit_operation(examples[0].operation)}")
    if multi:
        roles = ", ".join(example.role for example in examples)
        rest = ("" if cluster.member_count <= len(examples) else
                ". Данные остальных тестов группы в задание не вошли (в TestOps они есть)")
        parts.append(f"Примеров в данных: {len(examples)} ({roles}) — тесты группы отличаются, "
                     f"сравни их{rest}")
    sources: list[PromptSource] = []
    chars = {"message": 0, "trace": 0, "log": 0}

    def add_source(kind: str, text: str, example: PromptExample, **where: str | None) -> None:
        source = PromptSource(f"S{len(sources) + 1}", kind, text, example.test_name,
                              test_result_id=example.test_result_id, **where)
        sources.append(source)
        # Тест назван в шапке блока «### Пример N … · тест …» (или строкой «Данные теста»).
        parts.append(f"\n{source.header(example.test_name)}\n{text}")
        chars[kind] += len(text)

    first = examples[0] if examples else None
    trace_shares = redistributed_shares(distinct_trace_flags([e.trace for e in examples]))
    log_budgets = allocate_budgets([len(e.log) if e.log else 0 for e in examples], log_max_chars)
    for index, example in enumerate(examples):
        number = index + 1
        share = example_shares(len(examples), number)
        if multi:
            parts.append(f"\n### Пример {number} — {example.role} · тест "
                         f"{_clip_label(example.test_name)}")
            if example.step:
                parts.append(f"Шаг теста: {example.step}")
            if example.operation:
                parts.append(f"{OPERATION_LABEL}: {_limit_operation(example.operation)}")
        same_message = (number > 1 and first is not None and bool(example.message)
                        and example.message == first.message)
        if same_message:
            parts.append("Сообщение об ошибке — такое же, как в примере 1.")
        elif example.message:
            message_budget = message_max_chars
            if message_max_chars is not None and message_max_chars > 0:
                message_budget = max(1, int(message_max_chars * share))
            add_source("message", _truncate_message_text(example.message, message_budget), example)
        same_trace = (number > 1 and first is not None and bool(example.trace)
                      and _trace_key(example.trace) == _trace_key(first.trace))
        if same_trace:
            parts.append("Стек-трейс — такой же, как в примере 1.")
        elif example.trace:
            budget = max(1, int(trace_max_chars * trace_shares[index]))
            trace = example.trace
            if len(trace) > budget and example.short_trace:
                trace = example.short_trace
            add_source("trace", _truncate_prompt_text(trace, budget), example)
        if example.log:
            log_budget = max(1, log_budgets[index])
            log_text = _truncate_prompt_text(example.log, log_budget)
            for item in _coalesced_log_pieces(log_text):
                if item.meta:
                    parts.append(f"\n{item.body}")
                    continue
                add_source(
                    "log", item.body, example,
                    section=item.kind,
                    attachment=item.attachment,
                    lines=item.lines,
                )
        if example.log_note:
            parts.append(f"\n{example.log_note}")
    return ClusterAnalysisPrompt(
        user_prompt="\n".join(parts),
        message_chars=chars["message"],
        trace_chars=chars["trace"],
        log_chars=chars["log"],
        sources=tuple(sources),
    )


def example_shares(count: int, number: int) -> float:
    """Доля лимитов примера ``number`` из ``count``: первому половина, остальным поровну."""
    if count <= 1:
        return 1.0
    return 0.5 if number == 1 else 0.5 / (count - 1)


def redistributed_shares(present: Sequence[bool]) -> list[float]:
    """Перераспределить доли :func:`example_shares` между примерами, у которых есть данные."""
    count = len(present)
    if count == 0:
        return []
    weights = [example_shares(count, number) if has_data else 0.0
               for number, has_data in enumerate(present, start=1)]
    total = sum(weights)
    if total <= 0.0:
        return weights
    return [weight / total for weight in weights]


def allocate_budgets(lengths: Sequence[int], total_budget: int) -> list[int]:
    """Распределить ``total_budget`` между примерами методом water-filling по весам
    :func:`example_shares`: неизрасходованный остаток короткого примера (например,
    короткого HTTP-ответа) переходит длинным примерам, а не сгорает."""
    count = len(lengths)
    if count == 0 or total_budget <= 0:
        return [0] * count
    result = [0] * count
    active = [idx for idx, length in enumerate(lengths) if length > 0]
    remaining = total_budget
    while active and remaining > 0:
        weights = [example_shares(count, idx + 1) for idx in active]
        total_w = sum(weights)
        if total_w <= 0.0:
            break
        tentative: dict[int, int] = {}
        assigned = 0
        for idx, weight in zip(active, weights, strict=True):
            share = int(remaining * weight / total_w)
            tentative[idx] = share
            assigned += share
        leftover = remaining - assigned
        for idx in active[:leftover]:
            tentative[idx] += 1
        satisfied = [idx for idx in active if lengths[idx] <= tentative[idx]]
        if not satisfied:
            for idx in active:
                result[idx] = max(1, tentative[idx])
            remaining = 0
            break
        for idx in satisfied:
            result[idx] = lengths[idx]
            remaining -= lengths[idx]
        active = [idx for idx in active if idx not in set(satisfied)]
    # Если все примеры поместились и остался неиспользованный бюджет, отдаём запас
    # равномерно ненулевым примерам, чтобы оценка overhead не вызывала ложную обрезку.
    if remaining > 0:
        non_zero = [idx for idx, length in enumerate(lengths) if length > 0]
        if non_zero:
            bonus, extra = divmod(remaining, len(non_zero))
            for pos, idx in enumerate(non_zero):
                result[idx] += bonus + (1 if pos < extra else 0)
    return result


def distinct_trace_flags(traces: Sequence[str | None]) -> list[bool]:
    """Для каждого примера — нужен ли ему собственный бюджет трейса (не пуст и не дубль 1-го)."""
    if not traces:
        return []
    first_key = _trace_key(traces[0]) if traces[0] else ""
    flags: list[bool] = []
    for index, trace in enumerate(traces):
        if not trace:
            flags.append(False)
        elif index > 0 and first_key and _trace_key(trace) == first_key:
            flags.append(False)
        else:
            flags.append(True)
    return flags


def _trace_key(trace: str | None) -> str:
    """Трейс без времени и ID: тот же — только при полном совпадении кадров."""
    return normalize_text_for_llm(trace or "").strip()


# ---------------------------------------------------------------------------
# Launch summary data
# ---------------------------------------------------------------------------


def build_launch_summary_prompt(
    clustering_report: ClusteringReport,
    triage_report: TriageReport,
    analyses: Mapping[str, str] | None = None,
    problem_numbers: Mapping[str, int] | None = None,
) -> LaunchSummaryPrompt:
    """Собрать данные для итогового отчёта по прогону.

    ``analyses`` — разборы проблем по ``cluster_id`` (в скилле это сжатые разборы
    агента); у проблемы без разбора идут шаг, сообщение и трейс кластера.
    ``problem_numbers`` — номера проблем по ``cluster_id``, когда в
    ``clustering_report`` передана только часть кластеров (номер из отчёта
    должен совпадать с номером в задании); без него — порядковый номер.
    """
    parts: list[str] = [DATA_HEADING, ""]

    launch_label = f"Запуск: #{triage_report.launch_id}"
    if triage_report.launch_name:
        launch_label += f" ({triage_report.launch_name})"
    parts.append(launch_label)
    parts.append(
        f"Всего тестов: {triage_report.total_results}"
        f" | Упало: {triage_report.failure_count}"
    )
    parts.append(
        f"Уникальных проблем (кластеров): {clustering_report.cluster_count}"
    )

    for index, cluster in enumerate(clustering_report.clusters, 1):
        number = (problem_numbers or {}).get(cluster.cluster_id, index)
        parts.append("")
        parts.append(
            f"--- Проблема {number}: {cluster.label} "
            f"({cluster.member_count} тестов) ---"
        )
        analysis = (analyses or {}).get(cluster.cluster_id)
        if analysis:
            parts.append(analysis)
            continue

        if cluster.example_step_path:
            parts.append(f"Шаг теста: {cluster.example_step_path}")
        if cluster.example_message:
            parts.append(f"Сообщение: {_truncate_message_text(cluster.example_message, None)}")
        if cluster.example_trace_snippet:
            trace = cluster.example_trace_snippet
            if len(trace) > 800:
                trace = trace[:800] + _TRUNCATION_SUFFIX
            parts.append(f"Трейс: {trace}")

    return LaunchSummaryPrompt(
        user_prompt="\n".join(parts),
        cluster_count=clustering_report.cluster_count,
    )


def _limit_operation(operation: str) -> str:
    """Ограничить строку «Операция теста» максимум ``MAX_OPERATION_IDS`` значениями."""
    items = [part.strip() for part in operation.split(",") if part.strip()]
    if len(items) <= MAX_OPERATION_IDS:
        return operation
    rest = len(items) - MAX_OPERATION_IDS
    return f"{', '.join(items[:MAX_OPERATION_IDS])}, … и ещё {rest}"


def _truncate_message_text(text: str, max_chars: int | None) -> str:
    """Обрезать сообщение об ошибке по явному лимиту или аварийному потолку."""
    if max_chars is not None and max_chars > 0:
        return _truncate_prompt_text(text, max_chars)
    if len(text) <= SAFETY_MESSAGE_MAX_CHARS:
        return text
    marker = f"\n...[обрезано: было {len(text)} символов]...\n"
    available = max(0, SAFETY_MESSAGE_MAX_CHARS - len(marker))
    head_len = available // 2
    tail_len = available - head_len
    tail = text[-tail_len:] if tail_len > 0 else ""
    return f"{text[:head_len]}{marker}{tail}"


def _truncate_prompt_text(text: str, max_chars: int | None) -> str:
    if max_chars is None or max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[:max_chars] + _TRUNCATION_SUFFIX
