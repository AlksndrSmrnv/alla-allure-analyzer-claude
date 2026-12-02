"""Тесты для утилит разбора лог-секций."""

import time

import pytest

import skill_fixtures  # noqa: F401  # добавляет scripts/ в sys.path
from alla_core.utils.log_utils import (
    contains_operation_value,
    extract_correlation_pairs_from_json,
    extract_correlation_pairs_from_text,
    is_specific_operation_value,
    operation_ids,
    parse_log_sections,
)


def test_parse_log_sections_splits_file_and_http_sections() -> None:
    log_snippet = (
        "--- [файл: app.log] ---\n"
        "2026-03-31 [ERROR] Connection refused\n"
        "\n"
        "--- [HTTP: response.json] ---\n"
        "HTTP статус: 503\n"
        "error: Service unavailable"
    )

    assert parse_log_sections(log_snippet) == [
        ("app.log", "2026-03-31 [ERROR] Connection refused"),
        ("HTTP: response.json", "HTTP статус: 503\nerror: Service unavailable"),
    ]


def test_parse_log_sections_can_skip_http_sections() -> None:
    log_snippet = (
        "--- [файл: app.log] ---\n"
        "retry budget exhausted while saving order\n"
        "\n"
        "--- [HTTP: response.json] ---\n"
        "HTTP статус: 503\n"
        "error: Service unavailable"
    )

    assert parse_log_sections(log_snippet, include_http=False) == [
        ("app.log", "retry budget exhausted while saving order")
    ]


def test_parse_log_sections_returns_empty_when_only_http_is_filtered_out() -> None:
    log_snippet = (
        "--- [HTTP: response.json] ---\n"
        "HTTP статус: 503\n"
        "error: Service unavailable"
    )

    assert parse_log_sections(log_snippet, include_http=False) == []


def test_extract_correlation_pairs_from_text_json_format() -> None:
    text = '{"RqUID": "abc-123", "message": "failed"}'

    assert extract_correlation_pairs_from_text(text) == {"RqUID": "abc-123"}


def test_extract_correlation_pairs_from_text_drops_placeholder_json() -> None:
    text = '{"rqUID": "String", "OperUID": "12345abc"}'

    assert extract_correlation_pairs_from_text(text) == {"OperUID": "12345abc"}


def test_extract_correlation_pairs_from_text_kv_format() -> None:
    text = "OperUID=op-1\nrequestId: req-1"

    assert extract_correlation_pairs_from_text(text) == {
        "OperUID": "op-1",
        "requestId": "req-1",
    }


def test_extract_correlation_pairs_from_text_drops_placeholder_kv() -> None:
    text = "RqUID: String\nRqUID: 12345abc"

    assert extract_correlation_pairs_from_text(text) == {"RqUID": "12345abc"}


def test_extract_correlation_pairs_from_text_drops_common_type_names() -> None:
    text = "rqUID=Long\noperUID=Integer\ntraceId: real-trace-42"

    assert extract_correlation_pairs_from_text(text) == {"traceId": "real-trace-42"}


def test_extract_correlation_pairs_from_text_xml_format() -> None:
    text = "<traceId>tr-1</traceId>"

    assert extract_correlation_pairs_from_text(text) == {"traceId": "tr-1"}


def test_extract_correlation_pairs_from_text_mixed_in_one_blob() -> None:
    text = (
        'Caused by: HttpError("RqUID":"abc-1")\n'
        "OperUID=op-1 not found\n"
        "<traceId>tr-1</traceId>"
    )

    assert extract_correlation_pairs_from_text(text) == {
        "RqUID": "abc-1",
        "OperUID": "op-1",
        "traceId": "tr-1",
    }


def test_extract_correlation_pairs_from_text_empty_and_no_match() -> None:
    assert extract_correlation_pairs_from_text("") == {}
    assert extract_correlation_pairs_from_text("plain exception text") == {}


def test_extract_correlation_pairs_from_text_case_insensitive() -> None:
    text = "RQUID=req-1\noperuid=op-1\ntraceId: tr-1"

    assert extract_correlation_pairs_from_text(text) == {
        "RQUID": "req-1",
        "operuid": "op-1",
        "traceId": "tr-1",
    }


