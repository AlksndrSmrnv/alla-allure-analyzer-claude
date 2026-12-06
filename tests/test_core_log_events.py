"""События текстового лога: границы, уровни, склейка и совместимость со старым извлечением."""

from __future__ import annotations

import json
import re

import pytest
import skill_fixtures  # noqa: F401  # scripts/ в sys.path

from alla_core.services.log_extraction_service import _detect_content_type
from alla_core.utils.log_events import (
    _TIMESTAMP_RE,
    LogEvent,
    error_events,
    error_field_codes,
    has_error_fields,
    iter_events,
    render_error_blocks,
    strip_source_marks,
)
from eval import corpus_dev


def parse_events(text: str) -> list[LogEvent]:
    return list(iter_events(text))


def _extract_error_blocks(log_text: str) -> str:
    return "\n\n".join(event.text for event in error_events(log_text))

FORMAT_LOGS = {
    "spring-boot": (corpus_dev.SPRING_BOOT_LOG, "merchant terminal T-77 is blocked"),
    "logback": (corpus_dev.LOGBACK_LOG, "Price list PL-77 is not published"),
    "log4j2": (corpus_dev.LOG4J2_LOG, 'unique constraint "uk_profile_email"'),
    "jul": (corpus_dev.JUL_LOG, "554 5.7.1 Relay access denied"),
    "python-root": (corpus_dev.PYTHON_ROOT_LOG, "template 'monthly.xlsx' not found"),
    "python-format": (corpus_dev.PYTHON_FORMAT_LOG, "index_not_found_exception"),
    "python-traceback": (corpus_dev.PYTHON_TRACEBACK_LOG, "TypeError: unsupported operand"),
    "logfmt": (corpus_dev.LOGFMT_LOG, "reservation already exists"),
    "nginx": (corpus_dev.NGINX_LOG, "connect() failed (111: Connection refused)"),
    "current": (corpus_dev.CURRENT_FORMAT_LOG, "customer is null"),
    "bare-exception": (corpus_dev.BARE_EXCEPTION_LOG, "No space left on device"),
    "celery": (corpus_dev.CELERY_LOG, "KeyError: 'zone_id'"),
    "syslog": (corpus_dev.SYSLOG_LOG, "redis connection lost"),
    "pipe-level": (corpus_dev.PIPE_LEVEL_LOG, "has no rate for tier PLATINUM"),
    "klog-error": (corpus_dev.KLOG_ERROR_LOG, "failed to update shop/cart-api-7xk2p"),
    "klog-fatal": (corpus_dev.KLOG_FATAL_LOG, "did not find expected key"),
    "go-panic-nil": (corpus_dev.GO_PANIC_NIL_LOG, "nil pointer dereference"),
    "go-panic-map": (corpus_dev.GO_PANIC_MAP_LOG, "assignment to entry in nil map"),
    "go-fatal-error": (corpus_dev.GO_FATAL_ERROR_LOG, "concurrent map writes"),
    "logrus-panic": (corpus_dev.LOGRUS_PANIC_LOG, "payout ledger is inconsistent"),
    "exception-in-thread": (corpus_dev.EXCEPTION_IN_THREAD_LOG, "FileNotFoundException"),
    "exception-in-thread-bare": (corpus_dev.EXCEPTION_IN_THREAD_BARE_LOG,
                                 "Cannot deserialize value"),
    "long-mdc": (corpus_dev.LONG_MDC_LOG, "payment method PM-88 expired"),
    "zap-json": (corpus_dev.ZAP_JSON_LOG, "quota exceeded for account SH-12"),
    "zerolog-numeric": (corpus_dev.ZEROLOG_NUMERIC_LOG, "references deleted tier GOLD_OLD"),
    "slog-json": (corpus_dev.SLOG_JSON_LOG, "warehouse WH-3 is closed"),
    "logrus-json": (corpus_dev.LOGRUS_JSON_LOG, "registration token is not registered"),
    "logstash-json": (corpus_dev.LOGSTASH_JSON_LOG, "canceling statement due to lock timeout"),
    "ecs-json": (corpus_dev.ECS_JSON_LOG, "exceeds captured amount 1200.00"),
    "json-template": (corpus_dev.JSON_TEMPLATE_LOG,
                      "AccessDeniedException: /mnt/exports/invoices-2026-10.xml"),
    "ruby-logger": (corpus_dev.RUBY_LOGGER_LOG, "warehouse WH-9 has no slot for zone NORTH"),
    "dotnet-console": (corpus_dev.DOTNET_CONSOLE_LOG, "Tariff T-14 has no price for region 77"),
}


@pytest.mark.parametrize("name", FORMAT_LOGS)
def test_each_format_yields_its_error_and_no_info(name: str) -> None:
    log, evidence = FORMAT_LOGS[name]

    errors = list(error_events(log))

    assert len(errors) == 1, [event.lines for event in errors]
    assert evidence in errors[0].text
    assert not re.search(r"\binfo\b|\[notice\]|request finished", errors[0].text, re.IGNORECASE)


@pytest.mark.parametrize("log", [log for log, _ in FORMAT_LOGS.values()])
def test_every_line_belongs_to_exactly_one_event(log: str) -> None:
    events = parse_events(log)

    assert [line for event in events for line in event.lines] == log.splitlines()
    assert events[0].first_line == 1
    for previous, event in zip(events, events[1:]):
        assert event.first_line == previous.last_line + 1


def test_neighbouring_info_is_not_swallowed_by_the_stack() -> None:
    event, = error_events(corpus_dev.TRAP_INFO_AFTER_STACK_LOG)

    assert (event.first_line, event.last_line) == (2, 4)
    assert "health check OK" not in event.text


