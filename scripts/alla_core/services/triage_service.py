"""Сервис триажа: получение результатов тестов, фильтрация падений, формирование сводки."""

import asyncio
import logging
import re
from collections import Counter
from dataclasses import dataclass

from alla_core.clients.base import TestResultsProvider
from alla_core.config import Settings
from alla_core.exceptions import is_fatal_testops_error
from alla_core.models.common import TestStatus
from alla_core.models.testops import (
    AttemptSummary,
    ExecutionStep,
    FailedTestSummary,
    FetchInfo,
    PassedAfterRetry,
    RetryInfo,
    TestResultResponse,
    TriageReport,
)
from alla_core.services.retry_linking import RetryLinks, link_attempts
from alla_core.utils.text_normalization import message_key

logger = logging.getLogger(__name__)


# Ошибки попыток: не больше стольких последних попыток на тест, первая строка — до
# стольких символов.
MAX_ATTEMPTS_PER_TEST = 5
ATTEMPT_MESSAGE_CHARS = 300
_JAVA_FRAME_RE = re.compile(r"^\s+at\s|^\s*\.\.\.\s*\d+\s+more\b")
_PYTHON_FRAME_RE = re.compile(r'^\s+File "')
_TRACEBACK_RE = re.compile(r"^Traceback \(most recent call last\):")
_EXCEPTION_CLASS_RE = re.compile(r"^[\w.$]+(?:Exception|Error|Throwable|Failure)\w*:\s*")


def _diagnostic_text(value: object) -> str | None:
    """Unvalidated statusDetails values must not bypass model field types."""
    return value if isinstance(value, str) and value.strip() else None


def _first_line(text: str | None) -> str | None:
    """Первая непустая строка без краевых пробелов; ``None`` — текста нет."""
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return None


def _attempt_line(status_details: object, trace: str | None) -> str | None:
    """Первая строка ошибки попытки целиком: из ``statusDetails.message``, иначе
    ``.trace``, иначе верхнего ``trace``. По ней сравниваются ошибки (до обрезки)."""
    details = status_details if isinstance(status_details, dict) else {}
    return (
        _first_line(_diagnostic_text(details.get("message")))
        or _first_line(_diagnostic_text(details.get("trace")))
        or _first_line(_diagnostic_text(trace))
    )


def _without_frames(text: str | None) -> str | None:
    """Текст ошибки без кадров стека (Java ``at …``, ``... N more``, Python ``File "…"`` и
    строка кода под ним) и без заголовка ``Traceback``: сообщение, ``Caused by`` и строка
    исключения Python остаются."""
    kept: list[str] = []
    after_file = False
    for line in (text or "").splitlines():
        if _JAVA_FRAME_RE.match(line):
            after_file = False
            continue
        if _PYTHON_FRAME_RE.match(line):
            after_file = True
            continue
        if after_file and line[:1].isspace():
            continue  # строка кода под кадром Python
        after_file = False
        if not _TRACEBACK_RE.match(line):
            kept.append(line)
    block = "\n".join(kept)
    return block if block.strip() else None


def _top_exception(trace: str) -> str | None:
    """Текст верхнего исключения трейса без класса — то, что Allure кладёт в ``message``:
    Java — строки до первого кадра, Python — после последнего кадра."""
    lines = trace.splitlines()
    if any(_TRACEBACK_RE.match(line) for line in lines):
        last = max((index for index, line in enumerate(lines)
                    if _PYTHON_FRAME_RE.match(line) or line[:1].isspace()), default=-1)
        top = lines[last + 1:]
    else:
        first = next((index for index, line in enumerate(lines) if _JAVA_FRAME_RE.match(line)),
                     len(lines))
        top = lines[:first]
    return _without_class("\n".join(top))


def _without_class(text: str | None) -> str | None:
    text = _EXCEPTION_CLASS_RE.sub("", (text or "").strip(), count=1)
    return text if text.strip() else None


@dataclass(frozen=True)
class _ErrorKeys:
    """Ключи «та же ошибка» в трёх представлениях: сообщение целиком, трейс без кадров, текст
    верхнего исключения без класса. Сравнивается то представление, что есть у обеих сторон
    (:func:`_same_error`), — иначе одна и та же ошибка по сообщению и по трейсу (с ``Caused
    by``) выглядела бы разной (ревью Codex)."""

    message: str | None
    trace: str | None
    top: str | None

    @property
    def known(self) -> bool:
        return self.message is not None or self.top is not None or self.trace is not None


