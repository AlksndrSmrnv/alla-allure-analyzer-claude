"""Целевые тесты исправлений точности: cluster_task, analysis_format, kb и known_issues."""

from __future__ import annotations

from pathlib import Path

import pytest
import skill_fixtures  # noqa: F401  # добавляет scripts/ в sys.path
from skill_factories import make_failed_test_summary

from alla_core.config import Settings
from alla_core.models.clustering import ClusterExample, ClusterSignature, FailureCluster
from alla_core.models.testops import FailedTestSummary
from alla_skill_lib.analysis_format import (
    ANALYSIS_NOTE,
    LOG_NOT_FOUND_ERROR,
    code_ref_errors,
    parse_analysis,
    validate_analysis,
)
from alla_skill_lib.cluster_task import (
    LOG_NOT_FOUND,
    build_cluster_task_with_sources,
    project_frames,
    short_trace,
)
from alla_skill_lib.kb import (
    KBRecord,
    cluster_evidence,
    cluster_signature,
    cluster_tests,
    default_fingerprint,
    fingerprint_hits,
    match_cluster,
    normalize_fp,
    store_fingerprint,
)
from alla_skill_lib.known_issues import auto_resolution
from alla_skill_lib.signature import NO_LOG_ERRORS, cluster_log_errors, log_errors_digest

# ---------------------------------------------------------------------------
# 1. cluster_task.py: cross-test log mismatch & JVM Caused by preservation
# ---------------------------------------------------------------------------


def test_single_example_cross_test_log_is_promoted_to_distinct_examples() -> None:
    """Если representative (тест A без сервисного лога) и источник лога (тест B) разные,
    даже при пустом cluster.examples их нельзя смешивать в один блок."""
    test_a = FailedTestSummary(
        test_result_id=1, name="orderWithoutLog", status="failed",
        status_message="Order ORD-101 was not created",
        correlation_hint="operUID=op-A", operation_ids=["operUID=op-A"],
        operation_logs=["shop.log"], foreign_log_events=3,
    )
    test_b = FailedTestSummary(
        test_result_id=2, name="orderWithLog", status="failed",
        status_message="Order ORD-102 was not created",
        correlation_hint="operUID=op-B",
        log_snippet=(
            "--- [файл: shop.log] ---\n[строка 14]\n"
            "2026-10-03 10:00:00 [operUID=op-B] ERROR InventoryService: out of stock"
        ),
    )
    cluster = FailureCluster(
        cluster_id="c1", label="Order was not created", signature=ClusterSignature(),
        member_test_ids=[1, 2], member_count=2, representative_test_id=1,
        example_message=test_a.status_message,
        examples=[],  # пустой список примеров раньше попадал в одиночный путь!
    )
    task = build_cluster_task_with_sources(
        cluster=cluster, position=1, total=1, launch_id=1, answer_path="/a.md",
        next_command="next", tests_by_id={1: test_a, 2: test_b},
        log_snippet=test_b.log_snippet, full_trace=None, frames=[], hints=[],
        settings=Settings(),
    )

    assert task.blocks == 2
    assert not task.log_not_found
    assert [item["role"] for item in task.examples] == ["typical", "log"]
    first_block, second_block = task.text.split("### Пример 2", 1)
    assert "Операция теста: operUID=op-A" in first_block
    assert LOG_NOT_FOUND in first_block
    assert "out of stock" not in first_block
    assert "Операция теста: operUID=op-B" in second_block
    assert "out of stock" in second_block
    assert LOG_NOT_FOUND not in second_block.split("## Задание")[0]


def test_single_example_with_one_mismatched_cluster_example_does_not_mix_log_and_note() -> None:
    """Если в cluster.examples один тест B, а representative — тест A без лога, они разделяются."""
    test_a = FailedTestSummary(
        test_result_id=1, name="repNoLog", status="failed",
        status_message="Payment failed for A",
        correlation_hint="operUID=op-A", operation_ids=["operUID=op-A"],
        operation_logs=["pay.log"], foreign_log_events=1,
    )
    test_b = FailedTestSummary(
        test_result_id=2, name="memberWithLog", status="failed",
        status_message="Payment failed for B",
        correlation_hint="operUID=op-B",
        log_snippet=(
            "--- [файл: pay.log] ---\n[строка 7]\n"
            "2026-10-03 10:00:00 [operUID=op-B] ERROR CardDeclinedException: insufficient funds"
        ),
    )
    cluster = FailureCluster(
        cluster_id="c2", label="Payment failed", signature=ClusterSignature(),
        member_test_ids=[1, 2], member_count=2, representative_test_id=1,
        example_message=test_a.status_message,
        examples=[ClusterExample(role="typical", test_result_id=2)],
    )
    task = build_cluster_task_with_sources(
        cluster=cluster, position=1, total=1, launch_id=1, answer_path="/a.md",
        next_command="next", tests_by_id={1: test_a, 2: test_b},
        log_snippet=test_b.log_snippet, full_trace=None, frames=[], hints=[],
        settings=Settings(),
    )

    assert task.blocks == 2
    assert not task.log_not_found
    first_block, second_block = task.text.split("### Пример 2", 1)
    assert "operUID=op-A" in first_block and LOG_NOT_FOUND in first_block
    assert "CardDeclinedException" not in first_block
    assert "operUID=op-B" in second_block and "CardDeclinedException" in second_block
    assert LOG_NOT_FOUND not in second_block.split("## Задание")[0]