@pytest.mark.parametrize("line", [
    "2026-10-03 10:00:00 [INFO] Audit: user typed ERROR in search field",
    "2026-10-03 10:00:00,110 INFO  [main] c.e.imp.ImportJob: Processed 0 errors",
    "2026-10-03 10:00:00,100 INFO  [main] c.e.web.ErrorController: ErrorController registered",
    "2026-10-03 10:00:00 [WARN] Retrying after error",
    "2026-10-03 10:00:00,123 WARN [main] c.e.Svc: fallback ERROR budget is 3",
    "10:00:00.123 [main] some error happened in worker",
    'time=2026-10-03T10:00:00Z level=warn msg="error budget low"',
    'time=2026-10-03T10:00:00Z msg="got level=error in payload" level=info',
    "2026/10/03 11:00:00 INFO retry policy: on error wait 5s",
    'time=2026-10-03T11:00:01Z level=info msg="health ok" error=""',
    'time=2026-10-03T11:00:01Z level=warn msg="retrying upstream" err="unexpected EOF"',
    "I1003 11:00:01.000100       1 probe.go:30] error rate 0.0% over last minute",
    "W1003 11:00:01.000200       1 probe.go:35] error threshold is not configured",
    "2026-10-03 10:55:00.100 [exec-9] [traceId=a, spanId=b, userId=1, tenant=t, requestId=r] "
    "INFO  c.e.Svc - got ERROR from upstream",
    "E1003 garbage without a klog header",
    "  panic: indented, not a record",
    "Exception in thread main without quotes",
    '{"level": "info", "msg": "error budget ok", "error": ""}',
    '{"level": "warn", "msg": "retrying", "error": "connection reset by peer"}',
    '{"level": 2, "message": "cache miss", "error": "key not found"}',
    '{"level": 30, "msg": "pino scale is not read"}',
    '{"level": true, "msg": "not a level"}',
    '{"status": 500, "error": "Internal Server Error", "message": "no level field"}',
    '{"severity": "NOTICE", "message": "error rate dropped"}',
    '[{"level": "error", "msg": "array, not a record"}]',
    "I, [2026-10-03T10:58:00.100123 #41]  INFO -- : Rescued error in retry loop",
    "W, [2026-10-03T10:58:00.100123 #41]  WARN -- : error budget low",
    '{"level": 40, "msg": "pino warn: error budget low"}',
    "[10:00:02 INF] Request finished with error budget low",
    "E, garbage without a Ruby Logger header",
    "info: Billing.Jobs.ReportJob[0] error report sent",
    "warn: Billing.Jobs.ReportJob[0]\n      error rate above threshold",
    "fail: no category, just text",
])
def test_error_words_outside_the_level_position_are_not_errors(line: str) -> None:
    assert not list(error_events(line + "\n"))


@pytest.mark.parametrize("line", [
    "2026-10-03 10:00:00 [Error] mixed case in brackets",
    "2026-10-03 10:00:00 FATAL [main] c.e.Svc: down",
    "2026-10-03 10:00:00.130 | CRITICAL | svc | down",
    "[2026-10-04 08:20:01,300: ERROR/ForkPoolWorker-2] Task failed",
    "03.10.2026 10:00:00 ERROR svc down",
    "2026/10/03 10:00:00 [crit] 1#0: disk failure",
    'ts=2026-10-03T10:00:00Z level=fatal msg="down"',
    "CRITICAL:payments:gateway down",
    'time=2026-10-03T10:00:00Z msg="expected level=info in payload" level=error',
    'time=2026-10-03T10:00:00Z level="ERROR" msg="quoted level"',
    "2026/10/03 10:00:01 ERROR failed to connect: connection refused",
    "2026/10/03 10:00:01 main.go:42: ERROR failed to connect",
    'time="2026-10-03T10:00:01Z" level=error msg="payment declined" error="card expired"',
    'time="2026-10-03T10:00:01Z" level=panic msg="ledger broken"',
    "time=2026-10-03T10:00:01.000Z level=ERROR msg=\"db failed\" err=timeout",
    "2026-10-03T10:00:01.123Z\tERROR\tpayment/client.go:77\tcharge failed\t{\"order\": 42}",
    "2026-10-03T10:00:01.123Z\tDPANIC\tpayment/client.go:77\tinvariant broken",
    "2026-10-03 10:00:01.123 [http-nio-8080-exec-1] ERROR c.e.OrderService - order failed",
    "10:00:01.123 [main] ERROR c.e.Svc - aligned %-5level",
    "2026-10-03 10:00:01.123 [main] [traceId=abc spanId=def] ERROR c.e.Svc - short MDC",
    "2026-10-03 10:00:01.123 [exec-9] [traceId=a, spanId=b, userId=1, tenant=t, requestId=r] "
    "ERROR c.e.Svc - long MDC",
    "2026-10-03 10:00:01.123 [kafka-producer-network-thread | producer-1] ERROR c.e.Svc - x",
    "E1003 10:00:01.123456      12 handler.go:88] \"Failed to sync\" err=\"timeout\"",
    "F1003 10:00:01.123456      12 main.go:9] cannot open db",
    "panic: runtime error: index out of range [3] with length 3",
    "fatal error: all goroutines are asleep - deadlock!",
    'Exception in thread "main" java.lang.IllegalStateException: config missing',
    '{"level": "error", "msg": "zap"}',
    '{"lvl": "ERR", "msg": "short level"}',
    '{"severity": "CRITICAL", "message": "gcp"}',
    '{"log.level": "ERROR", "message": "ecs dotted"}',
    '{"log": {"level": "error", "logger": "x"}, "message": "ecs nested"}',
    '{"level": 3, "message": "zerolog error"}',
    '{"level": 5, "message": "zerolog panic"}',
    '{"level": 50, "msg": "pino error"}',
    '{"level": 60, "msg": "pino fatal"}',
    "[10:00:02 ERR] Failed to register claim",
    "[10:00:02 FTL] Host terminated unexpectedly",
    '{"level": "dpanic", "msg": "zap development panic"}',
])
def test_error_levels_in_the_level_position(line: str) -> None:
    assert len(list(error_events(line + "\n"))) == 1


