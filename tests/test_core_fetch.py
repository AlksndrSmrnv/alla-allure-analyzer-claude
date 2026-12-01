"""Полнота выгрузки прогона: лимит страниц, повторы id, идущий прогон, потерянные данные тестов."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from skill_fixtures import project_fixture  # noqa: F401
from skill_fake_testops import FakeTestOps, LaunchFixture, default_launch
from alla_core.clients import mcp_client
from alla_core.clients.mcp_client import TestOpsMcpClient
from alla_core.config import Settings
from alla_core.exceptions import AllureApiError, PaginationLimitError
from alla_core.models.testops import FailedTestSummary, FetchInfo
from alla_core.models.testops import TestResultResponse as Result
from alla_core.services.log_extraction_service import LogExtractionService
from alla_core.services.triage_service import _unique_results, fetch_warnings
from alla_skill_lib.errors import fetch_error_hint
from alla_skill_lib.pipeline import collect_launch
from test_skill_flow import _prepare

LAUNCH = 777


def test_unique_results_counts_repeated_ids() -> None:
    fetch = FetchInfo()
    results = [Result(id=item) for item in (1, 2, 2, 3, 1)]

    unique = _unique_results(results, fetch)

    assert [result.id for result in unique] == [1, 2, 3]
    assert (fetch.duplicates, fetch.results_received) == (2, 3)


def test_complete_fetch_has_no_warnings() -> None:
    complete = FetchInfo(launch_closed=True, results_reported=8, results_received=8)

    assert fetch_warnings(complete, LAUNCH) == []
    # Поле closed TestOps не прислал — прогон не считаем идущим.
    assert fetch_warnings(FetchInfo(), LAUNCH) == []


def test_incomplete_fetch_warns_with_rerun_command() -> None:
    info = FetchInfo(launch_closed=False, results_reported=9, results_received=7,
                     execution_failed=2, detail_failed=1)

    warnings = fetch_warnings(info, LAUNCH)

    assert len(warnings) == 3
    assert "ещё не закрыт" in warnings[0]
    assert "насчитал 9 результатов, получено 7" in warnings[1]
    assert "дерево шагов — у 2, ошибка теста — у 1" in warnings[2]
    assert all(f"prepare {LAUNCH} --fresh" in warning for warning in warnings)


def test_page_limit_fails_after_the_first_page(monkeypatch) -> None:
    """Лимит страниц виден по первой странице — остальные не запрашиваются."""
    fake = FakeTestOps(default_launch(LAUNCH))
    fake.install(monkeypatch)
    settings = Settings(endpoint="https://testops.example", token="t", page_size=3, max_pages=2,
                        allowed_origins=("https://testops.example",))

    async def fetch() -> None:
        async with TestOpsMcpClient(settings, project_id=5) as client:
            await client.get_all_test_results_for_launch(LAUNCH)

    with pytest.raises(PaginationLimitError) as exc_info:
        asyncio.run(fetch())

    assert exc_info.value.pages_needed == 3
    assert "8 результатов (3 страниц по 3)" in str(exc_info.value)
    assert [call["aql"] for call in fake.calls] == [f"launch = {LAUNCH}"]
    hint = fetch_error_hint(exc_info.value, settings, Path(".env"))
    assert "ALLURE_MAX_PAGES хотя бы до 3 (сейчас 2)" in hint


def test_collect_launch_propagates_access_error_from_log_extraction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeTestOps(default_launch(LAUNCH)).install(monkeypatch)
    settings = Settings(endpoint="https://testops.example", token="t",
                        allowed_origins=("https://testops.example",))
    denied = AllureApiError(403, "denied", "mcp")

    async def deny_log_extraction(
        self: LogExtractionService, summaries: list[FailedTestSummary],
    ) -> None:
        raise denied

    monkeypatch.setattr(LogExtractionService, "enrich_with_logs", deny_log_extraction)

    with pytest.raises(AllureApiError) as error:
        asyncio.run(collect_launch(LAUNCH, settings, project_id=5))

    assert error.value is denied


def test_collect_launch_keeps_results_when_image_fetch_hits_fatal_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    fixture = LaunchFixture(
        launch={"id": LAUNCH, "name": "images-partial", "projectId": 5},
        results=[
            {"id": 101, "name": "t1", "status": "failed",
             "statusDetails": {"message": "AlphaFailure: database", "trace": "t1"}},
            {"id": 102, "name": "t2", "status": "failed",
             "statusDetails": {"message": "BetaFailure: payments", "trace": "t2"}},
            {"id": 103, "name": "t3", "status": "failed",
             "statusDetails": {"message": "GammaFailure: inventory", "trace": "t3"}},
            {"id": 104, "name": "t4", "status": "failed",
             "statusDetails": {"message": "DeltaFailure: shipping", "trace": "t4"}},
        ],
        attachments={
            101: [{"id": 9901, "name": "screen-1.png", "contentType": "image/png"}],
            102: [{"id": 9902, "name": "screen-2.png", "contentType": "image/png"}],
            103: [{"id": 9903, "name": "screen-3.png", "contentType": "image/png"}],
            104: [{"id": 9904, "name": "evict.log", "contentType": "text/plain"}],
        },
        contents={9901: png, 9902: png, 9903: png, 9904: b"x" * len(png)},
    )

    class _DropSessionOnSecondImageRefetch(FakeTestOps):
        def __init__(self) -> None:
            super().__init__(fixture)
            self.seen_expand: set[str] = set()
            self.image_refetches: list[str] = []
            self.failed_aql: str | None = None

        def handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/mcp":
                message = json.loads(request.content)
                if message.get("method") == "tools/call":
                    args = message["params"]["arguments"]
                    aql = str(args.get("aql", ""))
                    if aql.startswith("id = ") and args.get("expand"):
                        if aql in self.seen_expand:
                            self.image_refetches.append(aql)
                            if len(self.image_refetches) >= 2:
                                if self.failed_aql is None:
                                    self.failed_aql = aql
                                return httpx.Response(404)
                        else:
                            self.seen_expand.add(aql)
            return super().handle(request)

    fake = _DropSessionOnSecondImageRefetch()
    fake.install(monkeypatch)
    monkeypatch.setattr(mcp_client, "CONTENT_BUDGET_BYTES", len(png))
    settings = Settings(
        endpoint="https://testops.example",
        token="t",
        allowed_origins=("https://testops.example",),
        detail_concurrency=1,
        logs_concurrency=1,
    )

    data = asyncio.run(collect_launch(LAUNCH, settings, images_dir=tmp_path, project_id=5))

    assert len(data.triage.failed_tests) == 4
    assert data.clustering is not None and len(data.clustering.clusters) == 4
    assert len(fake.image_refetches) == 3
    first_id = int(fake.image_refetches[0].removeprefix("id = "))
    assert fake.failed_aql is not None
    assert fake.image_refetches == [f"id = {first_id}", fake.failed_aql, fake.failed_aql]
    assert list(data.images) == [first_id]
    assert data.images[first_id].path.read_bytes() == png
    assert any("Скриншоты получены не полностью" in warning and "HTTP 404" in warning
               for warning in data.warnings)


class _UnstableTestOps(FakeTestOps):
    """Идущий прогон: страницы сдвигаются, полный результат одного падения не отдаётся."""

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/mcp":
            message = json.loads(request.content)
            arguments = (message.get("params") or {}).get("arguments") or {}
            if arguments.get("aql") == "id = 101" and arguments.get("expand"):
                self.requests.append((request.method, request.url.path))
                return httpx.Response(503, text="busy")
        return super().handle(request)

    def _decorate(self, result: dict[str, Any], launch_id: int) -> dict[str, Any]:
        # Сервер, который знает прогон результата: прогон ещё не закрыт.
        return {**super()._decorate(result, launch_id), "launch": {"id": launch_id, "closed": False}}

    def _find(self, arguments: dict[str, Any]) -> dict[str, Any]:
        body = super()._find(arguments)
        page = int(arguments.get("page", 0))
        if not str(arguments.get("aql")).startswith("launch") or page == 0:
            return body
        # Пока шла выгрузка, в начало добавился результат: TestOps насчитывает на один
        # больше, а вторая страница начинается с последнего результата первой.
        body["totalElements"] += 1
        if page == 1:
            size = int(arguments["size"])
            body["content"] = [self._decorate(item, LAUNCH)
                               for item in self.fixture.results[size - 1:2 * size - 1]]
        return body


def test_prepare_reports_incomplete_fetch(project: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("ALLURE_HTTP_RETRIES", "0")
    fake = _UnstableTestOps(default_launch(LAUNCH))
    fake.install(monkeypatch)

    _, run, out = _prepare(project, capsys, LAUNCH)

    fetch = run["triage"]["fetch"]
    assert fetch == {
        "launch_closed": False,
        "results_reported": 9,
        "results_received": 7,
        "duplicates": 1,
        "execution_failed": 1,
        "detail_failed": 0,
    }
    lines = [line for line in out.splitlines() if line.startswith("Внимание:")]
    assert any("ещё не закрыт" in line for line in lines)
    assert any("насчитал 9 результатов, получено 7" in line for line in lines)
    assert any("дерево шагов — у 1" in line for line in lines)
    assert sum(1 for warning in run["warnings"] if f"prepare {LAUNCH} --fresh" in warning) == 3