def test_single_example_synthetic_service_log_does_not_attach_log_not_found_note() -> None:
    test_a = FailedTestSummary(
        test_result_id=1, name="repNoLog", status="failed",
        status_message="Order failed",
        correlation_hint="operUID=op-A", operation_ids=["operUID=op-A"],
        operation_logs=["app.log"], foreign_log_events=2,
    )
    cluster = FailureCluster(
        cluster_id="c3", label="Order failed", signature=ClusterSignature(),
        member_test_ids=[1], member_count=1, representative_test_id=1,
        example_message=test_a.status_message, examples=[],
    )
    custom_service_log = (
        "--- [файл: app.log] ---\n[строка 5]\n"
        "2026-10-03 10:00:00 ERROR OrderService: deadlock detected"
    )
    task = build_cluster_task_with_sources(
        cluster=cluster, position=1, total=1, launch_id=1, answer_path="/a.md",
        next_command="next", tests_by_id={1: test_a},
        log_snippet=custom_service_log, full_trace=None, frames=[], hints=[],
        settings=Settings(),
    )

    assert not task.log_not_found
    data_section = task.text.split("## Задание")[0]
    assert "deadlock detected" in data_section
    assert LOG_NOT_FOUND not in data_section


def test_project_frames_preserves_chained_caused_by_beyond_frame_limit() -> None:
    outer_frames = "".join(
        f"\tat ru.company.app.Layer{i}.call(Layer{i}.java:{i})\n" for i in range(1, 55)
    )
    trace = (
        "org.springframework.web.client.RestClientException: Request failed\n"
        + outer_frames
        + "Caused by: ru.company.app.ServiceWrapperException: wrapped error\n"
        + "\tat ru.company.app.ServiceFacade.exec(ServiceFacade.java:88)\n"
        + "Caused by: org.postgresql.util.PSQLException: ERROR: duplicate key value\n"
        + "\tat ru.company.db.OrderRepo.insert(OrderRepo.java:42)\n"
        + "\tat ru.company.db.OrderRepo.save(OrderRepo.java:19)\n"
    )

    frames = project_frames(trace, limit=40)
    assert len(frames) == 40
    assert "Caused by: ru.company.app.ServiceWrapperException: wrapped error" in frames
    assert "Caused by: org.postgresql.util.PSQLException: ERROR: duplicate key value" in frames
    assert "at ru.company.db.OrderRepo.insert(OrderRepo.java:42)" in frames
    # Порядок в трейсе сохранён: внешние кадры до промежуточного Caused by, первопричина в конце.
    mid_idx = frames.index("Caused by: ru.company.app.ServiceWrapperException: wrapped error")
    root_idx = frames.index("Caused by: org.postgresql.util.PSQLException: ERROR: duplicate key value")
    repo_idx = frames.index("at ru.company.db.OrderRepo.insert(OrderRepo.java:42)")
    assert 0 < mid_idx < root_idx < repo_idx


def test_short_trace_preserves_innermost_caused_by_and_multiline_details_within_budget() -> None:
    outer_frames = "".join(
        f"\tat ru.company.flow.Step{i}.execute(Step{i}.java:{i})\n" for i in range(1, 35)
    )
    trace = (
        "org.springframework.web.client.RestClientException: Order submit failed\n"
        + outer_frames
        + "Caused by: ru.company.app.OrderProcessingException: transaction aborted\n"
        + "\tat ru.company.app.OrderService.process(OrderService.java:77)\n"
        + "\t... 18 more\n"
        + "Caused by: org.postgresql.util.PSQLException: ERROR: duplicate key violates orders_pkey\n"
        + "  Detail: Key (order_id)=(12345) already exists.\n"
        + "  Where: SQL statement \"INSERT INTO orders VALUES ($1)\"\n"
        + "\tat org.postgresql.core.v3.QueryExecutorImpl.receiveError(QueryExecutorImpl.java:2676)\n"
        + "\tat ru.company.db.OrderRepo.insert(OrderRepo.java:42)\n"
        + "\t... 31 common frames omitted\n"
    )

    compact = short_trace(trace, budget=700)
    assert compact is not None
    assert len(compact) <= 700
    assert "RestClientException: Order submit failed" in compact
    assert "Caused by: org.postgresql.util.PSQLException: ERROR: duplicate key violates orders_pkey" in compact
    assert "Detail: Key (order_id)=(12345) already exists." in compact
    assert 'Where: SQL statement "INSERT INTO orders VALUES ($1)"' in compact
    assert "ru.company.db.OrderRepo.insert(OrderRepo.java:42)" in compact
    assert "common frames omitted" not in compact


