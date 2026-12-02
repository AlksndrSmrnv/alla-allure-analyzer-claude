"""Тесты для LogExtractionService — извлечение ERROR-блоков из логов."""

import json
import logging
from unittest.mock import patch

import pytest

import skill_fixtures  # noqa: F401  # добавляет scripts/ в sys.path
from alla_core.models.common import TestStatus as Status
from alla_core.models.testops import AttachmentMeta, FailedTestSummary
from alla_core.services.log_extraction_service import (
    LogExtractionConfig,
    LogExtractionService,
    _collect_text_http_signals,
    _decode_text,
    _detect_content_type,
    _extract_http_artifacts,
    _format_http_info,
    _scan_json_for_http_signals,
)
from alla_core.utils.log_events import error_events
from skill_factories import make_failed_test_summary


def _extract_error_blocks(log_text: str) -> str:
    return "\n\n".join(event.text for event in error_events(log_text))


def _extract_text_http_info(text: str) -> str:
    return _format_http_info(_collect_text_http_signals(text))


def _scan_json_for_http_info(obj: object) -> str:
    return _format_http_info(_scan_json_for_http_signals(obj))


def _detect_and_extract_http(content: bytes, content_type: str, *, text: str | None = None) -> str:
    return _extract_http_artifacts(content, content_type, text=text)[0]


class TestExtractErrorBlocks:
    """Тесты для _extract_error_blocks."""

    def test_single_error_with_stacktrace(self):
        """Один [ERROR] с полным stack trace."""
        log = (
            "2026-02-09 10:23:44,100 [INFO] Starting test\n"
            "2026-02-09 10:23:45,123 [ERROR] NullPointerException in UserService\n"
            "    at com.example.UserService.getUser(UserService.java:42)\n"
            "    at com.example.Controller.handle(Controller.java:15)\n"
            "    at sun.reflect.NativeMethodAccessorImpl.invoke(NativeMethodAccessorImpl.java:62)\n"
            "2026-02-09 10:23:46,200 [INFO] Test finished"
        )
        result = _extract_error_blocks(log)
        assert "[ERROR] NullPointerException" in result
        assert "UserService.java:42" in result
        assert "Controller.java:15" in result
        assert "[INFO] Starting test" not in result
        assert "[INFO] Test finished" not in result

    def test_multiple_errors(self):
        """Несколько [ERROR] блоков — все извлекаются."""
        log = (
            "2026-02-09 10:23:44,100 [INFO] Boot\n"
            "2026-02-09 10:23:45,123 [ERROR] First error\n"
            "    at com.example.A.foo(A.java:1)\n"
            "2026-02-09 10:23:46,200 [INFO] In between\n"
            "2026-02-09 10:23:47,300 [ERROR] Second error\n"
            "    at com.example.B.bar(B.java:2)\n"
            "2026-02-09 10:23:48,400 [INFO] Done"
        )
        result = _extract_error_blocks(log)
        assert "First error" in result
        assert "A.java:1" in result
        assert "Second error" in result
        assert "B.java:2" in result
        assert "[INFO]" not in result

    def test_no_errors_returns_empty(self):
        """Лог без [ERROR] → пустая строка."""
        log = (
            "2026-02-09 10:23:44,100 [INFO] Starting test\n"
            "2026-02-09 10:23:45,123 [DEBUG] Connecting to DB\n"
            "2026-02-09 10:23:46,200 [INFO] Test finished"
        )
        result = _extract_error_blocks(log)
        assert result == ""

    def test_error_case_insensitive(self):
        """[Error], [error], [ERROR] — все находятся."""
        log = (
            "2026-02-09 10:23:45,123 [Error] Mixed case error\n"
            "2026-02-09 10:23:46,200 [INFO] gap\n"
            "2026-02-09 10:23:47,300 [error] Lower case error\n"
            "2026-02-09 10:23:48,400 [INFO] end"
        )
        result = _extract_error_blocks(log)
        assert "Mixed case error" in result
        assert "Lower case error" in result

    def test_stacktrace_stops_at_non_error_log_line(self):
        """Stack trace заканчивается при встрече новой лог-записи без [ERROR]."""
        log = (
            "2026-02-09 10:23:45,123 [ERROR] Exception occurred\n"
            "    at com.example.Main.run(Main.java:10)\n"
            "    at com.example.Main.main(Main.java:5)\n"
            "Caused by: java.io.IOException: Connection refused\n"
            "    at com.example.Net.connect(Net.java:33)\n"
            "2026-02-09 10:23:46,200 [WARN] Recovery attempted\n"
            "2026-02-09 10:23:47,300 [INFO] Done"
        )
        result = _extract_error_blocks(log)
        assert "Exception occurred" in result
        assert "Main.java:10" in result
        assert "Connection refused" in result
        assert "Net.java:33" in result
        assert "[WARN]" not in result
        assert "[INFO]" not in result

    def test_consecutive_errors_without_gap(self):
        """Два [ERROR] подряд без промежуточных строк."""
        log = (
            "2026-02-09 10:23:45,123 [ERROR] Error one\n"
            "2026-02-09 10:23:45,124 [ERROR] Error two\n"
            "    stacktrace line\n"
            "2026-02-09 10:23:46,200 [INFO] Done"
        )
        result = _extract_error_blocks(log)
        assert "Error one" in result
        assert "Error two" in result
        assert "stacktrace line" in result

    def test_error_at_end_of_log(self):
        """[ERROR] в конце лога без последующей записи."""
        log = (
            "2026-02-09 10:23:44,100 [INFO] Starting\n"
            "2026-02-09 10:23:45,123 [ERROR] Final error\n"
            "    at com.example.End.crash(End.java:99)"
        )
        result = _extract_error_blocks(log)
        assert "Final error" in result
        assert "End.java:99" in result

    def test_empty_log(self):
        """Пустой лог."""
        assert _extract_error_blocks("") == ""

    def test_error_with_iso_timestamp(self):
        """[ERROR] с ISO timestamp (T-separator)."""
        log = (
            "2026-02-09T10:23:45.123Z [ERROR] ISO format error\n"
            "    at some.Class.method(File.java:1)\n"
            "2026-02-09T10:23:46.200Z [INFO] Done"
        )
        result = _extract_error_blocks(log)
        assert "ISO format error" in result
        assert "File.java:1" in result
        assert "[INFO]" not in result


class TestDetectContentType:
    def test_json_mime_detected_as_json(self):
        content = b'{"key": "value", "status": 500}'
        assert _detect_content_type(content, fallback_mime="application/json") == "json"

    def test_text_plain_detected_as_text(self):
        content = b"2026-01-01 [ERROR] something failed"
        assert _detect_content_type(content, fallback_mime="text/plain") == "text"

    def test_xml_mime_detected_as_xml(self):
        content = b"<?xml version='1.0'?><root><error>fail</error></root>"
        assert _detect_content_type(content, fallback_mime="application/xml") == "xml"

    def test_binary_image_returns_binary(self):
        content = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
        assert _detect_content_type(content, fallback_mime="image/png") == "binary"

    def test_json_heuristic_when_mime_says_text(self):
        """Если MIME text/plain, но контент начинается с {, считать json."""
        content = b'{"RqUID": "abc"}'
        assert _detect_content_type(content, fallback_mime="text/plain") == "json"

    def test_mime_parameters_and_case_are_ignored(self):
        content = b'{"key": "value"}'
        assert _detect_content_type(content, fallback_mime="Application/JSON; charset=utf-8") == "json"

    def test_unknown_mime_uses_first_bytes(self):
        assert _detect_content_type(b'{"key": 1}') == "json"
        assert _detect_content_type(b"<root/>") == "xml"
        assert _detect_content_type(b"plain words") == "text"