def test_jul_header_and_severe_line_are_one_event() -> None:
    event, = error_events(corpus_dev.JUL_LOG)

    assert event.level == "SEVERE"
    assert event.lines[0].startswith("Oct 03, 2026 10:00:01 AM")
    assert event.lines[1].startswith("SEVERE: SMTP server rejected")
    assert event.level_line == 1
    assert "MessagingException" in event.lines[2]


def test_go_panic_with_goroutines_is_one_event_until_the_next_record() -> None:
    event, = error_events(corpus_dev.GO_PANIC_NIL_LOG)

    assert event.level == "PANIC"
    assert (event.first_line, event.last_line) == (3, 16)
    assert event.lines[1].startswith("[signal SIGSEGV")
    assert "goroutine 1 [IO wait]:" in event.lines


def test_nested_panic_and_exit_status_stay_in_the_event() -> None:
    log = ("panic: first [recovered]\n\tpanic: second\n\ngoroutine 1 [running]:\n"
           "main.main()\n\t/app/main.go:5 +0x2e\nexit status 2\n")

    event, = parse_events(log)

    assert event.is_error and event.last_line == 7


def test_klog_levels_come_from_the_first_letter() -> None:
    events = parse_events(corpus_dev.KLOG_FATAL_LOG)

    assert [event.level for event in events] == ["INFO", "FATAL"]
    assert events[1].lines[-1] == "\t/app/cmd/tariffs/main.go:57 +0x2f4"


def test_zap_console_stacktrace_stays_in_the_event() -> None:
    log = (
        "2026-10-03T10:00:00.000Z\tINFO\tserver/main.go:20\tstarting\n"
        "2026-10-03T10:00:01.123Z\tERROR\tpay/client.go:77\tcharge failed\t{\"order\": 42}\n"
        "main.(*Client).Charge\n\t/app/pay/client.go:77\nmain.main\n\t/app/main.go:30\n"
        "2026-10-03T10:00:02.000Z\tINFO\tserver/main.go:30\tdone\n"
    )

    event, = error_events(log)

    assert (event.first_line, event.last_line) == (2, 6)


def test_uncaught_exception_after_info_is_its_own_event() -> None:
    events = parse_events(corpus_dev.EXCEPTION_IN_THREAD_LOG)

    assert [(event.kind, event.is_error) for event in events] == [
        ("level", False), ("exception", True)]
    assert events[1].lines[-1] == "\t... 14 more"


def test_caused_by_and_suppressed_stay_in_the_event() -> None:
    log = (
        "2026-10-03 10:00:01 ERROR c.e.X - close failed\n"
        "java.io.IOException: primary\n\tat a.B.c(B.java:1)\n"
        "\tSuppressed: java.io.IOException: secondary\n\t\tat a.B.d(B.java:2)\n"
        "Caused by: java.net.SocketException: reset\n\t... 3 more\n"
        "2026-10-03 10:00:02 INFO c.e.X - ok\n"
    )

    event, = error_events(log)

    assert (event.first_line, event.last_line) == (1, 7)


def test_json_stack_goes_below_the_record_and_the_mark_is_the_record_line() -> None:
    blocks = render_error_blocks(corpus_dev.LOGSTASH_JSON_LOG)

    mark, header, *stack = blocks.splitlines()
    assert mark == "[строка 2]"
    assert header.startswith("{") and '"level": "ERROR"' in header
    assert "stack_trace" not in header and "\\n" not in header
    assert stack[0] == ("org.springframework.dao.CannotAcquireLockException: could not "
                        "execute statement; SQL [n/a]")
    assert "\tSuppressed: java.lang.IllegalStateException: Transaction rollback failed" in stack
    assert stack[-1] == "\t... 37 more"


def test_nested_json_stack_is_taken_out_too() -> None:
    event, = error_events(corpus_dev.JSON_TEMPLATE_LOG)

    header, first, *_ = event.shown
    assert '"exception_class": "java.nio.file.AccessDeniedException"' in header
    assert "stacktrace" not in header
    assert first == "java.nio.file.AccessDeniedException: /mnt/exports/invoices-2026-10.xml"


def test_multiline_json_message_stays_in_the_header() -> None:
    record = {"level": "error", "msg": "warehouse closed\nretry later",
              "stack_trace": "java.lang.IllegalStateException: closed\n\tat a.B.c(B.java:1)"}

    event, = error_events(json.dumps(record) + "\n")

    header, *stack = event.shown
    assert json.loads(header) == {"level": "error", "msg": "warehouse closed\nretry later"}
    assert stack == ["java.lang.IllegalStateException: closed", "\tat a.B.c(B.java:1)"]


def test_json_record_without_multiline_fields_is_shown_verbatim() -> None:
    event, = error_events(corpus_dev.SLOG_JSON_LOG)

    assert event.text == corpus_dev.SLOG_JSON_LOG.splitlines()[1]
    assert (event.first_line, event.level) == (2, "ERROR")


def test_rendered_json_block_parses_back_to_the_same_event() -> None:
    event, = error_events(corpus_dev.ZAP_JSON_LOG)

    again, = parse_events(event.text)

    assert again.is_error and again.text == event.text and not again.rendered


def test_json_records_repeated_at_other_times_are_folded() -> None:
    record = ('{{"time": "2026-10-03T10:00:0{0}Z", "level": "error", "msg": "charge failed", '
              '"stacktrace": "main.charge\\n\\t/app/charge.go:40"}}\n')
    blocks = render_error_blocks(record.format(1) + record.format(2))

    assert blocks.splitlines()[0] == "[строка 1 · повторялось 2 раза: 1, 2]"