def test_short_trace_ignores_suppressed_branch_when_picking_innermost_root_cause() -> None:
    outer_frames = "".join(
        f"\tat ru.company.flow.Step{i}.run(Step{i}.java:{i})\n" for i in range(1, 25)
    )
    trace = (
        "java.lang.RuntimeException: outer failure\n"
        + outer_frames
        + "\tSuppressed: java.io.IOException: close failed\n"
        + "\tCaused by: java.io.IOException: stream already closed\n"
        + "\t\tat ru.company.io.Closer.close(Closer.java:9)\n"
        + "Caused by: java.sql.SQLTimeoutException: query timed out after 5s\n"
        + "  Detail: statement canceled due to user request\n"
        + "\tat ru.company.db.Repo.query(Repo.java:33)\n"
    )

    compact = short_trace(trace, budget=450)
    assert compact is not None
    assert len(compact) <= 450
    assert "Caused by: java.sql.SQLTimeoutException: query timed out after 5s" in compact
    assert "Detail: statement canceled due to user request" in compact


def test_short_trace_preserves_innermost_caused_by_even_when_outer_head_is_huge() -> None:
    huge_outer = "java.lang.RuntimeException: " + ("outer wrapper detail " * 80)
    trace = (
        f"{huge_outer}\n"
        "\tat ru.company.app.Test.run(Test.java:10)\n"
        "Caused by: java.lang.IllegalArgumentException: currency code must be ISO-4217\n"
        "  Expected 3-letter code, got: 'RUR1'\n"
        "\tat ru.company.app.Money.parse(Money.java:25)\n"
    )

    compact = short_trace(trace, budget=500)
    assert compact is not None
    assert len(compact) <= 500
    assert "Caused by: java.lang.IllegalArgumentException: currency code must be ISO-4217" in compact
    assert "Expected 3-letter code, got: 'RUR1'" in compact


# ---------------------------------------------------------------------------
# 2. analysis_format.py: consistency_kind, КОД, mid-prose headers, log_not_found
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("СОГЛАСОВАННОСТЬ: разные проблемы — у createOrder одна причина (пул БД), у второго NPE", "different"),
        ("СОГЛАСОВАННОСТЬ: одна причина — недостаточно данных в логе второго теста, но сбой тот же", "same"),
        ("СОГЛАСОВАННОСТЬ: недостаточно данных — одна причина это или разные проблемы, не видно", "insufficient"),
        ("СОГЛАСОВАННОСТЬ: одна причина | разные проблемы — пул БД", None),
        ("СОГЛАСОВАННОСТЬ: одна причина / недостаточно данных", None),
        ("СОГЛАСОВАННОСТЬ: одна причина или разные проблемы — непонятно", None),
        ("СОГЛАСОВАННОСТЬ: одна причина, разные проблемы", None),
        ("СОГЛАСОВАННОСТЬ: разные проблемы — <чем отличаются примеры>", None),
    ],
)
def test_consistency_kind_matches_only_leading_option_prefix(
    line: str, expected: str | None
) -> None:
    analysis = parse_analysis(
        f"ЧТО СЛОМАЛОСЬ: Тесты упали.\nПРИЧИНА: приложение — сбой.\n{line}\nКАК ИСПРАВИТЬ:\n1. Починить.\n"
    )
    assert analysis.consistency_kind == expected


@pytest.mark.parametrize(
    "bad_code",
    [
        "нет",
        "—",
        "не открывал",
        "OrderService.create",
        "ru.company.orders.OrderTest.createOrder",
        "вызов orderApi.create в шаге",
    ],
)
def test_code_validation_rejects_placeholders_and_non_file_lines(
    tmp_path: Path, bad_code: str
) -> None:
    text = (
        "ЧТО СЛОМАЛОСЬ: Тест получил 500.\n"
        "ПРИЧИНА: тест — неверная проверка.\n"
        "КАК ИСПРАВИТЬ:\n1. Поправить проверку.\n"
        f"КОД: {bad_code}\n"
    )
    errors = code_ref_errors(parse_analysis(text), tmp_path)
    assert any("не содержит пути к файлу проекта" in err for err in errors), errors


def test_mid_prose_headers_and_feedback_headers_do_not_hijack_analysis_sections() -> None:
    text = (
        "ЧТО СЛОМАЛОСЬ: Заказ не создан.\n"
        "Код: 500\n"
        "Название: createOrder\n"
        "Признак: expected 200\n"
        "Примечание: падает с понедельника.\n"
        "ПРИЧИНА: приложение — сервис вернул ошибку.\n"
        "Код: 500 при сохранении заказа.\n"
        "НАЗВАНИЕ: OrderService\n"
        "ПРИЗНАК: customer is null\n"
        "Примечание: воспроизводится стабильно.\n"
        "КАК ИСПРАВИТЬ:\n"
        "1. Добавить проверку customer.\n"
        f"{ANALYSIS_NOTE}\n"
    )
    analysis = parse_analysis(text)

    assert analysis.title == ""
    assert analysis.fingerprint == ""
    assert analysis.code == []
    assert "Код: 500" in analysis.what
    assert "Название: createOrder" in analysis.what
    assert "Признак: expected 200" in analysis.what
    assert "Примечание: падает с понедельника." in analysis.what
    assert "Код: 500 при сохранении заказа." in analysis.cause
    assert "НАЗВАНИЕ: OrderService" in analysis.cause
    assert "ПРИЗНАК: customer is null" in analysis.cause
    assert "Примечание: воспроизводится стабильно." in analysis.cause
    assert analysis.fix == "1. Добавить проверку customer."


