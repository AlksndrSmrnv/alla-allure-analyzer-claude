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
import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from scipy import sparse
from scipy.cluster.hierarchy import fcluster, linkage
from sklearn.feature_extraction.text import CountVectorizer, TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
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
    error_field_codes,
    has_error_fields,
    iter_events,
    strip_source_marks,
)
from alla_core.utils.log_focus import split_source_mark, strip_log_selection_metadata
from alla_core.utils.message_resources import (
    MessageResources,
    message_resources,
    without_resolved_hosts,
)
from alla_core.utils.step_paths import normalize_step_path
from alla_core.utils.text_normalization import (
    normalize_text,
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

# Матчит: "but was: <Y>", "but was: [Y]", "but was: \"Y\"", "but was:<Y>"
# и русский вариант: "но было: <Y>", "но было: [Y]", "но было: \"Y\""
_ASSERTION_ACTUAL_RE = re.compile(
    r"(?:but\s+was|но\s+было)\s*:?\s*"
    r"(?:<([^>]+)>|\[([^\]]+)\]|\"([^\"]+)\")"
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
    raw = m.group(1) or m.group(2) or m.group(3) or m.group(4)
    return " ".join(raw.split()) if raw else raw


# ---------------------------------------------------------------------------
# Фильтр HTTP-секций только с корреляционными ID
# ---------------------------------------------------------------------------

_LOG_SECTION_HEADER_RE = re.compile(
    r"^---\s*\[(?P<section_type>[^\]:\s][^\]:]*?):\s.+?\]\s*---$", re.MULTILINE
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


def _file_error_text(body: str) -> str:
    """Оставить в теле секции ``файл`` только события-ошибки (и нераспознанный текст).

    Для общего лога ``ErrorBlocksHandler`` включает и обычные записи операции теста
    (INFO/WARN/DEBUG). В кластеризацию они не входят: одинаковые ``INFO Request
    received`` разных операций иначе держали бы вместе разные ошибки в ``_LogErrorGate``
    и давали ложный log override.
    """
    kept = [
        "\n".join(event.lines).strip("\n")
        for event in iter_events(body)
        if event.kind != "level" or event.reports_error
    ]
    return "\n\n".join(part for part in kept if part.strip())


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


def _build_log_document(
    failure: FailedTestSummary,
    *,
    head_lines: int,
    tail_lines: int,
) -> str:
    """Собрать log-документ из log_snippet с предварительной компактацией.

    Перед компактацией убираются HTTP-секции, содержащие только
    корреляционные ID, и обычные (не-ошибочные) записи секций ``файл`` —
    они одинаковы после нормализации и создают ложную схожесть между
    несвязанными тестами.
    """
    if not failure.log_snippet:
        return ""
    # Строки источника — метаданные: в лог-канал кластеризации не входят.
    snippet = strip_source_marks(failure.log_snippet)
    if failure.log_selection_truncated:
        snippet = strip_log_selection_metadata(snippet)
    filtered = _filter_file_error_sections(_strip_correlation_only_http_sections(snippet))
    if not filtered.strip():
        return ""
    compacted = _compact_trace(
        filtered,
        head_lines=head_lines,
        tail_lines=tail_lines,
    )
    return normalize_text(compacted) if compacted else ""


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


def _file_sections(snippet: str) -> list[str]:
    """Тела секций ``--- [файл: …] ---``; лог без заголовков — одна такая секция.

    Секции ``HTTP`` и ``журнал`` (весь JSON-массив, с INFO) в документ ошибок не входят;
    из секций ``файл`` обычные записи операции отсеивает :func:`_file_error_text`.
    """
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
    (``numeric_codes``) и ``codes``. ``codes`` — коды полей ошибки ответа
    (``error_field_codes``: ``"errorCode":6`` — ``errorcode=6``).
    """

    text: str
    keys: frozenset[str]
    lines: int
    codes: frozenset[str] = frozenset()


def _is_frame(lines: list[str], index: int) -> bool:
    """Строка ``index`` — кадр стека (Java, Python, Go) или заголовок дампа goroutine."""
    line = lines[index]
    return bool(_STACK_FRAME_RE.match(line) or _GO_FRAME_FILE_RE.match(line)
                or _GOROUTINE_RE.match(line)
                or (index + 1 < len(lines) and _GO_FRAME_FILE_RE.match(lines[index + 1])))


def _log_error_blocks(
    failure: FailedTestSummary,
    *,
    head_lines: int,
    tail_lines: int,
) -> tuple[_ErrorBlock, ...]:
    """Блоки ошибок лога для gate по логу; длинный лог — блоки начала и конца."""
    if not failure.log_snippet:
        return ()
    snippet = strip_source_marks(failure.log_snippet)
    if failure.log_selection_truncated:
        snippet = strip_log_selection_metadata(snippet)
    blocks: list[_ErrorBlock] = []
    for body in _file_sections(snippet):
        # Блоки событий разделены пустыми строками (render_event_blocks); обычные записи
        # операции (INFO/WARN/DEBUG) в gate по ошибкам не входят.
        for raw in re.split(r"\n[ \t]*\n", _file_error_text(body)):
            raw_lines = raw.splitlines()
            lines = [line for index, line in enumerate(raw_lines)
                     if line.strip() and not _is_frame(raw_lines, index)]
            source = "\n".join(lines)
            text = _DIGITS_RE.sub("#", normalize_text(replace_thread_names(source)))
            if not _TOKEN_RE.search(text):
                continue
            classes = _EXCEPTION_CLASS_RE.findall(source)
            codes = frozenset(error_field_codes(source))
            keys = frozenset(classes[-1:]) | frozenset(numeric_codes(source)) | codes
            blocks.append(_ErrorBlock(text, keys, len(lines), codes))
    return _compact_blocks(list(dict.fromkeys(blocks)), head_lines, tail_lines)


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

    def __init__(
        self,
        blocks: list[tuple[_ErrorBlock, ...]],
        threshold: float,
        ngram_range: tuple[int, int],
    ) -> None:
        self._threshold = threshold
        index: dict[_ErrorBlock, int] = {}
        for test_blocks in blocks:
            for block in test_blocks:
                index.setdefault(block, len(index))
        self._block_keys = [block.keys for block in index]
        self._sets = [frozenset(index[block] for block in test_blocks)
                      for test_blocks in blocks]
        self._keys = [frozenset().union(*(block.keys for block in test_blocks))
                      for test_blocks in blocks]
        self._block_codes = [bool(block.codes) for block in index]
        self._codes = [any(block.codes for block in test_blocks) for test_blocks in blocks]
        self._similarity: np.ndarray | None = None
        self._weighted: sparse.csr_matrix | None = None
        if not index:
            return
        vectorizer = CountVectorizer(token_pattern=_TOKEN_RE.pattern, ngram_range=ngram_range,
                                     lowercase=True)
        try:
            counts = sparse.csr_matrix(vectorizer.fit_transform([b.text for b in index]))
        except ValueError:
            return
        membership = self._membership(self._sets, len(index))
        per_test = membership @ counts
        documents = sum(1 for members in self._sets if members)
        frequency = np.asarray((per_test > 0).sum(axis=0)).ravel()
        idf = np.log((1 + documents) / (1 + frequency)) + 1.0
        vectors = normalize(sparse.csr_matrix(per_test.multiply(idf)))
        # Взвешенные счётчики блоков: остаток лога без общих блоков — сумма своих строк.
        self._weighted = sparse.csr_matrix(counts.multiply(idf))
        self._similarity = np.asarray((vectors @ vectors.T).todense())

    @staticmethod
    def _membership(sets: list[frozenset[int]], width: int) -> sparse.csr_matrix:
        rows = [row for row, members in enumerate(sets) for _ in members]
        columns = [column for members in sets for column in members]
        return sparse.csr_matrix(
            (np.ones(len(rows)), (rows, columns)), shape=(len(sets), width))

    def verdict(self, i: int, j: int) -> int:
        first, second = self._sets[i], self._sets[j]
        if self._similarity is None or not first or not second:
            return self.NOT_APPLICABLE
        if first & second:
            # Блоки одного лога целиком в другом — разделять нечем и без общих.
            if first <= second or second <= first:
                return self.SIMILAR
            return self.SHARED
        shared_key = bool(self._keys[i] & self._keys[j])
        if self._codes[i] and self._codes[j] and not shared_key:
            return self.SPLIT  # разные коды ошибки ответа: похожесть слов не решает
        if float(self._similarity[i, j]) >= self._threshold:
            return self.SIMILAR
        if shared_key:
            return self.HELD_BY_KEY
        return self.SPLIT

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
            first_keys = frozenset().union(*(self._block_keys[b] for b in first))
            second_keys = frozenset().union(*(self._block_keys[b] for b in second))
            if first_keys & second_keys:
                continue
            if (any(self._block_codes[b] for b in first)
                    and any(self._block_codes[b] for b in second)):
                held[position] = True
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

        # 1. Собрать документы по отдельным каналам
        message_documents: list[str] = [_build_message_document(f) for f in failures]
        trace_documents: list[str] = [
            _build_trace_document(
                f,
                head_lines=self._config.trace_compact_head_lines,
                tail_lines=self._config.trace_compact_tail_lines,
            )
            for f in failures
        ]

        log_documents: list[str] = [
            _build_log_document(
                f,
                head_lines=self._config.log_compact_head_lines,
                tail_lines=self._config.log_compact_tail_lines,
            )
            for f in failures
        ]
        log_errors = [
            _log_error_blocks(
                f,
                head_lines=self._config.log_compact_head_lines,
                tail_lines=self._config.log_compact_tail_lines,
            )
            for f in failures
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
            message_docs = [_build_message_document(failures[i], for_similarity=True)
                            for i in has_text_indices]
            trace_docs = [trace_documents[i] for i in has_text_indices]
            log_docs = [log_documents[i] for i in has_text_indices]
            step_docs = [step_documents[i] for i in has_text_indices]
            actuals = [assertion_actuals[i] for i in has_text_indices]
            errors = [log_errors[i] for i in has_text_indices]
            resources = (
                [message_resources(failures[i].status_message) for i in has_text_indices]
                if self._config.resource_gate else None
            )
            labels = self._cluster_texts(
                message_docs, trace_docs, log_docs if log_weight_positive else None, step_docs,
                assertion_actuals=actuals, log_errors=errors, resources=resources,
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
        documents = (message_documents, step_documents, log_documents)

        # 4. Конвертация в выходные модели
        result_clusters: list[FailureCluster] = []
        label_ids: dict[int, str] = {}

        for label, group_indices in cluster_groups.items():
            cluster = self._build_cluster(group_indices, failures)
            cluster.examples = select_examples(group_indices, failures, distance, documents)
            result_clusters.append(cluster)
            label_ids[label] = cluster.cluster_id

        # Singleton-кластеры — тесты без текста
        for idx in empty_indices:
            cluster = self._build_cluster([idx], failures)
            cluster.examples = select_examples([idx], failures, distance, documents)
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
    ) -> list[int]:
        """Message-first TF-IDF + агломеративная кластеризация.

        Возвращает список меток кластеров (одна метка на документ).
        """
        n = len(message_documents)
        message_sim = self._pairwise_similarity(message_documents)
        trace_sim = self._pairwise_similarity(trace_documents)

        log_sim: np.ndarray | None = None
        if log_documents and self._config.log_similarity_weight > 0:
            log_sim = self._pairwise_similarity(log_documents)
        log_gate: _LogErrorGate | None = None
        if (log_errors is not None and log_sim is not None
                and self._config.log_split_threshold > 0):
            log_gate = _LogErrorGate(log_errors, self._config.log_split_threshold,
                                     self._config.tfidf_ngram_range)
        step_sim: np.ndarray | None = None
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
        has_message = [bool(doc.strip()) for doc in message_documents]
        has_trace = [bool(doc.strip()) for doc in trace_documents]
        has_log = (
            [bool(doc.strip()) for doc in log_documents]
            if log_documents and log_weight > 0
            else [False] * n
        )
        has_step = (
            [bool(doc.strip()) for doc in step_documents]
            if step_documents
            else [False] * n
        )

        # Счётчики gates (ClusteringGateStats): пару засчитывает первый gate, который её решил.
        assertion_split = step_split = log_pairs = log_split = 0
        message_split = resource_split = override_resources = 0
        held_by_key: list[tuple[int, int]] = []
        shared: list[tuple[int, int]] = []
        overrides: list[tuple[int, int]] = []
        log_not_applicable, log_split_verdict = _LogErrorGate.NOT_APPLICABLE, _LogErrorGate.SPLIT
        log_held_by_key, log_shared = _LogErrorGate.HELD_BY_KEY, _LogErrorGate.SHARED

        idx = -1
        for i in range(n):
            for j in range(i + 1, n):
                # scipy's condensed order: (0,1), (0,2), ..., (1,2), ...
                idx += 1
                # Gate по actual-значению assertion: разные actual → разные корневые причины.
                if (
                    assertion_actuals is not None
                    and assertion_actuals[i] is not None
                    and assertion_actuals[j] is not None
                    and assertion_actuals[i] != assertion_actuals[j]
                ):
                    assertion_split += 1
                    reasons[idx] = _REASON_ASSERTION
                    if collect_stats:
                        final_min = 0.0
                    continue

                # Hard gate по step path: если у обоих failures есть непустой
                # нормализованный step path и их TF-IDF similarity ниже strict
                # threshold — пара принудительно не сливается. Применяется ДО
                # message/log логики, поэтому log override его не обходит.
                # Если у одного из failures step path отсутствует, gate не
                # применяется (не плодим мусорные «unknown step» кластера —
                # тогда работает только мягкий штраф ниже). Если разделение
                # оказалось ошибочным, лишнее дробление закроет шаг `relate`
                # скилла (после разбора модель объединяет проблемы с одной причиной).
                if (
                    step_sim is not None
                    and has_step[i]
                    and has_step[j]
                    and float(step_sim[i, j]) < self._config.step_path_strict_threshold
                ):
                    step_split += 1
                    reasons[idx] = _REASON_STEP
                    if collect_stats:
                        final_min = 0.0
                    continue

                # Gate по логу: общей ошибки в логах нет и они почти не похожи — разные
                # ошибки сервиса за одинаковым симптомом (пул БД и NPE за одним 500). Явный отказ от лога (ALLURE_LOGS_CLUSTERING_WEIGHT=0)
                # выключает и его.
                if log_gate is not None:
                    verdict = log_gate.verdict(i, j)
                    if verdict != log_not_applicable:
                        log_pairs += 1
                    if verdict == log_split_verdict:
                        log_split += 1
                        reasons[idx] = _REASON_LOG
                        if collect_stats:
                            final_min = 0.0
                        continue
                    if verdict == log_held_by_key:
                        held_by_key.append((i, j))
                    elif verdict == log_shared:
                        shared.append((i, j))

                if has_message[i] and has_message[j]:
                    # Override по log: если лог-кластеризация включена (weight > 0),
                    # оба теста имеют лог и лог-similarity выше порога —
                    # обойти gate по message. Одинаковый application log при
                    # разных assertion → скорее всего одна проблема.
                    # Если log_weight == 0 (ALLURE_LOGS_CLUSTERING_WEIGHT=0),
                    # override не срабатывает — явный opt-out уважается.
                    log_overrides_gate = (
                        log_weight > 0
                        and log_sim is not None
                        and has_log[i]
                        and has_log[j]
                        and log_sim[i, j] >= self._config.similarity_threshold
                    )
                    # Gate по ресурсам: разные хосты или локаторы — сообщения о разном,
                    # сколько бы ни совпадало остальное слово в слово.
                    resources_differ = (
                        resources is not None and resources[i].differ(resources[j])
                    )
                    messages_differ = (
                        message_sim[i, j] < self._config.similarity_threshold
                        or resources_differ
                    )
                    if messages_differ and not log_overrides_gate:
                        # Gate по message: если сообщения различаются ниже порога
                        # и лог не override'ит — пара не может быть склеена.
                        if message_sim[i, j] < self._config.similarity_threshold:
                            message_split += 1
                            reasons[idx] = _REASON_MESSAGE
                        else:
                            resource_split += 1
                            reasons[idx] = _REASON_RESOURCE
                        pair_sim = 0.0 if resources_differ else message_sim[i, j]
                    elif log_overrides_gate and messages_differ:
                        # Override по log: message различаются, но лог одинаковый.
                        # Лог становится доминирующим каналом (0.6 log + 0.2 msg + 0.2 trace).
                        assert log_sim is not None
                        overrides.append((i, j))
                        override_resources += resources_differ
                        log_pair_sim = float(log_sim[i, j])
                        pair_sim = 0.6 * log_pair_sim + 0.2 * message_sim[i, j]
                        if has_trace[i] and has_trace[j]:
                            pair_sim += 0.2 * trace_sim[i, j]
                        else:
                            pair_sim += 0.2 * message_sim[i, j]
                    elif not (has_trace[i] and has_trace[j]) and not (has_log[i] and has_log[j]):
                        # Нет дополнительных каналов — только message.
                        pair_sim = message_sim[i, j]
                    else:
                        pair_sim = message_weight * message_sim[i, j]
                        if has_trace[i] and has_trace[j]:
                            pair_sim += trace_weight * trace_sim[i, j]
                        else:
                            # Перераспределить вес trace на message
                            pair_sim += trace_weight * message_sim[i, j]
                        if log_sim is not None and has_log[i] and has_log[j]:
                            pair_sim += log_weight * log_sim[i, j]
                        else:
                            # Перераспределить вес log на message
                            pair_sim += log_weight * message_sim[i, j]
                else:
                    # Нет message — fallback на trace (+ log если есть и weight > 0)
                    pair_sim = trace_sim[i, j]
                    if log_weight > 0 and log_sim is not None and has_log[i] and has_log[j]:
                        # Смешать trace и log когда нет message
                        if has_trace[i] and has_trace[j]:
                            tw = trace_weight / (trace_weight + log_weight) if (trace_weight + log_weight) > 0 else 1.0
                            lw = 1.0 - tw
                            pair_sim = tw * trace_sim[i, j] + lw * log_sim[i, j]
                        else:
                            pair_sim = log_sim[i, j]

                if step_sim is not None and has_step[i] and has_step[j]:
                    step_penalty = self._config.step_path_mismatch_penalty
                    if log_weight > 0 and has_log[i] and has_log[j]:
                        step_penalty *= self._config.step_path_log_reduction
                    pair_sim = max(
                        0.0,
                        pair_sim - step_penalty * (1.0 - float(step_sim[i, j])),
                    )

                condensed[idx] = 1.0 - pair_sim
                if collect_stats:
                    final_min = min(final_min, float(pair_sim))
                    final_max = max(final_max, float(pair_sim))
                    final_sum += float(pair_sim)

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
        message_sim: np.ndarray,
        has_message: list[bool],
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
        with_message = np.asarray(has_message, dtype=bool)
        close = (np.triu(message_sim >= self._config.similarity_threshold, k=1)
                 & with_message[:, None] & with_message[None, :])
        rows, cols = np.nonzero(close)
        across = labels[rows] != labels[cols]
        counts = Counter(
            (int(min(a, b)), int(max(a, b)))
            for a, b in zip(labels[rows[across]], labels[cols[across]])
        )
        members = {int(label): np.flatnonzero(labels == label) for label in np.unique(labels)}
        limit = self._config.distance_threshold
        result = []
        for (la, lb), pairs in sorted(counts.items()):
            a, b = np.meshgrid(members[la], members[lb], indexing="ij")
            i, j = np.minimum(a, b).ravel(), np.maximum(a, b).ravel()
            index = n * i - i * (i + 1) // 2 + (j - i - 1)
            decided = Counter(int(code) for code in reasons[index][condensed[index] > limit])
            reason = min(decided, key=lambda code: (-decided[code], code)) if decided else 0
            result.append((la, lb, NEAR_REASONS[reason], pairs))
        return result

    def _pairwise_similarity(self, documents: list[str]) -> np.ndarray:
        """Матрица cosine similarity по списку документов.

        Пустые документы не участвуют в векторизации и имеют similarity=0
        с любыми другими документами (кроме диагонали=1).
        """
        n = len(documents)
        non_empty_indices = [i for i, doc in enumerate(documents) if doc.strip()]

        if len(non_empty_indices) <= 1:
            return np.eye(n, dtype=np.float64)

        vectorizer = TfidfVectorizer(
            max_features=self._config.tfidf_max_features,
            ngram_range=self._config.tfidf_ngram_range,
            token_pattern=r"(?u)\b\w\w+\b",
            lowercase=True,
        )
        subset_docs = [documents[i] for i in non_empty_indices]
        try:
            tfidf_matrix = vectorizer.fit_transform(subset_docs)
        except ValueError:
            return np.eye(n, dtype=np.float64)

        subset_sim: np.ndarray = cosine_similarity(tfidf_matrix)
        np.clip(subset_sim, 0.0, 1.0, out=subset_sim)
        np.fill_diagonal(subset_sim, 1.0)
        if len(non_empty_indices) == n:
            return subset_sim
        sim_matrix = np.eye(n, dtype=np.float64)
        sim_matrix[np.ix_(non_empty_indices, non_empty_indices)] = subset_sim
        return sim_matrix

    @staticmethod
    def _similarity_stats(matrix: np.ndarray) -> tuple[float, float, float]:
        """Вернуть min/avg/max по попарным similarity без диагонали."""
        if matrix.shape[0] < 2:
            return 1.0, 1.0, 1.0

        values = matrix[np.triu_indices(matrix.shape[0], k=1)]
        if values.size == 0:
            return 1.0, 1.0, 1.0

        return float(values.min()), float(values.mean()), float(values.max())

    def _log_similarity_stats(
        self,
        message_sim: np.ndarray,
        trace_sim: np.ndarray,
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

        # Представитель: тест с самым длинным message, при равенстве — меньший ID
        representative = max(
            group_failures,
            key=lambda f: (len(f.status_message or ""), -f.test_result_id),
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


def _log_codes(failure: FailedTestSummary) -> tuple[str, ...]:
    """Коды ошибок из исходного лога: нормализованный уже заменил длинные числа на <NUM>."""
    raw = strip_source_marks(failure.log_snippet or "")
    if failure.log_selection_truncated:
        raw = strip_log_selection_metadata(raw)
    raw = _filter_file_error_sections(_strip_correlation_only_http_sections(raw))
    http = {"http=" + (a or b) for a, b in _HTTP_STATUS_RE.findall(raw)}
    return tuple(sorted(set(numeric_codes(raw)) | set(error_field_codes(raw)) | http))


def _error_events(failure: FailedTestSummary) -> int:
    """Сколько событий-ошибок в логе теста (обычные INFO/WARN не считаются)."""
    if not failure.log_snippet:
        return 0
    snippet = failure.log_snippet
    if failure.log_selection_truncated:
        snippet = strip_log_selection_metadata(snippet)
    count = 0
    for body in _file_sections(snippet):
        in_non_error = False
        for raw in re.split(r"\n[ \t]*\n", body):
            mark, content = split_source_mark(raw.strip("\n"))
            if mark is None:
                continue
            events = list(iter_events(content))
            if any(event.kind != "plain" for event in events):
                non_error = all(event.kind == "level" and not event.reports_error for event in events)
                in_non_error = events[-1].kind == "level" and not events[-1].reports_error
                if not non_error:
                    count += 1
            elif not in_non_error or has_error_fields(content):
                in_non_error = False
                count += 1
    return count


def select_examples(
    indices: list[int],
    failures: list[FailedTestSummary],
    distance: Callable[[int, int], float],
    documents: tuple[list[str], list[str], list[str]],
) -> list[ClusterExample]:
    """До трёх примеров кластера, детерминированно; ничья — меньший id теста.

    * ``typical`` — медоид: минимальная сумма расстояний до остальных участников;
    * ``different`` — самый далёкий от типичного среди тех, чьё сообщение, шаг или лог
      отличаются после нормализации (логи — когда есть у обоих: нет лога — не отличие);
    * ``informative`` — больше всего событий-ошибок в логе среди остальных, если его
      лог отличается от логов уже выбранных.

    Кластер из одного теста или без различий — один пример.
    """
    def test_id(index: int) -> int:
        return failures[index].test_result_id

    if not indices:
        return []
    if len(indices) == 1:
        return [ClusterExample(role="typical", test_result_id=test_id(indices[0]))]

    messages, steps, raw_logs = documents
    # Номера строк, потоков, коротких id в логе (exec-1 / exec-7, Worker.java:40 / :41) — не
    # другая проблема: логи сравниваются без цифр, но с кодами ошибок (error_code=10001,
    # ORA-01017, HTTP 401) из исходного лога — разные коды остаются разными ошибками.
    logs = {
        index: (_DIGITS_RE.sub("#", raw_logs[index]), _log_codes(failures[index]))
        for index in indices
    }
    typical = min(indices, key=lambda i: (sum(distance(i, j) for j in indices), test_id(i)))
    chosen = [typical]
    examples = [ClusterExample(role="typical", test_result_id=test_id(typical))]

    def differs(a: int, b: int) -> bool:
        # Нет лога у одного из тестов — это не другая проблема: логи сравниваются, только
        # когда есть у обоих.
        both_logs = bool(raw_logs[a].strip()) and bool(raw_logs[b].strip())
        return (messages[a] != messages[b] or steps[a] != steps[b]
                or (both_logs and logs[a] != logs[b]))

    # Самый далёкий среди отличающихся: по расстоянию отличие бывает не видно (сбой DNS
    # сравнивается без хостов), а другой хост — всё равно другой пример.
    rest = [i for i in indices if i != typical and differs(i, typical)]
    if rest:
        farthest = min(rest, key=lambda i: (-distance(typical, i), test_id(i)))
        chosen.append(farthest)
        examples.append(ClusterExample(role="different", test_result_id=test_id(farthest)))
    # Повторы уже выбранных логов исключаются до выбора: иначе дубликат с наибольшим числом
    # ошибок закрывал бы следующий, действительно другой лог.
    others = [i for i in indices if i not in chosen and _error_events(failures[i]) > 0
              and all(logs[i] != logs[j] for j in chosen)]
    if others:
        richest = min(others, key=lambda i: (-_error_events(failures[i]), test_id(i)))
        examples.append(ClusterExample(role="informative", test_result_id=test_id(richest)))
    return examples


def _first_n_lines(text: str | None, n: int) -> str | None:
    """Вернуть первые n строк текста или None."""
    if not text:
        return None
    lines = text.strip().splitlines()[:n]
    return "\n".join(lines)