def test_extract_correlation_pairs_from_text_first_wins_on_duplicate() -> None:
    text = "RqUID=first\nRqUID=second\nrequestId=req-1"

    assert extract_correlation_pairs_from_text(text) == {
        "RqUID": "first",
        "requestId": "req-1",
    }


def test_extract_correlation_pairs_from_json_top_level() -> None:
    obj = {"RqUID": "abc-123", "statusCode": 500}

    assert extract_correlation_pairs_from_json(obj) == {"RqUID": "abc-123"}


def test_extract_correlation_pairs_from_json_drops_top_level_placeholder() -> None:
    obj = {"RqUID": "String", "headers": {"OperUID": "real-id-123"}}

    assert extract_correlation_pairs_from_json(obj) == {"OperUID": "real-id-123"}


def test_extract_correlation_pairs_from_json_nested_dict() -> None:
    obj = {"headers": {"OperUID": "op-1"}}

    assert extract_correlation_pairs_from_json(obj) == {"OperUID": "op-1"}


def test_extract_correlation_pairs_from_json_in_list_of_dicts() -> None:
    obj = [{"message": "first"}, {"traceId": "tr-1"}]

    assert extract_correlation_pairs_from_json(obj) == {"traceId": "tr-1"}


def test_extract_correlation_pairs_from_json_respects_max_depth() -> None:
    obj: dict[str, object] = {}
    current = obj
    for index in range(11):
        child: dict[str, object] = {}
        current[f"level{index}"] = child
        current = child
    current["RqUID"] = "too-deep"

    assert extract_correlation_pairs_from_json(obj, max_depth=10) == {}


def test_extract_correlation_pairs_from_json_ignores_non_scalar_values() -> None:
    obj = {"RqUID": {"value": "nested"}, "OperUID": ["op-1"], "traceId": "tr-1"}

    assert extract_correlation_pairs_from_json(obj) == {"traceId": "tr-1"}


BUSINESS_TEXT = (
    '{"businessId": "b-301"} {"BUSINESSID": 1234567} businessId=b-302 '
    "<businessId>b-303</businessId> operUID=op-1"
)


def test_operation_ids_take_project_keys_in_every_format() -> None:
    assert operation_ids(BUSINESS_TEXT, ("businessId",)) == {
        ("businessId", "b-301"), ("businessId", "1234567"), ("businessId", "b-302"),
        ("businessId", "b-303"), ("operUID", "op-1")}


def test_operation_ids_without_project_keys_take_only_the_registry() -> None:
    assert operation_ids(BUSINESS_TEXT) == {("operUID", "op-1")}


def test_project_key_is_matched_whole() -> None:
    assert operation_ids("myBusinessIdX=b-1 businessId2=b-2", ("businessId",)) == set()


def test_extended_canonical_correlation_keys_extracted() -> None:
    text = (
        "traceparent=00-625abea708c33c370e717ee744eb0ad6-f5bc8648d6c1b4c1-01 "
        "[corr=324128cf-0b6a-4c55-9a1e-324128cfb6a5] "
        '{"corrId": "cid-42", "request_id": "req_99", "trace_id": "tr_1234"}'
    )
    assert operation_ids(text) == {
        ("traceparent", "00-625abea708c33c370e717ee744eb0ad6-f5bc8648d6c1b4c1-01"),
        ("corr", "324128cf-0b6a-4c55-9a1e-324128cfb6a5"),
        ("corrId", "cid-42"),
        ("request_id", "req_99"),
        ("trace_id", "tr_1234"),
    }
    assert extract_correlation_pairs_from_json({"traceparent": "00-abcd1234-ef56-01", "corr": "c-1234"}) == {
        "traceparent": "00-abcd1234-ef56-01",
        "corr": "c-1234",
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('Operuid: String "1234"', {("operUID", "1234")}),
        ("Operuid: String '1234'", {("operUID", "1234")}),
        ('Operuid: String("1234")', {("operUID", "1234")}),
        ("Operuid: String(op-ord-1)", {("operUID", "op-ord-1")}),
        ("Operuid: Long 123456", {("operUID", "123456")}),
        ('Operuid: String = "1234"', {("operUID", "1234")}),
        (r'Operuid: String \"1234\"', {("operUID", "1234")}),
        ('Operuid: Text "1234"', {("operUID", "1234")}),
        ("Operuid: Varchar(op-own-1001)", {("operUID", "op-own-1001")}),
        (r'payload="{\"Operuid\":\"1234\"}"', {("operUID", "1234")}),
        (r'payload="{\"Operuid\": 123456}"', {("operUID", "123456")}),
        (r'payload="{\\"Operuid\\":\\"op-esc-1\\"}"', {("operUID", "op-esc-1")}),
        ("Operuid='1234'", {("operUID", "1234")}),
        ("<soap:rqUID>1234</soap:rqUID>", {("rqUID", "1234")}),
        ('<ns:Operuid xmlns:ns="http://example.com">op-xml-1</ns:Operuid>', {("operUID", "op-xml-1")}),
    ],
)
def test_operation_ids_extended_formats(text: str, expected: set[tuple[str, str]]) -> None:
    assert operation_ids(text) == expected