def test_unstyled_prose_code_inside_fix_does_not_hijack_code_section(tmp_path: Path) -> None:
    target = tmp_path / "src" / "OrderTest.java"
    target.parent.mkdir(parents=True)
    target.write_text("class OrderTest {\n  void run() {}\n}\n", encoding="utf-8")

    prose_in_fix = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Тест получил 500.\n"
        "ПРИЧИНА: приложение — ошибка сервера.\n"
        "КАК ИСПРАВИТЬ:\n"
        "1. Проверить обработчик заказов.\n"
        "Код: 500 означает ошибку сервера.\n"
    )
    assert prose_in_fix.code == []
    assert "Код: 500 означает ошибку сервера." in prose_in_fix.fix

    # Выделенный «КОД: нет» по-прежнему попадает в КОД и отклоняется валидатором.
    styled_placeholder = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Тест получил 500.\n"
        "ПРИЧИНА: тест — ошибка проверки.\n"
        "КАК ИСПРАВИТЬ:\n1. Поправить проверку.\n"
        "КОД: нет\n"
    )
    assert styled_placeholder.code == ["нет"]
    assert any("не содержит пути к файлу проекта" in err for err in code_ref_errors(styled_placeholder, tmp_path))

    # Невыделенный «Код: <путь к файлу>» после шагов по-прежнему распознаётся как КОД.
    title_case_file = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Тест получил 500.\n"
        "ПРИЧИНА: тест — ошибка проверки.\n"
        "КАК ИСПРАВИТЬ:\n1. Поправить проверку.\n"
        "Код: src/OrderTest.java:2 — вызов run\n"
    )
    assert title_case_file.code == ["src/OrderTest.java:2 — вызов run"]
    assert code_ref_errors(title_case_file, tmp_path) == []


def test_feedback_headers_still_parse_in_feedback_documents() -> None:
    feedback = (
        "НАЗВАНИЕ: NPE в OrderService\n"
        "ПРИЧИНА: приложение — сервис падает без customer.\n"
        "КАК ИСПРАВИТЬ:\n1. Добавить проверку customer.\n"
        "ПРИЗНАК: NullPointerException: customer is null\n"
    )
    parsed = parse_analysis(feedback)
    assert parsed.title == "NPE в OrderService"
    assert parsed.category == "приложение"
    assert parsed.fingerprint == "NullPointerException: customer is null"


