#!/usr/bin/env python3
"""Фейковый TestOps как настоящий HTTP-сервер — для прогонов агента вне pytest.

Отвечает тем же ``FakeTestOps.handle``, что и тесты, поэтому данные стенда и тестов
одни. Слушает только 127.0.0.1. Каждый запрос пишется строкой JSON в журнал (у запросов
к MCP — ещё метод JSON-RPC ``rpc`` и инструмент ``tool``).

    python tests/fake_testops_server.py --fixture default --port 8777 --log requests.jsonl

``--delay СЕК`` — задержка каждого ответа: медленный TestOps, на котором ``prepare`` уходит
в фоновое задание (ответ ``running``).
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))

from skill_fake_testops import (  # noqa: E402
    FakeTestOps,
    LaunchFixture,
    default_launch,
    flaky_launch,
    green_launch,
    info_only_launch,
    injection_launch,
    log_drilldown_launch,
    many_launch,
    no_logs_launch,
    scant_launch,
    screenshot_launch,
    test_bug_launch,
    wide_launch,
)

FIXTURES: dict[str, Callable[[], LaunchFixture]] = {
    "default": default_launch,
    "green": green_launch,
    "info_only": info_only_launch,
    "injection": injection_launch,
    "scant": scant_launch,
    "mixed": lambda: _mixed_launch(),
    "retries": lambda: _retries_launch(),
    "known": lambda: _known_launch(),
    "split": lambda: _split_launch(),
    "unique": lambda: _unique_launch(),
    "shared": lambda: _shared_launch(),
    "log_drilldown": log_drilldown_launch,
    "test_bug": test_bug_launch,
    "wide": wide_launch,
    "flaky": flaky_launch,
    "no_logs": no_logs_launch,
    "screenshot": lambda: screenshot_launch(
        png=(Path(__file__).parent / "fixtures" / "images" / "cookie_banner.png").read_bytes()),
}


def _mixed_launch() -> LaunchFixture:
    """Склеенная группа: одинаковый assertion, в логах два разных сбоя с общим специфичным
    классом исключения (корпус эталона, E08).

    Два разных NPE кластеризация уже разделяет по несхожести блоков; общий специфичный класс
    исключения (``OrderProcessingException``) удерживает группу вместе — её различает модель.
    """
    from eval.corpus_dev import same_assertion_two_npes

    fixture = same_assertion_two_npes().fixture
    fixture.contents = {
        att_id: raw.replace(
            b"java.lang.NullPointerException", b"ru.company.OrderProcessingException"
        ).replace(
            b'Cannot invoke "Discount.percent()" because "discount" is null',
            b"HikariPool-1 - Connection is not available, request timed out after 30000ms",
        )
        for att_id, raw in fixture.contents.items()
    }
    return fixture


def _retries_launch() -> LaunchFixture:
    """Повторы: те же и другие ошибки попыток, прошёл после повтора (корпус эталона, E09)."""
    from eval.corpus_dev import retries

    return retries().fixture


def _known_launch() -> LaunchFixture:
    """Одна причина за тремя симптомами и посторонняя проблема (корпус эталона, E10)."""
    from eval.corpus_dev import known_issue_symptoms

    return known_issue_symptoms().fixture


def _split_launch() -> LaunchFixture:
    """Одна NPE из двух шагов теста — кластеризация делит её, после разбора пометка «одна
    причина» (корпус эталона, E11)."""
    from eval.corpus_dev import step_split_one_cause

    return step_split_one_cause().fixture


def _unique_launch() -> LaunchFixture:
    """Отказ уникальности у ссылки и у папки: один класс причины, разные объекты — после
    разбора проблемы остаются раздельными (корпус эталона, E12)."""
    from eval.corpus_dev import unique_conflict_two_objects

    return unique_conflict_two_objects().fixture


def _shared_launch() -> LaunchFixture:
    """Общий лог сервиса с ошибками разных операций у всех тестов; у теста без запроса id
    операции неизвестен (корпус эталона, L01)."""
    from eval.corpus_dev import shared_service_log

    return shared_service_log().fixture


def build_fixture(spec: str) -> LaunchFixture:
    """``default`` | ``green`` | ``info_only`` | ``injection`` | ``scant`` | ``mixed`` |
    ``retries`` | ``known`` | ``split`` | ``unique`` | ``shared`` | ``log_drilldown`` |
    ``test_bug`` | ``screenshot`` | ``no_logs`` | ``wide`` | ``many:<число>``."""
    name, _, arg = spec.partition(":")
    if name == "many":
        return many_launch(int(arg or 40))
    if name not in FIXTURES or arg:
        raise ValueError(f"Неизвестный fixture: {spec}")
    return FIXTURES[name]()


def _rpc_fields(body: bytes) -> dict[str, Any]:
    """Метод JSON-RPC и инструмент запроса к MCP — для журнала (проверка «только чтение»)."""
    try:
        message = json.loads(body) if body else None
    except ValueError:
        return {}
    if not isinstance(message, dict) or "method" not in message:
        return {}
    fields: dict[str, Any] = {"rpc": message["method"]}
    params = message.get("params")
    if message["method"] == "tools/call" and isinstance(params, dict):
        fields["tool"] = params.get("name")
    return fields


class FakeTestOpsServer:
    """HTTP-обёртка над ``FakeTestOps`` в фоновом потоке."""

    def __init__(self, fixture: LaunchFixture, *, port: int = 0,
                 log_path: Path | None = None, delay: float = 0.0,
                 also_launches: tuple[int, ...] = ()) -> None:
        self.fake = FakeTestOps(fixture, also_launches=also_launches)
        self.log_path = log_path
        self.delay = delay
        self._lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", port), self._handler_class())
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def endpoint(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host!s}:{port}"

    def start(self) -> FakeTestOpsServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def __enter__(self) -> FakeTestOpsServer:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def _record(self, entry: dict[str, Any]) -> None:
        if self.log_path is None:
            return
        with self._lock, self.log_path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _handler_class(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                if server.delay:
                    time.sleep(server.delay)
                request = httpx.Request(self.command, f"http://testops.local{self.path}",
                                        headers=dict(self.headers), content=body)
                session = ""
                try:
                    response = server.fake.handle(request)
                    content = response.read()
                    status = response.status_code
                    content_type = response.headers.get("content-type", "application/json")
                    session = response.headers.get("mcp-session-id", "")
                except Exception as error:  # noqa: BLE001 — ошибка fixture видна в журнале
                    content = json.dumps({"error": repr(error)}).encode("utf-8")
                    status, content_type = 500, "application/json"
                server._record({"time": time.time(), "method": self.command,
                                "path": self.path, "status": status, **_rpc_fields(body)})
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                if session:
                    self.send_header("Mcp-Session-Id", session)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fixture", default="default")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--log", type=Path)
    parser.add_argument("--delay", type=float, default=0.0, help="задержка каждого ответа, с")
    args = parser.parse_args(argv)
    server = FakeTestOpsServer(build_fixture(args.fixture), port=args.port, log_path=args.log,
                               delay=args.delay)
    with server:
        print(f"ALLURE_ENDPOINT={server.endpoint}", flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