def _error_keys(status_details: object, trace: str | None) -> _ErrorKeys:
    """Ключи ошибки попытки или результата: ``statusDetails.message``/``.trace`` и верхний
    ``trace``. Не первая строка: у RestAssured она общая («1 expectation failed.»)."""
    details = status_details if isinstance(status_details, dict) else {}
    message = _without_frames(_diagnostic_text(details.get("message")))
    raw = _diagnostic_text(details.get("trace")) or _diagnostic_text(trace)
    full = _without_frames(raw)
    top = _without_class(message) if message else (_top_exception(raw) if raw else None)
    return _ErrorKeys(
        message=message_key(message) if message else None,
        trace=message_key(full) if full else None,
        top=message_key(top) if top else None,
    )


def _same_error(a: _ErrorKeys, b: _ErrorKeys) -> bool | None:
    """Та же ошибка по представлению, которое есть у обеих сторон; ``None`` — сравнить нечем."""
    for left, right in ((a.message, b.message), (a.trace, b.trace), (a.top, b.top)):
        if left is not None and right is not None:
            return left == right
    return None


def _clip_attempt_line(line: str | None) -> str | None:
    """Строка для run.json: длиннее :data:`ATTEMPT_MESSAGE_CHARS` — с «…»."""
    if line and len(line) > ATTEMPT_MESSAGE_CHARS:
        return line[:ATTEMPT_MESSAGE_CHARS - 1].rstrip() + "…"
    return line


def _attempt_message(status_details: object, trace: str | None) -> str | None:
    """Первая строка ошибки попытки, обрезанная для показа."""
    return _clip_attempt_line(_attempt_line(status_details, trace))


def _unique_results(
    results: list[TestResultResponse], fetch: FetchInfo,
) -> list[TestResultResponse]:
    """Результаты без повторов id (первое вхождение); число повторов — в ``fetch``."""
    seen: set[int] = set()
    unique: list[TestResultResponse] = []
    for result in results:
        if result.id in seen:
            fetch.duplicates += 1
            continue
        seen.add(result.id)
        unique.append(result)
    fetch.results_received = len(unique)
    return unique


def _earliest_created(results: list[TestResultResponse]) -> int | None:
    """Время самого раннего результата — вместо времени прогона, если сервер его не знает (MCP)."""
    return min((r.created_date for r in results if r.created_date), default=None)


def fetch_warnings(info: FetchInfo, launch_id: int) -> list[str]:
    """Предупреждения о неполной выгрузке: прогон идёт, результаты потерялись, данные тестов."""
    again = f"разберите прогон заново позже: prepare {launch_id} --fresh"
    warnings: list[str] = []
    if info.launch_closed is False:
        warnings.append(
            f"Прогон в TestOps ещё не закрыт: результаты и падения могут быть неполными — "
            f"{again}."
        )
    if info.results_reported is not None and info.results_received < info.results_reported:
        warnings.append(
            f"TestOps насчитал {info.results_reported} результатов, получено "
            f"{info.results_received}: прогон менялся во время выгрузки, часть падений может "
            f"отсутствовать — {again}."
        )
    lost = [
        f"{label} — у {count}" for label, count in (
            ("дерево шагов", info.execution_failed),
            ("ошибка теста", info.detail_failed),
        ) if count
    ]
    if lost:
        warnings.append(
            f"TestOps не отдал данные части падений даже после повторов ({', '.join(lost)}): "
            f"у этих тестов может не быть сообщения об ошибке, трейса или шага, и они могут попасть "
            f"не в ту проблему — {again}."
        )
    return warnings