class TestDecodeText:
    def test_utf8_text_decoded(self):
        content = "Ошибка подключения".encode("utf-8")
        result = _decode_text(content)
        assert result is not None
        assert "Ошибка" in result

    def test_latin1_text_decoded(self):
        content = "connection error".encode("latin-1")
        result = _decode_text(content)
        assert result is not None
        assert "connection" in result

    def test_binary_returns_none(self):
        content = bytes(range(256)) * 4
        result = _decode_text(content)
        assert result is None

    def test_nul_byte_binary_returns_none(self):
        assert _decode_text(b"\x00" * 100) is None
        assert _decode_text(b"hello\x00world") is None

    def test_truncated_multibyte_utf8_tail_decoded_cleanly(self):
        # Срез на середине 2-, 3- и 4-байтового UTF-8 символа не уводит в charset_normalizer
        for text, cut in [("Ошибка подключения", 1), ("Сумма 100€", 1), ("Статус 🔥", 2)]:
            raw = text.encode("utf-8")[:-cut]
            decoded = _decode_text(raw)
            assert decoded == text[:-1]

    def test_utf8_bom_truncated_tail_decoded_cleanly(self):
        text = "Ошибка подключения"
        raw = b"\xef\xbb\xbf" + text.encode("utf-8")[:-1]
        assert _decode_text(raw) == text[:-1]

    def test_cp1251_falls_back_to_charset_normalizer(self):
        text = "Ошибка подключения к базе данных сервера"
        decoded = _decode_text(text.encode("cp1251"))
        assert decoded is not None and "Ошибка подключения" in decoded

    def test_utf16_with_bom_decoded(self):
        text = "Ошибка подключения"
        decoded = _decode_text(text.encode("utf-16"))
        assert decoded is not None and "Ошибка подключения" in decoded


class TestExtractTextHttpInfo:
    def test_extracts_rquid_from_json_text(self):
        text = '{"RqUID": "abc-123", "statusCode": 500, "error": "Service unavailable"}'
        result = _extract_text_http_info(text)
        assert "RqUID=abc-123" in result
        assert "500" in result
        assert "Service unavailable" in result

    def test_extracts_operuid_from_kv_format(self):
        text = "OperUID=xyz-456\nHTTP/1.1 503 Service Unavailable"
        result = _extract_text_http_info(text)
        assert "OperUID=xyz-456" in result
        assert "503" in result

    def test_http_status_line_extracted(self):
        text = "HTTP/1.1 404 Not Found\n{\"message\": \"not found\"}"
        result = _extract_text_http_info(text)
        assert "404" in result

    def test_xml_corr_id_extracted(self):
        text = "<RqUID>req-789</RqUID><fault><faultCode>ERR</faultCode></fault>"
        result = _extract_text_http_info(text)
        assert "req-789" in result
        assert "ERR" in result

    def test_message_included_only_with_error_signal(self):
        """message без признака ошибки не включается."""
        text = '{"message": "All systems operational"}'
        result = _extract_text_http_info(text)
        assert result == ""

    def test_message_included_when_error_present(self):
        """message включается если рядом есть error-поле."""
        text = '{"error": "timeout", "message": "Connection timed out after 30s"}'
        result = _extract_text_http_info(text)
        assert "Connection timed out" in result

    def test_corr_id_without_error_signal_returns_empty(self):
        text = '{"RqUID": "abc-123"}'
        result = _extract_text_http_info(text)
        assert result == ""

    def test_no_http_signals_returns_empty(self):
        text = "Just a regular log line without any HTTP context"
        result = _extract_text_http_info(text)
        assert result == ""

    def test_fault_code_extracted(self):
        text = '{"faultCode": "SVC0001", "faultString": "Internal error"}'
        result = _extract_text_http_info(text)
        assert "SVC0001" in result


class TestDetectAndExtractHttp:
    def test_valid_json_uses_scanner(self):
        content = b'{"RqUID": "req-001", "statusCode": 503, "error": "Timeout"}'
        result = _detect_and_extract_http(content, "json")
        assert "req-001" in result
        assert "503" in result
        assert "Timeout" in result

    def test_ndjson_multiple_objects(self):
        content = (
            b'{"RqUID": "r1", "error": "first"}\n'
            b'{"RqUID": "r2", "statusCode": 500}\n'
        )
        result = _detect_and_extract_http(content, "json")
        assert "r1" in result
        assert "r2" in result

    def test_invalid_json_falls_back_to_regex(self):
        content = b'RqUID=fallback-id\nHTTP/1.1 500 Internal Server Error'
        result = _detect_and_extract_http(content, "json")
        assert "fallback-id" in result
        assert "500" in result

    def test_xml_content_uses_regex(self):
        content = b"<RqUID>xml-id</RqUID><faultCode>XML_ERR</faultCode>"
        result = _detect_and_extract_http(content, "xml")
        assert "xml-id" in result
        assert "XML_ERR" in result

    def test_text_content_uses_regex(self):
        content = b'"error": "connection refused"\nRqUID=txt-id'
        result = _detect_and_extract_http(content, "text")
        assert "txt-id" in result
        assert "connection refused" in result

    def test_no_signals_returns_empty(self):
        content = b'{"name": "Alice", "role": "admin"}'
        result = _detect_and_extract_http(content, "json")
        assert result == ""

    def test_json_with_no_http_info_returns_empty(self):
        content = b'{"count": 42, "items": ["a", "b"]}'
        result = _detect_and_extract_http(content, "json")
        assert result == ""

    def test_json_corr_id_without_error_signal_returns_empty(self):
        content = b'{"RqUID": "corr-only"}'
        result = _detect_and_extract_http(content, "json")
        assert result == ""


class TestScanJsonForHttpInfo:
    def test_flat_json_with_all_fields(self):
        obj = {"RqUID": "abc-123", "statusCode": 500, "error": "Service unavailable"}
        result = _scan_json_for_http_info(obj)
        assert "RqUID=abc-123" in result
        assert "500" in result
        assert "Service unavailable" in result

    def test_nested_corr_id(self):
        obj = {"header": {"RqUID": "nested-id", "OperUID": "op-42"}, "body": {}}
        result = _scan_json_for_http_info(obj)
        assert result == ""

    def test_http_status_not_included_if_2xx(self):
        obj = {"statusCode": 200, "message": "OK"}
        result = _scan_json_for_http_info(obj)
        assert result == ""

    def test_http_status_4xx_included(self):
        obj = {"httpStatus": 401, "error": "Unauthorized"}
        result = _scan_json_for_http_info(obj)
        assert "401" in result

    def test_message_not_included_without_error_signal(self):
        obj = {"message": "Transaction completed successfully"}
        result = _scan_json_for_http_info(obj)
        assert result == ""

    def test_message_included_when_error_present(self):
        obj = {"statusCode": 500, "error": "Internal Error", "message": "DB timeout"}
        result = _scan_json_for_http_info(obj)
        assert "DB timeout" in result

    def test_deeply_nested_error(self):
        obj = {
            "response": {
                "header": {"RqUID": "deep-id"},
                "body": {
                    "errors": [
                        {"errorCode": "E001", "errorMessage": "Service down"}
                    ]
                },
            }
        }
        result = _scan_json_for_http_info(obj)
        assert "deep-id" in result
        assert "E001" in result
        assert "Service down" in result

    def test_no_signals_returns_empty(self):
        obj = {"name": "John", "age": 30, "active": True}
        result = _scan_json_for_http_info(obj)
        assert result == ""

    def test_depth_limit_respected(self):
        obj: dict = {"level": 0}
        current = obj
        for i in range(1, 15):
            current["child"] = {"level": i}
            current = current["child"]
        current["RqUID"] = "deep-corr"
        result = _scan_json_for_http_info(obj)
        assert isinstance(result, str)

    def test_list_of_objects(self):
        obj = [
            {"RqUID": "id-1", "error": "first failure"},
            {"RqUID": "id-2", "statusCode": 503},
        ]
        result = _scan_json_for_http_info(obj)
        assert "id-1" in result or "id-2" in result


