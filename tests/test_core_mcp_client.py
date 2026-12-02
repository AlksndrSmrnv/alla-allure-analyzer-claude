"""Клиент MCP TestOps: сеанс, транспорт JSON/SSE, повторы, параметры по схеме, полный результат."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import skill_fixtures  # noqa: F401  # добавляет scripts/ в sys.path
from pydantic import ValidationError
from skill_fake_testops import (
    _REAL_ASYNC_CLIENT,
    APP_LOG,
    FIND_TOOL_SCHEMA,
    FULL_EXPAND,
    MCP_SESSION,
    TOKEN,
    FakeTestOps,
    LaunchFixture,
    default_launch,
)

from alla_core import exceptions
from alla_core.clients.mcp_client import TestOpsMcpClient, _decode
from alla_core.config import ProjectRef, Settings
from alla_core.exceptions import AllureApiError, ConfigurationError, McpError
from alla_core.models.common import TestStatus as Status
from alla_core.models.testops import FailedTestSummary, ImageAttachmentRef
from alla_core.services.log_extraction_service import LogExtractionConfig, LogExtractionService
from alla_core.services.triage_service import TriageService
from alla_skill_lib.errors import fetch_error_hint
from alla_skill_lib.images import fetch_images

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"endpoint": "https://testops.example", "token": TOKEN, "page_size": 3,
                              "allowed_origins": ("https://testops.example",)}
    return Settings(**{**values, **overrides})


def _run(settings: Settings, action: Callable[[TestOpsMcpClient], Any], *,
         project_id: int | None = 5) -> Any:
    async def main() -> Any:
        async with TestOpsMcpClient(settings, project_id=project_id) as client:
            client._sleep = _no_sleep  # type: ignore[assignment]
            return await action(client)
    return asyncio.run(main())


SLEPT: list[float] = []


async def _no_sleep(delay: float) -> None:
    SLEPT.append(delay)


@pytest.fixture(autouse=True)
def _clear_sleeps() -> None:
    SLEPT.clear()


def _install(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]],
) -> None:
    class _Client(_REAL_ASYNC_CLIENT):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)


def _failed_summary(result_id: int) -> FailedTestSummary:
    return FailedTestSummary(test_result_id=result_id, name=f"test-{result_id}", status=Status.FAILED)


def _reject_result_calls(
    fake: FakeTestOps, rejected: list[str],
) -> Callable[[httpx.Request], Awaitable[httpx.Response]]:
    async def handle(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        if message.get("method") == "tools/call":
            aql = message["params"]["arguments"]["aql"]
            if aql.startswith("id = "):
                rejected.append(aql)
                await asyncio.sleep(0)  # имитируем ожидание сети при параллельных запросах
                return httpx.Response(404)
        return fake.handle(request)

    return handle


# --- сеанс и транспорт ---------------------------------------------------------------------


def test_session_headers_and_token(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    fake = FakeTestOps(default_launch())

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return fake.handle(request)

    _install(monkeypatch, handler)
    tools = _run(_settings(), lambda client: client.connect())

    assert [tool["name"] for tool in tools] == ["testops_find_testresults"]
    assert all(request.url == "https://testops.example/api/mcp" for request in seen)
    assert all(request.headers["Authorization"] == f"api-token {TOKEN}" for request in seen)
    methods = [json.loads(request.content)["method"] for request in seen]
    assert methods == ["initialize", "notifications/initialized", "tools/list"]
    assert "Mcp-Session-Id" not in seen[0].headers
    assert all(request.headers["Mcp-Session-Id"] == MCP_SESSION for request in seen[1:])
    assert seen[1].headers["MCP-Protocol-Version"] == "2025-06-18"


def test_own_mcp_url_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []
    fake = FakeTestOps(default_launch())

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return fake.handle(httpx.Request(request.method, "https://testops.example/api/mcp",
                                         headers=request.headers, content=request.content))

    _install(monkeypatch, handler)
    _run(_settings(mcp_url="https://mcp.example/testops",
                   allowed_origins=("https://testops.example", "https://mcp.example")), lambda client: client.connect())
    assert set(urls) == {"https://mcp.example/testops"}


@pytest.mark.parametrize("sse", [False, True])
def test_launch_and_full_result_over_json_and_sse(monkeypatch: pytest.MonkeyPatch, sse: bool) -> None:
    fake = FakeTestOps(default_launch())
    fake.sse = sse
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        results = await client.get_all_test_results_for_launch(777)
        steps = await client.get_test_result_execution(101)
        attachments = await client.get_attachments_for_test_result(101)
        content = await client.get_attachment_content(9001)
        return results, steps, attachments, content

    results, steps, attachments, content = _run(_settings(), action)

    assert [result.id for result in results] == [item["id"] for item in default_launch().results]
    assert steps[0].name == "Создать заказ"
    assert [(item.id, item.name, item.size) for item in attachments] == [
        (9001, "app.log", len(APP_LOG.encode()))]
    assert content == APP_LOG.encode("utf-8")
    # Страницы по 3 и один полный запрос: шаги, вложения и содержимое — из одного ответа.
    assert fake.calls == [
        {"aql": "launch = 777", "projectId": 5, "page": 0, "size": 3},
        {"aql": "launch = 777", "projectId": 5, "page": 1, "size": 3},
        {"aql": "launch = 777", "projectId": 5, "page": 2, "size": 3},
        {"aql": "id = 101", "projectId": 5, "expand": FULL_EXPAND},
    ]


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
def test_sse_with_a_server_ping_and_any_line_breaks(monkeypatch: pytest.MonkeyPatch,
                                                     newline: str) -> None:
    fake = FakeTestOps(default_launch())
    fake.sse, fake.sse_ping, fake.sse_newline = True, True, newline
    fake.install(monkeypatch)

    page = _run(_settings(), lambda client: client.get_test_results_for_launch(777))
    assert [result.id for result in page.content] == [101, 102, 103]
    # На каждый ping в потоке клиент ответил пустым результатом.
    assert fake.answers and all(answer == {"jsonrpc": "2.0", "id": "srv-1", "result": {}}
                                for answer in fake.answers)


def test_sse_stream_is_closed_after_the_own_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервер не закрывает поток после ответа: клиент не ждёт его конца."""
    fake = FakeTestOps(default_launch())

    class _Endless(httpx.AsyncByteStream):
        def __init__(self, first: bytes) -> None:
            self.first = first

        async def __aiter__(self):  # type: ignore[override]
            yield self.first
            await asyncio.sleep(3600)  # поток висит, пока клиент его не закроет
            yield b""

    def handler(request: httpx.Request) -> httpx.Response:
        response = fake.handle(request)
        message = json.loads(request.content)
        if message.get("method") != "tools/call":
            return response
        frame = b"data: " + response.content + b"\n\n"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              stream=_Endless(frame))

    _install(monkeypatch, handler)

    async def action(client: TestOpsMcpClient) -> Any:
        return await asyncio.wait_for(client.get_test_results_for_launch(777), timeout=5)

    page = _run(_settings(), action)
    assert [result.id for result in page.content] == [101, 102, 103]