def test_log_not_found_gate_allows_proven_causes_without_forcing_log(tmp_path: Path) -> None:
    test_file = tmp_path / "src" / "OrderTest.java"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("class OrderTest {\n  void run() { assertEquals(200, code); }\n}\n", encoding="utf-8")

    # 1. Категория «тест» с проверенной строкой КОД -> НЕ ХВАТАЕТ: нет принимается.
    test_sources = {"S1": {"kind": "message", "text": "expected: <200> but was: <201>"}}
    test_ok = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Тест ждёт 200 вместо 201.\n"
        "ПРИЧИНА: тест — устаревшее ожидание кода ответа.\n"
        "НАБЛЮДЕНИЯ:\n- [S1] «expected: <200> but was: <201>»\n"
        "НЕ ХВАТАЕТ: нет\n"
        "КАК ИСПРАВИТЬ:\n1. Обновить ожидаемый код на 201.\n"
        "КОД: src/OrderTest.java:2 — assertEquals(200, code)\n"
    )
    assert validate_analysis(test_ok, tmp_path, observed=True, sources=test_sources, log_not_found=True) == []

    # Категория «тест» БЕЗ КОД -> по-прежнему требует «лог» в НЕ ХВАТАЕТ.
    test_no_code = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Тест ждёт 200 вместо 201.\n"
        "ПРИЧИНА: тест — устаревшее ожидание кода ответа.\n"
        "НАБЛЮДЕНИЯ:\n- [S1] «expected: <200> but was: <201>»\n"
        "НЕ ХВАТАЕТ: нет\n"
        "КАК ИСПРАВИТЬ:\n1. Обновить ожидаемый код на 201.\n"
    )
    assert LOG_NOT_FOUND_ERROR in validate_analysis(
        test_no_code, tmp_path, observed=True, sources=test_sources, log_not_found=True
    )

    # 2. Категория «окружение» с сетевой ошибкой / DNS / 503 -> принимается без «лог».
    for env_msg in (
        "java.net.ConnectException: Connection refused: auth-service:8080",
        "java.net.UnknownHostException: payments.stand.local",
        "expected: <200> but was: <503>",
    ):
        env_sources = {"S1": {"kind": "message", "text": env_msg}}
        env_ok = parse_analysis(
            "ЧТО СЛОМАЛОСЬ: Сервис недоступен.\n"
            "ПРИЧИНА: окружение — сервис на стенде недоступен.\n"
            f"НАБЛЮДЕНИЯ:\n- [S1] «{env_msg}»\n"
            "НЕ ХВАТАЕТ: нет\n"
            "КАК ИСПРАВИТЬ:\n1. Поднять сервис на стенде.\n"
        )
        assert validate_analysis(
            env_ok, tmp_path, observed=True, sources=env_sources, log_not_found=True
        ) == [], env_msg

    # Категория «окружение» с неоднозначным Read timed out -> по-прежнему требует «лог».
    ambiguous_sources = {"S1": {"kind": "message", "text": "java.net.SocketTimeoutException: Read timed out"}}
    env_ambiguous = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Тест не дождался ответа.\n"
        "ПРИЧИНА: окружение — таймаут.\n"
        "НАБЛЮДЕНИЯ:\n- [S1] «java.net.SocketTimeoutException: Read timed out»\n"
        "НЕ ХВАТАЕТ: нет\n"
        "КАК ИСПРАВИТЬ:\n1. Проверить сеть.\n"
    )
    assert LOG_NOT_FOUND_ERROR in validate_analysis(
        env_ambiguous, tmp_path, observed=True, sources=ambiguous_sources, log_not_found=True
    )

    # 3. Категория «приложение» / «данные» с деталями в теле HTTP-ответа -> принимается.
    http_detail_sources = {
        "S1": {"kind": "message", "text": "expected: <201> but was: <404>"},
        "S2": {"kind": "log", "section": "HTTP", "text": "HTTP статус: 404\nerror: product SKU-1001 not found"},
    }
    data_ok = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Заказ не создан: товара нет.\n"
        "ПРИЧИНА: данные — товар SKU-1001 отсутствует на стенде.\n"
        "НАБЛЮДЕНИЯ:\n- [S2] «product SKU-1001 not found»\n"
        "НЕ ХВАТАЕТ: нет\n"
        "КАК ИСПРАВИТЬ:\n1. Создать товар SKU-1001.\n"
    )
    assert validate_analysis(
        data_ok, tmp_path, observed=True, sources=http_detail_sources, log_not_found=True
    ) == []

    # Голый HTTP статус 500 / строка запроса / корреляция / заголовки без деталей тела ->
    # по-прежнему требуют «лог» в НЕ ХВАТАЕТ.
    for bare_http_line in (
        "error: Internal Server Error",
        "POST https://billing.stand/api/v1/orders -> 500 Internal Server Error",
        "GET /api/v1/orders?page=1 -> 404 Not Found",
        "Корреляция: X-Request-Id=req-123",
        "Content-Type: application/json",
    ):
        bare_http_sources = {
            "S1": {"kind": "message", "text": "expected: <200> but was: <500>"},
            "S2": {"kind": "log", "section": "HTTP", "text": f"HTTP статус: 500\n{bare_http_line}"},
        }
        bare_app = parse_analysis(
            "ЧТО СЛОМАЛОСЬ: Заказ получил 500.\n"
            "ПРИЧИНА: приложение — ошибка сервера.\n"
            f"НАБЛЮДЕНИЯ:\n- [S2] «{bare_http_line}»\n"
            "НЕ ХВАТАЕТ: нет\n"
            "КАК ИСПРАВИТЬ:\n1. Починить сервер.\n"
        )
        assert LOG_NOT_FOUND_ERROR in validate_analysis(
            bare_app, tmp_path, observed=True, sources=bare_http_sources, log_not_found=True
        ), bare_http_line

    # Встроенное тело JSON-ответа с деталями в сообщении -> принимается.
    embedded_sources = {
        "S1": {
            "kind": "message",
            "text": '500 Internal Server Error: {"errorCode": 6, "message": "Account is arrested"}',
        }
    }
    embedded_ok = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Перевод отклонён из-за ареста счёта.\n"
        "ПРИЧИНА: данные — тестовый счёт находится под арестом.\n"
        'НАБЛЮДЕНИЯ:\n- [S1] «{"errorCode": 6, "message": "Account is arrested"}»\n'
        "НЕ ХВАТАЕТ: нет\n"
        "КАК ИСПРАВИТЬ:\n1. Использовать свободный тестовый счёт.\n"
    )
    assert validate_analysis(
        embedded_ok, tmp_path, observed=True, sources=embedded_sources, log_not_found=True
    ) == []

    # 4. Категория «неизвестно» -> всегда требует «лог» в НЕ ХВАТАЕТ.
    unknown = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Тест получил 500.\n"
        "ПРИЧИНА: неизвестно — данных мало.\n"
        "НЕ ХВАТАЕТ: ответа сервиса заказов.\n"
        "КАК ИСПРАВИТЬ:\n1. Собрать данные.\n"
    )
    assert LOG_NOT_FOUND_ERROR in validate_analysis(
        unknown, tmp_path, observed=True, sources=bare_http_sources, log_not_found=True
    )


# ---------------------------------------------------------------------------
# 3. kb.py: normalize_fp, store_fingerprint, default_fingerprint
# ---------------------------------------------------------------------------