class FakeAttachmentProvider:
    def __init__(self, attachments: list[AttachmentMeta], content_map: dict[int, bytes]):
        self._attachments = attachments
        self._content_map = content_map

    async def get_attachments_for_test_result(self, test_result_id: int) -> list[AttachmentMeta]:
        return self._attachments

    async def get_attachment_content(self, attachment_id: int) -> bytes:
        return self._content_map[attachment_id]


def make_summary(test_result_id: int = 1) -> FailedTestSummary:
    return FailedTestSummary(test_result_id=test_result_id, name="test_foo", status=Status.FAILED)


class TestLogExtractionServiceIntegration:
    @pytest.mark.asyncio
    async def test_json_attachment_extracts_corr_id_and_error(self):
        content = b'{"RqUID": "req-abc", "statusCode": 503, "error": "Backend unavailable"}'
        att = AttachmentMeta(id=1, name="response.json", type="application/json")
        provider = FakeAttachmentProvider([att], {1: content})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_summary()

        await service.enrich_with_logs([summary])

        assert summary.log_snippet is not None
        assert "req-abc" in summary.log_snippet
        assert "503" in summary.log_snippet
        assert "Backend unavailable" in summary.log_snippet
        assert summary.correlation_hint == "rqUID=req-abc"

    @pytest.mark.asyncio
    async def test_text_attachment_extracts_both_log_and_http(self):
        content = (
            b"2026-01-01 10:00:00 [ERROR] Connection refused\n"
            b'    at Service.java:42\n'
            b'"RqUID": "mixed-id"\n'
            b'"error": "upstream timeout"\n'
        )
        att = AttachmentMeta(id=2, name="test.log", type="text/plain")
        provider = FakeAttachmentProvider([att], {2: content})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_summary()
        # В логе есть id операции: он берётся, только если это операция теста.
        summary.status_message = "Request RqUID=mixed-id failed"

        await service.enrich_with_logs([summary])

        assert summary.log_snippet is not None
        assert "Connection refused" in summary.log_snippet
        assert "mixed-id" in summary.log_snippet

    @pytest.mark.asyncio
    async def test_binary_attachment_skipped(self):
        content = b"\x89PNG\r\n\x1a\n" + b"\x00" * 50
        att = AttachmentMeta(id=3, name="screenshot.png", type="image/png")
        provider = FakeAttachmentProvider([att], {3: content})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_summary()

        await service.enrich_with_logs([summary])

        assert summary.log_snippet is None
        assert summary.correlation_hint is None

    @pytest.mark.asyncio
    async def test_no_processable_attachments_skips_download(self):
        att = AttachmentMeta(id=4, name="data.bin", type="application/octet-stream")
        download_called = []

        class TrackingProvider(FakeAttachmentProvider):
            async def get_attachment_content(self, attachment_id: int) -> bytes:
                download_called.append(attachment_id)
                return b""

        provider = TrackingProvider([att], {})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_summary()
        await service.enrich_with_logs([summary])

        assert len(download_called) == 0
        assert summary.log_snippet is None
        assert summary.correlation_hint is None

    @pytest.mark.asyncio
    async def test_enrich_falls_back_to_status_trace_when_no_processable_attachments(self):
        att = AttachmentMeta(id=40, name="screenshot.png", type="image/png")
        download_called = []

        class TrackingProvider(FakeAttachmentProvider):
            async def get_attachment_content(self, attachment_id: int) -> bytes:
                download_called.append(attachment_id)
                return b""

        provider = TrackingProvider([att], {})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_summary()
        summary.status_trace = "AssertionError: request failed with RqUID=trace-only"

        await service.enrich_with_logs([summary])

        assert len(download_called) == 0
        assert summary.log_snippet is None
        assert summary.correlation_hint == "rqUID=trace-only"

    @pytest.mark.asyncio
    async def test_multiple_json_attachments_combined(self):
        content1 = b'{"RqUID": "first", "error": "step1 failed"}'
        content2 = b'{"RqUID": "second", "statusCode": 500, "error": "step2 failed"}'
        atts = [
            AttachmentMeta(id=10, name="step1.json", type="application/json"),
            AttachmentMeta(id=11, name="step2.json", type="application/json"),
        ]
        provider = FakeAttachmentProvider(atts, {10: content1, 11: content2})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=2))
        summary = make_summary()

        await service.enrich_with_logs([summary])

        assert summary.log_snippet is not None
        assert "first" in summary.log_snippet
        assert "second" in summary.log_snippet

    @pytest.mark.asyncio
    async def test_attachment_name_with_newline_sanitized(self):
        """Имя вложения с переносом строки не ломает формат заголовка секции."""
        content = b'{"RqUID": "id1", "error": "fail"}'
        att = AttachmentMeta(
            id=20, name="Отправлен запрос ->\n", type="application/json"
        )
        provider = FakeAttachmentProvider([att], {20: content})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_summary()

        await service.enrich_with_logs([summary])

        assert summary.log_snippet is not None
        # Заголовок секции должен быть однострочным
        for line in summary.log_snippet.splitlines():
            if line.startswith("---"):
                assert line.strip().endswith("] ---"), (
                    f"Section header broken across lines: {line!r}"
                )

    @pytest.mark.asyncio
    async def test_correlation_only_attachments_do_not_create_log_snippet(self):
        atts = [
            AttachmentMeta(id=30, name="TrRq", type="text/plain"),
            AttachmentMeta(id=31, name="TrRs", type="application/json"),
            AttachmentMeta(id=32, name="DB_LOG", type="text/plain"),
        ]
        provider = FakeAttachmentProvider(
            atts,
            {
                30: b"OperUID=239482348\nRqUID=324234523420",
                31: b'{"OperUID": "239482348"}',
                32: b"OperUID=239482348",
            },
        )
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_summary()

        await service.enrich_with_logs([summary])

        assert summary.log_snippet is None
        assert summary.correlation_hint == "operUID=239482348, rqUID=324234523420"

    @pytest.mark.asyncio
    async def test_enrich_falls_back_to_status_trace_when_attachments_have_no_correlation(self):
        content = b"2026-01-01 10:00:00 [ERROR] Assertion failed"
        att = AttachmentMeta(id=40, name="test.log", type="text/plain")
        provider = FakeAttachmentProvider([att], {40: content})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_summary()
        summary.status_trace = "Caused by: HttpError: RqUID=abc-xyz not found"

        await service.enrich_with_logs([summary])

        assert summary.correlation_hint == "rqUID=abc-xyz"

    @pytest.mark.asyncio
    async def test_enrich_collects_own_ids_from_trace_and_response(self):
        content = b"OperUID=op-a\nHTTP/1.1 500 Internal Server Error"
        att = AttachmentMeta(id=41, name="response.txt", type="text/plain")
        provider = FakeAttachmentProvider([att], {41: content})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_summary()
        summary.status_trace = "OperUID=op-b"

        await service.enrich_with_logs([summary])

        # Ответ — не лог: его id и id трейса — операции самого теста.
        assert summary.correlation_hint == "operUID=op-a, operUID=op-b"
        assert summary.operation_ids == ["operUID=op-a", "operUID=op-b"]
        assert summary.operation_logs == []

    @pytest.mark.asyncio
    async def test_enrich_keeps_none_when_both_sources_empty(self):
        content = b"2026-01-01 10:00:00 [ERROR] Assertion failed"
        att = AttachmentMeta(id=42, name="test.log", type="text/plain")
        provider = FakeAttachmentProvider([att], {42: content})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_summary()

        await service.enrich_with_logs([summary])

        assert summary.correlation_hint is None

    @pytest.mark.asyncio
    async def test_structured_journal_attachment_extracted_in_full(self):
        """text/plain вложение с JSON-массивом структурированных лог-записей.

        Должно дать секцию ``--- [журнал: ...] ---`` со всеми объектами и
        полями, без HTTP-секции (handler `consumed=True`).
        """
        import json as _json

        items = [
            {
                "deploymentUnit": "billing-prod",
                "tenantCode": "tenant-42",
                "subsystem": "billing-service",
                "stackTrace": "com.example.Billing.charge(Billing.java:42)\n  at sun.reflect.GeneratedMethodAccessor1.invoke",
                "message": "Failed to charge order #123",
                "logLevel": "ERROR",
                "errorCode": "BILL_15",
            },
            {
                "deploymentUnit": "notification-prod",
                "tenantCode": "tenant-42",
                "subsystem": "notification",
                "stackTrace": "com.example.Notify.send(Notify.java:7)",
                "message": "Email gateway unreachable",
                "logLevel": "ERROR",
                "errorCode": "NOT_03",
            },
        ]
        content = _json.dumps(items, ensure_ascii=False).encode("utf-8")
        att = AttachmentMeta(id=99, name="journal_dump.txt", type="text/plain")
        provider = FakeAttachmentProvider([att], {99: content})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_summary()

        # Эвристика _detect_content_type увидит ведущий '[' и переключит
        # text/plain на 'json' — handler примет его как JSON-массив.
        await service.enrich_with_logs([summary])

        assert summary.log_snippet is not None
        # Заголовок секции — журнал
        assert "--- [журнал: journal_dump.txt] ---" in summary.log_snippet
        # HTTP-секция для этого же файла НЕ создаётся
        assert "--- [HTTP: journal_dump.txt] ---" not in summary.log_snippet
        # Тело секции — pretty-printed JSON, roundtrip даёт исходный массив.
        body = summary.log_snippet.split("--- [журнал: journal_dump.txt] ---\n", 1)[1]
        assert _json.loads(body) == items
        # id операций в журнале нет — сверять не с чем, журнал целиком.
        assert summary.correlation_hint is None
        assert summary.operation_logs == []

    @pytest.mark.asyncio
    async def test_log_snippet_is_truncated_when_exceeds_max_chars(self):
        """``max_snippet_chars`` обрезает финальный log_snippet с маркером."""
        # Лог с большим [ERROR]-блоком, расширяемый stack trace-ом.
        big_trace = "\n".join(
            f"    at com.example.deep.Frame{i}.call(Frame{i}.java:{i})"
            for i in range(500)
        )
        content = (
            f"2026-02-09 10:23:45,123 [ERROR] BoomException\n{big_trace}"
        ).encode("utf-8")
        att = AttachmentMeta(id=11, name="big.log", type="text/plain")
        provider = FakeAttachmentProvider([att], {11: content})
        service = LogExtractionService(
            provider,
            LogExtractionConfig(concurrency=1, max_snippet_chars=500),
        )
        summary = make_summary()

        await service.enrich_with_logs([summary])

        assert summary.log_snippet is not None
        # Общий бюджет включает точный заголовок, фрагмент и служебные пометки.
        assert "обрезано" in summary.log_snippet
        assert summary.log_snippet.startswith("--- [файл: big.log] ---\n")
        assert "BoomException" in summary.log_snippet
        assert len(summary.log_snippet) <= 500
        assert summary.log_selection_truncated is True
        _, _, marker = summary.log_snippet.partition("\n\n[... обрезано")
        assert marker.endswith("...]")