@pytest.mark.parametrize("indent", ["  ", "\t"])
def test_indented_json_record_after_info_is_a_record(indent: str) -> None:
    record = indent + '{"level":"error","msg":"database unavailable"}'
    log = f'{{"level":"info","msg":"start"}}\n{record}\n'

    event, = error_events(log)

    assert (event.first_line, event.text) == (2, record)


def test_json_without_a_level_after_an_error_stays_in_it() -> None:
    log = ("2026-10-03 10:00:01 ERROR c.e.Client - gateway answered 500\n"
           '{"status": 500, "error": "Internal Server Error"}\n'
           "2026-10-03 10:00:02 INFO c.e.Client - done\n")

    event, = error_events(log)

    assert (event.first_line, event.last_line) == (1, 2)


def test_json_records_inside_a_text_log_are_records() -> None:
    log = ("Go service banner v1.2\n"
           '{"level": "info", "msg": "started"}\n'
           '{"level": "error", "msg": "db failed", "error": "dial tcp: i/o timeout"}\n'
           "panic: db failed\n\ngoroutine 1 [running]:\nmain.main()\n")

    assert [(event.first_line, event.level) for event in error_events(log)] == [
        (3, "ERROR"), (4, "PANIC")]


def test_traceback_ends_at_the_exception_line() -> None:
    log = (
        "Traceback (most recent call last):\n"
        '  File "/app/a.py", line 3, in f\n'
        "    g()\n"
        "ValueError: bad value\n"
        "plain line after the traceback\n"
    )
    event, = error_events(log)

    assert event.kind == "traceback"
    assert event.lines[-1] == "ValueError: bad value"


def test_error_with_traceback_stays_one_event() -> None:
    log = (
        "2026-10-03 10:00:00,100 - svc - ERROR - request failed\n"
        "Traceback (most recent call last):\n"
        '  File "/app/a.py", line 3, in f\n'
        "KeyError: 'id'\n"
        "2026-10-03 10:00:00,200 - svc - INFO - next\n"
    )
    event, = error_events(log)

    assert event.kind == "level" and (event.first_line, event.last_line) == (1, 4)


def test_exception_starts_an_event_only_before_frames() -> None:
    with_frames = "2026-10-03 10:00:00 [INFO] start\njava.io.IOException: disk\n\tat a.B.c(B.java:1)\n"
    without = "2026-10-03 10:00:00 [INFO] start\njava.io.IOException: disk\nnext line\n"

    assert [event.kind for event in error_events(with_frames)] == ["exception"]
    assert not list(error_events(without))


# ---------------------------------------------------------------------------
# Поля ошибки ответа: запись любого уровня с ними — ошибка
# ---------------------------------------------------------------------------

BUSINESS_INFO = ('2026-10-16 10:00:01 [INFO] [businessId=b-301] c.e.AccountClient - Response '
                 '{"status":"REJECTED","errorCode":6 , "errorMessage":"счет закрыт"}')


def test_info_record_with_error_fields_is_an_error() -> None:
    log = ("2026-10-16 10:00:00 [INFO] c.e.TransferController - Transfer accepted\n"
           f"{BUSINESS_INFO}\n"
           "2026-10-16 10:00:02 [INFO] c.e.TransferController - Transfer finished\n")

    event, = error_events(log)

    assert (event.first_line, event.level, event.text) == (2, "INFO", BUSINESS_INFO)


@pytest.mark.parametrize("record", [
    "2026-10-16 10:00:01 [INFO] Response {\"errorCode\":0,\"errorMessage\":null}",
    "2026-10-16 10:00:01 [INFO] Response {\"errorCode\":\"000\",\"errorText\":\"\"}",
    "2026-10-16 10:00:01 [INFO] Response(errorCode=null, errorMessage=null)",
    "2026-10-16 10:00:01 [INFO] Response {\"errorMessage\":\"OK\",\"errorCount\":3}",
    "2026-10-16 10:00:01 [INFO] user typed error code in the search field",
    "2026-10-16 10:00:01 [INFO] <errorCode>0</errorCode>",
])
def test_success_values_and_other_fields_are_not_errors(record: str) -> None:
    assert not list(error_events(record + "\n"))


@pytest.mark.parametrize("record", [
    "time=2026-10-16T10:00:01Z level=info msg=response errorCode=6",
    "2026-10-16 10:00:01 WARN  c.e.Client - got {\"bizErrorCode\":\"E12\"}",
    "2026-10-16 10:00:01 [INFO] answer error_code: 10001",
    '{"level":"info","msg":"response","errorMessage":"счет закрыт"}',
    "2026-10-16 10:00:01 [INFO] SOAP <ns2:faultString>Server is busy</ns2:faultString>",
])
def test_error_fields_make_any_format_an_error(record: str) -> None:
    event, = error_events(record + "\n")

    assert event.first_line == 1


def test_error_fields_in_the_body_under_an_info_record() -> None:
    log = ("2026-10-16 10:00:01 [INFO] c.e.AccountClient - Response:\n"
           "{\n"
           '  "status": "REJECTED",\n'
           '  "errorMessage": "счет закрыт"\n'
           "}\n"
           "2026-10-16 10:00:02 [INFO] c.e.AccountClient - Next request\n")

    event, = error_events(log)

    assert (event.first_line, event.last_line) == (1, 5)


def test_info_record_with_error_fields_does_not_swallow_the_next_exception() -> None:
    log = (f"{BUSINESS_INFO}\n"
           "java.lang.IllegalStateException: account cache is stale\n"
           "\tat ru.company.AccountCache.get(AccountCache.java:12)\n")

    assert [(event.first_line, event.kind) for event in error_events(log)] == [
        (1, "level"), (2, "exception")]