class TriageService:
    """Оркестрирует процесс триажа упавших тестов.

    Получение результатов тестов, извлечение ошибок (трёхуровневый fallback),
    формирование сводки по упавшим тестам.
    """

    def __init__(self, client: TestResultsProvider, settings: Settings) -> None:
        self._client = client
        self._endpoint = str(settings.endpoint).rstrip("/")
        self._detail_concurrency = settings.detail_concurrency
        self._retry_max_detail_requests = settings.retry_max_detail_requests

    async def analyze_launch(self, launch_id: int) -> TriageReport:
        """Получить результаты тестов для запуска и сформировать отчёт триажа.

        Шаги:
            1. Получить метаданные запуска (имя; статус закрытия, если сервер его знает).
            2. Получить все результаты тестов для запуска (пагинация).
            3. Подсчитать результаты по статусам.
            4. Получить execution-шаги для упавших/сломанных тестов.
            5. Создать FailedTestSummary для каждого упавшего/сломанного теста.
            5.5. Fallback: для тестов без ошибки — запросить результат по id (MCP).
            6. Вернуть TriageReport.
        """
        # 1. Метаданные запуска
        launch = await self._client.get_launch(launch_id)
        logger.info("Анализ запуска #%d (%s)", launch_id, launch.name or "без названия")

        # 2. Все результаты тестов. Страницы идущего прогона сдвигаются: один результат
        # может прийти дважды — считаем его один раз.
        fetch = FetchInfo(launch_closed=launch.closed)
        all_results = _unique_results(
            await self._client.get_all_test_results_for_launch(launch_id), fetch,
        )
        fetch.results_reported = getattr(self._client, "last_total_elements", None)

        # 2.1. Связать hidden-результаты (попытки до финального) с финальными — до
        # фильтрации; статистика и активные падения считаются без hidden, как раньше.
        links = link_attempts(all_results)
        results = [r for r in all_results if not r.hidden]
        hidden_count = len(all_results) - len(results)
        if hidden_count:
            logger.info(
                "Исключено %d hidden-результатов (retry, не финальная попытка)",
                hidden_count,
            )

        # 3. Подсчёт по статусам (без hidden, но с muted)
        status_counts = Counter(
            self._normalize_status(r.status) for r in results
        )

        # 3.1. Подсчитать muted-падения (включены в status_counts, но не в анализ)
        failure_statuses = TestStatus.failure_statuses()
        muted_failure_count = sum(
            1 for r in results
            if self._normalize_status(r.status) in failure_statuses
            and r.muted
        )

        # 4. Получить execution-данные для упавших/сломанных тестов
        failures_with_execution = await self._fetch_failed_executions(results, fetch)

        # 5. Сформировать сводки из результатов + execution-шагов
        failed_tests = [
            self._build_failed_summary(r, steps, launch_id)
            for r, steps in failures_with_execution
        ]

        # 5.5. Fallback: для тестов без ошибки — запросить результат по id (MCP)
        await self._fetch_missing_traces(failed_tests, fetch)

        # 5.6. Попытки активных падений с ошибками и прошедшие после повтора
        retries = await self._attach_attempts(failed_tests, links, results, launch_id)

        report = TriageReport(
            launch_id=launch_id,
            launch_name=launch.name,
            project_id=launch.project_id,
            launch_created_ms=launch.created_date or _earliest_created(all_results),
            total_results=len(results),
            passed_count=status_counts.get(TestStatus.PASSED, 0),
            failed_count=status_counts.get(TestStatus.FAILED, 0),
            broken_count=status_counts.get(TestStatus.BROKEN, 0),
            skipped_count=status_counts.get(TestStatus.SKIPPED, 0),
            unknown_count=status_counts.get(TestStatus.UNKNOWN, 0),
            muted_failure_count=muted_failure_count,
            failed_tests=failed_tests,
            retries=retries,
            fetch=fetch,
        )

        self._log_report(report)
        return report

    # --- Внутренние вспомогательные методы ---

    @staticmethod
    def _normalize_status(raw: str | None) -> TestStatus:
        """Преобразовать сырую строку статуса в TestStatus enum, по умолчанию UNKNOWN."""
        if raw is None:
            return TestStatus.UNKNOWN
        try:
            return TestStatus(raw.lower())
        except ValueError:
            return TestStatus.UNKNOWN

    async def _fetch_failed_executions(
        self,
        results: list[TestResultResponse],
        fetch: FetchInfo | None = None,
    ) -> list[tuple[TestResultResponse, list[ExecutionStep]]]:
        """Получить execution-шаги для упавших/сломанных тестов параллельно.

        Запрашивает результат с деревом шагов (MCP, expand ``scenario``) для каждого
        упавшего теста: в шагах — ``statusDetails`` с сообщениями об ошибках и
        стек-трейсами. Семафор ограничивает параллелизм.

        Возвращает список пар (TestResultResponse, list[ExecutionStep]).
        """
        failure_statuses = TestStatus.failure_statuses()
        failed_results = [
            r for r in results
            if self._normalize_status(r.status) in failure_statuses
            and not r.muted
        ]

        muted_failures = sum(
            1 for r in results
            if self._normalize_status(r.status) in failure_statuses
            and r.muted
        )
        if muted_failures:
            logger.info(
                "Исключено %d muted-падений из анализа",
                muted_failures,
            )

        if not failed_results:
            return []

        logger.info(
            "Получение execution-деталей для %d упавших/сломанных тестов "
            "(параллелизм=%d)",
            len(failed_results),
            self._detail_concurrency,
        )

        semaphore = asyncio.Semaphore(self._detail_concurrency)
        abort: BaseException | None = None

        async def fetch_one(test_result_id: int) -> list[ExecutionStep]:
            nonlocal abort
            async with semaphore:
                if abort is not None:
                    return []
                try:
                    return await self._client.get_test_result_execution(test_result_id)
                except Exception as exc:
                    if abort is None and is_fatal_testops_error(exc):
                        abort = exc
                    raise

        tasks = [fetch_one(r.id) for r in failed_results]
        gathered_results = await asyncio.gather(*tasks, return_exceptions=True)
        if abort is not None:
            raise abort
        for item in gathered_results:
            if isinstance(item, BaseException) and is_fatal_testops_error(item):
                raise item
        execution_results: list[list[ExecutionStep] | BaseException] = [
            item if isinstance(item, BaseException) else list(item)
            for item in gathered_results
        ]

        if fetch is not None:
            fetch.execution_failed = sum(
                1 for item in execution_results if isinstance(item, BaseException)
            )
        return [
            self._collect_execution_result(original, exec_or_exc)
            for original, exec_or_exc in zip(failed_results, execution_results)
        ]

    @staticmethod
    def _collect_execution_result(
        result: TestResultResponse,
        execution_result: list[ExecutionStep] | BaseException,
    ) -> tuple[TestResultResponse, list[ExecutionStep]]:
        """Нормализовать результат fetch execution в пару (result, steps)."""
        if isinstance(execution_result, BaseException):
            logger.warning(
                "Не удалось получить execution для результата теста %d: %s. "
                "Ошибка может быть получена через fallback (результат по id (MCP)).",
                result.id,
                execution_result,
            )
            return result, []
        return result, execution_result

    async def _fetch_missing_traces(
        self,
        summaries: list[FailedTestSummary],
        fetch: FetchInfo | None = None,
    ) -> None:
        """Fallback: для тестов без трейса — запросить результат по id (MCP).

        Некоторые тесты имеют все execution steps в статусе passed, а в пагинированном
        списке ``trace`` обычно пустой: и при сообщении из списка (общий ассерт о коде
        ответа) трейс с причиной и местом падения доступен только в запросе одного
        результата по id (MCP).

        Мутирует объекты summaries in-place: заполняет status_trace, а status_message —
        только если его не было (и без трейса: сообщение полного ответа MCP).
        """
        missing = [s for s in summaries if not s.status_trace]
        if not missing:
            return

        logger.info(
            "Fallback: %d тестов без trace, запрос результат по id (MCP) для каждого",
            len(missing),
        )

        semaphore = asyncio.Semaphore(self._detail_concurrency)
        abort: BaseException | None = None

        async def fetch_one(test_result_id: int) -> TestResultResponse | None:
            nonlocal abort
            async with semaphore:
                if abort is not None:
                    return None
                try:
                    return await self._client.get_test_result_detail(test_result_id)
                except Exception as exc:
                    if is_fatal_testops_error(exc):
                        if abort is None:
                            abort = exc
                        return None
                    logger.warning(
                        "Не удалось получить детали результата теста %d: %s",
                        test_result_id,
                        exc,
                    )
                    return None

        tasks = [fetch_one(s.test_result_id) for s in missing]
        results = await asyncio.gather(*tasks)
        if abort is not None:
            raise abort
        if fetch is not None:
            fetch.detail_failed = sum(1 for detail in results if detail is None)

        for summary, detail in zip(missing, results):
            if detail is None:
                continue
            details = detail.status_details if isinstance(detail.status_details, dict) else {}
            trace = _diagnostic_text(detail.trace) or _diagnostic_text(details.get("trace"))
            if not trace:
                # Без трейса — хотя бы сообщение, если своего не было: по MCP в списке его
                # может не быть, а в полном ответе оно есть (ревью Codex).
                if not summary.status_message:
                    summary.status_message = _diagnostic_text(details.get("message"))
                continue
            summary.status_trace = trace
            if not summary.status_message:
                summary.status_message = (
                    _diagnostic_text(details.get("message")) or _first_line(trace)
                )
            logger.debug(
                "Fallback: получен trace для теста %d из результат по id (MCP)",
                summary.test_result_id,
            )

    async def _attach_attempts(
        self,
        summaries: list[FailedTestSummary],
        links: RetryLinks,
        results: list[TestResultResponse],
        launch_id: int,
    ) -> RetryInfo:
        """Заполнить ``attempts`` активных падений и найти прошедшие после повтора.

        Ошибка попытки — из ``statusDetails`` списка результатов; нет её там — из
        результат по id (MCP), не больше ``retry_max_detail_requests`` запросов на
        прогон (по порядку падений). Берутся последние :data:`MAX_ATTEMPTS_PER_TEST`
        попыток теста. При сбое запроса отдельной попытки её ошибка остаётся неизвестной.
        """
        info = links.info()
        failure_statuses = TestStatus.failure_statuses()
        pending: list[AttemptSummary] = []
        # Ключи ошибок попыток по id: «та же ошибка» — сообщение целиком (``message_key``), а
        # не показанная первая строка до ATTEMPT_MESSAGE_CHARS (общая у RestAssured, код ответа
        # бывает ниже или в конце длинной строки).
        keys: dict[int, _ErrorKeys] = {}
        for summary in summaries:
            attempts = links.attempts.get(summary.test_result_id, [])
            recent = attempts[-MAX_ATTEMPTS_PER_TEST:]
            summary.attempts_omitted = len(attempts) - len(recent)
            for attempt in recent:
                item = AttemptSummary(
                    test_result_id=attempt.id,
                    status=self._normalize_status(attempt.status),
                    message=_attempt_message(attempt.status_details, attempt.trace),
                )
                found = _error_keys(attempt.status_details, attempt.trace)
                if found.known:
                    keys[attempt.id] = found
                summary.attempts.append(item)
                if item.status in failure_statuses:
                    info.errors_total += 1
                    if item.message is None:
                        pending.append(item)

        allowed = pending[:self._retry_max_detail_requests]
        info.errors_capped = len(pending) - len(allowed)
        if allowed:
            logger.info(
                "Ошибки повторов: запрос результат по id (MCP) для %d попыток", len(allowed),
            )
        semaphore = asyncio.Semaphore(self._detail_concurrency)
        abort: BaseException | None = None

        async def fetch_one(item: AttemptSummary) -> None:
            nonlocal abort
            async with semaphore:
                if abort is not None:
                    return
                try:
                    detail = await self._client.get_test_result_detail(item.test_result_id)
                except Exception as exc:
                    if is_fatal_testops_error(exc):
                        if abort is None:
                            abort = exc
                        return
                    logger.warning(
                        "Не удалось получить ошибку попытки %d: %s", item.test_result_id, exc,
                    )
                    return
            item.message = _attempt_message(detail.status_details, detail.trace)
            found = _error_keys(detail.status_details, detail.trace)
            if found.known:
                keys[item.test_result_id] = found

        await asyncio.gather(*(fetch_one(item) for item in allowed))
        if abort is not None:
            raise abort

        by_id = {result.id: result for result in results}
        for summary in summaries:
            # Ошибка финального результата — из того же списка результатов, что у попыток
            # (у execution-дерева текст бывает другим); нет её там — из сводки.
            listed = by_id.get(summary.test_result_id)
            final = _error_keys(listed.status_details, listed.trace) if listed is not None else None
            if final is None or not final.known:
                final = _error_keys({"message": summary.status_message}, summary.status_trace)
            for item in summary.attempts:
                if item.status not in failure_statuses:
                    continue
                key = keys.get(item.test_result_id)
                if key is not None:
                    info.errors_known += 1
                    item.same_as_final = _same_error(key, final)

        info.passed_after_retry = self._passed_after_retry(links, results, launch_id)
        return info

    def _passed_after_retry(
        self,
        links: RetryLinks,
        results: list[TestResultResponse],
        launch_id: int,
    ) -> list[PassedAfterRetry]:
        """Финальный ``passed`` с неудачными попытками; ошибка — только из списка результатов."""
        failure_statuses = TestStatus.failure_statuses()
        found: list[PassedAfterRetry] = []
        for result in results:
            if self._normalize_status(result.status) != TestStatus.PASSED:
                continue
            failed = [
                attempt for attempt in links.attempts.get(result.id, [])
                if self._normalize_status(attempt.status) in failure_statuses
            ]
            if not failed:
                continue
            found.append(PassedAfterRetry(
                test_result_id=result.id,
                name=result.name or f"test-result-{result.id}",
                full_name=result.full_name,
                link=f"{self._endpoint}/launch/{launch_id}/testresult/{result.id}",
                failed_attempts=len(failed),
                message=next(
                    (message for attempt in failed
                     if (message := _attempt_message(attempt.status_details, attempt.trace))),
                    None,
                ),
            ))
        return found

    @staticmethod
    def _extract_error_from_step(
        step: ExecutionStep,
    ) -> tuple[str | None, str | None]:
        """Извлечь message/trace из шага.

        Allure TestOps может хранить ошибку в двух форматах:
        - Прямые поля ``message`` и ``trace`` на шаге
        - Вложенный dict ``statusDetails`` с ключами ``message``/``trace``
        """
        message = _diagnostic_text(step.message)
        trace = _diagnostic_text(step.trace)
        if (not message or not trace) and step.status_details and isinstance(step.status_details, dict):
            if not message:
                message = _diagnostic_text(step.status_details.get("message"))
            if not trace:
                trace = _diagnostic_text(step.status_details.get("trace"))
        if message or trace:
            return message, trace

        return None, None

    @staticmethod
    def _find_failure_details_in_steps(
        steps: list[ExecutionStep],
        _ancestors: list[str] | None = None,
    ) -> tuple[str | None, str | None, str | None]:
        """Рекурсивно найти упавшую цепочку и извлечь message/trace/breadcrumb.

        Стратегия — depth-first по первой найденной failure-цепочке.
        ``step_path`` — хлебные крошки до **самого глубокого** failed/broken-узла
        этой ветки, разделённые « → ». А вот ``message``/``trace`` берутся с
        **ближайшего внешнего** failed-шага, у которого они есть: внешний
        обычно содержит полную ошибку (assertion-префикс), а вложенные —
        обрезанный фрагмент того же сообщения. Если у внешнего failed-шага
        своих message/trace нет — каждое из них независимо подтягивается с
        глубокого failed-узла.

        Если самый глубокий failed-узел сам без message/trace, они также
        могут подтянуться со statusless-обёртки с ``statusDetails`` (см. ветку
        не-failed-родителя ниже).

        Если явного статуса нет (корневой execution-объект), но есть
        данные об ошибке — тоже извлекает.

        Если ни один шаг не содержит ошибку — возвращает (None, None, None).
        """
        ancestors = _ancestors or []
        failure_statuses = {"failed", "broken"}

        # Первый проход: шаги с явным failure-статусом (приоритет)
        for step in steps:
            current_path = [*ancestors, step.name] if step.name else list(ancestors)
            is_failed = bool(step.status and step.status.lower() in failure_statuses)

            if is_failed:
                own_message, own_trace = TriageService._extract_error_from_step(step)
                own_breadcrumb = " → ".join(current_path) if current_path else None

                # Сначала ищем более глубокий failed-шаг внутри текущего —
                # это нужно, чтобы step_path вёл до самого вложенного падения.
                # Но сам message/trace предпочитаем брать с внешнего failed-шага:
                # вложенные часто содержат лишь урезанный фрагмент той же ошибки
                # без assertion-префикса, что портит «Пример ошибки» в отчёте.
                if step.steps:
                    deeper_msg, deeper_trace, deeper_breadcrumb = (
                        TriageService._find_failure_details_in_steps(
                            step.steps, current_path,
                        )
                    )
                    if deeper_breadcrumb is not None:
                        return (
                            own_message or deeper_msg,
                            own_trace or deeper_trace,
                            deeper_breadcrumb,
                        )

                # Глубже failed-шагов нет — возвращаем текущий
                if own_message or own_trace or own_breadcrumb:
                    return own_message, own_trace, own_breadcrumb
            elif step.steps:
                # Не-failed родитель: рекурсия с включением имени в путь.
                # Если у вложенного failed-шага нет своего message или trace,
                # каждый из них независимо подтягивается с этого родителя —
                # он может быть statusless wrapper с statusDetails. Логика
                # симметрична с failed-веткой выше.
                message, trace, breadcrumb = TriageService._find_failure_details_in_steps(
                    step.steps, current_path,
                )
                if breadcrumb is not None:
                    if not message or not trace:
                        own_message, own_trace = TriageService._extract_error_from_step(step)
                        return message or own_message, trace or own_trace, breadcrumb
                    return message, trace, breadcrumb

        # Второй проход: шаги без статуса, но с данными об ошибке
        # (корневой execution-объект может не иметь поля status)
        for step in steps:
            if step.status is not None:
                continue
            message, trace = TriageService._extract_error_from_step(step)
            if message or trace:
                current_path = [*ancestors, step.name] if step.name else list(ancestors)
                breadcrumb = " → ".join(current_path) if current_path else None
                return message, trace, breadcrumb

        return None, None, None

    def _build_failed_summary(
        self,
        result: TestResultResponse,
        execution_steps: list[ExecutionStep],
        launch_id: int,
    ) -> FailedTestSummary:
        """Преобразовать результат теста + execution-шаги в сводку для триажа.

        Извлечение ошибки — двухуровневый fallback (третий уровень
        обрабатывается позже в ``_fetch_missing_traces``):
            1. Из execution-шагов (дерево шагов результат с деревом шагов (MCP, expand ``scenario``)).
            2. Из ``statusDetails`` результата (пагинированный список).
            3. (позже) Из ``trace`` индивидуального результата (результат по id (MCP)).
        """
        # Попытка 1: извлечь ошибку из execution-шагов
        status_message, status_trace, failed_step_path = self._find_failure_details_in_steps(
            execution_steps,
        )

        # Попытка 2 (fallback): из statusDetails — заполнить отсутствующие поля
        if result.status_details and isinstance(result.status_details, dict):
            if not status_message:
                status_message = _diagnostic_text(result.status_details.get("message"))
            if not status_trace:
                status_trace = _diagnostic_text(result.status_details.get("trace"))

        logger.debug(
            "Сборка сводки для теста %d: шагов=%d, "
            "сообщение=%s, трейс=%s, status_details результата=%s",
            result.id,
            len(execution_steps),
            repr(status_message[:100]) if status_message else None,
            repr(status_trace[:100]) if status_trace else None,
            repr(str(result.status_details)[:200]) if result.status_details else None,
        )

        link = (
            f"{self._endpoint}/launch/{launch_id}/testresult/{result.id}"
        )

        return FailedTestSummary(
            test_result_id=result.id,
            name=result.name or f"test-result-{result.id}",
            full_name=result.full_name,
            status=self._normalize_status(result.status),
            category=result.category,
            status_message=status_message,
            status_trace=status_trace,
            execution_steps=execution_steps or None,
            test_case_id=result.test_case_id,
            link=link,
            duration_ms=result.duration,
            test_start_ms=result.created_date,
            failed_step_path=failed_step_path,
        )

    @staticmethod
    def _log_report(report: TriageReport) -> None:
        """Залогировать сводку отчёта триажа."""
        msg = (
            "Запуск #%d (%s): всего=%d | успешно=%d | провалено=%d "
            "| сломано=%d | пропущено=%d | неизвестно=%d"
        )
        args: list[object] = [
            report.launch_id,
            report.launch_name or "без названия",
            report.total_results,
            report.passed_count,
            report.failed_count,
            report.broken_count,
            report.skipped_count,
            report.unknown_count,
        ]
        if report.muted_failure_count:
            msg += " | muted=%d"
            args.append(report.muted_failure_count)
        logger.info(msg, *args)

        if report.failed_tests:
            logger.info("Падения (%d):", len(report.failed_tests))
            for t in report.failed_tests:
                logger.info(
                    "  [%s] %s (ID: %d) %s",
                    t.status.value.upper(),
                    t.name,
                    t.test_result_id,
                    t.link or "",
                )
        else:
            logger.info("Падения не найдены.")