def test_unknown_protocol_version_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())

    def handler(request: httpx.Request) -> httpx.Response:
        response = fake.handle(request)
        if json.loads(request.content).get("method") == "initialize":
            body = json.loads(response.content)
            body["result"]["protocolVersion"] = "2024-11-05"
            return httpx.Response(200, json=body, headers={"Mcp-Session-Id": MCP_SESSION})
        return response

    _install(monkeypatch, handler)
    with pytest.raises(McpError) as exc_info:
        _run(_settings(), lambda client: client.connect())
    assert exc_info.value.reason == "protocol" and "2024-11-05" in str(exc_info.value)


def test_missing_tool_and_missing_server_get_hints(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    fake.tools = []
    fake.install(monkeypatch)
    settings = _settings()

    with pytest.raises(McpError) as no_tool:
        _run(settings, lambda client: client.connect())
    assert no_tool.value.reason == "no_tool" and "26.2.1.8" in str(no_tool.value)
    assert "ALLURE_MCP_URL" in fetch_error_hint(no_tool.value, settings, Path(".env"))

    for status, reason in ((404, "not_found"), (405, "transport")):
        _install(monkeypatch, lambda request, status=status: httpx.Response(status))
        with pytest.raises(McpError) as exc_info:
            _run(settings, lambda client: client.connect())
        assert exc_info.value.reason == reason
        assert "https://testops.example/api/mcp" in fetch_error_hint(exc_info.value, settings,
                                                                     Path(".env"))


def test_bad_token_is_a_token_error(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeTestOps(default_launch(), auth_status=403).install(monkeypatch)
    settings = _settings()
    with pytest.raises(AllureApiError) as exc_info:
        _run(settings, lambda client: client.connect())
    assert exc_info.value.status_code == 403
    assert "Проверь ALLURE_TOKEN" in fetch_error_hint(exc_info.value, settings, Path(".env"))


@pytest.mark.parametrize(("error", "fatal"), [
    *((AllureApiError(status, "error", "mcp"), True) for status in (302, 307, 401, 403)),
    *((AllureApiError(status, "error", "mcp"), False) for status in (0, 404, 503)),
    *((McpError(reason, "error"), True)
      for reason in ("not_found", "transport", "no_tool", "no_project", "protocol")),
    *((McpError(reason, "error"), False) for reason in ("tool", "response")),
    (RuntimeError("error"), False),
])
def test_is_fatal_testops_error(error: BaseException, fatal: bool) -> None:
    assert exceptions.is_fatal_testops_error(error) is fatal


def test_triage_stops_queued_results_after_redirect_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = default_launch()
    fixture.results = [{"id": result_id, "status": "failed"} for result_id in (201, 202, 203)]
    fake = FakeTestOps(fixture)
    redirected: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        if message.get("method") == "tools/call":
            aql = message["params"]["arguments"]["aql"]
            if aql.startswith("id = "):
                redirected.append(aql)
                return httpx.Response(302, headers={"Location": "https://sso.example/login"})
        return fake.handle(request)

    _install(monkeypatch, handle)
    settings = _settings(detail_concurrency=1)

    with pytest.raises(AllureApiError, match="перенаправление") as error:
        _run(settings, lambda client: TriageService(client, settings).analyze_launch(777))

    assert error.value.status_code == 302
    assert redirected == ["id = 201"]


@pytest.mark.parametrize("kind", ["truncated_sse", "non_json_tool"])
def test_triage_skips_single_bad_tool_response_and_keeps_others(
    monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    fixture = default_launch()
    fixture.results = [{"id": 201, "status": "failed"}, {"id": 202, "status": "failed"}]
    fixture.details[202] = {
        "id": 202,
        "status": "failed",
        "scenario": {"steps": [{"name": "Step 202", "status": "failed",
                                "statusDetails": {"message": "boom", "trace": "trace-202"}}]},
    }
    fake = FakeTestOps(fixture)

    def handle(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        if message.get("method") == "tools/call":
            args = message["params"]["arguments"]
            if args["aql"] == "id = 201" and args.get("expand"):
                if kind == "truncated_sse":
                    return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                          content=b": keep-alive\n\n")
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"content": [{"type": "text", "text": "not-json"}]},
                })
        return fake.handle(request)

    _install(monkeypatch, handle)
    settings = _settings(detail_concurrency=1)
    report = _run(settings, lambda client: TriageService(client, settings).analyze_launch(777))

    assert report.fetch.execution_failed == 1
    by_id = {item.test_result_id: item for item in report.failed_tests}
    assert by_id[202].status_message == "boom" and by_id[202].status_trace == "trace-202"


def test_truncated_sse_during_initialize_is_protocol_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, lambda request: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, content=b": empty\n\n",
    ))

    with pytest.raises(McpError, match="SSE") as error:
        _run(_settings(), lambda client: client.connect())

    assert error.value.reason == "protocol"


def test_triage_stops_queued_results_after_session_recovery_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fixture = default_launch()
    fixture.results = [{"id": result_id, "status": "failed"} for result_id in range(201, 207)]
    rejected: list[str] = []
    _install(monkeypatch, _reject_result_calls(FakeTestOps(fixture), rejected))
    settings = _settings(detail_concurrency=2)

    with pytest.raises(McpError, match="HTTP 404") as error:
        _run(settings, lambda client: TriageService(client, settings).analyze_launch(777))

    assert error.value.reason == "protocol"
    assert sorted(rejected) == ["id = 201"] * 2 + ["id = 202"] * 2
    assert "Не удалось получить execution" not in caplog.text