def test_response_inside_a_json_string_field_is_read() -> None:
    record = '{"level":"INFO","message":"Response {\\"errorCode\\":6,\\"errorMessage\\":\\"closed\\"}"}'

    event, = error_events(record + "\n")

    assert event.text == record
    assert not list(error_events('{"level":"INFO","message":"Response {\\"errorCode\\":0}"}\n'))


@pytest.mark.parametrize("record", [
    '{"level":"INFO","errMsg":"\\"account\\" not found"}',
    '{"level":"INFO","message":"Response {\\"errMsg\\":\\"\\\\\\"account\\\\\\" not found\\"}"}',
])
def test_escaped_quotes_inside_an_error_value_keep_it(record: str) -> None:
    event, = error_events(record + "\n")

    assert event.text == record


def test_a_read_field_is_not_read_again_cut_at_its_escaped_quote() -> None:
    def codes(code: str) -> list[str]:
        return error_field_codes(f'{{"level":"INFO","errorCode":"RULE\\"{code}"}}')

    assert (codes("6"), codes("12")) == (['errorcode=rule"6'], ['errorcode=rule"12'])
    assert error_field_codes('{"message":"Response {\\"errorCode\\":6}"}') == ["errorcode=6"]


def test_has_error_fields_reads_quoted_values_whole() -> None:
    assert has_error_fields('"errorMessage": "say \\"no\\""')
    assert not has_error_fields('"errorMessage": {"text": null}')


@pytest.mark.parametrize(("text", "codes"), [
    ('{"status":"REJECTED","errorCode":6,"errorMessage":"счет закрыт"}', ["errorcode=6"]),
    ("error_code=E_LIMIT errorMessage=limit exceeded", ["errorcode=e_limit"]),
    ('{"bizErrorCode":"12","errorCode":"12"}', ["bizerrorcode=12", "errorcode=12"]),
    ("<soap:faultCode>SOAP-ENV:Server</soap:faultCode>", ["faultcode=soap-env:server"]),
    ('{"errorCode":0,"errorMessage":null}', []),
    ('{"errorMessage":"счет закрыт","errorCount":3}', []),
])
def test_error_field_codes_take_code_fields_only(text: str, codes: list[str]) -> None:
    """Коды — только поля на ``code``, без «успеха»; имя без регистра и ``_``."""
    assert error_field_codes(text) == codes


# ---------------------------------------------------------------------------
# Совместимость: лог вида «<ISO-время> [ERROR] …» извлекается побайтово как раньше
# ---------------------------------------------------------------------------

_OLD_START_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}")
_OLD_ERROR_RE = re.compile(r"\[error\]", re.IGNORECASE)


def _old_extract_error_blocks(log_text: str) -> str:
    """Извлечение до log_events (коммит 47215cf) — эталон совместимости."""
    blocks: list[str] = []
    current: list[str] = []
    in_block = False
    for line in log_text.splitlines():
        is_new = bool(_OLD_START_RE.match(line))
        is_error = bool(_OLD_ERROR_RE.search(line))
        if is_error and is_new:
            if current:
                blocks.append("\n".join(current))
            current = [line]
            in_block = True
        elif in_block:
            if is_new and not is_error:
                blocks.append("\n".join(current))
                current = []
                in_block = False
            else:
                current.append(line)
    if current:
        blocks.append("\n".join(current))
    return "\n\n".join(blocks)


OLD_FORMAT_LOGS = [
    corpus_dev.CURRENT_FORMAT_LOG,
    corpus_dev.HIKARI_LOG,
    corpus_dev.DISCOUNT_NPE_LOG,
    corpus_dev.SLOW_QUERY_LOG,
    corpus_dev.AUTH_DOWN_LOG,
    corpus_dev.TRAP_ERROR_WORD_LOG,
    corpus_dev.TRAP_INFO_AFTER_STACK_LOG,
    "2026-02-09 10:23:45,123 [ERROR] Exception occurred\n"
    "    at com.example.Main.run(Main.java:10)\n"
    "Caused by: java.io.IOException: Connection refused\n"
    "\t... 3 more\n"
    "\n"
    "[ERROR] continuation without time\n"
    "2026-02-09 10:23:46,200 [WARN] Recovery attempted\n",
    "2026-02-09 10:23:45,123 [ERROR] Error one\n2026-02-09 10:23:45,124 [ERROR] Error two\n"
    "    stacktrace line\n2026-02-09 10:23:46,200 [INFO] Done",
    "2026-02-09T10:23:45.123Z [error] ISO\r\n    at some.Class.method(File.java:1)\r\n"
    "2026-02-09T10:23:46.200Z [INFO] Done\r\n",
    "preamble without time\n2026-02-09 10:23:45 [ERROR] last\n    at x.Y.z(Y.java:9)",
    "",
]


@pytest.mark.parametrize("log", OLD_FORMAT_LOGS)
def test_old_format_extraction_is_byte_identical(log: str) -> None:
    assert _extract_error_blocks(log).encode() == _old_extract_error_blocks(log).encode()


@pytest.mark.parametrize(("content", "expected"), [
    (b"[2026-10-04 08:20:00,001: INFO/MainProcess] Task received\n", "text"),
    (b"[main] INFO started\n", "text"),
    (b'[{"level": "error"}]', "json"),
    (b"[1, 2, 3]", "json"),
    (b'  ["a", "b"]', "json"),
    (b"[]", "json"),
    (b'{"a": 1}', "json"),
])
def test_bracketed_text_log_is_not_mistaken_for_json(content: bytes, expected: str) -> None:
    assert _detect_content_type(content, fallback_mime="text/plain") == expected
    assert _detect_content_type(content) == expected


# --- префикс сборщика логов контейнера: docker logs -t, kubectl logs --timestamps, CRI -------

