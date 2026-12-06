"""Несколько примеров в задании: блоки данных, общие id, лимиты и «СОГЛАСОВАННОСТЬ»."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from skill_fixtures import project_fixture  # noqa: F401
from test_skill_flow import _next, _prepare

from alla_core.config import Settings
from alla_core.exceptions import ConfigurationError
from alla_core.models.clustering import ClusterExample, ClusterSignature, FailureCluster
from alla_core.models.testops import FailedTestSummary
from alla_core.services.prompt_builder_service import (
    PromptExample,
    build_cluster_analysis_prompt,
    build_cluster_examples_prompt,
    example_shares,
)
from alla_skill_lib.analysis_format import parse_analysis, validate_analysis
from alla_skill_lib.cluster_task import (
    build_cluster_task_with_sources,
    build_task_text,
    short_trace,
)
from eval.cassette import replay
from eval.corpus import LaunchBuilder
from eval.corpus_dev import same_assertion_two_npes

HEAD = ("ЧТО СЛОМАЛОСЬ: Тесты получили 500.\nПРИЧИНА: приложение — сервис падает.\n"
        "НАБЛЮДЕНИЯ:\n- [S2] «HikariPool-1 - Connection is not available»\n"
        "- [S1] «expected: <200> but was: <500>»\n")
TAIL = "КАК ИСПРАВИТЬ:\n1. Починить сервис.\n"
SOURCES = {"S1": {"kind": "message", "text": "expected: <200> but was: <500>"},
           "S2": {"kind": "log", "section": "лог",
                  "text": "ERROR HikariPool-1 - Connection is not available"}}


def _errors(consistency: str, examples: int = 2) -> list[str]:
    text = HEAD + consistency + TAIL
    return validate_analysis(parse_analysis(text), Path("."), observed=True, sources=SOURCES,
                             examples=examples)


@pytest.mark.parametrize(("line", "kind"), [
    ("СОГЛАСОВАННОСТЬ: одна причина\n", "same"),
    ("СОГЛАСОВАННОСТЬ: разные проблемы — оба теста видят expected: <200> but was: <500>, "
     "но у первого пул БД, у второго NPE\n", "different"),
    ("СОГЛАСОВАННОСТЬ: одна причина — в обоих логах code=<NUM> не важен, ошибка одна\n", "same"),
    ("СОГЛАСОВАННОСТЬ: разные проблемы — у первого expected: <Подтверждено> but was: <Ошибка>, "
     "у второго пул БД\n", "different"),
    ("СОГЛАСОВАННОСТЬ: разные проблемы — у одного теста пул БД, у другого NPE\n", "different"),
    ("**Согласованность:** недостаточно данных — у второго примера нет лога\n", "insufficient"),
])
def test_consistency_values(line: str, kind: str) -> None:
    from alla_skill_lib.analysis_format import TEMPLATE_PLACEHOLDERS

    assert "<чем отличаются примеры>" in TEMPLATE_PLACEHOLDERS
    assert _errors(line) == []
    assert parse_analysis(HEAD + line + TAIL).consistency_kind == kind


@pytest.mark.parametrize(("line", "message"), [
    ("", "добавь «СОГЛАСОВАННОСТЬ:»"),
    ("СОГЛАСОВАННОСТЬ: вроде одинаково\n", "выбери ровно один вариант"),
    ("СОГЛАСОВАННОСТЬ: разные проблемы\n", "назови, чем отличаются примеры"),
])
def test_consistency_errors(line: str, message: str) -> None:
    assert any(message in error for error in _errors(line))


def test_consistency_is_needed_only_with_several_examples() -> None:
    assert _errors("", examples=1) == []
    written_by_code = validate_analysis(parse_analysis(HEAD + TAIL), Path("."), examples=3)
    assert written_by_code == []  # разбор auto-кластера: без наблюдений и согласованности


def test_task_asks_for_consistency_only_with_several_examples() -> None:
    single = build_task_text(has_symptom=True, has_log=True, low_evidence=False, has_kb=False)
    several = build_task_text(has_symptom=True, has_log=True, low_evidence=False, has_kb=False,
                              examples=2)
    assert "СОГЛАСОВАННОСТЬ" not in single
    line = "СОГЛАСОВАННОСТЬ: одна причина | разные проблемы — <чем отличаются примеры> | " \
           "недостаточно данных"
    assert line in several.splitlines()
    text = " ".join(several.split())
    for phrase in ("сравни их", "назови причину каждого примера",
                   "Наблюдения — из любого примера, с id его куска"):
        assert phrase in text


def _merged_two_errors_fixture():
    """Две разные ошибки сервиса с общим специфичным классом исключения (удерживаются в 1 кластере)."""
    fixture = same_assertion_two_npes().fixture
    fixture.contents = {
        att_id: raw.replace(b"java.lang.NullPointerException", b"ru.company.OrderProcessingException")
        for att_id, raw in fixture.contents.items()
    }
    return fixture


def test_merged_cluster_shows_both_server_errors_and_needs_consistency(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = _merged_two_errors_fixture()
    with replay(fixture):
        run_dir, run, _ = _prepare(project, capsys, launch_id=fixture.launch["id"])
    entry, = run["clusters"]
    assert entry["example_blocks"] == 2
    assert [example["role"] for example in entry["examples"]] == ["typical", "different"]
    task = (run_dir / "clusters" / "01.md").read_text(encoding="utf-8")
    assert "Примеров в данных: 2 (типичный, наиболее отличающийся)" in task
    # E08: сводка писала «логи остальных тестов не сохранились» — они просто не в задании.
    assert "Данные остальных тестов группы в задание не вошли (в TestOps они есть)" in task
    assert "### Пример 1 — типичный · тест " in task and "### Пример 2 — наиболее отличающийся" in task
    assert 'Cannot invoke "Discount.percent()"' in task and '"Customer.id()"' in task
    assert "Сообщение об ошибке — такое же, как в примере 1." in task
    sources = json.loads((run_dir / "evidence" / "01.sources.json").read_text("utf-8"))
    tests = {record["test_result_id"] for record in sources.values()}
    assert tests == {example["test_result_id"] for example in entry["examples"]}
    # В долю примера (1000 символов) помещаются и кадр теста, и кадры JUnit.
    traces = [record["text"] for record in sources.values() if record["kind"] == "trace"]
    assert traces and all("ru.company.orders.OrderApiTest." in text for text in traces)
    assert all("org.junit" in text for text in traces)

    log_ids = [key for key, record in sources.items() if record["kind"] == "log"]
    quotes = [sources[key]["text"].splitlines()[1][:60] for key in log_ids]
    base = (
        "ЧТО СЛОМАЛОСЬ: Тесты создания заказа получили 500 вместо 200.\n"
        "ПРИЧИНА: приложение — сервис заказов падает.\nНАБЛЮДЕНИЯ:\n"
        + "".join(f"- [{key}] «{quote}»\n" for key, quote in zip(log_ids, quotes))
        + "НЕ ХВАТАЕТ: нет\n{consistency}КАК ИСПРАВИТЬ:\n1. Починить сервис заказов.\n"
    )
    analysis = run_dir / "analyses" / "01.md"
    analysis.write_text(base.format(consistency=""), encoding="utf-8")
    out = _next(run_dir, capsys)
    assert out.startswith("STATUS: fix") and "добавь «СОГЛАСОВАННОСТЬ:»" in out
    assert "СОГЛАСОВАННОСТЬ ✗" in out
    analysis.write_text(base.format(
        consistency="СОГЛАСОВАННОСТЬ: разные проблемы — у одного теста NPE клиента, у другого NPE скидки.\n"),
        encoding="utf-8")
    assert _next(run_dir, capsys).startswith("STATUS: summary")


@pytest.mark.parametrize(("trace", "expected"), [
    ("java.lang.AssertionError: expected: <200> but was: <500>\n"
     "\tat org.junit.Assert.fail(Assert.java:89)\n"
     "\tat ru.company.orders.OrderApiTest.createOrder(OrderApiTest.java:40)\n"
     "Caused by: java.io.IOException: closed\n"
     "\tat java.base/java.io.FileInputStream.read(FileInputStream.java:10)\n",
     "java.lang.AssertionError: expected: <200> but was: <500>\n"
     "\tat ru.company.orders.OrderApiTest.createOrder(OrderApiTest.java:40)\n"
     "Caused by: java.io.IOException: closed"),
    ('Traceback (most recent call last):\n  File "/ci/tests/test_orders.py", line 12, in test_x\n'
     '  File "/usr/lib/python3.11/site-packages/requests/api.py", line 5, in get\n'
     "AssertionError: 500 != 200\n",
     'Traceback (most recent call last):\n\tFile "/ci/tests/test_orders.py", line 12, in test_x\n'
     "AssertionError: 500 != 200"),
    # AssertJ: expected/actual — на строках после исключения, до кадров (ревью Codex).
    ("org.opentest4j.AssertionFailedError: \nexpected: 300.00\n but was: 0.00\n"
     "\tat org.assertj.core.api.Assertions.assertThat(Assertions.java:10)\n"
     "\tat ru.company.cart.CartTest.cartTotal(CartTest.java:33)\n",
     "org.opentest4j.AssertionFailedError:\nexpected: 300.00\n but was: 0.00\n"
     "\tat ru.company.cart.CartTest.cartTotal(CartTest.java:33)"),
    ('Traceback (most recent call last):\n  File "/ci/tests/test_cart.py", line 3, in test_total\n'
     "    assert total == 300\nAssertionError: assert 0 == 300\n +  where 0 = total()\n",
     'Traceback (most recent call last):\n\tFile "/ci/tests/test_cart.py", line 3, in test_total\n'
     "AssertionError: assert 0 == 300\n +  where 0 = total()"),
    ("", None),
])
def test_short_trace_keeps_the_exception_and_project_frames(trace: str, expected: str | None) -> None:
    assert short_trace(trace) == expected


@pytest.mark.parametrize("trace", [
    # Python: сообщение после кадров — обрезка до доли не должна его отрезать (ревью Codex).
    "Traceback (most recent call last):\n" + "".join(
        f'  File "/ci/tests/cart/test_cart_{n}.py", line {n}, in step_{n}\n    helper_{n}()\n'
        for n in range(1, 30)) + "AssertionError: Cart total expected 300.00 but was 0.00\n",
    # Java: многострочное сообщение AssertJ перед кадрами.
    "org.opentest4j.AssertionFailedError: \nexpected: 300.00\n but was: 0.00\n" + "".join(
        f"\tat ru.company.cart.CartSteps.step{n}(CartSteps.java:{n})\n" for n in range(1, 30)),
])
def test_example_trace_keeps_the_message_within_its_share(trace: str) -> None:
    tests = {i: FailedTestSummary(test_result_id=i, name=f"t{i}", status="failed",
                                  status_trace=trace if i == 2 else f"java.lang.AssertionError: {i}")
             for i in (1, 2)}
    cluster = FailureCluster(
        cluster_id="c", label="x", signature=ClusterSignature(), member_test_ids=[1, 2],
        member_count=2, representative_test_id=1,
        examples=[ClusterExample(role="typical", test_result_id=1),
                  ClusterExample(role="different", test_result_id=2)])
    settings = Settings()
    task = build_cluster_task_with_sources(
        cluster=cluster, position=1, total=1, launch_id=1, answer_path="/a.md",
        next_command="next", tests_by_id=tests, log_snippet=None, full_trace=None, frames=[],
        hints=[], settings=settings)
    shown, = [source.text for source in task.sources
              if source.kind == "trace" and source.test_result_id == 2]
    assert len(shown) <= settings.llm_prompt_trace_max_chars // 2
    assert "but was: 0.00" in shown or "but was 0.00" in shown
    assert "step1(" in shown or "step_1" in shown  # первый кадр проекта влез рядом


def test_words_of_another_option_are_named_in_the_error() -> None:
    # В пояснении после «—» слова других вариантов допустимы (это свободный текст).
    assert _errors("СОГЛАСОВАННОСТЬ: разные проблемы — у createOrder одна причина (пул БД), "
                   "у createPromoOrder другая\n") == []
    # Перечисление вариантов в начале строки до «—» по-прежнему отклоняется.
    errors = _errors("СОГЛАСОВАННОСТЬ: одна причина | разные проблемы — у createOrder пул БД\n")
    assert any("«одна причина» и «разные проблемы»" in error for error in errors), errors


@pytest.mark.parametrize(("line", "expected"), [
    ("СОГЛАСОВАННОСТЬ: «разные проблемы» — первый по 500, второй по таймауту.",
     "первый по 500, второй по таймауту."),
    ("СОГЛАСОВАННОСТЬ: *разные проблемы* — «первый» по 500, второй по таймауту.",
     "«первый» по 500, второй по таймауту."),
    ("СОГЛАСОВАННОСТЬ:\n**разные проблемы** — \"OrderService\" и \"PayService\"",
     '"OrderService" и "PayService"'),
])
def test_consistency_detail_strips_leading_markup_without_mangling(line: str, expected: str) -> None:
    analysis = parse_analysis(
        f"ЧТО СЛОМАЛОСЬ: Упало.\nПРИЧИНА: неизвестно — непонятно.\nНЕ ХВАТАЕТ: логов.\n"
        f"{line}\nКАК ИСПРАВИТЬ:\n1. Проверить.\n"
    )
    assert analysis.consistency_kind == "different"
    assert analysis.consistency_detail == expected


@pytest.mark.parametrize(("members", "rest_shown"), [(2, False), (3, True)])
def test_rest_of_the_group_is_mentioned_only_when_it_exists(members: int, rest_shown: bool) -> None:
    tests = {i: FailedTestSummary(test_result_id=i, name=f"t{i}", status="failed",
                                  status_message=f"expected: <200> but was: <50{i}>")
             for i in range(1, members + 1)}
    cluster = FailureCluster(
        cluster_id="c", label="x", signature=ClusterSignature(),
        member_test_ids=list(tests), member_count=members, representative_test_id=1,
        example_message=tests[1].status_message,
        examples=[ClusterExample(role="typical", test_result_id=1),
                  ClusterExample(role="different", test_result_id=2)])
    task = build_cluster_task_with_sources(
        cluster=cluster, position=1, total=1, launch_id=1, answer_path="/a.md",
        next_command="next", tests_by_id=tests, log_snippet=None, full_trace=None, frames=[],
        hints=[], settings=Settings()).text
    assert "Примеров в данных: 2" in task
    assert ("Данные остальных тестов группы в задание не вошли" in task) is rest_shown


def _big_test(test_id: int, error: str) -> FailedTestSummary:
    noise = "\n\n".join(f"[строка {n}]\n2026-10-03 10:00:00 [ERROR] {error} {n} " + "x" * 300
                        for n in range(1, 120))
    return FailedTestSummary(
        test_result_id=test_id, name=f"test{test_id}", status="failed",
        status_message=f"expected: <200> but was: <500> {error} " + "m" * 3000,
        status_trace=f"java.lang.AssertionError: {error}\n" + "\tat a.B.c(B.java:1)\n" * 200,
        failed_step_path="step", log_snippet="--- [файл: app.log] ---\n" + noise)


def test_three_big_examples_share_trace_and_log_budgets_but_keep_full_messages() -> None:
    tests = {i: _big_test(i, error) for i, error in
             ((1, "PoolTimeout"), (2, "NullPointer"), (3, "Deadlock"))}
    roles = ["typical", "different", "informative"]
    settings = Settings()
    common = dict(position=1, total=1, launch_id=1, answer_path="/a.md", next_command="next",
                  tests_by_id=tests, full_trace=tests[1].status_trace, frames=[], hints=[],
                  settings=settings)

    def cluster(count: int) -> FailureCluster:
        return FailureCluster(
            cluster_id="c", label="x", signature=ClusterSignature(), member_test_ids=[1, 2, 3],
            member_count=3, representative_test_id=1,
            example_message=tests[1].status_message, example_step_path="step",
            examples=[ClusterExample(role=role, test_result_id=i)
                      for i, role in zip(range(1, count + 1), roles)])

    one = build_cluster_task_with_sources(cluster=cluster(1), log_snippet=tests[1].log_snippet,
                                          **common)
    three = build_cluster_task_with_sources(cluster=cluster(3), log_snippet=tests[1].log_snippet,
                                            **common)
    assert three.blocks == 3 and one.blocks == 1
    assert settings.llm_prompt_trace_max_chars == 2000
    for test_id, test in tests.items():
        sources = [source for source in three.sources if source.test_result_id == test_id]
        assert [source.text for source in sources if source.kind == "message"] == [test.status_message]
        share = example_shares(3, test_id)
        trace, = [source.text for source in sources if source.kind == "trace"]
        trace_chars = len(trace.removesuffix("...[обрезано]"))
        assert 0 < trace_chars <= settings.llm_prompt_trace_max_chars * share
        log_chars = sum(len(source.text) for source in sources if source.kind == "log")
        assert 0 < log_chars <= settings.llm_prompt_log_max_chars * share


def test_prompt_builders_keep_full_message_with_none_limit() -> None:
    message = "expected: <200> but was: <500>\n" + "Строка ответа сервиса\n" * 250 + "Конец ответа"
    cluster = FailureCluster(
        cluster_id="c", label="x", signature=ClusterSignature(), member_test_ids=[1],
        member_count=1, representative_test_id=1, example_message=message)
    example = PromptExample(
        role="typical", test_result_id=1, test_name="createOrder", step=None,
        message=message, trace=None, log=None)

    analysis_prompt = build_cluster_analysis_prompt(cluster, message_max_chars=None)
    examples_prompt = build_cluster_examples_prompt(cluster, [example], message_max_chars=None)

    assert message in analysis_prompt.user_prompt
    assert message in examples_prompt.user_prompt


def test_prompt_message_limit_rejects_negative_value() -> None:
    with pytest.raises(ConfigurationError, match="ALLURE_LLM_PROMPT_MESSAGE_MAX_CHARS"):
        Settings.load(environ={"ALLURE_LLM_PROMPT_MESSAGE_MAX_CHARS": "-1"}, require_testops=False)


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize("message_limit", [None, 0, 500])
def test_prepare_preserves_long_messages_and_limits_them_only_when_configured(
    project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    count: int, message_limit: int | None,
) -> None:
    if message_limit is None:
        monkeypatch.delenv("ALLURE_LLM_PROMPT_MESSAGE_MAX_CHARS", raising=False)
    else:
        monkeypatch.setenv("ALLURE_LLM_PROMPT_MESSAGE_MAX_CHARS", str(message_limit))
    builder = LaunchBuilder(5113, "Long status details")
    messages = {}
    for number in range(1, count + 1):
        quote = f"Последний элемент ответа: пример {number}"
        message = "expected: <200> but was: <500>\n" + "Строка ответа сервиса\n" * 250 + quote
        result_id = builder.add_failure(
            "orders-500", cause="unexpected-status", name=f"createOrder{number}",
            message=message, step="Отправить заказ")
        messages[result_id] = (message, quote)
    fixture = builder.build("long_status_details").fixture
    with replay(fixture):
        run_dir, run, _ = _prepare(project, capsys, launch_id=fixture.launch["id"])
    entry, = run["clusters"]
    assert entry["example_blocks"] == count
    file_id = entry["file_id"]
    task = (run_dir / "clusters" / f"{file_id}.md").read_text(encoding="utf-8")
    sources = json.loads((run_dir / "evidence" / f"{file_id}.sources.json").read_text("utf-8"))
    message_sources = {key: source for key, source in sources.items() if source["kind"] == "message"}
    assert {source["test_result_id"] for source in message_sources.values()} == messages.keys()
    observations = []
    for source_id, source in message_sources.items():
        message, quote = messages[source["test_result_id"]]
        if not message_limit:
            expected = message
        else:
            budget = message_limit // count
            expected = message[:budget] + "...[обрезано]"
            assert quote not in task
            quote = message.splitlines()[0]
        assert source["text"] == expected
        assert f"--- [{source_id} · сообщение об ошибке] ---\n{expected}\n" in task
        observations.append(f"- [{source_id}] «{quote}»\n")

    analysis = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Заказ не создан.\nПРИЧИНА: тест — неверно задан ожидаемый статус.\n"
        "НАБЛЮДЕНИЯ:\n" + "".join(observations)
        + ("СОГЛАСОВАННОСТЬ: одна причина\n" if count > 1 else "") + TAIL)
    assert validate_analysis(analysis, project, observed=True, sources=sources, examples=count) == []


def _mixed_run(project: Path, capsys: pytest.CaptureFixture[str], consistency: str,
               category: str = "тест") -> tuple[Path, str]:
    fixture = _merged_two_errors_fixture()
    with replay(fixture):
        run_dir, _run, _ = _prepare(project, capsys, launch_id=fixture.launch["id"])
    sources = json.loads((run_dir / "evidence" / "01.sources.json").read_text("utf-8"))
    log_id = next(key for key, record in sources.items() if record["kind"] == "log")
    quote = sources[log_id]["text"].splitlines()[1][:60]
    (run_dir / "analyses" / "01.md").write_text(
        "ЧТО СЛОМАЛОСЬ: Тесты создания заказа получили 500 вместо 200.\n"
        f"ПРИЧИНА: {category} — тест ждёт 200 при сбое сервиса.\n"
        f"НАБЛЮДЕНИЯ:\n- [{log_id}] «{quote}»\nНЕ ХВАТАЕТ: нет\n"
        f"СОГЛАСОВАННОСТЬ: {consistency}\n"
        "КАК ИСПРАВИТЬ:\n1. Разобрать падения по отдельности.\n"
        "КОД: src/test/java/ru/company/orders/OrderTest.java:6 — assertEquals(200, …)\n",
        encoding="utf-8")
    return run_dir, _next(run_dir, capsys)


def test_mixed_group_is_flagged_and_gets_no_common_fix(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    detail = "у одного теста нет клиента в OrderService, у другого NPE в DiscountService"
    run_dir, out = _mixed_run(project, capsys, f"разные проблемы — {detail}")
    # Категория «тест» с КОД, но правку для неоднородной группы не предлагают.
    assert out.startswith("STATUS: summary"), out
    summary_task = (run_dir / "summary_task.md").read_text(encoding="utf-8")
    assert f"СОГЛАСОВАННОСТЬ: разные проблемы — {detail}" in summary_task
    (run_dir / "summary.md").write_text("Итог.", encoding="utf-8")
    out = _next(run_dir, capsys)
    assert out.startswith("STATUS: done") and "apply 1" not in out
    brief = out.split("===ОТЧЁТ===\n", 1)[1].split("\n===КОНЕЦ===", 1)[0]
    assert "### 🔴 Требуют вашего внимания (1)" in brief
    assert "в группе, похоже, несколько проблем" in brief
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert f"- В группе, похоже, несколько проблем: {detail}" in report
    assert f"- **В группе, похоже, несколько проблем:** {detail}" in report


def test_unchecked_group_is_marked_and_one_cause_keeps_the_usual_flow(
    project: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    run_dir, out = _mixed_run(project, capsys, "недостаточно данных — у второго примера нет "
                                               "кода ответа", category="приложение")
    assert out.startswith("STATUS: summary")
    (run_dir / "summary.md").write_text("Итог.", encoding="utf-8")
    _next(run_dir, capsys)
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "- Однородность группы не проверена: недостаточно данных, чтобы сравнить примеры" in report

    _run_dir, out = _mixed_run(project, capsys, "одна причина")
    assert out.startswith("STATUS: propose")  # обычная группа «тест» с КОД — правку предлагают


@pytest.mark.parametrize("line", [
    "СОГЛАСОВАННОСТЬ: одна причина | разные проблемы — <чем отличаются примеры> | "
    "недостаточно данных\n",
    "СОГЛАСОВАННОСТЬ: одна причина или разные проблемы\n",
    "СОГЛАСОВАННОСТЬ: одна причина, хотя возможно разные проблемы\n",
    "СОГЛАСОВАННОСТЬ: разные проблемы — <чем отличаются примеры>\n",
])
def test_ambiguous_consistency_is_rejected(line: str) -> None:
    assert parse_analysis(HEAD + line + TAIL).consistency_kind is None
    assert any("выбери ровно один вариант" in error for error in _errors(line))


def test_copied_template_does_not_unlock_a_common_fix(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    template = ("одна причина | разные проблемы — <чем отличаются примеры> | "
                "недостаточно данных")
    _run_dir, out = _mixed_run(project, capsys, template)
    assert out.startswith("STATUS: fix") and "выбери ровно один вариант" in out


def test_headers_of_many_short_errors_with_long_names_stay_within_the_budget() -> None:
    long_name = "createOrder[" + ", ".join(f"param{i}=value-{i}" for i in range(60)) + "]"
    assert len(long_name) > 1000
    tests = {}
    for test_id, error in ((1, "PoolTimeout"), (2, "NullPointer"), (3, "Deadlock")):
        log = "\n\n".join(f"[строка {n}]\n2026-10-03 10:00:00 [ERROR] {error} {n}"
                          for n in range(1, 501))
        tests[test_id] = FailedTestSummary(
            test_result_id=test_id, name=f"{long_name}-{test_id}", status="failed",
            status_message=f"expected: <200> but was: <500> {error}", failed_step_path="step",
            log_snippet=f"--- [файл: {long_name}.log] ---\n{log}")
    settings = Settings()

    def task(count: int) -> str:
        cluster = FailureCluster(
            cluster_id="c", label="x", signature=ClusterSignature(), member_test_ids=[1, 2, 3],
            member_count=3, representative_test_id=1, example_message=tests[1].status_message,
            examples=[ClusterExample(role=role, test_result_id=i) for i, role in
                      zip(range(1, count + 1), ("typical", "different", "informative"))])
        return build_cluster_task_with_sources(
            cluster=cluster, position=1, total=1, launch_id=1, answer_path="/a.md",
            next_command="next", tests_by_id=tests, log_snippet=tests[1].log_snippet,
            full_trace=None, frames=[], hints=[], settings=settings).text

    one, three = task(1), task(3)
    data = three.split("## Данные", 1)[1].split("--- Тесты кластера", 1)[0]
    # Лог с заголовками кусков — в пределах лимита лога (плюс сообщения и шапки примеров).
    limits = settings.llm_prompt_log_max_chars + sum(len(test.status_message or "")
                                                    for test in tests.values())
    assert len(data) <= limits + 3 * 200, len(data)
    assert len(three) <= len(one) + 2500, (len(one), len(three))
    assert long_name not in data.split("### Пример 1", 1)[1]  # длинное имя не повторяется
