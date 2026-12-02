"""Сбор данных прогона: триаж → логи из вложений → кластеризация.

Использует ядро ``alla_core``: ``TriageService`` → извлечение логов
→ ``ClusteringService``. TestOps читается через его MCP-сервер (``TestOpsMcpClient``):
только чтение, ни комментариев, ни ссылок.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from alla_core.clients.mcp_client import TestOpsMcpClient
from alla_core.config import Settings
from alla_core.exceptions import is_fatal_testops_error
from alla_core.models.clustering import ClusteringReport
from alla_core.models.testops import TriageReport
from alla_core.services.clustering_service import ClusteringConfig, ClusteringService
from alla_core.services.log_extraction_service import (
    LogExtractionConfig,
    LogExtractionService,
)
from alla_core.services.retry_linking import retry_warnings
from alla_core.services.triage_service import TriageService, fetch_warnings

from alla_skill_lib.cluster_task import select_log_source, shown_tests
from alla_skill_lib.images import StagedImage, fetch_images, plan_images
from alla_skill_lib.log_drilldown import MAX_FULL_LOG_CHARS_PER_TEST

logger = logging.getLogger(__name__)


@dataclass
class LaunchData:
    """Результат сбора: триаж, кластеры и предупреждения для отчёта."""

    triage: TriageReport
    clustering: ClusteringReport | None
    warnings: list[str] = field(default_factory=list)
    # Скриншоты тестов-примеров во временной папке: id результата → файл.
    images: dict[int, StagedImage] = field(default_factory=dict)
    # Полные отфильтрованные по операции логи показанных тестов, чьи ``log_snippet``
    # обрезались в StreamingLogSelector (> logs_max_snippet_chars): id результата → текст.
    full_logs: dict[int, str] = field(default_factory=dict)
    # Проект TestOps, в котором найден прогон (явный, из настроек или автоопределённый).
    project_id: int | None = None


async def collect_launch(
    launch_id: int,
    settings: Settings,
    progress: Callable[[str], None] | None = None,
    images_dir: Path | None = None,
    *,
    project_id: int | None = None,
    candidate_project_ids: Sequence[int] = (),
) -> LaunchData:
    """Получить результаты прогона из TestOps, обогатить логами и кластеризовать.

    ``progress`` получает короткие строки о стадиях: выгрузка большого прогона
    идёт минуты, и без них не понять, что скрипт жив. ``images_dir`` — временная папка
    для скриншотов тестов-примеров (они скачиваются после кластеризации: нужны только
    тестам, чьи данные увидит модель); ``None`` — скриншоты не скачиваются.
    ``project_id`` — явный проект TestOps; если не задан, но переданы ``candidate_project_ids``
    (или в ``ALLURE_PROJECT_ID`` несколько разных проектов), проект определяется автоматически
    лёгким запросом ``launch = <id>`` (``size=1``) по MCP.
    """
    say = progress or (lambda message: None)
    warnings: list[str] = []
    candidates = tuple(dict.fromkeys(candidate_project_ids))
    if project_id is None and not candidates and settings.projects:
        unique = tuple(dict.fromkeys(item.id for item in settings.projects))
        if len(unique) == 1:
            project_id = unique[0]
        else:
            candidates = unique
    async with TestOpsMcpClient(settings, project_id=project_id) as client:
        if project_id is None and candidates:
            say(f"Определяю проект TestOps для прогона #{launch_id}…")
            found = await client.find_launch_project(
                launch_id, candidates, concurrency=settings.detail_concurrency,
            )
            if client.project_param and found is None:
                return LaunchData(
                    triage=TriageReport(launch_id=launch_id, total_results=0),
                    clustering=None,
                    warnings=warnings,
                    project_id=None,
                )
            project_id = found
        say(f"Получаю результаты прогона #{launch_id} из TestOps…")
        triage = await TriageService(client, settings).analyze_launch(launch_id)
        warnings.extend(fetch_warnings(triage.fetch, launch_id))
        warnings.extend(retry_warnings(triage.retries))
        say(
            f"Результатов: {triage.total_results}, активных падений: "
            f"{len(triage.failed_tests)}"
        )
        if triage.failed_tests:
            say("Загружаю логи из вложений упавших тестов…")
            log_service = LogExtractionService(
                client,
                LogExtractionConfig(
                    concurrency=settings.logs_concurrency,
                    max_snippet_chars=settings.logs_max_snippet_chars,
                    operation_id_keys=settings.operation_keys,
                ),
            )
            try:
                await log_service.enrich_with_logs(triage.failed_tests)
            except Exception as exc:
                if is_fatal_testops_error(exc):
                    raise
                logger.warning("Логи из вложений не получены: %s", exc)
                warnings.append(f"Логи из вложений не получены: {exc}")

        if triage.failed_tests:
            say(f"Кластеризую {len(triage.failed_tests)} падений…")
        clustering = cluster_failures(launch_id, triage, settings)
        full_logs: dict[int, str] = {}
        if clustering is not None:
            tests_by_id = {test.test_result_id: test for test in triage.failed_tests}
            truncated_shown = []
            seen_ids: set[int] = set()
            for cluster in clustering.clusters:
                log_src = select_log_source(cluster, tests_by_id)
                snippet = log_src.log_snippet if log_src is not None else None
                for test in shown_tests(cluster, tests_by_id, snippet):
                    if test.log_selection_truncated and test.test_result_id not in seen_ids:
                        seen_ids.add(test.test_result_id)
                        truncated_shown.append(
                            test.model_copy(update={
                                "log_snippet": None,
                                "log_attachments": [],
                                "log_selection_truncated": False,
                                "foreign_log_events": 0,
                                "operation_ids": [],
                                "operation_logs": [],
                            })
                        )
            if truncated_shown:
                say(f"Сохраняю полные логи усечённых примеров: {len(truncated_shown)}…")
                full_service = LogExtractionService(
                    client,
                    LogExtractionConfig(
                        concurrency=settings.logs_concurrency,
                        max_snippet_chars=MAX_FULL_LOG_CHARS_PER_TEST,
                        operation_id_keys=settings.operation_keys,
                    ),
                )
                try:
                    await full_service.enrich_with_logs(truncated_shown)
                    for clone in truncated_shown:
                        if clone.log_snippet:
                            full_logs[clone.test_result_id] = clone.log_snippet
                except Exception as exc:
                    if is_fatal_testops_error(exc):
                        raise
                    logger.warning("Полные логи для дочита не сохранены: %s", exc)
        images: dict[int, StagedImage] = {}
        plan = plan_images(clustering.clusters, {
            test.test_result_id: test for test in triage.failed_tests
        }, settings.images_per_problem) if clustering is not None and images_dir else []
        if plan and images_dir is not None:
            say(f"Скачиваю скриншоты тестов-примеров: {len(plan)}…")
            images = await fetch_images(client, plan, images_dir,
                                        max_bytes=settings.images_max_bytes,
                                        concurrency=settings.logs_concurrency,
                                        warnings=warnings)
    resolved_project = project_id if project_id is not None else triage.project_id
    return LaunchData(
        triage=triage,
        clustering=clustering,
        warnings=warnings,
        images=images,
        full_logs=full_logs,
        project_id=resolved_project,
    )


def cluster_failures(
    launch_id: int,
    triage: TriageReport,
    settings: Settings,
) -> ClusteringReport | None:
    """Кластеризовать активные падения с параметрами кластеризации из настроек."""
    if not triage.failed_tests:
        return None
    service = ClusteringService(
        ClusteringConfig(
            similarity_threshold=settings.clustering_threshold,
            log_similarity_weight=settings.logs_clustering_weight,
            step_path_strict_threshold=settings.clustering_step_strict_threshold,
            log_split_threshold=settings.clustering_log_split_threshold,
            resource_gate=settings.clustering_resource_gate,
        )
    )
    return service.cluster_failures(launch_id, triage.failed_tests)