_SHARED_LOG = (
    b"2026-10-03 11:00:00.100 [exec-1] [operUID=op-own-1] INFO  Create order ORD-11\n"
    b"2026-10-03 11:00:00.150 [exec-2] [operUID=op-other-2] ERROR Order ORD-90 failed: "
    b"stock reservation timeout\n"
    b"2026-10-03 11:00:00.180 [exec-1] [operUID=op-own-1] ERROR Order ORD-11 failed: "
    b"stock reservation timeout\n"
    b"\tat c.e.orders.Stock.reserve(Stock.java:42)\n"
    b"2026-10-03 11:00:00.200 [exec-3] [operUID=op-other-3] ERROR Payment provider "
    b"returned DECLINED\n"
    b"2026-10-03 11:00:00.250 [exec-3] ERROR Health check failed without operation\n"
    b'2026-10-03 11:00:00.300 [exec-2] [operUID=op-other-2] INFO  HTTP/1.1 503 '
    b'"error": "foreign upstream"\n'
)


class _CountingProvider(FakeAttachmentProvider):
    def __init__(self, attachments: list[AttachmentMeta], content_map: dict[int, bytes]):
        super().__init__(attachments, content_map)
        self.downloads: list[int] = []

    async def get_attachment_content(self, attachment_id: int) -> bytes:
        self.downloads.append(attachment_id)
        return await super().get_attachment_content(attachment_id)