def test_normalize_fp_preserves_http_status_and_structured_error_codes() -> None:
    # HTTP-статусы в expected/actual и HTTP-контексте различаются.
    assert normalize_fp("expected: <200> but was: <500>") != normalize_fp("expected: <201> but was: <404>")
    assert normalize_fp("expected: <200> but was: <500>") == "expected: <200> but was: <500>"
    assert normalize_fp("HTTP статус: 401") != normalize_fp("HTTP статус: 403")
    assert normalize_fp("502 Bad Gateway") != normalize_fp("503 Service Unavailable")
    assert normalize_fp("HTTP/1.1 422 Unprocessable Entity") != normalize_fp("HTTP/1.1 400 Bad Request")

    # Структурированные коды ошибок различаются.
    assert normalize_fp("errorCode=6") != normalize_fp("errorCode=12")
    assert normalize_fp('{"errorCode": 12, "orderId": 998877}') == '{"errorCode": 12, "orderId": <#>}'
    assert normalize_fp("code=4013 for user 554433") == "code=4013 for user <#>"
    assert normalize_fp("code=4013") != normalize_fp("code=4014")

    # Round-trip через store_fingerprint сохраняет 4-значный структурированный код.
    stored = store_fingerprint("Response failed: code=4013 for order 998877 at 2026-09-01 10:00:01")
    assert "code=4013" in stored
    assert fingerprint_hits(stored, "Response failed: code=4013 for order 112233 at 2026-10-02 12:34:56")
    assert not fingerprint_hits(stored, "Response failed: code=4014 for order 112233 at 2026-10-02 12:34:56")

    # Волатильные числа (ID, порты, счётчики, таймауты, UUID, даты) по-прежнему нормализуются.
    assert normalize_fp("Order 84736251 timed out after 500 ms on port 8080") == (
        "Order <#> timed out after <#> ms on port <#>"
    )
    assert normalize_fp("expected 200 items, got 500 items") == "expected <#> items, got <#> items"


@pytest.mark.parametrize(
    "symptom_message",
    [
        'org.springframework.web.client.HttpServerErrorException$InternalServerError: 500 on POST "http://orders/api"',
        "httpx.HTTPStatusError: Server error '500 Internal Server Error' for url 'https://api.stand/orders'",
        "java.net.SocketTimeoutException: Read timed out while waiting for response from billing-service",
        "org.springframework.web.client.RestClientException: Error while extracting response for type [OrderDto]",
    ],
)
def test_default_fingerprint_adds_log_line_for_long_client_symptom_exceptions(
    symptom_message: str,
) -> None:
    assert len(symptom_message) >= 40
    log = (
        "--- [файл: service.log] ---\n"
        "[строка 12]\n"
        "2026-10-03 11:10:00 [ERROR] OrderController: request failed\n"
        "org.springframework.web.util.NestedServletException: Request processing failed\n"
        "Caused by: java.sql.SQLTransientConnectionException: HikariPool-1 - Connection is not available\n"
    )
    fp = default_fingerprint(symptom_message, "", log)
    lines = fp.splitlines()
    assert len(lines) == 2
    assert lines[0] == symptom_message
    # Предпочитает Caused by: внешней обёртке ERROR / NestedServletException.
    assert lines[1].startswith("Caused by: java.sql.SQLTransientConnectionException: HikariPool-1")
    assert fingerprint_hits(fp, symptom_message + "\n" + log)


@pytest.mark.parametrize(
    ("log_text", "expected_substr"),
    [
        (
            '{"message":"db pool exhausted","level":"error","service":"orders"}',
            '"message":"db pool exhausted"',
        ),
        (
            "2026-10-03 10:00:00 PANIC worker crashed: nil pointer dereference",
            "PANIC worker crashed: nil pointer dereference",
        ),
        (
            "fail: OrderService[0] failed to persist order entity",
            "fail: OrderService[0] failed to persist order entity",
        ),
        (
            "2026-10-03 10:00:00 [INFO] PayService: response errorCode=6 account arrested",
            "errorCode=6 account arrested",
        ),
        (
            '2026-10-03 10:00:00 [INFO] PayService: {"errorCode": 12, "msg": "limit exceeded"}',
            '"errorCode": 12',
        ),
        (
            '2026-10-03 10:00:00 [INFO] PayService: {"errorCode": "01017", "msg": "invalid credentials"}',
            '"errorCode": "01017"',
        ),
        (
            "2026-10-03 10:00:00 [INFO] PayService: response errorCode=05 card blocked",
            "errorCode=05 card blocked",
        ),
    ],
)
def test_default_fingerprint_recognizes_extended_log_error_formats(
    log_text: str, expected_substr: str
) -> None:
    msg = "expected: <200> but was: <500>"
    fp = default_fingerprint(msg, "", log_text)
    lines = fp.splitlines()
    assert len(lines) == 2, fp
    assert expected_substr in lines[1]
    assert fingerprint_hits(fp, msg + "\n" + log_text)


@pytest.mark.parametrize(
    "benign_log",
    [
        '2026-10-03 10:00:00 [INFO] PayService: {"errorCode": 0, "status": "ok"}',
        '2026-10-03 10:00:00 [INFO] PayService: {"errorCode": "00", "status": "ok"}',
        '2026-10-03 10:00:00 [INFO] PayService: {"errorCode": "OK", "status": "ok"}',
        '2026-10-03 10:00:00 [INFO] PayService: {"errorCode": "NONE"}',
        '2026-10-03 10:00:00 [INFO] PayService: {"errorCode": null}',
        "2026-10-03 10:00:00 [INFO] PayService: response errorCode=null processed",
        "2026-10-03 10:00:00 [INFO] PayService: response errorCode=OK processed",
        "2026-10-03 10:00:00 [INFO] PayService: response errorCode=none processed",
        "2026-10-03 10:00:00 [INFO] PayService: response errorCode=n/a processed",
        "2026-10-03 10:00:00 [INFO] PayService: response errorCode=false processed",
    ],
)
def test_default_fingerprint_ignores_zero_and_benign_sentinel_error_codes_in_info_logs(
    benign_log: str,
) -> None:
    msg = "expected: <200> but was: <500>"
    fp = default_fingerprint(msg, "", benign_log)
    assert fp.splitlines() == [msg]