def _collected(text: str, collector: str) -> str:
    """Вывод сборщика: время RFC3339 перед каждой строкой (у kubectl доли без хвостовых нулей)."""
    out = []
    for index, line in enumerate(text.splitlines()):
        fraction = f"{(index * 7919 + 13) % 10**9:09d}"
        if collector == "kubectl":
            fraction = fraction.rstrip("0") or "0"
        prefix = f"2026-09-01T10:00:{index % 60:02d}.{fraction}Z "
        out.append(prefix + ("stdout F " if collector == "cri" else "") + line)
    return "\n".join(out) + "\n"


@pytest.mark.parametrize("collector", ["docker", "kubectl", "cri"])
@pytest.mark.parametrize("log", [log for log, _ in FORMAT_LOGS.values()], ids=list(FORMAT_LOGS))
def test_collector_prefix_gives_the_same_error_blocks(log: str, collector: str) -> None:
    """Приложение пишет свои записи — префикс сборщика снимается: блоки ошибок, пометки строк
    и показ те же, что у лога без сборщика (кадры, ``Caused by``, Traceback — продолжение)."""
    assert render_error_blocks(_collected(log, collector)) == render_error_blocks(log)


def test_collector_prefix_keeps_the_stack_under_its_record() -> None:
    log = _collected(
        "2026-09-01 10:00:00.120  INFO 1 --- [exec-1] r.c.OrderController : POST /orders\n"
        "2026-09-01 10:00:00.125 ERROR 1 --- [exec-1] r.c.OrderService    : failed to create order\n"
        "java.lang.NullPointerException: customer is null\n"
        "\tat ru.company.OrderService.create(OrderService.java:10)\n"
        "Caused by: java.lang.IllegalStateException: profile cache empty\n"
        "\t... 12 more\n"
        "2026-09-01 10:00:00.130  INFO 1 --- [exec-1] r.c.OrderController : responded 500\n",
        "docker")

    events = parse_events(log)

    assert [(event.first_line, event.level, len(event.lines)) for event in events] == [
        (1, "INFO", 1), (2, "ERROR", 5), (7, "INFO", 1)]
    assert events[1].lines[1] == "java.lang.NullPointerException: customer is null"  # без префикса


def test_without_own_records_the_collector_time_bounds_records() -> None:
    """Приложение пишет без времени и уровня (``printStackTrace``, ``console.log``): запись —
    строка вывода, продолжения (отступ, ``Caused by``, исключение со стеком, Traceback, пустая)
    к ней пристают; строки — с префиксом, другого времени у них нет."""
    log = (
        "2026-09-01T10:00:00.000000101Z Starting order worker\n"
        "2026-09-01T10:00:01.000000102Z java.lang.IllegalStateException: queue closed\n"
        "2026-09-01T10:00:01.000000103Z \tat ru.company.Worker.poll(Worker.java:42)\n"
        "2026-09-01T10:00:01.000000104Z Caused by: java.io.IOException: broken pipe\n"
        "2026-09-01T10:00:01.000000105Z \n"
        "2026-09-01T10:00:02.000000106Z   INFO aligned level is a record\n"
        "2026-09-01T10:00:03.000000107Z Traceback (most recent call last):\n"
        '2026-09-01T10:00:03.000000108Z   File "/app/sync.py", line 7, in run\n'
        "2026-09-01T10:00:03.000000109Z KeyError: 'zone_id'\n"
        "2026-09-01T10:00:04.000000110Z ERROR retry budget exhausted\n"
        "2026-09-01T10:00:04.000000111Z Next tick\n"
    )

    events = parse_events(log)

    assert [(event.first_line, event.kind, event.level, len(event.lines)) for event in events] == [
        (1, "level", None, 1), (2, "exception", None, 4), (6, "level", "INFO", 1),
        (7, "traceback", None, 3), (10, "level", "ERROR", 1), (11, "level", None, 1)]
    assert events[1].lines[1] == "2026-09-01T10:00:01.000000103Z \tat ru.company.Worker.poll(Worker.java:42)"
    assert [event.first_line for event in error_events(log)] == [2, 7, 10]


@pytest.mark.parametrize("record", ["[ERROR] database unavailable",
                                    "[worker-1] ERROR database unavailable"])
def test_level_line_without_own_time_starts_a_record_among_own_records(record: str) -> None:
    """Смешанный вывод контейнера: JSON-записи приложения и ``… ERROR …`` соседнего процесса
    без своего времени. Строка с уровнем в позиции уровня — своя запись со временем сборщика
    (с префиксом в показе), её стек — продолжение; к INFO она не пристаёт (ревью Codex)."""
    log = ('2026-09-01T10:00:00.000000101Z {"level":"info","message":"startup"}\n'
           f"2026-09-01T10:00:00.000000102Z {record}\n"
           "2026-09-01T10:00:00.000000103Z java.lang.IllegalStateException: pool closed\n"
           "2026-09-01T10:00:00.000000104Z \tat a.B.c(B.java:1)\n")

    events = parse_events(log)

    assert [(event.level, event.lines) for event in events] == [
        ("INFO", ['{"level":"info","message":"startup"}']),
        ("ERROR", [f"2026-09-01T10:00:00.000000102Z {record}",
                   "java.lang.IllegalStateException: pool closed", "\tat a.B.c(B.java:1)"])]
    blocks = render_error_blocks(log)
    # отрендеренный блок разбирается обратно в то же событие (так его читает сигнатура)
    assert [(event.level, event.lines) for event in parse_events(strip_source_marks(blocks))] == [
        ("ERROR", events[1].lines)]