def test_operation_ids_typed_kv_rejects_non_values_and_mismatched_xml() -> None:
    # Типы без значения, обычные слова после типа, пары key=val после типа и несовпадающие XML-теги
    text = (
        "Operuid: String\n"
        "RqUID: 12345abc\n"
        "Operuid: String required\n"
        "Operuid: String status=200\n"
        "Operuid: Text\n"
        "<ns:Operuid>1234</other:Operuid>\n"
        "<Operuid>5678</rqUID>"
    )
    assert operation_ids(text) == {("rqUID", "12345abc")}
    assert extract_correlation_pairs_from_text('Operuid: String "1234"') == {"Operuid": "1234"}
    assert extract_correlation_pairs_from_text(r'{\"Operuid\":\"1234\"}') == {"Operuid": "1234"}


def test_operation_ids_backslash_run_stays_linear() -> None:
    """Длинная цепочка обратных слешей не вызывает квадратичного отката regex."""
    text = "\\" * 8000 + '"Operuid":"1234"'
    start = time.monotonic()
    operation_ids(text)
    elapsed = time.monotonic() - start
    assert elapsed < 0.05


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("324128cf-0b6a-4c55-9a1e-324128cfb6a5", True),
        ("4d71683ca0384e159c8b1f0a2b3c4d5e", True),
        ("op-ord-1001", True),
        ("1234567890", True),
        ("12345-67890", True),
        ("1234", False),
        ("8080", False),
        ("20261014", False),
        ("op-1", False),
        ("processing", False),
        ("0000000000", False),
        ("192.168.100.200", False),
        ("2026-12-02T10", False),
        ("2026-12-02", False),
        ("20261202T104500", False),
    ],
)
def test_is_specific_operation_value(value: str, expected: bool) -> None:
    assert is_specific_operation_value(value) is expected


def test_contains_operation_value_respects_token_boundaries() -> None:
    ids = frozenset({"op-ord-1001"})
    assert contains_operation_value("INFO superUID=op-ord-1001 started", ids)
    assert contains_operation_value("INFO [op-ord-1001] started", ids)
    assert contains_operation_value("INFO op-ord-1001: failed", ids)
    assert contains_operation_value("INFO processed OP-ORD-1001.", ids)
    assert not contains_operation_value("INFO superUID=op-ord-10012 started", ids)
    assert not contains_operation_value("INFO superUID=xop-ord-1001 started", ids)
    assert not contains_operation_value("INFO superUID=op-ord-1001-child started", ids)
    assert not contains_operation_value("INFO superUID=op-ord-1001.2 started", ids)
    # Короткий числовой id и дата не ищутся без ключа
    assert not contains_operation_value("INFO superUID=1234 port=1234", frozenset({"1234"}))
    assert not contains_operation_value(
        "2026-12-02T10:45:00 INFO foreign event", frozenset({"2026-12-02t10"})
    )