class TestOperationLog:
    """Общий лог сервиса: блоки только операции теста (id из запроса и сообщения)."""

    @staticmethod
    async def _enrich(attachments: list[tuple[AttachmentMeta, bytes]],
                      message: str | None = None,
                      keys: tuple[str, ...] = (),
                      max_snippet_chars: int = 64 * 1024) -> tuple[FailedTestSummary, _CountingProvider]:
        provider = _CountingProvider([att for att, _ in attachments],
                                     {att.id: content for att, content in attachments
                                      if att.id is not None})
        service = LogExtractionService(provider, LogExtractionConfig(
            concurrency=1,
            max_snippet_chars=max_snippet_chars,
            operation_id_keys=keys,
        ))
        summary = make_summary()
        summary.status_message = message
        await service.enrich_with_logs([summary])
        return summary, provider

    @pytest.mark.asyncio
    async def test_keeps_only_own_operation_and_its_repeat(self):
        log = AttachmentMeta(id=1, name="service.log", type="text/plain")
        request = AttachmentMeta(id=2, name="Request", type="application/json")
        summary, provider = await self._enrich([
            (log, _SHARED_LOG),
            (request, b'{"headers": {"operUID": "op-own-1"}, "url": "/orders"}'),
        ])

        snippet = summary.log_snippet or ""
        # Повтор свёрнут бы в первое вхождение — чужое; отбор идёт до свёртки.
        assert "Create order ORD-11" in snippet
        assert "Order ORD-11 failed" in snippet and "Stock.java:42" in snippet
        assert snippet.index("Create order ORD-11") < snippet.index("Order ORD-11 failed")
        assert "ORD-90" not in snippet and "DECLINED" not in snippet
        assert "without operation" not in snippet
        assert "foreign upstream" not in snippet and "op-other" not in snippet
        assert summary.foreign_log_events == 4
        assert summary.operation_ids == ["operUID=op-own-1"]
        assert summary.operation_logs == ["service.log"]
        assert summary.correlation_hint == "operUID=op-own-1"
        # Общий лог — второй раз, когда свои id уже известны.
        assert provider.downloads == [1, 2, 1]

    @pytest.mark.asyncio
    async def test_project_key_and_an_info_business_error(self):
        """Ключ проекта: id операции — ``businessId``, ошибка ответа — на уровне INFO."""
        log = AttachmentMeta(id=1, name="transfer.log", type="text/plain")
        request = AttachmentMeta(id=2, name="Request", type="application/json")
        content = (
            '2026-10-16 10:00:00.100 [INFO] [businessId=b-own-1] Transfer accepted\n'
            '2026-10-16 10:00:00.150 [INFO] [businessId=b-own-1] Response '
            '{"errorCode":6 , "errorMessage":"счет закрыт"}\n'
            '2026-10-16 10:00:00.200 [INFO] [businessId=b-other-2] Response '
            '{"errorCode":12, "errorMessage":"недостаточно средств"}\n'
        ).encode()
        attachments = [(log, content),
                       (request, b'{"body": {"businessId": "b-own-1"}, "url": "/transfers"}')]

        summary, _ = await self._enrich(attachments, keys=("businessId",))

        snippet = summary.log_snippet or ""
        assert '"errorMessage":"счет закрыт"' in snippet
        assert "недостаточно средств" not in snippet and "b-other-2" not in snippet
        assert summary.operation_ids == ["businessId=b-own-1"]
        assert summary.operation_logs == ["transfer.log"] and summary.foreign_log_events == 1
        assert summary.correlation_hint == "businessId=b-own-1"

        # Без настройки лог — без id операции: берётся как есть, обе ошибки.
        summary, _ = await self._enrich(attachments)
        assert "недостаточно средств" in (summary.log_snippet or "")
        assert summary.operation_logs == []

    @pytest.mark.asyncio
    async def test_json_array_log_keeps_only_own_operation(self):
        """Журнал массивом (выгрузка записей) — тоже лог: чужие ошибки отбираются (ревью Codex)."""
        log = AttachmentMeta(id=1, name="records.json", type="application/json")
        request = AttachmentMeta(id=2, name="Request", type="application/json")
        records = json.dumps([
            {"level": "ERROR", "operUID": "op-own-1", "message": "Order ORD-11 failed"},
            {"level": "ERROR", "operUID": "op-other-2", "message": "Order ORD-90 failed"},
        ]).encode()
        summary, _ = await self._enrich([
            (log, records), (request, b'{"headers": {"operUID": "op-own-1"}}')])

        snippet = summary.log_snippet or ""
        assert "ORD-11" in snippet and "ORD-90" not in snippet and "op-other" not in snippet
        assert summary.operation_ids == ["operUID=op-own-1"]
        assert summary.operation_logs == ["records.json"] and summary.foreign_log_events == 1

    @pytest.mark.asyncio
    async def test_own_id_from_the_message(self):
        log = AttachmentMeta(id=1, name="service.log", type="text/plain")
        summary, _ = await self._enrich([(log, _SHARED_LOG)],
                                        message="Order failed, operUID=op-own-1")

        assert "Order ORD-11 failed" in (summary.log_snippet or "")
        assert "ORD-90" not in (summary.log_snippet or "")

    @pytest.mark.asyncio
    async def test_unknown_own_operation_takes_nothing_from_a_shared_log(self):
        log = AttachmentMeta(id=1, name="service.log", type="text/plain")
        summary, _ = await self._enrich([(log, _SHARED_LOG)])

        assert summary.log_snippet is None
        assert summary.foreign_log_events == 6
        assert summary.operation_ids == [] and summary.operation_logs == ["service.log"]
        assert summary.correlation_hint is None

    @pytest.mark.asyncio
    async def test_log_without_operation_ids_is_kept_as_is(self):
        log = AttachmentMeta(id=1, name="test.log", type="text/plain")
        request = AttachmentMeta(id=2, name="Request", type="application/json")
        summary, provider = await self._enrich([
            (log, b"2026-10-03 11:00:00.180 [main] ERROR Stock reservation timeout\n"),
            (request, b'{"headers": {"operUID": "op-own-1"}}'),
        ])

        assert "Stock reservation timeout" in (summary.log_snippet or "")
        assert summary.operation_logs == [] and summary.foreign_log_events == 0
        assert provider.downloads == [1, 2]

    @pytest.mark.asyncio
    async def test_stderr_without_timestamps_is_a_log_too(self):
        """Traceback и исключения без времени — тоже лог: их id не свои, ошибки — с отбором."""
        stderr = (
            b"Traceback (most recent call last):\n"
            b'  File "/app/orders.py", line 12, in create\n'
            b"    reserve(order)\n"
            b"RuntimeError: reservation failed operUID=op-other-2\n"
            b"java.lang.IllegalStateException: own failure operUID=op-own-1\n"
            b"\tat c.e.Orders.create(Orders.java:10)\n"
        )
        log = AttachmentMeta(id=1, name="stderr.txt", type="text/plain")
        request = AttachmentMeta(id=2, name="Request", type="application/json")
        summary, _ = await self._enrich([
            (log, stderr),
            (request, b'{"headers": {"operUID": "op-own-1"}}'),
        ])

        snippet = summary.log_snippet or ""
        assert "own failure" in snippet and "reservation failed" not in snippet
        assert summary.operation_ids == ["operUID=op-own-1"]
        assert summary.operation_logs == ["stderr.txt"] and summary.foreign_log_events == 1

    @pytest.mark.asyncio
    async def test_journal_keeps_only_own_entries(self):
        import json as _json

        items = [
            {"deploymentUnit": "orders", "tenantCode": "t", "rqUID": "req-own",
             "logLevel": "ERROR", "message": "own failure"},
            {"deploymentUnit": "orders", "tenantCode": "t", "rqUID": "req-other",
             "logLevel": "ERROR", "message": "foreign failure"},
        ]
        journal = AttachmentMeta(id=1, name="journal.json", type="application/json")
        request = AttachmentMeta(id=2, name="Request", type="application/json")
        summary, _ = await self._enrich([
            (journal, _json.dumps(items).encode()),
            (request, b'{"rqUID": "req-own"}'),
        ])

        snippet = summary.log_snippet or ""
        assert "own failure" in snippet and "foreign failure" not in snippet
        assert summary.foreign_log_events == 1

    @pytest.mark.asyncio
    async def test_keeps_own_non_error_events_when_app_has_no_error(self):
        """Тест упал без ошибки в приложении: записи его операции (INFO/WARN/DEBUG) сохраняются."""
        content = (
            b"2026-10-03 11:00:00.050 [boot] INFO  Service started\n"
            b"2026-10-03 11:00:00.100 [exec-1] [operUID=op-own-7] INFO  Transfer accepted amount=1500.00\n"
            b"2026-10-03 11:00:00.120 [exec-2] [operUID=op-other-9] ERROR Foreign ABS failure\n"
            b"2026-10-03 11:00:00.140 [exec-1] [operUID=op-own-7] WARN  Daily limit 90% reached\n"
            b"2026-10-03 11:00:00.160 [exec-1] [operUID=op-own-7] DEBUG Step audit persisted\n"
            b"2026-10-03 11:00:00.200 [exec-1] [operUID=op-own-7] INFO  Transfer executed doc=0042-118207\n"
            b"2026-10-03 11:00:00.250 [exec-3] [operUID=op-other-8] INFO  Other transfer ok\n"
        )
        log = AttachmentMeta(id=1, name="payhub.log", type="text/plain")
        request = AttachmentMeta(id=2, name="Request", type="application/json")
        summary, _ = await self._enrich([
            (log, content),
            (request, b'{"headers": {"operUID": "op-own-7"}}'),
        ])

        snippet = summary.log_snippet or ""
        assert "Transfer accepted amount=1500.00" in snippet
        assert "Daily limit 90% reached" in snippet
        assert "Step audit persisted" in snippet
        assert "Transfer executed doc=0042-118207" in snippet
        assert "Foreign ABS failure" not in snippet
        assert "Other transfer ok" not in snippet
        assert "Service started" not in snippet
        assert summary.operation_ids == ["operUID=op-own-7"]
        assert summary.operation_logs == ["payhub.log"]
        assert summary.foreign_log_events == 3

    @pytest.mark.asyncio
    async def test_error_events_have_priority_over_own_info_within_snippet_limit(self):
        """При переполнении лимита сниппета ошибки операции не вытесняются её INFO-записями."""
        lines = [
            f"2026-10-03 11:00:{i:02d}.100 [operUID=op-own-1] INFO  OrderService step {i} "
            f"payload {'x' * 70}\n"
            for i in range(12)
        ]
        lines.append(
            "2026-10-03 11:00:20.000 [operUID=op-own-1] ERROR NullPointerException: discount is null\n"
        )
        lines.append(
            "2026-10-03 11:00:21.000 [operUID=op-other-2] ERROR Foreign timeout must not appear\n"
        )
        log = AttachmentMeta(id=1, name="service.log", type="text/plain")
        request = AttachmentMeta(id=2, name="Request", type="application/json")
        summary, _ = await self._enrich(
            [(log, "".join(lines).encode()), (request, b'{"headers": {"operUID": "op-own-1"}}')],
            message="OrderService step payload mismatch",
            max_snippet_chars=550,
        )

        snippet = summary.log_snippet or ""
        assert len(snippet) <= 550
        assert summary.log_selection_truncated is True
        assert "NullPointerException: discount is null" in snippet
        assert "Foreign timeout" not in snippet
        assert "OrderService step 0" in snippet

    @pytest.mark.asyncio
    async def test_own_info_only_stays_within_snippet_limit(self):
        """Одни INFO-записи операции без ошибок тоже режутся по лимиту сниппета."""
        lines = [
            f"2026-10-03 11:00:{i:02d}.100 [operUID=op-own-1] INFO  Transfer step {i} {'y' * 70}\n"
            for i in range(15)
        ]
        lines.append(
            "2026-10-03 11:00:30.000 [operUID=op-other-2] ERROR Foreign error excluded\n"
        )
        log = AttachmentMeta(id=1, name="service.log", type="text/plain")
        request = AttachmentMeta(id=2, name="Request", type="application/json")
        summary, _ = await self._enrich(
            [(log, "".join(lines).encode()), (request, b'{"headers": {"operUID": "op-own-1"}}')],
            message="Transfer step 9 mismatch",
            max_snippet_chars=550,
        )

        snippet = summary.log_snippet or ""
        assert len(snippet) <= 550
        assert summary.log_selection_truncated is True
        assert "Transfer step 0" in snippet
        assert "Foreign error excluded" not in snippet

    @pytest.mark.asyncio
    async def test_non_shared_log_still_skips_info_events(self):
        """Лог без id операций остаётся в прежнем режиме: обычные INFO не берутся."""
        content = (
            b"2026-10-03 11:00:00.100 [main] INFO  Request received\n"
            b"2026-10-03 11:00:00.200 [main] WARN  Slow query\n"
        )
        log = AttachmentMeta(id=1, name="app.log", type="text/plain")
        summary, _ = await self._enrich([(log, content)])

        assert summary.log_snippet is None
        assert summary.operation_logs == [] and summary.foreign_log_events == 0

    @pytest.mark.asyncio
    async def test_own_non_error_events_keep_distinct_numbers_and_collapse_exact_repeats(self):
        """Обычные записи операции с разными суммами/числами не сворачиваются в одну,
        а точные повторы с разным временем сворачиваются."""
        content = (
            b"2026-10-03 11:00:00.100 [http-nio-8080-exec-1] [operUID=op-own-1] INFO  Transfer amount=1500.00 RUB\n"
            b"2026-10-03 11:00:00.200 [http-nio-8080-exec-1] [operUID=op-own-1] INFO  Transfer amount=2500.00 RUB\n"
            b"2026-10-03 11:00:00.300 [http-nio-8080-exec-1] [operUID=op-own-1] INFO  Waiting for ABS response\n"
            b"2026-10-03 11:00:01.300 [http-nio-8080-exec-2] [operUID=op-own-1] INFO  Waiting for ABS response\n"
            b"2026-10-03 11:00:02.000 [http-nio-8080-exec-3] [operUID=op-other-2] INFO  Transfer amount=9999.00 RUB\n"
        )
        log = AttachmentMeta(id=1, name="payhub.log", type="text/plain")
        request = AttachmentMeta(id=2, name="Request", type="application/json")
        summary, _ = await self._enrich([
            (log, content),
            (request, b'{"headers": {"operUID": "op-own-1"}}'),
        ])

        snippet = summary.log_snippet or ""
        assert "Transfer amount=1500.00 RUB" in snippet
        assert "Transfer amount=2500.00 RUB" in snippet
        assert "повторялось 2 раза" in snippet
        assert "9999.00" not in snippet

    @pytest.mark.asyncio
    async def test_multiline_own_info_event_stays_atomic_with_its_header(self):
        """Многоабзацная INFO-запись с пустой строкой остаётся одним блоком со своим заголовком."""
        content = (
            b"2026-10-03 11:00:00.100 [operUID=op-own-1] INFO  Payload:\n"
            b'{"step": "prepare",\n'
            b"\n"
            b'"detail": "OrderService payload body"}\n'
            b"2026-10-03 11:00:00.200 [operUID=op-other-2] ERROR Foreign failure\n"
        )
        log = AttachmentMeta(id=1, name="service.log", type="text/plain")
        request = AttachmentMeta(id=2, name="Request", type="application/json")
        summary, _ = await self._enrich([
            (log, content),
            (request, b'{"headers": {"operUID": "op-own-1"}}'),
        ])

        snippet = summary.log_snippet or ""
        assert snippet.count("[строк") == 1
        assert "INFO  Payload:" in snippet and "OrderService payload body" in snippet
        assert "Foreign failure" not in snippet

    @pytest.mark.asyncio
    async def test_unrecognized_multi_operation_blob_does_not_poison_own_ids(self):
        """Файл, не распознанный как лог, но с >3 разных значений одного ключа на разных строках,
        не должен добавлять чужие id в own_ids."""
        custom_log = (
            b"line-a operUID=op-foreign-1 ok\n"
            b"line-b operUID=op-foreign-2 ok\n"
            b"line-c operUID=op-foreign-3 ok\n"
            b"line-d operUID=op-foreign-4 ok\n"
        )
        atts = [
            (AttachmentMeta(id=1, name="custom.txt", type="text/plain"), custom_log),
            (AttachmentMeta(id=2, name="service.log", type="text/plain"), _SHARED_LOG),
            (AttachmentMeta(id=3, name="Request", type="application/json"),
             b'{"headers": {"operUID": "op-own-1"}}'),
        ]
        summary, _ = await self._enrich(atts)
        assert summary.operation_ids == ["operUID=op-own-1"]
        assert "op-foreign" not in (summary.correlation_hint or "")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reverse_order", [False, True])
    async def test_one_step_transitivity_links_second_shared_log(self, reverse_order: bool):
        """1-шаговая транзитивность: request.json знает rqUID, payhub.log связывает rqUID с operUID,
        а abs-adapter.clef содержит только operUID (работает в любом порядке вложений)."""
        payhub = (
            b"2026-10-14 12:30:01,100 INFO  [Transfer] [rqUID=rq-own-1, operUID=op-own-1] started\n"
            b"2026-10-14 12:30:02,200 INFO  [Transfer] [rqUID=rq-other-2, operUID=op-other-2] started\n"
        )
        clef = (
            b'{"@t":"2026-10-14T12:30:01.500Z","@mt":"Limit check failed","@l":"Error","OperUID":"op-own-1"}\n'
            b'{"@t":"2026-10-14T12:30:02.500Z","@mt":"Foreign failure","@l":"Error","OperUID":"op-other-2"}\n'
        )
        request = b'{"headers": {"rqUID": "rq-own-1"}}'
        att_payhub = (AttachmentMeta(id=1, name="payhub.log", type="text/plain"), payhub)
        att_clef = (AttachmentMeta(id=2, name="abs-adapter.clef", type="text/plain"), clef)
        att_req = (AttachmentMeta(id=3, name="request.json", type="application/json"), request)
        items = [att_clef, att_payhub, att_req] if reverse_order else [att_payhub, att_req, att_clef]

        summary, _ = await self._enrich(items)
        snippet = summary.log_snippet or ""
        assert "Limit check failed" in snippet
        assert "Foreign failure" not in snippet
        assert "rqUID=rq-own-1" in summary.operation_ids
        assert "operUID=op-own-1" in summary.operation_ids
        assert summary.foreign_log_events == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reverse_order", [False, True])
    async def test_transitive_id_retries_partially_matched_earlier_log(self, reverse_order: bool):
        """Частично совпавший ранний лог (INFO по rqUID + ERROR по operUID) переобрабатывается
        после обнаружения operUID во втором логе независимо от порядка вложений."""
        first_log = (
            b"2026-10-14 12:30:01,100 INFO  [Gateway] [rqUID=rq-own-1] accepted request\n"
            b"2026-10-14 12:30:01,400 ERROR [Gateway] [operUID=op-own-1] downstream timeout\n"
            b"2026-10-14 12:30:02,000 ERROR [Gateway] [operUID=op-other-2] foreign crash\n"
        )
        bridge_log = (
            b"2026-10-14 12:30:01,200 INFO  [PayHub] [rqUID=rq-own-1, operUID=op-own-1] routed\n"
            b"2026-10-14 12:30:02,200 INFO  [PayHub] [rqUID=rq-other-2, operUID=op-other-2] routed\n"
        )
        request = b'{"headers": {"rqUID": "rq-own-1"}}'
        att_first = (AttachmentMeta(id=1, name="gateway.log", type="text/plain"), first_log)
        att_bridge = (AttachmentMeta(id=2, name="payhub.log", type="text/plain"), bridge_log)
        att_req = (AttachmentMeta(id=3, name="request.json", type="application/json"), request)
        items = [att_bridge, att_first, att_req] if reverse_order else [att_first, att_bridge, att_req]

        summary, _ = await self._enrich(items)
        snippet = summary.log_snippet or ""
        assert "downstream timeout" in snippet
        assert "foreign crash" not in snippet
        assert snippet.count("--- [файл: gateway.log] ---") == 1
        assert summary.foreign_log_events == 2

    @pytest.mark.asyncio
    async def test_single_operation_per_test_log_with_request_id_keeps_errors(self):
        """Однооперационный лог (1 request_id в файле) при пустых own_ids остаётся обычным логом."""
        content = (
            b"ERROR    2026-10-14 11:09:40,260 [poller] certificate has expired\n"
            b"INFO     2026-10-14 11:10:00,000 [exec-1] POST /v2/quotes request_id=f162b493dd9bf56e\n"
        )
        summary, _ = await self._enrich([
            (AttachmentMeta(id=1, name="fx-quote.log", type="text/plain"), content),
        ])
        assert "certificate has expired" in (summary.log_snippet or "")
        assert summary.operation_logs == []

    @pytest.mark.asyncio
    async def test_extended_formats_and_value_fallback_in_shared_log(self):
        """В общем логе находятся записи своей операции в JSON, экранированном JSON,
        типизированном KV и под произвольным ключом/без ключа (fallback по специфичному значению)."""
        content = (
            b'2026-10-14 12:00:01.100 INFO  [gw] {"Operuid":"op-ord-1001"} step-json\n'
            b'2026-10-14 12:00:01.200 INFO  [gw] payload="{\\"Operuid\\":\\"op-ord-1001\\"}" step-esc\n'
            b'2026-10-14 12:00:01.300 INFO  [gw] Operuid: String "op-ord-1001" step-typed\n'
            b"2026-10-14 12:00:01.400 WARN  [worker] superUID=op-ord-1001 step-custom-key\n"
            b"2026-10-14 12:00:01.500 ERROR [worker] [op-ord-1001] step-bare-token\n"
            b"2026-10-14 12:00:01.600 ERROR [worker] superUID=op-ord-10012 foreign-boundary\n"
            b'2026-10-14 12:00:01.700 ERROR [gw] {"Operuid":"op-other-9999"} foreign-other\n'
        )
        summary, _ = await self._enrich(
            [(AttachmentMeta(id=1, name="service.log", type="text/plain"), content)],
            message="AssertionError: transfer failed, Operuid=op-ord-1001",
        )
        snippet = summary.log_snippet or ""
        for marker in ("step-json", "step-esc", "step-typed", "step-custom-key", "step-bare-token"):
            assert marker in snippet
        assert "foreign-boundary" not in snippet
        assert "foreign-other" not in snippet
        assert summary.operation_logs == ["service.log"]
        assert summary.foreign_log_events == 2

    @pytest.mark.asyncio
    async def test_short_numeric_id_requires_known_or_configured_key(self):
        """Короткий числовой id (1234) находится по известному ключу в разных форматах,
        но не срабатывает по value-fallback без настройки ключа (защита от port=1234)."""
        content = (
            b'2026-10-14 12:00:01.100 INFO  [gw] {"Operuid":"1234"} match-json\n'
            b'2026-10-14 12:00:01.200 INFO  [gw] payload="{\\"Operuid\\":\\"1234\\"}" match-esc\n'
            b'2026-10-14 12:00:01.300 INFO  [gw] Operuid: String "1234" match-typed\n'
            b"2026-10-14 12:00:01.400 ERROR [worker] superUID=1234 custom-short\n"
            b"2026-10-14 12:00:01.500 ERROR [net] connect port=1234 foreign-port\n"
            b'2026-10-14 12:00:01.600 ERROR [gw] {"Operuid":"9999"} foreign-other\n'
        )
        summary_default, _ = await self._enrich(
            [(AttachmentMeta(id=1, name="service.log", type="text/plain"), content)],
            message="AssertionError: failed Operuid=1234",
        )
        snippet_default = summary_default.log_snippet or ""
        assert "match-json" in snippet_default
        assert "match-esc" in snippet_default
        assert "match-typed" in snippet_default
        assert "custom-short" not in snippet_default
        assert "foreign-port" not in snippet_default
        assert "foreign-other" not in snippet_default

        summary_custom, _ = await self._enrich(
            [(AttachmentMeta(id=1, name="service.log", type="text/plain"), content)],
            message="AssertionError: failed Operuid=1234",
            keys=("superUID",),
        )
        snippet_custom = summary_custom.log_snippet or ""
        assert "custom-short" in snippet_custom
        assert "foreign-port" not in snippet_custom
        assert "foreign-other" not in snippet_custom