def test_error_level_line_keeps_its_level_unless_it_continues_an_error() -> None:
    """Строка с уровнем ошибки в позиции уровня не теряет его из-за сборщика: после WARN
    ``Caused by: … ERROR: …`` — своя ошибка (как до сборщика), внутри стека ошибки — продолжение."""
    log = _collected(
        "2026-09-01 10:00:00.100 WARN  [db] PoolMonitor : retrying insert\n"
        "Caused by: org.postgresql.util.PSQLException: ERROR: duplicate key value\n"
        "2026-09-01 10:00:00.200 ERROR [db] OrderRepo : insert failed\n"
        "Caused by: org.postgresql.util.PSQLException: ERROR: deadlock detected\n"
        "\tat org.postgresql.core.v3.QueryExecutorImpl.receiveErrorResponse(QueryExecutorImpl.java:2713)\n",
        "docker")

    events = parse_events(log)

    assert [(event.first_line, event.level, len(event.lines)) for event in events] == [
        (1, "WARN", 1), (2, "ERROR", 1), (3, "ERROR", 3)]


@pytest.mark.parametrize("log", [
    # своё время ISO с миллисекундами и Z, стек без времени — лог приложения, не сборщика
    "2026-09-01T10:00:00.123Z ERROR boom\njava.lang.IllegalStateException: x\n"
    "\tat a.B.c(B.java:1)\n2026-09-01T10:00:00.130Z INFO next\n",
    # Spring Boot 3 в UTC: выравнивание уровня двумя пробелами — не продолжение
    "2026-09-01T10:00:00.123Z ERROR 1 --- [main] c.e.Svc : failed\n"
    "2026-09-01T10:00:00.124Z  INFO 1 --- [main] c.e.Svc : next\n",
    # префикс только у половины строк
    "2026-09-01T10:00:00.000000101Z ERROR boom\nplain line\n"
    "2026-09-01T10:00:00.000000102Z INFO next\nanother plain line\n",
])
def test_application_iso_log_is_not_taken_for_a_collector(log: str) -> None:
    lines = log.splitlines()
    events = parse_events(log)
    assert [line for event in events for line in event.lines] == lines  # показ дословный
    assert all(_TIMESTAMP_RE.match(event.lines[0]) for event in events if event.kind == "level")


# --- расширенные форматы (ANSI, уровень до времени, CLEF, MongoDB, PG, браузер, kubectl) ----


def test_ansi_escape_sequences_are_stripped_preserving_line_numbers() -> None:
    log = (
        "\x1b[32m[Nest] 31  - \x1b[39m10/04/2026, 10:13:00 AM \x1b[32m    LOG\x1b[39m "
        "\x1b[33m[App]\x1b[39m \x1b[32mStarted\x1b[39m\n"
        "\x1b[31m[Nest] 31  - \x1b[39m10/04/2026, 10:13:02 AM \x1b[31m  ERROR\x1b[39m "
        "\x1b[33m[Transcode]\x1b[39m \x1b[31mmoov atom not found\x1b[39m\n"
        "\x1b[33m[Nest] 31  - \x1b[39m10/04/2026, 10:13:02 AM \x1b[33m   WARN\x1b[39m "
        "\x1b[33m[Jobs]\x1b[39m \x1b[33mNo retries left\x1b[39m\n"
    )
    event, = error_events(log)
    assert event.first_line == 2 and event.level == "ERROR"
    assert "moov atom not found" in event.text and "\x1b[" not in event.text


@pytest.mark.parametrize("line", [
    "ERROR    2026-10-14 11:09:40,260 [feed-poller-1] certificate has expired",
    "ERROR [ReadStage-3] 2026-10-14 10:07:16,104 StorageProxy.java:2104 - Scanned over 100001 tombstones",
    "[ERROR] [10/14/2026 11:02:00.403] [cards-akka] HSM error 0x21",
    "[2026-10-04 10:00:07] testing.ERROR: Imagick extension is not loaded",
    "[Wed Oct 14 10:03:17.402613 2026] [proxy_http:error] [pid 9:tid 140101] AH01114: failed",
    "2026.10.14 10:08:41.774012 [ 734 ] {099128} <Error> executeQuery: UNKNOWN_TABLE",
    "[14-Oct-2026 10:09:13 UTC] PHP Fatal error:  Allowed memory size exhausted",
    "####<Oct 14, 2026 10:40:02,874 AM UTC> <Error> <JDBC> <wls> <srv> <main> IO Error",
    "[notify-gw] 2026-10-14 12:31:07.402 ERROR sms send failed: provider responded 403",
    '{"@t":"2026-10-14T10:33:01.902Z","@mt":"Query failed","@l":"Error","@x":"ORA-01652\\n  at Repo.cs:74"}',
    '{"t":{"$date":"2026-10-14T10:00:01Z"},"s":"E","c":"STORAGE","msg":"WiredTiger error"}',
    '{"t":{"$date":"2026-10-14T10:00:01Z"},"s":"F","c":"ASSERT","msg":"Fatal assertion"}',
    "GET https://ib.ift.local/assets/App.js net::ERR_ABORTED 404 (Not Found)",
    "Uncaught (in promise) Error: Unable to preload CSS",
    '3m58s       Warning   Failed    pod/notif-dispatcher-6c9f7d8b4-tq2lm      Error: secret "fcm" not found',
    "2m03s       Warning   OOMKilling   node/uat-worker-07                    Memory cgroup out of memory",
])
def test_extended_error_formats_recognized(line: str) -> None:
    events = list(error_events(line + "\n"))
    assert len(events) == 1