@pytest.mark.parametrize("stage", ["missing_trace", "attempt"])
def test_triage_stops_queued_detail_requests_after_access_error(
    monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    fixture = default_launch()
    fixture.results = [{"id": result_id, "status": "failed", "historyId": f"test-{result_id}"}
                       for result_id in (201, 202, 203)]
    if stage == "attempt":
        for result in list(fixture.results):
            fixture.results.append({**result, "id": result["id"] + 100, "hidden": True})
            result["statusDetails"] = {"message": "failure", "trace": "stack trace"}
    fake = FakeTestOps(fixture)
    rejected: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        if message.get("method") == "tools/call":
            args = message["params"]["arguments"]
            if args["aql"].startswith("id = "):
                if not args.get("expand"):
                    rejected.append(args["aql"])
                    return httpx.Response(403)
                if stage == "missing_trace":
                    return httpx.Response(503)  # полный результат не кешируется
        return fake.handle(request)

    _install(monkeypatch, handle)
    settings = _settings(detail_concurrency=1, http_retries=0)

    with pytest.raises(AllureApiError) as error:
        _run(settings, lambda client: TriageService(client, settings).analyze_launch(777))

    assert error.value.status_code == 403
    assert rejected == ["id = 301" if stage == "attempt" else "id = 201"]


def test_temporary_failures_are_retried_like_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    script: list[object] = [httpx.Response(502), httpx.ConnectError("refused"),
                            httpx.Response(429, headers={"Retry-After": "7"})]

    def handler(request: httpx.Request) -> httpx.Response:
        if script:
            item = script.pop(0)
            if isinstance(item, Exception):
                raise item
            assert isinstance(item, httpx.Response)
            return item
        return fake.handle(request)

    _install(monkeypatch, handler)
    _run(_settings(), lambda client: client.connect())
    assert SLEPT == [1.0, 2.0, 7.0]


def test_retries_give_up_and_internal_error_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def handler(status: int) -> Callable[[httpx.Request], httpx.Response]:
        def handle(request: httpx.Request) -> httpx.Response:
            calls.append(status)
            return httpx.Response(status, text="boom")
        return handle

    _install(monkeypatch, handler(503))
    with pytest.raises(AllureApiError) as exc_info:
        _run(_settings(http_retries=2), lambda client: client.connect())
    assert exc_info.value.status_code == 503 and len(calls) == 3

    calls.clear()
    _install(monkeypatch, handler(500))
    with pytest.raises(AllureApiError):
        _run(_settings(), lambda client: client.connect())
    assert len(calls) == 1


def test_forgotten_session_is_reopened_once(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    dropped: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        if message.get("method") == "tools/call" and not dropped:
            dropped.append(True)
            return httpx.Response(404)  # сервер перезапустился и забыл сеанс
        return fake.handle(request)

    _install(monkeypatch, handler)
    page = _run(_settings(), lambda client: client.get_test_results_for_launch(777))
    assert [result.id for result in page.content] == [101, 102, 103]
    assert fake.calls == [{"aql": "launch = 777", "projectId": 5, "page": 0, "size": 3}]


def test_parallel_requests_share_one_new_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервер забыл сеанс посреди параллельной выгрузки: новый сеанс один, и все запросы
    проходят в нём, а не уходят без Mcp-Session-Id."""
    fake = FakeTestOps(default_launch())
    sessions = iter(["session-a", "session-b", "session-c"])
    current: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        if message.get("method") == "initialize":
            current.append(next(sessions))
            body = json.loads(fake.handle(request).content)
            return httpx.Response(200, json=body, headers={"Mcp-Session-Id": current[-1]})
        if request.headers.get("Mcp-Session-Id") != current[-1]:
            return httpx.Response(404)
        headers = dict(request.headers)
        headers["mcp-session-id"] = MCP_SESSION
        forwarded = httpx.Request(request.method, request.url, content=request.content,
                                  headers=headers)
        return fake.handle(forwarded)

    _install(monkeypatch, handler)

    async def action(client: TestOpsMcpClient) -> Any:
        await client.connect()
        current.append("session-z")  # сервер перезапустился: прежний сеанс забыт
        return await asyncio.gather(*(client.get_test_result_execution(result_id)
                                      for result_id in (101, 102, 103, 108)))

    steps = _run(_settings(), action)
    assert len(steps) == 4 and steps[0][0].name == "Создать заказ"
    assert current == ["session-a", "session-z", "session-b"]  # одно новое открытие


def test_tool_error_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        return await client._call_tool({"aql": "launch = 777", "projectId": 5,
                                       "expand": FULL_EXPAND})

    with pytest.raises(McpError) as exc_info:
        _run(_settings(), action)
    assert exc_info.value.reason == "tool" and "expand работает только с одним id" in str(exc_info.value)


# --- параметры и страницы ------------------------------------------------------------------


def test_parameter_names_come_from_the_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[dict[str, Any]] = []
    fake = FakeTestOps(default_launch())
    fake.tools = [{**FIND_TOOL_SCHEMA, "inputSchema": {"type": "object", "properties": {
        "query": {}, "pageNumber": {}, "pageSize": {}, "expansion": {}}}}]
    original = fake._find

    def find(arguments: dict[str, Any]) -> dict[str, Any]:
        received.append(arguments)
        renamed = {"query": "aql", "pageNumber": "page", "pageSize": "size", "expansion": "expand"}
        return original({renamed[key]: value for key, value in arguments.items()})

    fake._find = find  # type: ignore[method-assign]
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        await client.get_test_results_for_launch(777)
        return await client.get_test_result_execution(101)

    _run(_settings(), action)
    assert received == [{"query": "launch = 777", "pageNumber": 0, "pageSize": 3},
                        {"query": "id = 101", "expansion": FULL_EXPAND}]


def test_pages_without_totals_continue_until_a_short_page(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    original = fake._find

    def find(arguments: dict[str, Any]) -> Any:
        return original(arguments)["content"]  # голый список, без totalPages

    fake._find = find  # type: ignore[method-assign]
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        results = await client.get_all_test_results_for_launch(777)
        return results, client.last_total_elements

    results, total = _run(_settings(), action)
    assert len(results) == 8 and total is None
    assert [call["page"] for call in fake.calls] == [0, 1, 2, 3]  # последняя — пустая


def test_server_page_size_wins_over_the_requested_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервер урезает страницу до 2 и не шлёт totalPages: страниц по 2, а не по 3 — все 8."""
    fake = FakeTestOps(default_launch())
    original = fake._find

    def find(arguments: dict[str, Any], with_size: bool) -> Any:
        body = original({**arguments, "size": 2})
        del body["totalPages"]
        if not with_size:
            del body["size"]
        return body

    for with_size in (True, False):
        fake.calls.clear()
        fake._find = lambda arguments, with_size=with_size: find(arguments, with_size)  # type: ignore[method-assign]
        fake.install(monkeypatch)
        results = _run(_settings(), lambda client: client.get_all_test_results_for_launch(777))
        assert len({result.id for result in results}) == len(results) == 8 and [call["page"] for call in fake.calls] == [0, 1, 2, 3]


def test_tool_without_page_parameter_gets_one_page(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    fake.tools = [{**FIND_TOOL_SCHEMA, "inputSchema": {"type": "object", "properties": {
        "aql": {}, "size": {}, "expand": {}}}}]
    fake.install(monkeypatch)

    results = _run(_settings(), lambda client: client.get_all_test_results_for_launch(777))
    assert [result.id for result in results] == [101, 102, 103]  # первая страница — один раз
    assert fake.calls == [{"aql": "launch = 777", "size": 3}]  # в схеме нет и проекта


def test_short_pages_without_totals_continue_until_nothing_new(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сервер отдаёт по 2 без итогов и размера: короткая страница — ещё не конец."""
    fake = FakeTestOps(default_launch())
    original = fake._find

    def find(arguments: dict[str, Any]) -> Any:
        return original({**arguments, "size": 2})["content"]

    fake._find = find  # type: ignore[method-assign]
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        results = await client.get_all_test_results_for_launch(777)
        return results, client.last_total_elements

    results, total = _run(_settings(), action)
    assert len({result.id for result in results}) == len(results) == 8
    assert total is None  # итог сервер не сообщил — сверять не с чем
    assert [call["page"] for call in fake.calls] == [0, 1, 2, 3, 4]  # последняя — пустая


def test_total_pages_alone_leave_the_result_count_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    original = fake._find

    def find(arguments: dict[str, Any]) -> Any:
        body = original({**arguments, "size": 2})
        return {"content": body["content"], "totalPages": body["totalPages"]}

    fake._find = find  # type: ignore[method-assign]
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        results = await client.get_all_test_results_for_launch(777)
        return results, client.last_total_elements

    results, total = _run(_settings(), action)
    assert len(results) == 8 and total is None  # не 4 × 3 = 11 «насчитанных» TestOps
    assert [call["page"] for call in fake.calls] == [0, 1, 2, 3]


def test_launch_comes_from_results(monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = default_launch()
    fake = FakeTestOps(fixture)
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        return await TriageService(client, _settings()).analyze_launch(777)

    report = _run(_settings(), action)
    assert (report.launch_name, report.project_id, report.fetch.launch_closed) == (
        "Regression nightly", 5, None)
    assert report.launch_created_ms == fixture.launch["createdDate"]  # самый ранний результат
    # Первая страница из get_launch не запрашивается заново.
    assert [call["page"] for call in fake.calls if "page" in call] == [0, 1, 2]


def test_empty_launch_has_no_results(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeTestOps(default_launch()).install(monkeypatch)
    launch = _run(_settings(), lambda client: client.get_launch(999))
    assert launch.id == 999 and launch.name is None


# --- полный результат ----------------------------------------------------------------------


def _full_fixture(full: dict[str, Any]) -> LaunchFixture:
    fixture = default_launch()
    fixture.details[101] = {"id": 101, "status": "failed", **full}
    return fixture


def test_full_result_decodes_attachments_and_orders_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = _full_fixture({
        "message": "expected: <200> but was: <500>",
        "trace": "java.lang.AssertionError",
        "scenario": {"steps": [{"name": "Создать заказ", "status": "failed",
                                "attachments": [{"id": 2}, 3],
                                "steps": [{"name": "вложенный", "status": "passed"}]}]},
        "fixtures": [{"name": "tearDown", "type": "after", "status": "passed"},
                     {"name": "setUp", "type": "before", "status": "passed",
                      "attachments": [1]}],
        "attachments": {
            "1": {"name": "setup.log", "contentType": "text/plain", "contentLength": 5,
                  "content": "ready"},
            "2": {"name": "screen.png", "contentType": "image/png", "contentLength": len(PNG),
                  "content": base64.b64encode(PNG).decode()},
            "3": {"id": 3, "name": "body.json", "contentType": "application/json",
                  "content": '{"a": 1}'},
        },
    })
    FakeTestOps(fixture).install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        steps = await client.get_test_result_execution(101)
        detail = await client.get_test_result_detail(101)
        contents = [await client.get_attachment_content(item) for item in (1, 2, 3)]
        attachments = await client.get_attachments_for_test_result(101)
        return steps, detail, contents, attachments

    steps, detail, contents, attachments = _run(_settings(), action)

    assert [step.name for step in steps] == ["setUp", "Создать заказ", "tearDown"]
    assert [item.id for item in steps[0].attachments or []] == [1]
    body = steps[1]
    assert [item.name for item in body.attachments or []] == ["screen.png", "body.json"]
    assert body.steps is not None and body.steps[0].name == "вложенный"
    assert detail.status_details == {"message": "expected: <200> but was: <500>",
                                     "trace": "java.lang.AssertionError"}
    assert contents == [b"ready", PNG, b'{"a": 1}']
    assert [(item.id, item.size, item.content_type) for item in attachments] == [
        (1, 5, "text/plain"), (2, len(PNG), "image/png"), (3, None, "application/json")]
    assert all("content" not in (item.model_extra or {}) for item in attachments)


@pytest.mark.parametrize("root", [
    {"name": "createOrder", "status": "failed"},
    {"name": "Checkout"},  # имя без статуса — шаг пути
    {"status": "failed"},  # безымянный failed-корень — предок упавшего шага
])
def test_scenario_root_with_step_fields_is_kept(monkeypatch: pytest.MonkeyPatch,
                                                root: dict[str, Any]) -> None:
    fixture = _full_fixture({
        "message": "boom",
        "scenario": {**root, "steps": [{"name": "Открыть", "status": "passed"}]},
        "attachments": {},
    })
    FakeTestOps(fixture).install(monkeypatch)
    steps = _run(_settings(), lambda client: client.get_test_result_execution(101))
    assert [(step.name, step.status) for step in steps] == [(root.get("name"), root.get("status"))]
    assert steps[0].steps is not None and steps[0].steps[0].name == "Открыть"


def test_message_of_the_full_result_reaches_triage_without_a_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """В списке у теста нет ошибки, в полном ответе — только сообщение, шаги passed."""
    fixture = default_launch()
    fixture.details[108] = {"id": 108, "status": "failed", "message": "Order not found",
                            "scenario": {"steps": [{"name": "Шаг", "status": "passed"}]},
                            "attachments": {}}
    FakeTestOps(fixture).install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        return await TriageService(client, _settings()).analyze_launch(777)

    report = _run(_settings(), action)
    silent = next(test for test in report.failed_tests if test.test_result_id == 108)
    assert silent.status_message == "Order not found" and not silent.status_trace


def test_teardown_fixtures_go_after_the_test_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = _full_fixture({
        "scenario": {"steps": [{"name": "Тело", "status": "failed"}]},
        "fixtures": {"setups": [{"name": "setUp", "status": "passed"}],
                     "teardowns": [{"name": "tearDown", "status": "broken"}]},
        "attachments": {},
    })
    FakeTestOps(fixture).install(monkeypatch)
    steps = _run(_settings(), lambda client: client.get_test_result_execution(101))
    assert [step.name for step in steps] == ["setUp", "Тело", "tearDown"]


def test_content_is_capped_and_evicted_content_is_fetched_again(monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = default_launch()
    fixture.contents[9001] = b"x" * 5000
    fake = FakeTestOps(fixture)
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        client.content_budget = 100  # одно вложение больше бюджета — остаётся последним
        await client.get_attachments_for_test_result(101)
        capped = await client.get_attachment_content(9001, max_bytes=1024)
        default = await client.get_attachment_content(9001)
        client._contents.clear()  # вытеснено
        again = await client.get_attachment_content(9001, max_bytes=10)
        return capped, default, again

    capped, default, again = _run(_settings(logs_max_attachment_bytes=2048), action)
    assert (len(capped), len(default), again) == (1024, 2048, b"x" * 10)
    assert [call for call in fake.calls if call.get("expand")] == [
        {"aql": "id = 101", "projectId": 5, "expand": FULL_EXPAND}] * 2


def test_attachments_of_one_result_larger_than_the_budget_are_all_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = default_launch()
    fixture.attachments[101] = [{"id": 9001 + index, "name": f"part{index}.log", "type": "text/plain"}
                                for index in range(3)]
    for index in range(3):
        fixture.contents[9001 + index] = str(index).encode() * 100
    FakeTestOps(fixture).install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        client.content_budget = 150  # помещается одно вложение из трёх
        await client.get_attachments_for_test_result(101)
        return [await client.get_attachment_content(9001 + index) for index in range(3)]

    assert _run(_settings(), action) == [str(index).encode() * 100 for index in range(3)]


def test_detail_without_expand_for_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    fake.install(monkeypatch)
    detail = _run(_settings(), lambda client: client.get_test_result_detail(106))
    assert detail.hidden and fake.calls == [{"aql": "id = 106", "projectId": 5}]


@pytest.mark.parametrize("returned_id", [202, None])
@pytest.mark.parametrize("expanded", [False, True])
def test_single_foreign_result_is_never_used(
    monkeypatch: pytest.MonkeyPatch, returned_id: int | None, expanded: bool,
) -> None:
    fixture = default_launch()
    fixture.details[101] = {"id": returned_id, "status": "failed", "scenario": [],
                            "message": "Foreign error", "attachments": {}}
    FakeTestOps(fixture).install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> None:
        with pytest.raises(AllureApiError) as exc_info:
            if expanded:
                await client.get_test_result_execution(101)
            else:
                await client.get_test_result_detail(101)
        assert exc_info.value.status_code == 404
        # Ошибочный полный ответ не должен остаться в кеше под запрошенным id.
        fixture.details[101]["id"] = 101
        assert (await client.get_test_result_detail(101)).id == 101

    _run(_settings(), action)


def test_missing_attachment_content_is_not_requested_again(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(_full_fixture({"attachments": {
        "1": {"name": "missing.log", "contentType": "text/plain"},
        "2": {"name": "null.log", "contentType": "text/plain", "content": None},
    }}))
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> None:
        metas = await client.get_attachments_for_test_result(101)
        assert [(meta.id, meta.name) for meta in metas] == [(1, "missing.log"), (2, "null.log")]
        for attachment_id in (1, 2, 1, 2):
            with pytest.raises(AllureApiError) as error:
                await client.get_attachment_content(attachment_id)
            assert error.value.status_code == 404

    _run(_settings(), action)
    assert [call["aql"] for call in fake.calls] == ["id = 101"]


def test_full_refetch_updates_missing_content_and_cache_size(monkeypatch: pytest.MonkeyPatch) -> None:
    attachments = {
        "1": {"name": "evicted.log", "contentType": "text/plain", "content": "a" * 10},
        "2": {"name": "cached.log", "contentType": "text/plain", "content": "b" * 10},
        "4": {"name": "empty.log", "contentType": "text/plain", "content": None},
        "5": {"name": "vanished.log", "contentType": "text/plain", "content": "d" * 10},
    }
    fixture = _full_fixture({"attachments": attachments})
    fixture.details[102] = {"id": 102, "attachments": {
        "3": {"name": "other.log", "contentType": "text/plain", "content": "c" * 10},
    }}
    fake = FakeTestOps(fixture)
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> None:
        client.content_budget = 30
        await client.get_attachments_for_test_result(101)
        await client.get_attachments_for_test_result(102)
        assert await client.get_attachment_content(2) == b"b" * 10
        assert await client.get_attachment_content(5) == b"d" * 10

        del attachments["1"]
        del attachments["5"]
        attachments["2"]["content"] = None
        attachments["4"]["content"] = ""
        for attachment_id in (1, 2, 5, 1, 5):
            with pytest.raises(AllureApiError) as error:
                await client.get_attachment_content(attachment_id)
            assert error.value.status_code == 404
        assert await client.get_attachment_content(4) == b""
        assert 5 not in client._contents and 5 in client._missing_content
        assert client._contents_size == 10

    _run(_settings(), action)
    assert [call["aql"] for call in fake.calls] == ["id = 101", "id = 102", "id = 101"]


@pytest.mark.parametrize("missing_last", [True, False], ids=["missing-last", "content-last"])
def test_duplicate_attachment_content_on_refetch(
    monkeypatch: pytest.MonkeyPatch, missing_last: bool,
) -> None:
    meta = {"id": 1, "name": "duplicate.log", "contentType": "text/plain"}
    fixture = _full_fixture({"attachments": [{**meta, "content": "first"}]})
    fixture.details[102] = {"id": 102, "attachments": {
        "2": {"name": "other.log", "contentType": "text/plain", "content": "other"},
    }}
    fake = FakeTestOps(fixture)
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> None:
        client.content_budget = 5
        await client.get_attachments_for_test_result(101)
        await client.get_attachments_for_test_result(102)
        assert 1 not in client._contents  # вытеснено вложением другого результата

        with_content = {**meta, "content": "final"}
        fixture.details[101]["attachments"] = (
            [with_content, meta] if missing_last else [meta, with_content]
        )
        for _ in range(2):
            if missing_last:
                with pytest.raises(AllureApiError) as error:
                    await client.get_attachment_content(1)
                assert error.value.status_code == 404
            else:
                assert await client.get_attachment_content(1) == b"final"
        assert (1 in client._missing_content) is missing_last
        assert client._contents.get(1) == (None if missing_last else b"final")
        # Промежуточный дубликат с content не должен вытеснять чужой кеш при missing-last.
        assert client._contents.get(2) == (b"other" if missing_last else None)
        assert client._contents_size == 5

    _run(_settings(), action)
    assert [call["aql"] for call in fake.calls] == ["id = 101", "id = 102", "id = 101"]


@pytest.mark.parametrize("refetch", [False, True], ids=["initial-fetch", "evicted-refetch"])
def test_invalid_full_response_keeps_attachment_cache(
    monkeypatch: pytest.MonkeyPatch, refetch: bool,
) -> None:
    attachments = {
        "1": {"name": "first.log", "contentType": "text/plain", "content": "first"},
        "2": {"name": "second.log", "contentType": "text/plain", "content": "second"},
    }
    fixture = _full_fixture({"attachments": attachments})
    fake = FakeTestOps(fixture)
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> None:
        client.content_budget = 6
        if refetch:
            await client.get_attachments_for_test_result(101)
            assert list(client._contents.items()) == [(2, b"second")]

        owners = client._owner.copy()
        contents = client._contents.copy()
        missing = client._missing_content.copy()
        size = client._contents_size
        full = client._full.copy()
        fixture.details[101]["attachments"] = {
            "1": {"name": "first.log"},
            "2": {"name": "second.log"},
            "3": {"name": []},
        }
        with pytest.raises(ValidationError, match="name"):
            if refetch:
                await client.get_attachment_content(1)
            else:
                await client.get_attachments_for_test_result(101)
        assert client._owner == owners
        assert client._contents == contents
        assert client._missing_content == missing
        assert client._contents_size == size
        assert client._full == full

        fixture.details[101]["attachments"] = attachments
        if not refetch:
            await client.get_attachments_for_test_result(101)
        assert await client.get_attachment_content(1) == b"first"
        assert await client.get_attachment_content(2) == b"second"

    _run(_settings(), action)
    assert [call["aql"] for call in fake.calls] == ["id = 101"] * 3


def test_parallel_reads_of_evicted_attachments_share_one_full_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _full_fixture({"attachments": {
        "1": {"name": "first.log", "contentType": "text/plain", "content": "a" * 10},
        "2": {"name": "second.log", "contentType": "text/plain", "content": "b" * 10},
    }})
    fixture.details[102] = {"id": 102, "attachments": {
        "3": {"name": "evicts.log", "contentType": "text/plain", "content": "c" * 20},
    }}
    fake = FakeTestOps(fixture)

    async def handle(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)  # обе операции чтения успевают обратиться к кешу
        return fake.handle(request)

    _install(monkeypatch, handle)

    async def action(client: TestOpsMcpClient) -> list[bytes]:
        client.content_budget = 20
        await client.get_attachments_for_test_result(101)
        await client.get_attachments_for_test_result(102)
        return await asyncio.gather(client.get_attachment_content(1),
                                    client.get_attachment_content(2))

    assert _run(_settings(), action) == [b"a" * 10, b"b" * 10]
    assert [call["aql"] for call in fake.calls] == ["id = 101", "id = 102", "id = 101"]


@pytest.mark.parametrize("attachment_name", [None, "Details.txt", "app.log"])
def test_log_extraction_stops_after_session_recovery_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, attachment_name: str | None,
) -> None:
    fixture = default_launch()
    result_ids = (101, 102, 103, 104)
    for result_id in result_ids:
        fixture.details[result_id] = {"id": result_id, "attachments": {
            str(result_id): {"name": attachment_name, "contentType": "text/plain", "content": "log"},
        }}
    fake = FakeTestOps(fixture)
    rejected: list[str] = []
    reject = _reject_result_calls(fake, rejected)
    unavailable = False

    async def handle(request: httpx.Request) -> httpx.Response:
        return await reject(request) if unavailable else fake.handle(request)

    _install(monkeypatch, handle)

    summaries = [_failed_summary(result_id) for result_id in result_ids]
    summaries[0].status_message = "operUID=op-123"

    async def action(client: TestOpsMcpClient) -> None:
        nonlocal unavailable
        if attachment_name is not None:
            client.content_budget = 3
            for result_id in result_ids:
                await client.get_attachments_for_test_result(result_id)
        unavailable = True
        service = LogExtractionService(client, LogExtractionConfig(concurrency=1))
        await service.enrich_with_logs(summaries)

    with pytest.raises(McpError, match="HTTP 404") as error:
        _run(_settings(), action)

    assert error.value.reason == "protocol"
    assert rejected == ["id = 101"] * 2
    assert "аттачмент" not in caplog.text
    assert summaries[0].operation_ids == []
    assert summaries[0].correlation_hint is None


def test_log_extraction_stops_on_second_pass_operation_log_fatal_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    fixture = default_launch()
    fixture.details[101] = {"id": 101, "attachments": {
        "1": {"name": "service.log", "contentType": "text/plain",
              "content": "2026-09-01 10:00:01 [ERROR] Service: failed [operUID=op-999]\n"},
        "2": {"name": "tail.txt", "contentType": "text/plain", "content": "x" * 20},
    }}
    fixture.details[102] = {"id": 102, "attachments": {
        "3": {"name": "other.log", "contentType": "text/plain", "content": "other"},
    }}
    fake = FakeTestOps(fixture)
    rejected: list[str] = []
    reject = _reject_result_calls(fake, rejected)
    fetches_101 = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal fetches_101
        message = json.loads(request.content)
        if message.get("method") == "tools/call":
            aql = message["params"]["arguments"]["aql"]
            if aql == "id = 101":
                fetches_101 += 1
                if fetches_101 >= 3:
                    return await reject(request)
            elif fetches_101 >= 3:
                return await reject(request)
        return fake.handle(request)

    _install(monkeypatch, handle)
    summaries = [_failed_summary(101), _failed_summary(102)]
    summaries[0].status_message = "operUID=op-123"

    async def action(client: TestOpsMcpClient) -> None:
        client.content_budget = 20
        service = LogExtractionService(client, LogExtractionConfig(concurrency=1))
        await service.enrich_with_logs(summaries)

    with pytest.raises(McpError, match="HTTP 404") as error:
        _run(_settings(), action)

    assert error.value.reason == "protocol"
    assert rejected == ["id = 101"] * 2
    assert "аттачмент" not in caplog.text
    assert summaries[0].operation_ids == []
    assert summaries[0].operation_logs == []
    assert summaries[0].correlation_hint is None
    assert summaries[0].log_snippet is None


def test_log_extraction_keeps_other_attachments_after_item_404(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    fixture = _full_fixture({"attachments": {
        "1": {"name": "missing.log", "contentType": "text/plain"},
        "2": {"name": "app.log", "contentType": "text/plain", "content": APP_LOG},
    }})
    fake = FakeTestOps(fixture)
    fake.install(monkeypatch)
    summary = _failed_summary(101)

    _run(_settings(), lambda client: LogExtractionService(client).enrich_with_logs([summary]))

    assert [(ref.id, ref.name) for ref in summary.log_attachments] == [(2, "app.log")]
    assert "аттачмент 1 (missing.log)" in caplog.text and "HTTP 404" in caplog.text
    assert [call["aql"] for call in fake.calls] == ["id = 101"]


@pytest.mark.parametrize("session_lost", [False, True])
def test_fetch_images_distinguishes_session_404_from_item_404(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    session_lost: bool,
) -> None:
    fixture = default_launch()
    result_ids = (101, 102, 103)
    for result_id in result_ids:
        meta = {"name": "screen.png", "contentType": "image/png"}
        if result_id != 101 or session_lost:
            meta["content"] = base64.b64encode(PNG).decode()
        fixture.details[result_id] = {"id": result_id, "attachments": {str(result_id): meta}}
    fake = FakeTestOps(fixture)
    rejected: list[str] = []
    reject = _reject_result_calls(fake, rejected)
    unavailable = False

    async def handle(request: httpx.Request) -> httpx.Response:
        return await reject(request) if unavailable else fake.handle(request)

    _install(monkeypatch, handle)

    async def action(client: TestOpsMcpClient) -> Any:
        nonlocal unavailable
        client.content_budget = len(PNG)
        for result_id in result_ids:
            await client.get_attachments_for_test_result(result_id)
        unavailable = session_lost
        plan = [(_failed_summary(result_id), ImageAttachmentRef(id=result_id, name="screen.png"))
                for result_id in result_ids]
        return await fetch_images(client, plan, tmp_path, max_bytes=len(PNG), concurrency=1)

    if session_lost:
        with pytest.raises(McpError, match="HTTP 404") as error:
            _run(_settings(), action)
        assert error.value.reason == "protocol"
        assert rejected == ["id = 101"] * 2
        assert not list(tmp_path.iterdir())
    else:
        staged = _run(_settings(), action)
        assert {result_id: image.path.read_bytes() for result_id, image in staged.items()} == {
            102: PNG, 103: PNG,
        }
        assert "Скриншот 101 (screen.png) теста 101 не скачан: HTTP 404" in caplog.text


def test_unknown_attachment_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeTestOps(default_launch()).install(monkeypatch)
    with pytest.raises(AllureApiError) as exc_info:
        _run(_settings(), lambda client: client.get_attachment_content(42))
    assert exc_info.value.status_code == 404


@pytest.mark.parametrize(("content", "mime", "expected"), [
    ("test", None, b"test"),  # правильный base64, но без MIME это текст
    (base64.b64encode("лог".encode("cp1251")).decode(), None,
     base64.b64encode("лог".encode("cp1251"))),  # не UTF-8, но и не файл — текст
    ("test", "text/plain", b"test"),
    (base64.b64encode(PNG).decode(), None, PNG),  # нулевые байты — бинарное
    (base64.b64encode(PNG).decode(), "image/png", PNG),
    ("\r\n".join([base64.b64encode(PNG).decode()[:12], base64.b64encode(PNG).decode()[12:]]) + "\n",
     "image/png", PNG),
    ("\n".join([base64.b64encode(PNG).decode()[:12], base64.b64encode(PNG).decode()[12:]]),
     None, PNG),
    ("   \n\t ", "image/png", b"   \n\t "),
    ("не base64", "image/png", "не base64".encode()),
    ('{"a":1}', "application/vnd.api+json", b'{"a":1}'),
])
def test_attachment_decoding(content: str, mime: str | None, expected: bytes) -> None:
    assert _decode(content, mime) == expected


# --- настройки -----------------------------------------------------------------------------


def test_mcp_url_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill_fixtures.use_memory_keyring(monkeypatch, "t")
    skill_fixtures.allow_testops(
        tmp_path, "https://testops.example", "https://mcp.example",
        endpoint="https://testops.example/",
    )
    assert Settings.load(project_root=tmp_path, environ={}).mcp_endpoint == "https://testops.example/api/mcp"
    # Env ALLURE_MCP_URL is ignored.
    ignored = Settings.load(project_root=tmp_path, environ={"ALLURE_MCP_URL": "https://mcp.example/env"})
    assert ignored.mcp_endpoint == "https://testops.example/api/mcp"
    # File / config.toml MCP URL is accepted.
    skill_fixtures.allow_testops(
        tmp_path, "https://testops.example", "https://mcp.example",
        endpoint="https://testops.example/", mcp_url="https://mcp.example/x",
    )
    own = Settings.load(project_root=tmp_path, environ={})
    assert own.mcp_endpoint == "https://mcp.example/x"
    skill_fixtures.allow_testops(
        tmp_path, "https://testops.example", "https://mcp.example",
        endpoint="https://testops.example/", mcp_url="mcp.example",
    )
    with pytest.raises(ConfigurationError, match="ALLURE_MCP_URL"):
        Settings.load(project_root=tmp_path, environ={})


@pytest.mark.parametrize(("raw", "expected"), [
    ("", ()),
    (" 5 ", (ProjectRef("", 5),)),
    ("5, 7, 12", (ProjectRef("", 5), ProjectRef("", 7), ProjectRef("", 12))),
    ("5, 7, 5,", (ProjectRef("", 5), ProjectRef("", 7))),
    ("orders=5, payments/api=7,", (ProjectRef("orders", 5), ProjectRef("payments/api", 7))),
    ("\\services\\orders\\=5,smoke=5", (ProjectRef("services/orders", 5), ProjectRef("smoke", 5))),
])
def test_project_id_setting(
    raw: str, expected: tuple[ProjectRef, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_fixtures.use_memory_keyring(monkeypatch, "t")
    skill_fixtures.allow_testops(tmp_path, "https://testops.example", endpoint="https://testops.example")
    assert Settings.load(project_root=tmp_path, environ={"ALLURE_PROJECT_ID": raw}).projects == expected


@pytest.mark.parametrize("raw", ["x", "0", "orders=", "=5", "orders=x", "a=1,a=2", "../x=1",
                                 "a/../b=1", "5,orders=6", "²", ","])
def test_wrong_project_id_setting_is_named(
    raw: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_fixtures.use_memory_keyring(monkeypatch, "t")
    skill_fixtures.allow_testops(tmp_path, "https://testops.example", endpoint="https://testops.example")
    with pytest.raises(ConfigurationError, match="ALLURE_PROJECT_ID"):
        Settings.load(project_root=tmp_path, environ={"ALLURE_PROJECT_ID": raw})


# --- проект TestOps --------------------------------------------------------------------------


def test_project_parameter_name_comes_from_the_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    properties = {**FIND_TOOL_SCHEMA["inputSchema"]["properties"]}
    properties["project_id"] = properties.pop("projectId")
    fake.tools = [{**FIND_TOOL_SCHEMA, "inputSchema": {"type": "object", "properties": properties,
                                                       "required": ["aql", "project_id"]}}]
    fake.install(monkeypatch)

    _run(_settings(), lambda client: client.get_test_result_detail(101))
    assert fake.calls == [{"aql": "id = 101", "project_id": 5}]


def test_tool_that_needs_a_project_without_one_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    fake.install(monkeypatch)

    with pytest.raises(McpError) as exc_info:
        _run(_settings(), lambda client: client.get_launch(777), project_id=None)
    assert exc_info.value.reason == "no_project" and fake.calls == []
    hint = fetch_error_hint(exc_info.value, _settings(), Path("/skill/.env"))
    assert "ALLURE_PROJECT_ID" in hint and "orders=5" in hint


def test_project_is_sent_only_if_the_tool_knows_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Схема без проекта (старый сервер): проект не шлётся; схемы нет — шлётся projectId."""
    fake = FakeTestOps(default_launch())
    fake.tools = [{"name": FIND_TOOL_SCHEMA["name"]}]
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> Any:
        await client.connect()
        return client.project_param, client.project_required, await client.get_test_result_detail(101)

    known, required, _ = _run(_settings(), action)
    assert (known, required) == (True, False) and fake.calls == [{"aql": "id = 101", "projectId": 5}]


def test_launch_project_falls_back_to_the_client_project(monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = default_launch()
    fixture.launch["projectId"] = None  # сервер не прислал проект в результатах
    FakeTestOps(fixture).install(monkeypatch)

    launch = _run(_settings(), lambda client: client.get_launch(777), project_id=12)
    assert launch.project_id == 12


def test_other_project_has_no_such_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeTestOps(default_launch()).install(monkeypatch)

    results = _run(_settings(), lambda client: client.get_all_test_results_for_launch(777),
                   project_id=7)
    assert results == []


def test_find_launch_project_detects_project_in_one_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeTestOps(default_launch())
    fake.install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> tuple[int | None, int | None, int | None]:
        found = await client.find_launch_project(777, [7, 9, 5])
        launch = await client.get_launch(777)
        return found, client.project_id, launch.project_id

    found, client_pid, launch_pid = _run(_settings(), action, project_id=None)
    assert (found, client_pid, launch_pid) == (5, 5, 5)
    probes = [call for call in fake.calls if call.get("size") == 1]
    assert any(call.get("projectId") == 5 and call.get("page") == 0 for call in probes)
    assert any(call.get("projectId") == 5 and call.get("size") == 3 for call in fake.calls)


def test_find_launch_project_returns_none_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    fake.install(monkeypatch)

    found = _run(
        _settings(),
        lambda client: client.find_launch_project(777, [7, 9]),
        project_id=None,
    )
    assert found is None
    assert {call.get("projectId") for call in fake.calls} == {7, 9}


def test_find_launch_project_tolerates_single_candidate_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeTestOps(default_launch())
    original = fake._find

    def find(arguments: dict[str, Any]) -> Any:
        if arguments.get("projectId") == 7:
            raise ValueError("access denied to project 7")
        return original(arguments)

    fake._find = find  # type: ignore[method-assign]
    fake.install(monkeypatch)

    found = _run(
        _settings(),
        lambda client: client.find_launch_project(777, [7, 5]),
        project_id=None,
    )
    assert found == 5


def test_find_launch_project_raises_when_all_candidates_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeTestOps(default_launch())

    def find(arguments: dict[str, Any]) -> Any:
        raise ValueError(f"boom {arguments.get('projectId')}")

    fake._find = find  # type: ignore[method-assign]
    fake.install(monkeypatch)

    with pytest.raises(McpError) as exc_info:
        _run(
            _settings(),
            lambda client: client.find_launch_project(777, [7, 9]),
            project_id=None,
        )
    assert exc_info.value.reason == "tool"


def test_find_launch_project_aborts_on_fatal_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTestOps(default_launch())
    original_handle = fake.handle

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("method") == "tools/call":
            return httpx.Response(401, text="unauthorized")
        return original_handle(request)

    fake.handle = handle  # type: ignore[method-assign]
    fake.install(monkeypatch)

    with pytest.raises(AllureApiError) as exc_info:
        _run(
            _settings(),
            lambda client: client.find_launch_project(777, [7, 5]),
            project_id=None,
        )
    assert exc_info.value.status_code == 401


def test_find_launch_project_skips_when_tool_has_no_project_param(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeTestOps(default_launch())
    fake.tools = [{**FIND_TOOL_SCHEMA, "inputSchema": {"type": "object",
                                                       "properties": {"aql": {}}}}]
    fake.install(monkeypatch)

    found = _run(
        _settings(),
        lambda client: client.find_launch_project(777, [7, 5]),
        project_id=None,
    )
    assert found is None and fake.calls == []


@pytest.mark.parametrize("raw", ["nan", "NaN", "inf", "-inf", "+Infinity"])
def test_non_finite_float_settings_rejected(raw: str) -> None:
    with pytest.raises(ConfigurationError, match="ALLURE_CLUSTERING_THRESHOLD"):
        Settings.load(require_testops=False, environ={"ALLURE_CLUSTERING_THRESHOLD": raw})
    with pytest.raises(ConfigurationError, match="ALLURE_CLUSTERING_THRESHOLD"):
        Settings(clustering_threshold=float(raw)).validate(require_testops=False)


def test_failed_reinitialize_does_not_bump_generation_for_concurrent_waiters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой tools/list при переоткрытии сеанса не увеличивает generation: ожидающий повторит init."""
    fake = FakeTestOps(default_launch())
    state = {"tools_calls": 0, "expired": True}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        if method == "tools/call" and state["expired"]:
            return httpx.Response(404, text="session expired")
        if method == "tools/list":
            state["tools_calls"] += 1
            if state["tools_calls"] == 2:
                # Первое переоткрытие падает на tools/list после initialize.
                state["expired"] = False
                return httpx.Response(500, text="temporary failure")
        return fake.handle(request)

    orig_async_client = httpx.AsyncClient

    def patched(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched)

    async def scenario(client: TestOpsMcpClient) -> tuple[list[Any], int]:
        await client.connect()
        gen_before = client._generation
        # Два параллельных запроса получают 404; первый падает в tools/list, второй должен
        # заново выполнить _initialize(), а не уйти в tools/call с _params=None.
        results = await asyncio.gather(
            client.get_test_result_detail(101),
            client.get_test_result_detail(102),
            return_exceptions=True,
        )
        return list(results), client._generation - gen_before

    results, gen_delta = _run(_settings(), scenario)
    errors = [item for item in results if isinstance(item, BaseException)]
    ok = [item for item in results if not isinstance(item, BaseException)]
    assert len(errors) == 1 and isinstance(errors[0], AllureApiError) and errors[0].status_code == 500
    assert len(ok) == 1 and ok[0].id in (101, 102)
    assert gen_delta == 1


def test_utf8_text_attachment_truncation_never_splits_multibyte_char(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Обрезка текстового вложения сверх лимита не рвёт многобайтовый символ UTF-8."""
    fixture = default_launch()
    # Каждая буква кириллицы — 2 байта, эмодзи — 4 байта.
    text = "Ошибка оплаты: " + "Ж" * 200 + "🔥" * 50
    fixture.contents[9001] = text.encode("utf-8")
    FakeTestOps(fixture).install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> list[bytes]:
        await client.get_attachments_for_test_result(101)
        return [
            await client.get_attachment_content(9001, max_bytes=cap)
            for cap in (15, 16, 17, 425, 426, 427, 428)
        ]

    chunks = _run(_settings(logs_max_attachment_bytes=2048), action)
    for chunk in chunks:
        decoded = chunk.decode("utf-8")  # не должно быть UnicodeDecodeError
        assert text.startswith(decoded)


def test_large_multiline_text_log_preserves_head_tail_and_line_numbering_under_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Многострочный лог сверх лимита сохраняет head+tail (безопасно по UTF-8) и
    точную нумерацию строк хвоста через маркер пропуска в ``iter_events``."""
    from alla_core.utils.log_events import iter_events

    fixture = default_launch()
    lines = ["2026-10-14 10:00:00 INFO startup banner line"]
    lines += [f"2026-10-14 10:01:{i % 60:02d} INFO кириллица #{i:04d} " + "а" * 40 for i in range(120)]
    lines.append("2026-10-14 10:09:59 ERROR final crash: DB pool exhausted")
    full_text = "\n".join(lines) + "\n"
    fixture.contents[9001] = full_text.encode("utf-8")
    FakeTestOps(fixture).install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> bytes:
        await client.get_attachments_for_test_result(101)
        return await client.get_attachment_content(9001)

    capped = _run(_settings(logs_max_attachment_bytes=4096), action)
    assert len(capped) <= 4096
    decoded = capped.decode("utf-8")
    assert "startup banner line" in decoded
    assert "final crash: DB pool exhausted" in decoded
    events = list(iter_events(decoded))
    crash = next(ev for ev in events if "final crash: DB pool exhausted" in ev.text)
    assert crash.first_line == len(lines)  # 122 — исходный номер строки в файле!


def test_binary_attachment_with_explicit_max_bytes_keeps_exact_slice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Бинарное вложение режется ровно по ``max_bytes`` (важно для images_max_bytes + 1)."""
    payload = PNG + b"\xd0\x9e" * 3000
    fixture = _full_fixture({
        "attachments": {
            "2": {
                "name": "screen.png",
                "contentType": "image/png",
                "content": base64.b64encode(payload).decode(),
            },
        },
    })
    FakeTestOps(fixture).install(monkeypatch)

    async def action(client: TestOpsMcpClient) -> bytes:
        await client.get_attachments_for_test_result(101)
        return await client.get_attachment_content(2, max_bytes=101)

    sliced = _run(_settings(), action)
    assert len(sliced) == 101
    assert sliced == payload[:101]
