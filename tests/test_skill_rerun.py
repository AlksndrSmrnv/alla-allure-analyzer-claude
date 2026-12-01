"""Перезапуск тестов локально (``rerun``): план, Maven фоновым заданием, ход и итог.

Maven — фейковый ``mvn`` в PATH (``skill_fake_maven``): он пишет отчёты surefire так же,
как настоящий (``TEST-<класс>-<суффикс>.xml``, ``classname`` с суффиксом в скобках).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from skill_fixtures import configure_extension
import skill_fake_maven
from skill_fake_testops import FakeTestOps, default_launch, flaky_launch
from skill_fixtures import (  # noqa: F401
    multimodule_project_fixture,
    nested_project_fixture,
    project_fixture,
    testops_fixture,
)
from test_skill_flow import MARKDOWN_ANALYSIS, _finish, _prepare, _run

from alla_skill_lib import flaky, rerun
from alla_skill_lib import workspace as ws
from alla_skill_lib.rerun import (
    JobFiles,
    PlannedTest,
    method_result,
    read_reports,
    same_error,
    surefire_filter,
    worker_env,
)
from alla_skill_lib import rerun_worker
from alla_skill_lib.rerun_worker import execute

ORDER = "ru.company.orders.OrderTest"
FAILED_500 = "failed:expected: <200> but was: <500>"
UNKNOWN_500 = (
    "ЧТО СЛОМАЛОСЬ: Тест получил ответ 500 вместо 200.\n\n"
    "ПРИЧИНА: неизвестно — по коду ответа причину не видно.\n\n"
    "НАБЛЮДЕНИЯ:\n- [S1] «expected: <200> but was: <500>»\n"
    "НЕ ХВАТАЕТ: лога сервиса заказов за время теста.\n\n"
    "КАК ИСПРАВИТЬ:\n1. Посмотреть лог сервиса заказов за время теста.\n"
)


@pytest.fixture(autouse=True)
def fake_maven_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install fake Maven as a PATH executable, with environment restored after each test."""
    original = skill_fake_maven.install

    def install(folder: Path, *args: Any, **kwargs: Any) -> Path:
        result = original(folder, *args, **kwargs)
        monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ.get("PATH", ""))
        return result

    monkeypatch.setattr(skill_fake_maven, "install", install)


@pytest.fixture(name="flaky_testops")
def flaky_testops_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeTestOps:
    """Прогон 777, где у createOrder повтор упал иначе, а у updateOrder — прошёл."""
    fake = FakeTestOps(flaky_launch(777))
    fake.install(monkeypatch)
    return fake


def _problem_of(run: dict[str, Any], test_id: int) -> str:
    cluster = next(item for item in run["clustering"]["clusters"]
                   if test_id in item["member_test_ids"])
    entry = next(item for item in run["clusters"] if item["cluster_id"] == cluster["cluster_id"])
    return str(int(entry["file_id"]))


def _rerun(run_dir: Path, capsys: pytest.CaptureFixture[str], *args: str) -> str:
    _code, out = _run(["rerun", *args, "--run", str(run_dir)], capsys)
    return out


def _plan_hash(out: str) -> str:
    return out.split("--plan ", 1)[1].split()[0]


def _wait_done(run_dir: Path, capsys: pytest.CaptureFixture[str]) -> str:
    for _ in range(40):
        out = _rerun(run_dir, capsys, "--wait")
        if not out.startswith("STATUS: running"):
            return out
    raise AssertionError(out)


def _start(run_dir: Path, capsys: pytest.CaptureFixture[str], number: str) -> str:
    plan = _rerun(run_dir, capsys, number)
    assert plan.startswith("STATUS: rerun"), plan
    return _rerun(run_dir, capsys, number, "--yes", "--plan", _plan_hash(plan))


def test_plan_names_the_tests_the_maven_command_and_the_confirmed_launch(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {})
    run_dir, run, _ = _prepare(nested_project, capsys)
    order = _problem_of(run, 101)

    out = _rerun(run_dir, capsys, order)

    assert out.startswith("STATUS: rerun\n"), out
    assert f"Проблема {order}: {ORDER}.createOrder (модуль autotests)" in out
    assert f"Проблема {order}: {ORDER}.updateOrder" in out
    assert f"-Dtest={ORDER}#createOrder+updateOrder" in out
    assert "-DskipTests=false -Dmaven.test.skip=false" in out
    assert "до 3 раз" in out and "Только после явного «да»" in out
    assert f"rerun {order} --run {run_dir} --yes --plan {_plan_hash(out)}" in out
    assert not (run_dir / "rerun").exists()  # без --yes ничего не запущено