class TestDetailsAttachmentAugmentation:
    """Details-вложение Expected/Actual поднимается в status_message."""

    @pytest.mark.asyncio
    async def test_details_appended_to_existing_status_message(self):
        details = "Expected: <200>\nActual: <500>"
        att = AttachmentMeta(id=101, name="Details", type="text/plain")
        provider = FakeAttachmentProvider([att], {101: details.encode("utf-8")})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(status_message="AssertionError")

        await service.enrich_with_logs([summary])

        assert summary.status_message == f"AssertionError\n\n{details}"
        assert summary.log_snippet is None

    @pytest.mark.asyncio
    async def test_details_becomes_status_message_when_empty(self):
        details = "Expected: success\r\nActual: failure"
        att = AttachmentMeta(id=102, name="Details.txt", type="text/plain")
        provider = FakeAttachmentProvider([att], {102: details.encode("utf-8")})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(status_message=None)

        await service.enrich_with_logs([summary])

        assert summary.status_message == "Expected: success\nActual: failure"
        assert summary.log_snippet is None

    @pytest.mark.asyncio
    async def test_no_details_keeps_status_message_and_runs_handlers(self):
        content = b"2026-01-01 10:00:00 [ERROR] backend failed"
        att = AttachmentMeta(id=103, name="test.log", type="text/plain")
        provider = FakeAttachmentProvider([att], {103: content})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(status_message="AssertionError")

        await service.enrich_with_logs([summary])

        assert summary.status_message == "AssertionError"
        assert summary.log_snippet is not None
        assert "backend failed" in summary.log_snippet

    @pytest.mark.parametrize(
        ("name", "mime", "matches"),
        [
            ("Details", "text/plain", True),
            ("DETAILS", "text/plain", True),
            ("details.txt", "text/plain", True),
            ("Details.log", "text/plain", True),
            ("Details", "", True),
            ("assertion_details.txt", "text/plain", False),
            ("my_details", "text/plain", False),
            ("details.json", "text/plain", False),
            ("Details.png", "text/plain", False),
        ],
    )
    @pytest.mark.asyncio
    async def test_details_name_and_mime_matrix(self, name, mime, matches):
        details = "Expected: <a>\nActual: <b>"
        att = AttachmentMeta(id=104, name=name, type=mime)
        provider = FakeAttachmentProvider([att], {104: details.encode("utf-8")})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(status_message="AssertionError")

        await service.enrich_with_logs([summary])

        if matches:
            assert summary.status_message == f"AssertionError\n\n{details}"
        else:
            assert summary.status_message == "AssertionError"

    @pytest.mark.asyncio
    async def test_details_accepts_content_type_when_type_is_missing(self):
        details = "Expected: <left>\nActual: <right>"
        att = AttachmentMeta(
            id=114,
            name="Details",
            type=None,
            content_type="text/plain",
        )
        provider = FakeAttachmentProvider([att], {114: details.encode("utf-8")})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(status_message="AssertionError")

        await service.enrich_with_logs([summary])

        assert summary.status_message == f"AssertionError\n\n{details}"

    @pytest.mark.asyncio
    async def test_details_with_non_text_mime_is_not_augmented(self):
        att = AttachmentMeta(id=105, name="Details", type="image/png")
        provider = FakeAttachmentProvider([att], {105: b"Expected: a\nActual: b"})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(status_message="AssertionError")

        await service.enrich_with_logs([summary])

        assert summary.status_message == "AssertionError"

    @pytest.mark.asyncio
    async def test_multiple_details_uses_first_and_logs_skipped_rest(self, caplog):
        first_details = "Expected: <first>\nActual: <used>"
        second_details = (
            "Expected: <second>\nActual: <skipped>\n"
            "2026-01-01 10:00:00 [ERROR] should not become log"
        )
        atts = [
            AttachmentMeta(id=115, name="Details", type="text/plain"),
            AttachmentMeta(id=116, name="Details.txt", type="text/plain"),
        ]
        provider = FakeAttachmentProvider(
            atts,
            {
                115: first_details.encode("utf-8"),
                116: second_details.encode("utf-8"),
            },
        )
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(status_message="AssertionError")
        caplog.set_level(logging.DEBUG, logger="alla_core.services.log_extraction_service")

        await service.enrich_with_logs([summary])

        assert summary.status_message == f"AssertionError\n\n{first_details}"
        assert summary.log_snippet is None
        assert "пропущено дополнительных Details" in caplog.text

    @pytest.mark.asyncio
    async def test_large_details_is_appended_in_full(self):
        details = "Expected: <ok>\nActual: " + "x" * 5000 + "\nПоследняя строка Details"
        att = AttachmentMeta(id=106, name="Details", type="text/plain")
        provider = FakeAttachmentProvider([att], {106: details.encode("utf-8")})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(status_message="AssertionError")

        await service.enrich_with_logs([summary])

        assert summary.status_message == f"AssertionError\n\n{details}"

    @pytest.mark.asyncio
    async def test_details_is_idempotent_when_already_inline(self):
        details = "Expected: <ok>\nActual: <fail>"
        att = AttachmentMeta(id=107, name="Details", type="text/plain")
        provider = FakeAttachmentProvider([att], {107: details.encode("utf-8")})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(
            status_message=f"AssertionError\n\n{details}",
        )

        await service.enrich_with_logs([summary])

        assert summary.status_message == f"AssertionError\n\n{details}"

    @pytest.mark.asyncio
    async def test_details_is_idempotent_with_different_newline_style(self):
        details = "Expected: <ok>\nActual: <fail>"
        inline_details = "Expected: <ok>\r\nActual: <fail>"
        att = AttachmentMeta(id=113, name="Details", type="text/plain")
        provider = FakeAttachmentProvider([att], {113: details.encode("utf-8")})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(
            status_message=f"AssertionError\r\n\r\n{inline_details}",
        )

        await service.enrich_with_logs([summary])

        assert summary.status_message == f"AssertionError\r\n\r\n{inline_details}"

    @pytest.mark.asyncio
    async def test_details_and_neighbor_log_are_split_between_channels(self):
        details = "Expected: <active>\nActual: <blocked>"
        log = b"2026-01-01 10:00:00 [ERROR] Service unavailable"
        atts = [
            AttachmentMeta(id=108, name="Details", type="text/plain"),
            AttachmentMeta(id=109, name="test.log", type="text/plain"),
        ]
        provider = FakeAttachmentProvider(
            atts,
            {108: details.encode("utf-8"), 109: log},
        )
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(status_message="AssertionError")

        await service.enrich_with_logs([summary])

        assert summary.status_message == f"AssertionError\n\n{details}"
        assert summary.log_snippet is not None
        assert "Service unavailable" in summary.log_snippet
        assert "Expected: <active>" not in summary.log_snippet

    @pytest.mark.asyncio
    async def test_details_download_error_does_not_stop_pipeline(self):
        details_att = AttachmentMeta(id=110, name="Details", type="text/plain")
        log_att = AttachmentMeta(id=111, name="test.log", type="text/plain")

        class FailingDetailsProvider(FakeAttachmentProvider):
            async def get_attachment_content(self, attachment_id: int) -> bytes:
                if attachment_id == 110:
                    raise RuntimeError("download failed")
                return await super().get_attachment_content(attachment_id)

        provider = FailingDetailsProvider(
            [details_att, log_att],
            {111: b"2026-01-01 10:00:00 [ERROR] downstream failed"},
        )
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(status_message="AssertionError")

        await service.enrich_with_logs([summary])

        assert summary.status_message == "AssertionError"
        assert summary.log_snippet is not None
        assert "downstream failed" in summary.log_snippet

    @pytest.mark.asyncio
    async def test_binary_garbage_details_is_skipped(self):
        att = AttachmentMeta(id=112, name="Details.txt", type="text/plain")
        provider = FakeAttachmentProvider([att], {112: bytes(range(256)) * 4})
        service = LogExtractionService(provider, LogExtractionConfig(concurrency=1))
        summary = make_failed_test_summary(status_message="AssertionError")

        with patch("alla_core.services.log_extraction_service._decode_text", return_value=None):
            await service.enrich_with_logs([summary])

        assert summary.status_message == "AssertionError"