# ---------------------------------------------------------------------------
# 4. known_issues.py: auto_resolution with empty member logs
# ---------------------------------------------------------------------------


def test_auto_resolution_rejects_empty_log_member_when_cluster_relies_on_service_log() -> None:
    client = 'HttpServerErrorException$InternalServerError: 500 Internal Server Error: "submit failed"'
    pool_log = (
        "--- [файл: app.log] ---\n"
        "2026-10-03 11:10:00 [ERROR] OrderRepository: HikariPool-7 - Connection is not available\n"
    )
    t1 = make_failed_test_summary(
        test_result_id=1, name="withLog", full_name="ru.company.OrderTest.withLog",
        status_message=client, status_trace=client + "\n\tat ru.company.OrderTest.withLog(OrderTest.java:6)\n",
        log_snippet=pool_log,
    )
    t2 = make_failed_test_summary(
        test_result_id=2, name="withoutLog", full_name="ru.company.OrderTest.withoutLog",
        status_message=client, status_trace=client + "\n\tat ru.company.OrderTest.withoutLog(OrderTest.java:12)\n",
        log_snippet=None,
    )
    tests = {1: t1, 2: t2}
    cluster = FailureCluster(
        cluster_id="c1", label="submit failed", signature=ClusterSignature(),
        member_test_ids=[1, 2], member_count=2, representative_test_id=1,
        example_message=client,
    )
    digest = log_errors_digest(cluster_log_errors(cluster, tests))
    assert digest != NO_LOG_ERRORS

    sig = cluster_signature(cluster, tests)
    assert sig is not None
    record = KBRecord(
        id="pool_exhausted_12345678",
        title="Пул БД исчерпан",
        category="service",
        description="Не хватает соединений пула БД.",
        resolution_steps=["Увеличить пул БД"],
        error_example="HikariPool-7 - Connection is not available",
        confirmed_signatures=[sig],
        confirmed_logs=[digest],
    )
    evidence = "\n".join(part for part in cluster_evidence(cluster, tests) if part)
    matches = match_cluster([record], sig, evidence, cluster_tests(cluster, tests))
    sources = {"S1": {"kind": "message", "text": client}}

    # Участник t2 без собственного лога не получает авторазбор молча — кластер отдаётся модели.
    assert auto_resolution(matches, [record], cluster, tests, sources, digest) is None

    # Когда оба участника имеют тот же лог сервиса — авторазбор срабатывает.
    t2_with_log = t2.model_copy(update={"log_snippet": pool_log})
    both_tests = {1: t1, 2: t2_with_log}
    assert auto_resolution(matches, [record], cluster, both_tests, sources, digest) is not None


def test_log_not_found_does_not_fire_on_test_code_typo_and_task_has_no_contradiction(
    tmp_path: Path,
) -> None:
    from alla_skill_lib.cluster_task import build_task_text

    test_file = tmp_path / "src" / "OrderTest.java"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("class OrderTest {\n  void run() {}\n}\n", encoding="utf-8")
    sources = {"S1": {"kind": "message", "text": "AssertionError: expected 200 but was 201"}}

    # Опечатка в номере строки или имени файла в КОД: не должна порождать ложный LOG_NOT_FOUND_ERROR.
    typo_line = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Тест ждёт 200 вместо 201.\n"
        "ПРИЧИНА: тест — устаревшее ожидание в тесте.\n"
        "НАБЛЮДЕНИЯ:\n- [S1] «AssertionError: expected 200 but was 201»\n"
        "НЕ ХВАТАЕТ: нет\n"
        "КАК ИСПРАВИТЬ:\n1. Обновить ожидание в тесте.\n"
        "КОД: src/OrderTest.java:999 — проверка ответа\n"
    )
    errs = validate_analysis(typo_line, tmp_path, observed=True, sources=sources, log_not_found=True)
    assert any("вне файла" in err for err in errs)
    assert LOG_NOT_FOUND_ERROR not in errs

    # А заглушка «КОД: нет» (не путь к файлу) по-прежнему требует лог.
    placeholder = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Тест ждёт 200 вместо 201.\n"
        "ПРИЧИНА: тест — устаревшее ожидание в тесте.\n"
        "НАБЛЮДЕНИЯ:\n- [S1] «AssertionError: expected 200 but was 201»\n"
        "НЕ ХВАТАЕТ: нет\n"
        "КАК ИСПРАВИТЬ:\n1. Обновить ожидание в тесте.\n"
        "КОД: нет\n"
    )
    errs_placeholder = validate_analysis(
        placeholder, tmp_path, observed=True, sources=sources, log_not_found=True
    )
    assert LOG_NOT_FOUND_ERROR in errs_placeholder

    # В задании с log_not_found=True нет противоречия в строке ПРИЧИНА vs НЕ ХВАТАЕТ.
    task = " ".join(
        build_task_text(
            has_symptom=True, has_log=False, low_evidence=False, has_kb=False, log_not_found=True
        ).split()
    )
    assert "при 502/503/504 — и балансировщика): «нет» тут не подходит" not in task
    assert "кроме случаев, когда причина уже доказана" in task