def test_rerun_until_the_first_pass_tells_flaky_from_reproduced(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    autotests = nested_project / "autotests"
    skill_fake_maven.install(autotests, {
        f"{ORDER}#createOrder": [FAILED_500, "passed"],
        f"{ORDER}#updateOrder": [FAILED_500],
    })
    run_dir, run, _ = _prepare(nested_project, capsys)
    order = _problem_of(run, 101)

    out = _start(run_dir, capsys, order)
    if out.startswith("STATUS: running"):
        out = _wait_done(run_dir, capsys)

    assert out.startswith("STATUS: rerun_done\n"), out
    body = out.split("===ПЕРЕЗАПУСК===", 1)[1].split("===КОНЕЦ===", 1)[0]
    assert "Нестабильные — упали в CI, а при перезапуске прошли (1):" in body
    assert f"Проблема {order}: {ORDER}.createOrder — прошёл на запуске 2 из 3" in body
    assert f"Проблема {order}: {ORDER}.updateOrder — упал 3 из 3" in body
    assert skill_fake_maven.runs(autotests) == {
        f"{ORDER}#createOrder": 2, f"{ORDER}#updateOrder": 3}
    files = JobFiles(run_dir / "rerun")
    assert sorted(files.logs.iterdir()) == [files.maven_log(k, "autotests") for k in (1, 2, 3)]
    result = json.loads((run_dir / "rerun" / "result.json").read_text(encoding="utf-8"))
    assert [item["outcome"] for item in result["tests"]] == ["passed", "reproduced"]


def test_other_local_error_is_not_retried_and_build_failure_is_reported(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    autotests = nested_project / "autotests"
    skill_fake_maven.install(autotests, {
        f"{ORDER}#createOrder": ["failed:Connection refused: localhost:8080"],
        f"{ORDER}#updateOrder": ["skipped"],
    })
    run_dir, run, _ = _prepare(nested_project, capsys)
    order = _problem_of(run, 101)

    out = _wait_done(run_dir, capsys) if (out := _start(run_dir, capsys, order)).startswith(
        "STATUS: running") else out

    assert "Падают локально с другой ошибкой — о нестабильности не говорят (1):" in out
    assert "createOrder — «Connection refused: localhost:8080»" in out
    assert "updateOrder — пропущен (skipped)" in out
    assert skill_fake_maven.runs(autotests) == {f"{ORDER}#createOrder": 1, f"{ORDER}#updateOrder": 1}

    skill_fake_maven.install(autotests, {}, exit_code=1)
    out = _start(run_dir, capsys, order)
    out = _wait_done(run_dir, capsys) if out.startswith("STATUS: running") else out
    assert "Не запустились (2):" in out
    assert "createOrder — сборка не прошла: COMPILATION ERROR :" in out


def test_module_missing_from_the_reactor_runs_as_its_own_project(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    (nested_project / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    skill_fake_maven.install(nested_project, {f"{ORDER}#createOrder": ["passed"],
                                              f"{ORDER}#updateOrder": ["passed"]},
                             not_in_reactor=True)
    run_dir, run, _ = _prepare(nested_project, capsys)
    order = _problem_of(run, 101)
    plan = _rerun(run_dir, capsys, order)
    assert "-pl autotests -am test" in plan

    out = _rerun(run_dir, capsys, order, "--yes", "--plan", _plan_hash(plan))
    out = _wait_done(run_dir, capsys) if out.startswith("STATUS: running") else out

    assert "Нестабильные — упали в CI, а при перезапуске прошли (2):" in out
    log = JobFiles(run_dir / "rerun").maven_log(1, "autotests").read_text(encoding="utf-8")
    assert "Could not find the selected project in the reactor" in log
    assert f"$ cd {nested_project / 'autotests'} && " in log  # повтор из папки модуля


def test_wrong_plan_hash_starts_nothing(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {})
    run_dir, run, _ = _prepare(nested_project, capsys)

    out = _rerun(run_dir, capsys, _problem_of(run, 101), "--yes", "--plan", "deadbeef")

    assert out.startswith("STATUS: rerun\nПлан изменился")
    assert not (run_dir / "rerun").exists()


def test_running_job_is_waited_for_and_then_left_to_the_background(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {
        f"{ORDER}#createOrder": ["passed"], f"{ORDER}#updateOrder": ["passed"]}, sleep=3)
    run_dir, run, _ = _prepare(nested_project, capsys)
    monkeypatch.setattr(rerun, "WAIT_BUDGET", 0.0)

    out = _start(run_dir, capsys, _problem_of(run, 101))
    assert out.startswith("STATUS: running\n"), out
    assert f"rerun --run {run_dir} --wait" in out and "Пользователю пока ничего не пиши" in out
    for _ in range(rerun.MAX_WAITS - 2):
        assert "Пользователю пока" in _rerun(run_dir, capsys, "--wait")
    out = _rerun(run_dir, capsys, "--wait")
    assert "продолжается в фоне" in out and "Сам больше не жди" in out
    again = _rerun(run_dir, capsys, "2")
    assert again.startswith("STATUS: running\nНовый перезапуск не начат")
    assert "ход и итог можно спросить позже: /alla:rerun" in again

    monkeypatch.setattr(rerun, "WAIT_BUDGET", 30.0)
    assert _rerun(run_dir, capsys, "--wait").startswith("STATUS: rerun_done")


def test_another_rerun_in_the_project_blocks_the_start(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {})
    run_dir, run, _ = _prepare(nested_project, capsys)
    order = _problem_of(run, 101)
    plan = _rerun(run_dir, capsys, order)

    with rerun.hold_lock(run_dir.parent / rerun.LOCK_NAME) as held:
        assert held
        out = _rerun(run_dir, capsys, order, "--yes", "--plan", _plan_hash(plan))

    assert out.startswith("STATUS: ok\nВ проекте уже идёт перезапуск")
    assert not (run_dir / "rerun").exists()


def test_gradle_and_projects_without_maven_are_explained(
    multimodule_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, run, _ = _prepare(multimodule_project, capsys)

    out = _rerun(run_dir, capsys, _problem_of(run, 101))

    assert out.startswith("STATUS: ok\nПерезапустить нечего.")
    assert "createOrder — Gradle пока не поддерживается — только Maven" in out


def test_no_maven_anywhere_is_explained(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, run, _ = _prepare(nested_project, capsys)
    monkeypatch.setattr(rerun.shutil, "which", lambda name: None)

    out = _rerun(run_dir, capsys, _problem_of(run, 101))

    assert out.startswith("STATUS: ok\nПерезапустить нечего: Maven не найден")


def test_test_without_a_build_file_cannot_be_rerun(
    project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, run, _ = _prepare(project, capsys)

    out = _rerun(run_dir, capsys, _problem_of(run, 103))

    assert "ru.company.auth.LoginTest.login — нет файла сборки (pom.xml)" in out


def test_applied_fix_makes_the_rerun_a_check_of_the_fix(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {
        f"{ORDER}#createOrder": ["passed"], f"{ORDER}#updateOrder": ["passed"]})
    run_dir, order, _ = _applied(
        nested_project, capsys, "autotests/src/test/java/ru/company/orders/OrderTest.java")

    plan = _rerun(run_dir, capsys, order)
    assert "проверка правки (правка агента применена): о нестабильности не скажет" in plan
    out = _rerun(run_dir, capsys, order, "--yes", "--plan", _plan_hash(plan))
    out = _wait_done(run_dir, capsys) if out.startswith("STATUS: running") else out

    assert "Прошли на изменённом коде теста — проверка правки, не нестабильность (2):" in out
    assert "Нестабильные" not in out


def test_zero_max_tests_turns_the_rerun_off(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_dir, run, _ = _prepare(nested_project, capsys)
    monkeypatch.setenv("ALLURE_RERUN_MAX_TESTS", "0")

    out = _rerun(run_dir, capsys, _problem_of(run, 101))

    assert out.startswith("STATUS: ok\nПерезапуск тестов выключен")


def test_wait_without_a_rerun_says_so(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, _, _ = _prepare(nested_project, capsys)

    assert _rerun(run_dir, capsys, "--wait").startswith("STATUS: ok\nПерезапуска тестов")


# ---------------------------------------------------------------------------
# части без CLI
# ---------------------------------------------------------------------------


def _planned(method: str, message: str = "expected: <200> but was: <500>") -> PlannedTest:
    return PlannedTest(test_result_id=hash(method) % 1000, file_id="01", name=method,
                       full_name=f"{ORDER}.{method}", class_name=ORDER, method=method,
                       source="src/test/java/ru/company/orders/OrderTest.java", module="",
                       message=message)


def test_surefire_reports_are_read_per_method_with_parameters_and_reruns(tmp_path: Path) -> None:
    reports = tmp_path / "target" / "surefire-reports"
    reports.mkdir(parents=True)
    message = "boom 2: " + "diagnostic context " * 250 + "last field"
    (reports / "TEST-ru.company.orders.OrderTest-alla-j-1.xml").write_text(
        '<testsuite name="ru.company.orders.OrderTest(alla-j-1)">'
        '<testcase name="param(int)[1]" classname="ru.company.orders.OrderTest(alla-j-1)"/>'
        '<testcase name="param(int)[2]" classname="ru.company.orders.OrderTest(alla-j-1)">'
        f'<failure message="{message}">trace</failure></testcase>'
        '<testcase name="flaky" classname="ru.company.orders.OrderTest(alla-j-1)">'
        '<flakyFailure message="first"/></testcase>'
        '<testcase name="always" classname="ru.company.orders.OrderTest(alla-j-1)">'
        '<rerunFailure message="again"/></testcase>'
        '<testcase name="off" classname="ru.company.orders.OrderTest(alla-j-1)"><skipped/></testcase>'
        "</testsuite>", encoding="utf-8")
    (reports / "TEST-ru.company.orders.OrderTest.xml").write_text(  # чужой, старый запуск
        '<testsuite><testcase name="param" classname="ru.company.orders.OrderTest"/></testsuite>',
        encoding="utf-8")

    cases = read_reports(tmp_path, "alla-j-1")

    assert method_result(cases, _planned("param")) == rerun.CaseResult("failed", message)
    assert method_result(cases, _planned("flaky")) == rerun.CaseResult("passed", flaky=True)
    assert method_result(cases, _planned("always")) == rerun.CaseResult("failed", "again")
    assert method_result(cases, _planned("off")) == rerun.CaseResult("skipped")
    assert method_result(cases, _planned("missing")) is None


def test_reports_without_our_suffix_never_count_as_this_run(tmp_path: Path) -> None:
    """Время изменения не доказывает, что отчёт записал наш Maven, а не IDE."""
    reports = tmp_path / "target" / "surefire-reports"
    reports.mkdir(parents=True)
    old = reports / "TEST-ru.company.orders.OrderTest.xml"
    old.write_text('<testsuite><testcase name="flaky" classname="ru.company.orders.OrderTest"/>'
                   "</testsuite>", encoding="utf-8")
    before = old.stat().st_mtime_ns
    assert not read_reports(tmp_path, "alla-j-1")
    old.write_text(old.read_text(encoding="utf-8"), encoding="utf-8")
    os.utime(old, ns=(before + 10**9, before + 10**9))
    assert not read_reports(tmp_path, "alla-j-1")


@pytest.mark.parametrize("exit_code", [0, 1])
def test_worker_does_not_accept_a_fresh_foreign_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int,
) -> None:
    files, plan = _job(tmp_path, timeout=60, test=_planned("flaky"))

    def foreign_maven(group, batch, suffix, extra, log, deadline, fallback):
        reports = tmp_path / "target" / "surefire-reports"
        reports.mkdir(parents=True, exist_ok=True)
        (reports / "TEST-OrderTest.xml").write_text(
            f'<testsuite><testcase name="flaky" classname="{ORDER}"/></testsuite>')
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("[ERROR] Synthetic compilation failure\n" if exit_code else "")
        return exit_code, False

    monkeypatch.setattr(rerun_worker, "_maven", foreign_maven)
    item = execute(files, plan)["tests"][0]
    assert item["outcome"] == "not_run"
    assert item["runs"] == 0


def test_same_error_ignores_ids_and_time_but_not_codes() -> None:
    assert same_error("Order 123456789 not found at 2026-10-24T10:00:00",
                      "Order 987654321 not found at 2026-10-23T09:00:00")
    assert not same_error("error_code=10001 rejected", "error_code=10002 rejected")
    assert same_error("anything", "")  # в TestOps ошибки нет — сравнивать не с чем


def test_filter_groups_methods_by_class() -> None:
    tests = [_planned("a"), _planned("b"),
             PlannedTest(1, "02", "c", "ru.x.C.c", "ru.x.C", "c", "C.java", "", "")]

    assert surefire_filter(tests) == f"{ORDER}#a+b,ru.x.C#c"


def test_worker_env_drops_skill_settings_and_qwen_session() -> None:
    env = worker_env({"ALLURE_TOKEN": "t", "QWEN_CODE_SESSION_ID": "s", "PYTHONPATH": "p",
                      "PATH": "/bin", "MAVEN_OPTS": "-Xmx1g"})

    assert env == {"PATH": "/bin", "MAVEN_SKIP_RC": "1"}


def test_time_limit_stops_maven_and_reports_what_did_not_run(tmp_path: Path) -> None:
    skill_fake_maven.install(tmp_path, {f"{ORDER}#a": ["passed"]}, sleep=30)
    files, plan = _job(tmp_path, timeout=1)

    started = time.monotonic()
    result = execute(files, plan)

    assert time.monotonic() - started < 20  # Maven остановлен, а не дождались его 30 с
    assert result["timed_out"] is True
    assert [item["reason"] for item in result["tests"]] == [rerun_worker.TIMEOUT_REASON]


def test_maven_args_are_split_like_a_shell() -> None:
    assert rerun.maven_args('-Pstand -Dstand.url="https://stand x" ') == [
        "-Pstand", "-Dstand.url=https://stand x"]
    assert rerun.maven_args("  ") == []


def test_rerun_settings_need_no_testops_but_keep_their_bounds() -> None:
    from alla_core.config import Settings
    from alla_core.exceptions import ConfigurationError

    settings = Settings.load(environ={"ALLURE_RERUN_ATTEMPTS": "2"}, require_testops=False)
    assert (settings.rerun_attempts, settings.rerun_max_tests, settings.rerun_timeout) == (2, 20, 1800)
    with pytest.raises(ConfigurationError, match="ALLURE_RERUN_ATTEMPTS: допустимо от 1 до 5"):
        Settings.load(environ={"ALLURE_RERUN_ATTEMPTS": "9"}, require_testops=False)
    with pytest.raises(ConfigurationError, match="ALLURE_ENDPOINT"):
        Settings.load(environ={})


# ---------------------------------------------------------------------------
# кандидаты скилла (flaky.py) и предложение после отчёта
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("message", [
    "Expected condition failed: waiting for visibility of element (tried for 10 second(s))",
    "java.net.SocketTimeoutException: Read timed out",
    "stale element reference: element is not attached to the page document",
    "element click intercepted: Element <button> is not clickable",
    "expected: <200> but was: <503>",
    "Status code: 502 Bad Gateway",
    "HTTP/1.1 504 Gateway Time-out",
    "Connection reset by peer",
])
def test_transient_messages_are_recognised(message: str) -> None:
    assert flaky.transient(message)


@pytest.mark.parametrize("message", [
    "expected: <200> but was: <500>",
    "java.net.ConnectException: Connection refused: auth-service:8080",
    "Order 503 not found",  # число без контекста статуса
    "NullPointerException: customer is null",
])
def test_stable_messages_are_not_transient(message: str) -> None:
    assert not flaky.transient(message)


def _failed(message: str = "", *attempts: dict[str, Any]) -> dict[str, Any]:
    return {"status_message": message, "attempts": list(attempts)}


def test_signals_need_a_retry_or_a_transient_error_outside_test_and_data() -> None:
    passed = {"status": "passed"}
    other = {"status": "failed", "message": "x", "same_as_final": False}
    same = {"status": "failed", "message": "Read timed out", "same_as_final": True}

    assert flaky.signals_of(_failed("", passed), "тест") == ["retry_passed"]
    assert flaky.signals_of(_failed("Read timed out", other), None) == [
        "retry_different", "transient"]
    assert flaky.signals_of(_failed("Read timed out"), "окружение") == ["transient"]
    assert flaky.signals_of(_failed("Read timed out"), "данные") == []
    assert flaky.signals_of(_failed("Read timed out", same), None) == []  # все повторы — так же
    assert flaky.signals_of(_failed("expected: <200> but was: <500>"), "окружение") == []


def test_offer_after_the_report_reruns_the_candidates_with_one_yes(
    nested_project: Path, flaky_testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {
        f"{ORDER}#createOrder": [FAILED_500, "passed"], f"{ORDER}#updateOrder": ["passed"]})
    run_dir, run, _ = _prepare(nested_project, capsys)
    order, login = _problem_of(run, 101), _problem_of(run, 103)

    done = _finish(run_dir, capsys, {f"{int(order):02d}": UNKNOWN_500,
                                     f"{int(login):02d}": MARKDOWN_ANALYSIS})

    offer = next(line for line in done.splitlines() if "Похожи на нестабильные" in line)
    assert f"2 теста в проблемах {order}" in offer and "Только после явного «да»" in offer
    assert "уже ответил на этот вопрос или сам попросил перезапустить тесты, не спрашивай" in offer
    assert f"({ORDER}.createOrder; {ORDER}.updateOrder)" in offer and "на этой машине" in offer
    plan = _rerun(run_dir, capsys)
    assert plan.startswith("STATUS: rerun\n"), plan
    assert "createOrder (модуль autotests) — в TestOps повтор упал с другой ошибкой" in plan
    assert "updateOrder (модуль autotests) — в TestOps повтор прошёл" in plan
    command = offer.split("выполни: ", 1)[1].split(" — дальше", 1)[0]
    assert command.endswith(f"rerun --run {run_dir} --yes --plan {_plan_hash(plan)}")

    out = _rerun(run_dir, capsys, "--yes", "--plan", _plan_hash(plan))
    out = _wait_done(run_dir, capsys) if out.startswith("STATUS: running") else out
    assert "Нестабильные — упали в CI, а при перезапуске прошли (2):" in out
    assert "Похожи на нестабильные" not in _run(["next", str(run_dir)], capsys)[1]  # уже был
    assert _rerun(run_dir, capsys).startswith("STATUS: rerun_done")  # без номеров — итог


@pytest.mark.parametrize("fixture", ["project", "nested_project"])
def test_no_offer_without_maven_or_with_an_unverifiable_fix(
    fixture: str, flaky_testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    request: pytest.FixtureRequest,
) -> None:
    root: Path = request.getfixturevalue(fixture)
    run_dir, run, _ = _prepare(root, capsys)
    order = f"{int(_problem_of(run, 101)):02d}"
    if fixture == "nested_project":  # битая отметка: совпадение кода с CI не доказано
        (run_dir / "proposals").mkdir(exist_ok=True)
        (run_dir / "proposals" / f"{order}.applied.json").write_text("{}", encoding="utf-8")

    done = _finish(run_dir, capsys, {order: UNKNOWN_500,
                                     f"{int(_problem_of(run, 103)):02d}": MARKDOWN_ANALYSIS})

    assert "Похожи на нестабильные" not in done
    assert _rerun(run_dir, capsys).startswith("STATUS: ok\nТестов, похожих на нестабильные")


def test_rerun_result_goes_to_the_report_without_a_new_summary_or_hooks(
    nested_project: Path, flaky_testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    from alla_skill_lib import extensions as ext
    from test_skill_extensions import make_demo

    make_demo(nested_project)
    configure_extension(nested_project, "demo")
    skill_fake_maven.install(nested_project / "autotests", {
        f"{ORDER}#createOrder": [FAILED_500, "passed"], f"{ORDER}#updateOrder": [FAILED_500]})
    run_dir, run, _ = _prepare(nested_project, capsys)
    order, login = _problem_of(run, 101), _problem_of(run, 103)
    done = _finish(run_dir, capsys, {f"{int(order):02d}": UNKNOWN_500,
                                     f"{int(login):02d}": MARKDOWN_ANALYSIS})
    assert "событие after_report" in done
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))

    plan = _rerun(run_dir, capsys)
    out = _rerun(run_dir, capsys, "--yes", "--plan", _plan_hash(plan))
    out = _wait_done(run_dir, capsys) if out.startswith("STATUS: running") else out

    assert f"Полный разбор с итогом: {run_dir / 'report.md'}\n===КОНЕЦ===" in out
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "Перезапуск локально: нестабильных 1 из 2 перезапущенных тестов — раздел" in report
    section = report.split("### Перезапуск локально (2)", 1)[1].split("\n### ", 1)[0]
    assert "Нестабильные — упали в CI, а при перезапуске прошли (1):" in section
    assert f"- Проблема {order}: {ORDER}.updateOrder — упал 3 из 3" in section
    assert ("- Перезапуск локально: 2 теста: нестабильные — 1, воспроизводятся — 1 "
            "(раздел «Перезапуск локально»)") in report
    brief = _run(["next", str(run_dir)], capsys)[1]
    assert "Перезапуск локально: нестабильных 1 из 2 перезапущенных тестов (список в полном " \
           "разборе)" in brief
    assert "[прошёл при перезапуске: 1 из 2]" in brief
    assert ext.BLOCK_HEADING not in brief  # after_report на итог перезапуска не повторяется
    after = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    assert after["summary_data_hash"] == state["summary_data_hash"]
    assert (run_dir / "summary.md").is_file()


def test_failed_job_offers_the_retry_command(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, run, _ = _prepare(nested_project, capsys)
    order = _problem_of(run, 101)
    files = JobFiles(run_dir / "rerun")
    files.root.mkdir()
    files.plan.write_text(json.dumps({"job": "j", "tests": [{"file_id": f"{int(order):02d}"}]}),
                          encoding="utf-8")
    files.failed.write_text("сбой перезапуска: OSError: диск полон\n", encoding="utf-8")

    out = _rerun(run_dir, capsys)

    assert out.startswith("STATUS: ok\nПерезапуск тестов не удался: сбой перезапуска: OSError")
    assert "Повторить (покажет план заново): " in out
    assert out.rstrip().endswith(f"rerun {order} --run {run_dir}")


def test_problem_with_a_proposed_fix_is_not_offered(
    nested_project: Path, flaky_testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    from test_skill_flow import PROPOSAL, TEST_ANALYSIS

    source = "src/test/java/ru/company/orders/OrderTest.java"
    run_dir, run, _ = _prepare(nested_project, capsys)
    order, login = f"{int(_problem_of(run, 101)):02d}", f"{int(_problem_of(run, 103)):02d}"
    (run_dir / "analyses" / f"{order}.md").write_text(
        TEST_ANALYSIS.replace(source, f"autotests/{source}"), encoding="utf-8")
    assert _run(["next", str(run_dir)], capsys)[1].startswith("STATUS: propose")
    (run_dir / "proposals" / f"{order}.md").write_text(
        PROPOSAL.replace(source, f"autotests/{source}"), encoding="utf-8")

    done = _finish(run_dir, capsys, {login: MARKDOWN_ANALYSIS})

    assert f"Правка автотеста для проблемы {int(order)}" in done
    assert "Похожи на нестабильные" not in done  # повтор в TestOps прошёл, но правка предложена


# ---------------------------------------------------------------------------
# отметки «нестабильный» в базе знаний
# ---------------------------------------------------------------------------


def test_flaky_tests_are_remembered_without_a_question_offered_next_time_and_unmarked(
    nested_project: Path, flaky_testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    autotests = nested_project / "autotests"
    skill_fake_maven.install(autotests, {
        f"{ORDER}#createOrder": [FAILED_500, "passed"], f"{ORDER}#updateOrder": [FAILED_500]})
    run_dir, run, _ = _prepare(nested_project, capsys)
    order, login = _problem_of(run, 101), _problem_of(run, 103)
    _finish(run_dir, capsys, {f"{int(order):02d}": UNKNOWN_500,
                              f"{int(login):02d}": MARKDOWN_ANALYSIS})
    out = _rerun(run_dir, capsys, "--yes", "--plan", _plan_hash(_rerun(run_dir, capsys)))
    out = _wait_done(run_dir, capsys) if out.startswith("STATUS: running") else out

    # Отметка «нестабильный» — проверенный итог: записана сразу, без вопроса.
    told = out.split(rerun.RESULT_END, 1)[1]
    assert ("Записано в базу знаний без вопроса (это проверенный итог перезапуска, а не догадка "
            f"агента):\n- Отмечены в базе знаний нестабильными: {ORDER}.createOrder.") in told
    assert "напомни закоммитить папку базы знаний alla-kb" in told
    assert "Спрашивать, сохранять ли это, не нужно" in told
    assert "--testops" not in out and "отметить успешными в TestOps" not in told
    marks = list((nested_project / "alla-kb" / "flaky").glob("*.json"))
    assert [path.name.split("_")[:2] for path in marks] == [["OrderTest", "createOrder"]]
    mark = json.loads(marks[0].read_text(encoding="utf-8"))
    assert mark["test"] == f"{ORDER}.createOrder" and mark["launch_id"] == 777
    assert (mark["passed_on"], mark["attempts"], mark["signals"]) == (2, 3, ["retry_different"])
    assert "Папка `flaky/`" in (nested_project / "alla-kb" / "README.md").read_text(encoding="utf-8")
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert f"- Нестабильные по базе знаний: {ORDER}.createOrder (с " in report

    # Повторный показ итога ничего не дописывает, но говорит то же.
    marks[0].write_text(json.dumps({**mark, "owner": "qa"}), encoding="utf-8")
    again = _rerun(run_dir, capsys, "--wait")
    assert f"Отмечены в базе знаний нестабильными: {ORDER}.createOrder." in again
    assert json.loads(marks[0].read_text(encoding="utf-8"))["owner"] == "qa"
    assert not [path for _, path in flaky_testops.requests if path.endswith("/resolve")]

    # Следующий прогон: повторов нет, но тест отмечен — его снова предлагают, отчёт его помечает.
    FakeTestOps(default_launch(778)).install(monkeypatch)
    skill_fake_maven.install(autotests, {f"{ORDER}#createOrder": [FAILED_500]})
    run_dir, run, prepared = _prepare(nested_project, capsys, launch_id=778)
    assert "База знаний: пропущен" not in prepared  # подпапка отметок — не запись базы знаний
    order = _problem_of(run, 101)
    done = _finish(run_dir, capsys, {f"{int(order):02d}": UNKNOWN_500,
                                     f"{int(_problem_of(run, 103)):02d}": MARKDOWN_ANALYSIS})
    assert "Похожи на нестабильные (флаки): 1 тест" in done
    assert "[нестабильные по базе знаний: 1]" in done
    today = mark["since"]
    assert f"- Нестабильные по базе знаний: {ORDER}.createOrder (с {today})" in \
        (run_dir / "report.md").read_text(encoding="utf-8")
    plan = _rerun(run_dir, capsys)
    assert "createOrder (модуль autotests) — отмечен нестабильным в базе знаний" in plan

    out = _rerun(run_dir, capsys, "--yes", "--plan", _plan_hash(plan))
    out = _wait_done(run_dir, capsys) if out.startswith("STATUS: running") else out
    assert ("Сняты в базе знаний отметки «нестабильный» (тест воспроизводится каждый раз): "
            f"{ORDER}.createOrder.") in out
    assert "TestOps" not in out.split(rerun.RESULT_END, 1)[1]  # прошедших нет
    assert not list((nested_project / "alla-kb" / "flaky").glob("*.json"))
    assert "Нестабильные по базе знаний" not in (run_dir / "report.md").read_text(encoding="utf-8")


def test_result_the_model_did_not_wait_for_is_remembered_by_the_report(
    nested_project: Path, flaky_testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    """Модель перестала ждать перезапуск: отметку запишет сборка отчёта (next), один раз."""
    skill_fake_maven.install(nested_project / "autotests", {
        f"{ORDER}#createOrder": [FAILED_500, "passed"], f"{ORDER}#updateOrder": [FAILED_500]})
    run_dir, run, _ = _prepare(nested_project, capsys)
    _finish(run_dir, capsys, {f"{int(_problem_of(run, 101)):02d}": UNKNOWN_500,
                              f"{int(_problem_of(run, 103)):02d}": MARKDOWN_ANALYSIS})
    _rerun(run_dir, capsys, "--yes", "--plan", _plan_hash(_rerun(run_dir, capsys)))
    files = rerun.job_files(ws.resolve_run(str(run_dir), nested_project / "alla-reports"))
    deadline = time.monotonic() + 60
    while rerun.job_state(files).state == "running" and time.monotonic() < deadline:
        time.sleep(0.2)
    files.learned.unlink(missing_ok=True)  # итог ещё никто не показывал
    flaky_dir = nested_project / "alla-kb" / "flaky"
    for path in flaky_dir.glob("*.json"):
        path.unlink()

    done = _run(["next", "--run", str(run_dir)], capsys)[1]

    assert done.startswith("STATUS: done")
    assert "Итог перезапуска тестов, который ты не дождался, уже в отчёте." in done
    assert "Записано в базу знаний без вопроса" in done
    assert "Записано в базу знаний" not in _run(["next", "--run", str(run_dir)], capsys)[1]
    assert len(list(flaky_dir.glob("*.json"))) == 1
    assert f"- Нестабильные по базе знаний: {ORDER}.createOrder (с " in \
        (run_dir / "report.md").read_text(encoding="utf-8")
    assert rerun.read_learned(files, str(rerun.job_state(files).result["job"])) is not None  # type: ignore[index]


def test_knowledge_base_write_error_keeps_the_result(
    nested_project: Path, flaky_testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Запись в базу знаний не удалась — итог показан, а следующий показ попробует снова."""
    skill_fake_maven.install(nested_project / "autotests", {
        f"{ORDER}#createOrder": [FAILED_500, "passed"], f"{ORDER}#updateOrder": [FAILED_500]})
    run_dir, run, _ = _prepare(nested_project, capsys)
    _finish(run_dir, capsys, {f"{int(_problem_of(run, 101)):02d}": UNKNOWN_500,
                              f"{int(_problem_of(run, 103)):02d}": MARKDOWN_ANALYSIS})

    def broken(*_args: object, **_kwargs: object) -> Path:
        raise PermissionError("нет прав на alla-kb/flaky")

    monkeypatch.setattr(flaky.FlakyStore, "mark", broken)
    out = _rerun(run_dir, capsys, "--yes", "--plan", _plan_hash(_rerun(run_dir, capsys)))
    out = _wait_done(run_dir, capsys) if out.startswith("STATUS: running") else out

    assert out.startswith("STATUS: rerun_done")
    assert "В базу знаний итог не записан: нет прав на alla-kb/flaky." in out
    # Итог подхватил next — ошибка видна и там (ревью Grok).
    assert "В базу знаний итог не записан" in _run(["next", "--run", str(run_dir)], capsys)[1]
    monkeypatch.undo()
    assert "Отмечены в базе знаний нестабильными" in _rerun(run_dir, capsys, "--wait")


def test_failed_write_restores_a_removed_flaky_mark(
    nested_project: Path, flaky_testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Снятие отметки откатывается вместе с упавшей записью: иначе оно пропало бы без
    уведомления (ревью Codex)."""
    from alla_skill_lib import fix_facts, learn

    autotests = nested_project / "autotests"
    skill_fake_maven.install(autotests, {
        f"{ORDER}#createOrder": [FAILED_500, "passed"], f"{ORDER}#updateOrder": [FAILED_500]})
    run_dir, run, _ = _prepare(nested_project, capsys)
    _finish(run_dir, capsys, {f"{int(_problem_of(run, 101)):02d}": UNKNOWN_500,
                              f"{int(_problem_of(run, 103)):02d}": MARKDOWN_ANALYSIS})
    out = _rerun(run_dir, capsys, "--yes", "--plan", _plan_hash(_rerun(run_dir, capsys)))
    _wait_done(run_dir, capsys) if out.startswith("STATUS: running") else out
    [mark] = (nested_project / "alla-kb" / "flaky").glob("*.json")
    kept = mark.read_bytes()

    FakeTestOps(default_launch(778)).install(monkeypatch)
    skill_fake_maven.install(autotests, {f"{ORDER}#createOrder": [FAILED_500]})
    run_dir, run, _ = _prepare(nested_project, capsys, launch_id=778)
    _finish(run_dir, capsys, {f"{int(_problem_of(run, 101)):02d}": UNKNOWN_500,
                              f"{int(_problem_of(run, 103)):02d}": MARKDOWN_ANALYSIS})

    def broken(*_args: object, **_kwargs: object) -> tuple[list[str], list[str]]:
        raise OSError("диск заполнен")

    original = fix_facts.record_checked
    monkeypatch.setattr(learn.fix_facts, "record_checked", broken)
    out = _rerun(run_dir, capsys, "--yes", "--plan", _plan_hash(_rerun(run_dir, capsys)))
    out = _wait_done(run_dir, capsys) if out.startswith("STATUS: running") else out

    assert "В базу знаний итог не записан: диск заполнен." in out
    assert mark.read_bytes() == kept
    monkeypatch.setattr(learn.fix_facts, "record_checked", original)
    assert "Сняты в базе знаний отметки" in _rerun(run_dir, capsys, "--wait")


def test_passed_test_without_a_ci_signal_is_not_marked_in_kb_or_testops(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {
        f"{ORDER}#createOrder": ["passed"], f"{ORDER}#updateOrder": ["passed"]})
    run_dir, run, _ = _prepare(nested_project, capsys)

    out = _start(run_dir, capsys, _problem_of(run, 101))  # 500 без повторов: стенд мог лежать
    out = _wait_done(run_dir, capsys) if out.startswith("STATUS: running") else out

    assert "Нестабильные — упали в CI, а при перезапуске прошли (2):" in out
    assert "--testops" not in out and "в TestOps" not in out and "базу знаний" not in out
    assert not (nested_project / "alla-kb" / "flaky").exists()
    with pytest.raises(SystemExit) as exc:
        _run(["rerun", "--run", str(run_dir), "--testops", "--result", "j1"], capsys)
    assert exc.value.code == 2
    assert capsys.readouterr().out.startswith("STATUS: error")


def test_partly_skipped_method_is_not_a_pass(tmp_path: Path) -> None:
    """Параметризованный метод: один вызов пропущен — упавший в CI вариант мог не выполниться."""
    cases = {(ORDER, "param"): [rerun.CaseResult("passed"), rerun.CaseResult("skipped")]}

    assert method_result(cases, _planned("param")) == rerun.CaseResult("skipped")


def _job(tmp_path: Path, timeout: int, test: PlannedTest | None = None,
         ) -> tuple[JobFiles, dict[str, Any]]:
    files = JobFiles(tmp_path / "rerun")
    files.root.mkdir()
    group = rerun.MavenGroup(module="", cwd=str(tmp_path), tool=[str(tmp_path / "mvn")],
                             select=[], fallback_cwd="")
    return files, {"job": "j", "attempts": 3, "timeout": timeout, "maven_args": [],
                   "project_root": str(tmp_path), "tests": [vars(test or _planned("a"))],
                   "groups": [vars(group)]}


@pytest.mark.parametrize("config", ["-DskipTests", "-Dmaven.test.skip=true\n-Pci"])
def test_skip_from_maven_config_is_overridden(tmp_path: Path, config: str) -> None:
    """``.mvn/maven.config`` проекта выключает тесты для обычной сборки — перезапуск их включает."""
    (tmp_path / ".mvn").mkdir()
    (tmp_path / ".mvn" / "maven.config").write_text(config + "\n", encoding="utf-8")
    skill_fake_maven.install(tmp_path, {f"{ORDER}#a": ["passed"]})
    files, plan = _job(tmp_path, timeout=60)

    result = execute(files, plan)

    assert [item["outcome"] for item in result["tests"]] == ["passed"]


def test_tests_skipped_by_the_pom_are_explained(tmp_path: Path) -> None:
    skill_fake_maven.install(tmp_path, {f"{ORDER}#a": ["passed"]}, pom_skip=True)
    files, plan = _job(tmp_path, timeout=60)

    result = execute(files, plan)

    item = result["tests"][0]
    assert (item["outcome"], item["reason"]) == ("not_run", rerun_worker.SKIPPED_BY_BUILD_REASON)
    assert "Maven пропустил тесты (Tests are skipped)" in "\n".join(
        rerun.RerunView(3, result["tests"], {}).lines())


def test_timeout_after_a_reproduced_run_keeps_the_reproduction(tmp_path: Path) -> None:
    skill_fake_maven.install(tmp_path, {f"{ORDER}#a": [FAILED_500]}, sleep=30, sleep_from_call=2)
    files, plan = _job(tmp_path, timeout=6)  # с запасом на первый запуск под нагрузкой

    result = execute(files, plan)

    item = result["tests"][0]
    assert (item["outcome"], item["runs"], item["cut"]) == (
        "reproduced", 1, rerun_worker.TIMEOUT_REASON)
    assert "упал 1 из 1 (дальше не проверен: вышел потолок времени" in "\n".join(
        rerun.RerunView(3, result["tests"], {}).lines())


def test_timeout_kills_the_whole_maven_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Maven выходит по SIGTERM, а его потомок (форк surefire) SIGTERM игнорирует."""
    import os

    monkeypatch.setattr(rerun_worker, "KILL_GRACE_S", 1)
    skill_fake_maven.install(tmp_path, {f"{ORDER}#a": ["passed"]}, sleep=30, orphan=True)
    files, plan = _job(tmp_path, timeout=4)  # Maven должен успеть запустить потомка

    execute(files, plan)

    pid = int((tmp_path / skill_fake_maven.ORPHAN_PID_NAME).read_text(encoding="utf-8"))
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    os.kill(pid, 9)
    raise AssertionError("потомок Maven пережил остановку по времени")


def test_second_start_while_running_does_not_replace_the_job(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {
        f"{ORDER}#createOrder": ["passed"], f"{ORDER}#updateOrder": ["passed"]}, sleep=3)
    run_dir, run, _ = _prepare(nested_project, capsys)
    order = _problem_of(run, 101)
    plan = _rerun(run_dir, capsys, order)
    paths = rerun.ws.RunPaths(run_dir)
    built = rerun.build_plan(paths, json.loads((run_dir / "run.json").read_text()),
                             [(entry, test) for entry in json.loads((run_dir / "run.json")
                                                                     .read_text())["clusters"]
                              if str(int(entry["file_id"])) == order
                              for test in rerun.failed_tests_of(run, entry)],
                             attempts=3, max_tests=20)
    assert built.digest == _plan_hash(plan)

    first = rerun.start_job(paths, built, 60, [])
    second = rerun.start_job(paths, built, 60, [])

    assert first is not None and second is None
    assert json.loads((run_dir / "rerun" / "plan.json").read_text())["job"] == first
    assert _wait_done(run_dir, capsys).startswith("STATUS: rerun_done")


def test_test_edited_during_the_rerun_is_a_check_of_the_fix(tmp_path: Path) -> None:
    source = tmp_path / "src" / "OrderTest.java"
    source.parent.mkdir()
    source.write_text("class OrderTest {}\n", encoding="utf-8")
    planned = PlannedTest(1, "01", "a", f"{ORDER}.a", ORDER, "a", "src/OrderTest.java", "", "",
                          source_sha=rerun.source_digest(tmp_path, "src/OrderTest.java"))
    skill_fake_maven.install(tmp_path, {f"{ORDER}#a": [FAILED_500, "passed"]})
    files, plan = _job(tmp_path, timeout=60, test=planned)
    assert execute(files, plan)["tests"][0]["changed"] == ""  # код тот же

    shutil.rmtree(files.root)
    (tmp_path / skill_fake_maven.RUNS_NAME).unlink()
    files, plan = _job(tmp_path, timeout=60, test=planned)
    source.write_text("class OrderTest { /* правка */ }\n", encoding="utf-8")
    item = execute(files, plan)["tests"][0]

    assert (item["outcome"], item["changed"]) == ("passed", rerun_worker.EDITED_REASON)
    assert item["edited"] is True  # у правки агента changed тот же — флаг отличает (fix_facts)
    assert rerun.RerunView.group(item) == "fixed"


def test_fix_file_edited_during_the_rerun_is_marked(tmp_path: Path) -> None:
    """Правка не в исходнике теста (хелпер): изменился он — итог тоже «edited» (ревью Grok)."""
    source = tmp_path / "src" / "OrderTest.java"
    source.parent.mkdir()
    source.write_text("class OrderTest {}\n", encoding="utf-8")
    page = tmp_path / "src" / "OrderPage.java"
    page.write_text("class OrderPage {}\n", encoding="utf-8")
    planned = PlannedTest(1, "01", "a", f"{ORDER}.a", ORDER, "a", "src/OrderTest.java", "", "",
                          changed="правка агента применена",
                          source_sha=rerun.source_digest(tmp_path, "src/OrderTest.java"),
                          fix_sha=rerun.source_digest(tmp_path, "src/OrderPage.java"),
                          fix_file="src/OrderPage.java")
    skill_fake_maven.install(tmp_path, {f"{ORDER}#a": ["passed"]})
    files, plan = _job(tmp_path, timeout=60, test=planned)
    page.write_text("class OrderPage { /* другая */ }\n", encoding="utf-8")
    item = execute(files, plan)["tests"][0]

    assert item["outcome"] == "passed" and item["edited"] is True
    assert item["changed"] == "правка агента применена"


def test_project_lock_holds_across_report_folders(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {})
    reports = tmp_path / "elsewhere"
    code, out = _run(["prepare", "777", "--project-root", str(nested_project),
                      "--reports-dir", str(reports)], capsys)
    assert code == 0, out
    run_dir = next(path for path in reports.iterdir() if (path / "run.json").is_file())
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    order = _problem_of(run, 101)
    plan = _rerun(run_dir, capsys, order)

    with rerun.hold_lock(rerun.project_lock(nested_project)) as held:  # перезапуск другого разбора
        assert held
        out = _rerun(run_dir, capsys, order, "--yes", "--plan", _plan_hash(plan))

    assert out.startswith("STATUS: ok\nВ проекте уже идёт перезапуск")
    assert not (run_dir / "rerun" / "plan.json").exists()


def test_multiline_errors_are_compared_whole() -> None:
    """RestAssured: первая строка у всех одна, а код ответа — ниже."""
    ci = "1 expectation failed.\nExpected status code <200> but was <500>.\n"

    assert same_error("1 expectation failed.\n  Expected status code <200> but was <500>.", ci)
    assert not same_error("1 expectation failed.\nExpected status code <200> but was <401>.", ci)


def test_failed_invocation_matching_ci_wins_whatever_the_xml_order() -> None:
    other = rerun.CaseResult("failed", "expected: <200> but was: <401>")
    same = rerun.CaseResult("failed", "expected: <200> but was: <500>")

    for order in ([other, same], [same, other]):
        assert method_result({(ORDER, "param"): order}, _planned("param")) == same
    assert method_result({(ORDER, "param"): [other]}, _planned("param")) == other


def test_failure_without_a_message_attribute_drops_the_exception_class(tmp_path: Path) -> None:
    reports = tmp_path / "target" / "surefire-reports"
    reports.mkdir(parents=True)
    (reports / "TEST-x-alla-j-1.xml").write_text(
        f'<testsuite><testcase name="a" classname="{ORDER}(alla-j-1)"><error type="E">'
        "java.net.SocketTimeoutException: Read timed out\n\tat x.y(Z.java:1)</error>"
        "</testcase></testsuite>", encoding="utf-8")

    cases = read_reports(tmp_path, "alla-j-1")

    assert method_result(cases, _planned("a")) == rerun.CaseResult("failed", "Read timed out")


@pytest.mark.parametrize("full_name", [
    f"{ORDER}#createOrder+updateOrder", f"{ORDER}#*", f"{ORDER}#create?rder",
    f"{ORDER}#createOrder,ru.x.Other", f"{ORDER}#should create order",
])
def test_selector_characters_from_testops_never_reach_maven(
    nested_project: Path, full_name: str,
) -> None:
    """Имя теста — данные TestOps: шаблон surefire запустил бы больше показанного в плане."""
    index = rerun.ProjectIndex(nested_project)

    found = rerun.locate(nested_project, index, full_name)

    assert found == "в имени теста есть символы, которые Maven понял бы как шаблон"


def test_plan_limit_is_checked_before_git_status(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {})
    run_dir, run, _ = _prepare(nested_project, capsys)
    entry = next(item for item in run["clusters"] if str(int(item["file_id"])) == _problem_of(run, 101))
    calls: list[str] = []
    monkeypatch.setattr(rerun, "_git_status",
                        lambda root, source: calls.append(str(source)) or "clean")

    plan = rerun.build_plan(rerun.ws.RunPaths(run_dir), run,
                            [(entry, test) for test in rerun.failed_tests_of(run, entry)],
                            attempts=3, max_tests=1)

    assert [test.method for test in plan.tests] == ["createOrder"]
    assert [item.reason for item in plan.skipped] == [
        "сверх лимита ALLURE_RERUN_MAX_TESTS (1 за раз)"]
    assert len(calls) == 1  # сверх лимита git status не вызывается


def test_unanswered_git_is_not_code_as_in_ci(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """git не ответил — прошедший тест не «код как в CI»: отметки без вопроса нет (ревью Grok)."""
    skill_fake_maven.install(nested_project / "autotests", {})
    run_dir, run, _ = _prepare(nested_project, capsys)
    entry = next(item for item in run["clusters"] if str(int(item["file_id"])) == _problem_of(run, 101))
    assert rerun._git_status(nested_project, Path("x.java")) == "none"  # не репозиторий
    monkeypatch.setattr(rerun, "_git_status", lambda root, source: "unknown")

    plan = rerun.build_plan(rerun.ws.RunPaths(run_dir), run,
                            [(entry, test) for test in rerun.failed_tests_of(run, entry)],
                            attempts=3, max_tests=5)

    assert {test.changed for test in plan.tests} == {rerun.GIT_UNKNOWN}


def test_variants_of_a_method_keep_every_ci_error_and_each_problem_its_own_test(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    run_dir, run, _ = _prepare(nested_project, capsys)
    tests = {test["test_result_id"]: test for test in run["triage"]["failed_tests"]}
    message = "diagnostic context " * 250 + "first variant"
    variant_message = "diagnostic context " * 250 + "second variant"
    tests[101]["status_message"] = message
    tests[102].update(full_name=f"{ORDER}.createOrder[2]", status_message=variant_message)
    tests[103].update(full_name=f"{ORDER}.createOrder[3]")  # тот же метод в другой проблеме
    order, login = _problem_of(run, 101), _problem_of(run, 103)
    picks = [(entry, test) for entry in run["clusters"]
             if str(int(entry["file_id"])) in (order, login)
             for test in rerun.failed_tests_of(run, entry)]

    plan = rerun.build_plan(rerun.ws.RunPaths(run_dir), run, picks, attempts=3, max_tests=20)

    assert [(int(t.file_id), t.method) for t in plan.tests] == [
        (int(order), "createOrder"), (int(login), "createOrder")]
    assert plan.tests[0].message == message
    assert plan.tests[0].other_messages == [variant_message]
    assert plan.tests[0].other_ids == [102]
    signals = {int(t["test_result_id"]): codes for t, codes in ((tests[101], []),
                                                                 (tests[102], ["retry_passed"]))}
    merged = rerun.build_plan(rerun.ws.RunPaths(run_dir), run, picks, attempts=3, max_tests=20,
                              signals=signals)
    assert merged.tests[0].signals == ["retry_passed"]  # признак второго варианта не теряется
    assert surefire_filter(plan.tests) == f"{ORDER}#createOrder"

    # Локально воспроизводится ошибка второго варианта — это падение из CI, а не «иначе».
    skill_fake_maven.install(tmp_path, {f"{ORDER}#createOrder": [f"failed:{variant_message}"]})
    files, job = _job(tmp_path, timeout=60, test=replace(plan.tests[0], module=""))
    item = execute(files, job)["tests"][0]
    assert (item["outcome"], item["runs"]) == ("reproduced", 3)


def test_module_logs_never_share_a_file(tmp_path: Path) -> None:
    files = JobFiles(tmp_path)

    assert files.maven_log(1, "a/b") != files.maven_log(1, "a_b")
    assert files.maven_log(1, "").name.startswith("attempt-1-root-")


# ---------------------------------------------------------------------------
# проверка правки после apply
# ---------------------------------------------------------------------------


def _applied(root: Path, capsys: pytest.CaptureFixture[str], source: str) -> tuple[Path, str, str]:
    from test_skill_flow import PROPOSAL, TEST_ANALYSIS

    plain = "src/test/java/ru/company/orders/OrderTest.java"
    run_dir, run, _ = _prepare(root, capsys)
    order, login = f"{int(_problem_of(run, 101)):02d}", f"{int(_problem_of(run, 103)):02d}"
    (run_dir / "analyses" / f"{order}.md").write_text(TEST_ANALYSIS.replace(plain, source),
                                                      encoding="utf-8")
    assert _run(["next", str(run_dir)], capsys)[1].startswith("STATUS: propose")
    (run_dir / "proposals" / f"{order}.md").write_text(PROPOSAL.replace(plain, source),
                                                       encoding="utf-8")
    _finish(run_dir, capsys, {login: MARKDOWN_ANALYSIS})
    diff = _run(["apply", order, "--run", str(run_dir)], capsys)[1]
    out = _run(["apply", order, "--run", str(run_dir), "--yes", "--diff",
                diff.split("--yes --diff ")[1].split()[0]], capsys)[1]
    assert out.startswith("STATUS: applied"), out
    return run_dir, order, out


def test_applied_fix_offers_to_rerun_the_problem_tests_with_one_yes(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {
        f"{ORDER}#createOrder": ["passed"], f"{ORDER}#updateOrder": [FAILED_500]})
    run_dir, order, out = _applied(nested_project, capsys,
                                   "autotests/src/test/java/ru/company/orders/OrderTest.java")

    offer = out.splitlines()[-1]
    assert offer.startswith(f"Проверить правку: 2 теста проблемы {int(order)} ({ORDER}.createOrder; "
                            f"{ORDER}.updateOrder) можно перезапустить на этой машине")
    assert "«Да» на правку сюда не относится" in offer and "Тесты сам не запускай." in offer
    command = offer.split("выполни: ", 1)[1].split(" — дальше", 1)[0]
    assert f"rerun {int(order)} --run {run_dir} --yes --plan " in command

    done = _run(["rerun", *command.split(" rerun ", 1)[1].split()], capsys)[1]
    done = _wait_done(run_dir, capsys) if done.startswith("STATUS: running") else done

    assert ("Прошли на изменённом коде теста — проверка правки, не нестабильность (1):\n"
            f"- Проблема {int(order)}: {ORDER}.createOrder — прошёл на запуске 1 из 3; правка "
            "агента применена") in done
    assert f"{ORDER}.updateOrder — упал 3 из 3" in done
    question = done.split(rerun.RESULT_END, 1)[1]
    assert "в базе знаний" not in done  # проверка правки — не отметка «нестабильный»
    assert "--testops" not in done and "в TestOps" not in question


def test_applied_fix_without_maven_asks_the_user_to_run_the_test(
    project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    _, _, out = _applied(project, capsys, "src/test/java/ru/company/orders/OrderTest.java")

    assert out.splitlines()[-1] == "Тесты не запускай: предложи пользователю запустить исправленный тест."


@pytest.mark.parametrize("state", ["reverted", "corrupt", "unknown", "missing_proposal"])
def test_rerun_plan_checks_the_recorded_fix_not_just_the_record_file(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {})
    source = "autotests/src/test/java/ru/company/orders/OrderTest.java"
    run_dir, order, _ = _applied(nested_project, capsys, source)
    paths = ws.RunPaths(run_dir)
    if state == "reverted":
        (nested_project / source).write_bytes(paths.proposal_backup(order).read_bytes())
    elif state == "corrupt":
        paths.proposal_record(order).write_text("{}")
    elif state == "unknown":
        (nested_project / source).write_text(
            paths.proposal_backup(order).read_text().replace("assertEquals(200", "assertEquals(202"))
    else:
        paths.proposal(order).unlink()
    monkeypatch.setattr(rerun, "_git_status", lambda *_args: "clean")
    run = ws.read_json(paths.run_json)
    entry = next(item for item in run["clusters"] if item["file_id"] == order)
    plan = rerun.build_plan(paths, run,
                           [(entry, test) for test in rerun.failed_tests_of(run, entry)],
                           attempts=3, max_tests=20)
    assert plan.tests
    if state == "reverted":
        assert all(not test.changed for test in plan.tests)
    else:
        assert all(test.changed and test.changed != "правка агента применена" for test in plan.tests)


@pytest.mark.parametrize("raw", ["verify", "deploy", "--settings /tmp/custom.xml", "-f other.xml",
    "-Dtest=Other#method", "-Dit.test=Other", "-DskipTests=true", "-DskipITs=true",
    "-Dsurefire.includes=**/*", "-Dfailsafe.skip=true", "-Dmaven.test.skip=true", "-pl other"])
def test_runner_rejects_arguments_that_change_execution(raw: str) -> None:
    with pytest.raises(ValueError, match="Maven"):
        rerun.maven_args(raw)


def test_named_tests_and_offline_are_enforced_at_command_boundary(tmp_path: Path) -> None:
    group = rerun.MavenGroup("", str(tmp_path), [str(tmp_path / "mvn")], [], "")
    for fallback in (False, True):
        command = rerun.maven_command(group, [_planned("a")], "run", ["-Pci"], fallback=fallback)
        assert command[1:3] == ["-o", "-B"]
        assert "-Dtest=" + ORDER + "#a" in command
    for tests in ([], [replace(_planned("a"), method="*")],
                  [replace(_planned("a"), class_name="Other,Unplanned")]):
        with pytest.raises(ValueError, match="Maven"):
            rerun.maven_command(group, tests, "run", [])


def test_wrapper_does_not_substitute_for_installed_maven(tmp_path: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "mvnw").write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert rerun.maven_tool(tmp_path, Path(".")) is None


@pytest.mark.parametrize("config", ["deploy", "-Dtest=Other#method", "--settings=custom.xml"])
def test_conflicting_maven_config_prevents_any_process(tmp_path: Path, config: str) -> None:
    skill_fake_maven.install(tmp_path, {f"{ORDER}#a": ["passed"]})
    (tmp_path / ".mvn").mkdir()
    (tmp_path / ".mvn/maven.config").write_text(config)
    files, plan = _job(tmp_path, timeout=60)
    result = execute(files, plan)
    assert result["tests"][0]["outcome"] == "not_run"
    assert not (tmp_path / skill_fake_maven.CALLS_NAME).exists()


@pytest.mark.parametrize("config", [
    "-Dsafe=1\\\n--settings=chosen-settings.xml\n",
    "-Dsafe=1\\\n-fchosen-pom.xml\n",
    "-Dsafe=1\\\n-plother\n",
    "-Dsafe=1\\\nclean\n",
    "-Dsafe=1 # --settings=chosen-settings.xml\n",
    "-Dsafe=1\t--settings=chosen-settings.xml\n",
    "-Dsafe=1 --settings=chosen-settings.xml\n",
    '-Dsafe="1 --settings=chosen-settings.xml"\n',
    "-Dsafe='1 --settings=chosen-settings.xml'\n",
    "-Dsafe=1\r--settings=chosen-settings.xml\n",
    "-Dsafe=1\r-Denv=ift\n",
    "-Dsafe=1\\\r\n--settings=chosen-settings.xml\r\n",
    "-Dsafe=1\x00\n",
])
@pytest.mark.parametrize("fallback", [False, True])
def test_config_tokenization_bypass_is_rejected_before_popen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str, fallback: bool,
) -> None:
    module = tmp_path / "module"
    module.mkdir()
    cwd = module if fallback else tmp_path
    (cwd / ".mvn").mkdir()
    (cwd / ".mvn" / "maven.config").write_bytes(config.encode())
    group = rerun.MavenGroup("", str(tmp_path), [str(tmp_path / "mvn")], [], str(module))

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Unsafe maven.config reached subprocess.Popen")

    monkeypatch.setattr(rerun_worker.subprocess, "Popen", forbidden)
    log = tmp_path / "maven.log"
    assert rerun_worker._maven(group, [_planned("a")], "j", [], log,
                               time.monotonic() + 5, fallback) == (126, False)
    assert "maven.config" in log.read_text()


@pytest.mark.parametrize("config", [
    "", "\n# complete comment, not an inline one\n-Pci\n-Denv=ift\n-o\n-B\n",
    "-Dtag=value#literal\n-DskipTests\n-Dmaven.test.skip=true\n",
    "-Denv=ift\r\n-Pci\r\n",
])
def test_safe_config_uses_single_options_without_shell_reinterpretation(
    tmp_path: Path, config: str,
) -> None:
    (tmp_path / ".mvn").mkdir()
    (tmp_path / ".mvn" / "maven.config").write_bytes(config.encode())
    assert rerun.maven_config_error(tmp_path) == ""


def test_maven_config_lookup_stops_at_nearest_mvn_directory(tmp_path: Path) -> None:
    (tmp_path / ".mvn").mkdir()
    (tmp_path / ".mvn" / "maven.config").write_text("--settings=outer.xml\n")
    module = tmp_path / "module"
    (module / ".mvn").mkdir(parents=True)
    assert rerun.maven_config_error(module) == ""  # Maven never reads outer config here.
    (module / ".mvn" / "maven.config").write_text("--settings=inner.xml\n")
    assert rerun.maven_config_error(module)


def test_fake_maven_config_preserves_native_line_boundaries(tmp_path: Path) -> None:
    (tmp_path / ".mvn").mkdir()
    (tmp_path / ".mvn" / "maven.config").write_text(
        "# full comment\n-Dsafe=1\\\n--settings=chosen.xml\n-Dtag=a#b\n")
    assert skill_fake_maven._maven_config(tmp_path) == [
        "-Dsafe=1\\", "--settings=chosen.xml", "-Dtag=a#b"]


def test_maven_environment_keeps_test_settings_and_drops_secrets_and_injection() -> None:
    denied = {"ALLURE_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN", "JIRA_TOKEN",
              "TRACKER_TOKEN", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY",
              "QWEN_CODE_SESSION_ID", "MAVEN_ARGS", "MAVEN_OPTS", "JAVA_TOOL_OPTIONS",
              "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "NODE_OPTIONS", "PYTHONPATH", "SSH_AUTH_SOCK",
              "MAVEN_BASEDIR", "MAVEN_PROJECTBASEDIR", "MAVEN_CONFIG"}
    env = worker_env({**dict.fromkeys(denied, "secret-canary"), "TEST_PASSWORD": "test-password",
                      "PATH": "/bin", "JAVA_HOME": "/jdk"})
    assert env == {"TEST_PASSWORD": "test-password", "PATH": "/bin", "JAVA_HOME": "/jdk",
                   "MAVEN_SKIP_RC": "1"}


@pytest.mark.parametrize("parent_skip", [None, "", "0"])
def test_maven_startup_cannot_source_rc_to_restore_removed_arguments(
    tmp_path: Path, parent_skip: str | None,
) -> None:
    """A real child shell models the launcher's rc loading before Maven starts."""
    home = tmp_path / "home"
    home.mkdir()
    canary = tmp_path / "rc-executed"
    capture = tmp_path / "environment.txt"
    (home / ".mavenrc").write_text(
        'printf sourced > "$RC_CANARY"\n'
        'export MAVEN_ARGS="--settings=unapproved.xml"\n')
    launcher = tmp_path / "mvn"
    launcher.write_text(
        'if [ -z "$MAVEN_SKIP_RC" ]; then\n'
        '  if [ -f "$HOME/.mavenrc" ]; then . "$HOME/.mavenrc"; fi\n'
        'fi\n'
        'printf "%s\\n" "$MAVEN_SKIP_RC" "${MAVEN_ARGS-unset}" > "$ENV_CAPTURE"\n')
    env = {"PATH": "/bin", "HOME": str(home), "RC_CANARY": str(canary),
           "ENV_CAPTURE": str(capture)}
    subprocess.run(["/bin/sh", str(launcher)], env=env, check=True, timeout=5)
    assert canary.read_text() == "sourced"  # the fixture really executes without the guard
    assert capture.read_text().splitlines() == ["", "--settings=unapproved.xml"]
    canary.unlink()

    if parent_skip is not None:
        env["MAVEN_SKIP_RC"] = parent_skip
    env["MAVEN_ARGS"] = "--settings=parent.xml"
    subprocess.run(["/bin/sh", str(launcher)], env=worker_env(env), check=True, timeout=5)
    assert not canary.exists()
    assert capture.read_text().splitlines() == ["1", "unset"]


def test_maven_rc_guard_does_not_change_reviewer_cli_environment() -> None:
    from alla_skill_lib.child_env import inherited_env

    assert inherited_env({"MAVEN_SKIP_RC": "0", "OPENAI_API_KEY": "exported-model-key"}) == {
        "MAVEN_SKIP_RC": "0", "OPENAI_API_KEY": "exported-model-key"}


def test_job_state_rechecks_result_and_failed_after_worker_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Если воркер записал result.json или failed между проверкой файлов и _alive, итог не теряется."""
    files = JobFiles(tmp_path / "rerun")
    files.root.mkdir()
    ws.write_json(files.plan, {"job": "j1", "timeout": 60})

    def write_result_on_alive(target: JobFiles, timeout: int) -> bool:
        ws.write_json(target.result, {"job": "j1", "tests": []})
        return False

    monkeypatch.setattr(rerun, "_alive", write_result_on_alive)
    assert rerun.job_state(files).state == "done"

    files.result.unlink()

    def write_failed_on_alive(target: JobFiles, timeout: int) -> bool:
        target.failed.write_text("явная причина\n", encoding="utf-8")
        return False

    monkeypatch.setattr(rerun, "_alive", write_failed_on_alive)
    failed = rerun.job_state(files)
    assert failed.state == "failed" and failed.reason == "явная причина"


def test_start_job_publishes_plan_only_after_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """plan.json публикуется только после записи pid, чтобы параллельный job_state не видел план без pid."""
    run_root = tmp_path / "run"
    run_root.mkdir()
    paths = ws.RunPaths(run_root)
    files = rerun.job_files(paths)
    plan = rerun.Plan(tests=[_planned("a")], groups=[], attempts=1, project_root=str(tmp_path))
    seen_during_popen: dict[str, Any] = {}

    class FakeProc:
        pid = 424242

    def fake_popen(cmd: list[str], **kwargs: Any) -> FakeProc:
        seen_during_popen["plan_exists"] = files.plan.exists()
        seen_during_popen["staged"] = Path(cmd[-1])
        seen_during_popen["staged_exists"] = Path(cmd[-1]).is_file()
        return FakeProc()

    monkeypatch.setattr(rerun.subprocess, "Popen", fake_popen)
    job = rerun.start_job(paths, plan, 60, [])
    assert job is not None
    assert not seen_during_popen["plan_exists"]
    assert seen_during_popen["staged_exists"]
    assert not seen_during_popen["staged"].exists()
    assert files.pid.is_file() and files.plan.is_file()
    assert rerun_worker._read_plan(files, seen_during_popen["staged"])["job"] == job


def test_fallback_build_error_is_not_masked_by_reactor_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """После NOT_IN_REACTOR ошибка сборки в fallback-запуске не маскируется ошибкой реактора."""
    files, plan = _job(tmp_path, timeout=60, test=_planned("a"))
    plan["groups"][0]["module"] = "mod"
    plan["groups"][0]["select"] = ["-pl", "mod", "-am"]
    plan["groups"][0]["fallback_cwd"] = str(tmp_path / "mod")
    plan["tests"][0]["module"] = "mod"
    calls: list[bool] = []

    def fake_maven(group: Any, batch: Any, suffix: str, extra: list[str], log: Path,
                   deadline: float, fallback: bool) -> tuple[int, bool]:
        calls.append(fallback)
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as handle:
            if not fallback:
                handle.write(f"[ERROR] {rerun.NOT_IN_REACTOR} : mod\n".encode("utf-8"))
            else:
                handle.write(b"[ERROR] COMPILATION ERROR : missing symbol Foo\n")
        return 1, False

    monkeypatch.setattr(rerun_worker, "_maven", fake_maven)
    result = rerun_worker.execute(files, plan)
    assert calls == [False, True]
    assert result["build_errors"]["mod"] == ["COMPILATION ERROR : missing symbol Foo"]
    full_log = files.maven_log(1, "mod").read_text(encoding="utf-8")
    assert rerun.NOT_IN_REACTOR in full_log and "missing symbol Foo" in full_log


def test_render_running_polls_on_status_running_not_text_change() -> None:
    state = rerun.JobState("running", plan={"started": time.time()},
                           progress={"attempt": 1, "attempts": 3, "done": 1, "total": 2, "passed": 0})
    wait_cmd = "python3 alla_skill.py rerun --run /tmp/run --wait"
    text = rerun.render_running(state, waits=1, wait_command=wait_cmd)
    assert "STATUS: running" in text
    assert "пока ответ не сменится" not in text
    assert text.splitlines()[-1] == wait_cmd


def test_new_rerun_while_previous_is_running_under_max_waits_has_no_silence_conflict(
    nested_project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_fake_maven.install(nested_project / "autotests", {
        f"{ORDER}#createOrder": ["passed"], f"{ORDER}#updateOrder": ["passed"]}, sleep=3)
    run_dir, run, _ = _prepare(nested_project, capsys)
    monkeypatch.setattr(rerun, "WAIT_BUDGET", 0.0)

    out = _start(run_dir, capsys, _problem_of(run, 101))
    assert out.startswith("STATUS: running\n")
    waits_before = rerun.job_files(ws.RunPaths(run_dir)).waits.read_text(encoding="utf-8")

    again = _rerun(run_dir, capsys, "2")
    assert again.startswith("STATUS: running\nНовый перезапуск не начат")
    assert "Скажи это пользователю" in again
    assert "Пользователю пока ничего не пиши" not in again
    assert "--wait" not in again
    assert "ход и итог можно спросить позже: /alla:rerun" in again
    assert rerun.job_files(ws.RunPaths(run_dir)).waits.read_text(encoding="utf-8") == waits_before

    monkeypatch.setattr(rerun, "WAIT_BUDGET", 30.0)
    assert _rerun(run_dir, capsys, "--wait").startswith("STATUS: rerun_done")