@pytest.mark.parametrize("line", [
    "INFO     2026-10-14 11:09:00,780 [MainThread] fx-quote started with 0 errors",
    "WARN  [ReadStage-2] 2026-10-14 10:07:15,882 ReadCommand - tombstone warning",
    "[INFO] [10/14/2026 10:59:00.001] [cards-akka] Cards service started",
    "[2026-10-04 10:00:07] testing.INFO: Publishing listing 3301",
    "[Wed Oct 14 09:12:04.118204 2026] [mpm_event:notice] [pid 1:tid 140245] configured",
    "2026.10.14 08:30:00.115201 [ 612 ] {} <Information> Application: Ready",
    "[14-Oct-2026 10:09:12 UTC] PHP Warning:  Undefined array key",
    "####<Oct 14, 2026 10:39:30,690 AM UTC> <Info> <Health> <wls> <srv> ok",
    '{"@t":"2026-10-14T10:33:01.221Z","@mt":"Request starting","ErrorCount":0}',
    '{"t":{"$date":"2026-10-14T10:00:00Z"},"s":"I","c":"NETWORK","msg":"Connection accepted"}',
    '{"s":"E","product":"shirt"}',
    '4m          Normal    Pulled    pod/notif-dispatcher-6c9f7d8b4-tq2lm      Container image pulled',
    "2026-10-14 10:00:00 [INFO] user saw net::ERR_ABORTED in docs",
])
def test_extended_non_error_formats_stay_out_of_errors(line: str) -> None:
    assert not list(error_events(line + "\n"))


def test_serilog_clef_extracts_at_x_stack_below_header() -> None:
    line = (
        '{"@t":"2026-10-14T10:33:01.902Z","@mt":"Query failed","@l":"Error",'
        '"@x":"OracleException: ORA-01652\\n   at Statements.Repo.Query(Repo.cs:74)"}\n'
    )
    event, = error_events(line)
    header, *stack = event.shown
    assert "@x" not in header and '"@l": "Error"' in header
    assert stack == ["OracleException: ORA-01652", "   at Statements.Repo.Query(Repo.cs:74)"]


def test_postgres_detail_hint_statement_stay_in_same_pid_error() -> None:
    log = (
        "2026-10-04 10:00:04.731 UTC [2231] ERROR:  deadlock detected\n"
        "2026-10-04 10:00:04.731 UTC [2231] DETAIL:  Process 2231 waits for ShareLock.\n"
        "\tProcess 2240 waits for ShareLock.\n"
        "2026-10-04 10:00:04.731 UTC [2231] HINT:  See server log for query details.\n"
        "2026-10-04 10:00:04.731 UTC [2231] STATEMENT:  UPDATE doctor_slots SET state = 'BOOKED'\n"
        "2026-10-04 10:00:05.000 UTC [2240] LOG:  unrelated session\n"
    )
    event, = error_events(log)
    assert (event.first_line, event.last_line) == (1, 5)
    assert "UPDATE doctor_slots SET state = 'BOOKED'" in event.text
    assert "unrelated session" not in event.text


def test_is_log_text_is_lazy_and_skips_collector_scan_on_normal_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from alla_core.utils import log_events as le

    def boom(_lines: list[str]) -> list[int] | None:
        raise AssertionError("_collector_prefixes should not run on normal log")

    monkeypatch.setattr(le, "_collector_prefixes", boom)
    text = "2026-10-14 10:00:00 [INFO] line 1\n" + "plain filler\n" * 500
    assert le.is_log_text(text) is True
    assert le.is_log_text('{\n  "status": "ok",\n  "items": [1, 2, 3]\n}\n') is False


def test_redis_log_extracts_errors_and_skips_startup_banner() -> None:
    text = (
        "1:C 14 Oct 2026 09:00:00.512 # oO0OoO0OoO0Oo Redis is starting oO0OoO0OoO0Oo\n"
        "1:C 14 Oct 2026 09:00:00.512 # Redis version=7.2.5, bits=64, just started\n"
        "1:M 14 Oct 2026 09:00:00.514 * Ready to accept connections tcp\n"
        "1:M 14 Oct 2026 10:06:02.004 # Can't save in background: fork: Cannot allocate memory\n"
    )
    errors = list(error_events(text))
    assert len(errors) == 1
    assert "Cannot allocate memory" in errors[0].text
    assert "Redis is starting" not in errors[0].text


def test_ibm_mq_amqerr_log_extracts_error_and_ignores_info() -> None:
    text = (
        "10/14/2026 10:09:00 AM - Process(3311.10) User(mqm) Program(amqrmppa)\n"
        "AMQ5026I: The listener has started.\n"
        "10/14/2026 10:10:05 AM - Process(3311.27) User(mqm) Program(amqrmppa)\n"
        "                    Host(mq-clr-01) QMgr(QM.CLR.UAT)\n"
        "\n"
        "AMQ9777E: Channel was blocked\n"
        "\n"
        "EXPLANATION:\n"
        "The inbound channel 'PAYHUB.SVRCONN' was blocked.\n"
    )
    errors = list(error_events(text))
    assert len(errors) == 1
    assert errors[0].level == "ERROR"
    assert "AMQ9777E: Channel was blocked" in errors[0].text
    assert "AMQ5026I" not in errors[0].text


def test_sidekiq_warn_job_exception_extracted_with_ruby_backtrace() -> None:
    text = (
        "2026-10-14T10:31:12.000Z pid=7 tid=3c0 class=StatementPdfJob jid=abc INFO: start\n"
        "2026-10-14T10:31:12.733Z pid=7 tid=3c0 class=StatementPdfJob jid=abc elapsed=0.3 INFO: fail\n"
        '2026-10-14T10:31:12.734Z pid=7 tid=3c0 WARN: {"context":"Job raised exception","job":{"class":"StatementPdfJob"}}\n'
        "2026-10-14T10:31:12.734Z pid=7 tid=3c0 WARN: Prawn::Errors::IncompatibleStringEncoding: bad text\n"
        "2026-10-14T10:31:12.734Z pid=7 tid=3c0 WARN: /app/app/pdfs/statement_pdf.rb:57:in 'render'\n"
        "2026-10-14T10:31:13.000Z pid=7 tid=3c0 WARN: Slow redis ping\n"
    )
    errors = list(error_events(text))
    assert len(errors) == 1
    assert "Prawn::Errors::IncompatibleStringEncoding" in errors[0].text
    assert "statement_pdf.rb:57" in errors[0].text
    assert "Slow redis ping" not in errors[0].text