def test_env_exception_requires_observed_502_504_not_expected_or_line_number(tmp_path: Path) -> None:
    """[P2] expected: <503> but was: <200> и OrderTest.java:503 не доказывают недоступность стенда."""
    for bogus_quote in (
        "AssertionError: expected: <503> but was: <200>",
        "Expected status code <503> but was <200>.",
        'Expected: {"statusCode":503} but was {"statusCode":200}',
        'Response: {"errorCode":503}',
        "at ru.company.OrderTest.run(OrderTest.java:503)",
    ):
        sources = {"S1": {"kind": "message", "text": bogus_quote}}
        analysis = parse_analysis(
            "ЧТО СЛОМАЛОСЬ: Тест упал.\n"
            "ПРИЧИНА: окружение — сервис недоступен.\n"
            f"НАБЛЮДЕНИЯ:\n- [S1] «{bogus_quote}»\n"
            "НЕ ХВАТАЕТ: нет\n"
            "КАК ИСПРАВИТЬ:\n1. Проверить стенд.\n"
        )
        assert LOG_NOT_FOUND_ERROR in validate_analysis(
            analysis, tmp_path, observed=True, sources=sources, log_not_found=True
        ), bogus_quote

    for valid_quote in (
        "AssertionError: expected: <200> but was: <503>",
        'Expected: {"statusCode":200} but was {"statusCode":503}',
        'Response: {"statusCode":503}',
        "HTTP/1.1 502 on POST /api/orders",
        "POST /api/orders -> 504",
    ):
        sources = {"S1": {"kind": "message", "text": valid_quote}}
        analysis = parse_analysis(
            "ЧТО СЛОМАЛОСЬ: Сервис не ответил.\n"
            "ПРИЧИНА: окружение — сервис недоступен.\n"
            f"НАБЛЮДЕНИЯ:\n- [S1] «{valid_quote}»\n"
            "НЕ ХВАТАЕТ: нет\n"
            "КАК ИСПРАВИТЬ:\n1. Проверить стенд.\n"
        )
        assert validate_analysis(
            analysis, tmp_path, observed=True, sources=sources, log_not_found=True
        ) == [], valid_quote


def test_embedded_http_body_check_inspects_body_not_assertion_prose(tmp_path: Path) -> None:
    """[P2] Пустое тело ответа в «expected HTTP 200 but was 500; response body: {}» не снимает log_not_found."""
    for empty_body_quote in (
        "expected HTTP 200 but was 500; response body: {}",
        "response body: {}; expected object",
        '{"error":null,"errorMessage":null}',
        'AssertionError: expected 200 but was 500; {"error": ""}',
        'AssertionError: expected 200 but was 500; {"message": null}',
        'AssertionError: expected 200 but was 500; {"errorCode": 0}',
        'response body: {"statusCode": 500, "error": "Internal Server Error"}',
        "response body: <faultstring></faultstring>",
    ):
        sources = {"S1": {"kind": "message", "text": empty_body_quote}}
        analysis = parse_analysis(
            "ЧТО СЛОМАЛОСЬ: Запрос вернул 500.\n"
            "ПРИЧИНА: приложение — внутренняя ошибка сервиса.\n"
            f"НАБЛЮДЕНИЯ:\n- [S1] «{empty_body_quote}»\n"
            "НЕ ХВАТАЕТ: нет\n"
            "КАК ИСПРАВИТЬ:\n1. Починить сервис.\n"
        )
        assert LOG_NOT_FOUND_ERROR in validate_analysis(
            analysis, tmp_path, observed=True, sources=sources, log_not_found=True
        ), empty_body_quote

    for rich_body_quote in (
        'expected HTTP 200 but was 500; response body: {"fault":"Order rejected"}',
        'response body: {"error":"","violations":["stock unavailable"]}',
        'AssertionError: expected 200 but was 500; {"error":"","violations":["stock unavailable"]}',
        'AssertionError: 500 {"errorMessage":"stock unavailable',
        'AssertionError: 500 {"errorCode":10042}',
        "SOAP fault: <faultstring><![CDATA[stock unavailable]]></faultstring>",
    ):
        sources = {"S1": {"kind": "message", "text": rich_body_quote}}
        analysis = parse_analysis(
            "ЧТО СЛОМАЛОСЬ: Запрос вернул ошибку сервиса.\n"
            "ПРИЧИНА: приложение — внутренняя ошибка сервиса.\n"
            f"НАБЛЮДЕНИЯ:\n- [S1] «{rich_body_quote}»\n"
            "НЕ ХВАТАЕТ: нет\n"
            "КАК ИСПРАВИТЬ:\n1. Починить сервис.\n"
        )
        assert validate_analysis(
            analysis, tmp_path, observed=True, sources=sources, log_not_found=True
        ) == [], rich_body_quote


def test_fingerprint_hits_enforces_numeric_boundary_for_error_codes() -> None:
    """[P2] payment errorCode=6 не должен совпадать с payment errorCode=60."""
    assert fingerprint_hits("payment errorCode=6", "payment errorCode=6 declined") is True
    assert fingerprint_hits("payment errorCode=6", "payment errorCode=6") is True
    assert fingerprint_hits("payment errorCode=6", "payment errorCode=60") is False
    assert fingerprint_hits("payment errorCode=6", "payment errorCode=60 declined") is False
    assert fingerprint_hits("500 Internal Server Error", "1500 Internal Server Error") is False

