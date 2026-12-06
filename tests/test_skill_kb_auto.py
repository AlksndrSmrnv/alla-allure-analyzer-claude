"""Точно узнанная проблема разбирается по записи базы знаний, без модели."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from skill_fixtures import (  # noqa: F401
    project_fixture,
    testops_fixture,
)
from skill_factories import make_failed_test_summary
from skill_fake_testops import FakeTestOps, default_launch
from test_skill_flow import FEEDBACK, MARKDOWN_ANALYSIS, VALID_ANALYSIS, _finish, _next, _prepare, _run

from alla_core.models.clustering import ClusterSignature, FailureCluster
from alla_core.models.testops import FailedTestSummary
from alla_skill_lib.analysis_format import parse_analysis, validate_analysis
from alla_skill_lib.kb import KBRecord, cluster_evidence, cluster_signature, cluster_tests, match_cluster
from alla_skill_lib.known_issues import (
    KB_AUTO_STATE, auto_resolution, kb_auto_written, known_issue_analysis,
)
from alla_skill_lib.signature import (
    NO_LOG_ERRORS,
    SIGNATURE_VERSION,
    cluster_log_errors,
    log_errors_digest,
)

POOL = "java.lang.IllegalStateException: HikariPool-1 - Connection is not available"
TRACE = POOL + "\n\tat ru.company.orders.OrderTest.create(OrderTest.java:6)\n"


def _cluster(*messages: str, logs: tuple[str, ...] = ()) -> tuple[FailureCluster, dict[int, FailedTestSummary]]:
    tests = {
        number: make_failed_test_summary(
            test_result_id=number, name=f"test{number}", full_name=f"ru.company.OrderTest.test{number}",
            status_message=message, status_trace=message + "\n\tat ru.company.OrderTest.run(OrderTest.java:6)\n",
            log_snippet=logs[number - 1] if logs else None)
        for number, message in enumerate(messages, start=1)
    }
    cluster = FailureCluster(
        cluster_id="c1", label="l", signature=ClusterSignature(), member_test_ids=list(tests),
        member_count=len(tests), representative_test_id=1, example_message=messages[0],
    )
    return cluster, tests


def _record(signature: str | None, entry_id: str = "pool_1a2b3c4d", **kwargs: Any) -> KBRecord:
    kwargs.setdefault("confirmed_logs", [NO_LOG_ERRORS])  # подтверждали на падении без лога
    return KBRecord(
        id=entry_id, title=kwargs.pop("title", "Пул соединений БД исчерпан"), category="service",
        description=kwargs.pop("description", "Сервис заказов не получает соединение из пула."),
        resolution_steps=kwargs.pop("steps", ["Увеличить пул", "Найти утечку соединений"]),
        error_example=kwargs.pop("error_example", "HikariPool-1 - Connection is not available"),
        confirmed_signatures=kwargs.pop("confirmed_signatures", [signature] if signature else []),
        **kwargs,
    )


def _sources(message: str) -> dict[str, dict[str, Any]]:
    return {"S1": {"kind": "message", "text": message}, "S2": {"kind": "trace", "text": TRACE}}


def _decide(
    cluster: FailureCluster,
    tests: dict[int, FailedTestSummary],
    records: list[KBRecord],
    sources: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    signature = cluster_signature(cluster, tests)
    evidence = "\n".join(part for part in cluster_evidence(cluster, tests) if part)
    matches = match_cluster(records, signature, evidence, cluster_tests(cluster, tests))
    decision = auto_resolution(matches, records, cluster, tests,
                               sources if sources is not None else _sources(POOL),
                               log_errors_digest(cluster_log_errors(cluster, tests)))
    if decision is not None:  # тесты группы и признак — для next; здесь сверяем id и цитату
        assert decision.pop("members")
        assert decision.pop("fingerprint") == next(r for r in records if r.id == decision["id"]).error_example
    return decision


def test_exact_match_is_resolved_with_a_quote_of_its_fingerprint() -> None:
    cluster, tests = _cluster(POOL, POOL)
    record = _record(cluster_signature(cluster, tests))

    assert _decide(cluster, tests, [record]) == {"id": record.id, "quote": ["S1", POOL]}


@pytest.mark.parametrize("case", ["fingerprint_only", "two_exact", "no_steps", "other_member"])
def test_only_one_confirmed_record_for_every_member_resolves(case: str) -> None:
    other = "java.lang.NullPointerException: customer is null"
    cluster, tests = _cluster(POOL, POOL, other if case == "other_member" else POOL)
    signature = cluster_signature(cluster, tests)
    records = {
        "fingerprint_only": [_record(None)],
        "two_exact": [_record(signature), _record(signature, "pool_copy_9f8e7d6c")],
        "no_steps": [_record(signature, steps=[" "])],
        "other_member": [_record(signature)],
    }[case]

    # Тест с другой ошибкой — группа может быть смешанной (даже если он не пример задания):
    # однородность проверяет модель.
    assert _decide(cluster, tests, records) is None


def test_same_exception_with_other_errors_in_the_log_is_left_to_the_model() -> None:
    # Исключение называет причину само — лог в сигнатуру не входит, и у пула и NPE она одна.
    client = 'HttpServerErrorException$InternalServerError: 500 Internal Server Error: "submit failed"'
    pool = "2026-10-03 11:10:00 [ERROR] OrderRepository: HikariPool-7 - Connection is not available\n"
    npe = "2026-10-03 11:10:00 [ERROR] PromoService: NullPointerException: promo is null\n"
    cluster, tests = _cluster(client, client, logs=(pool, npe))
    pool_log = log_errors_digest(cluster_log_errors(cluster, tests))
    record = _record(cluster_signature(cluster, tests), error_example="submit failed",
                     confirmed_logs=[pool_log])
    assert cluster_signature(cluster.model_copy(update={"representative_test_id": 2}), tests) == \
        cluster_signature(cluster, tests)

    # В группе пул и NPE: модель.
    assert _decide(cluster, tests, [record], _sources(client)) is None
    same, same_tests = _cluster(client, client, logs=(pool, pool))
    assert _decide(same, same_tests, [record], _sources(client))
    # Следующий прогон: только NPE за тем же исключением — сигнатура та же, лог другой (ревью
    # Codex): запись подтверждали на логе пула, разбирает модель.
    npe_only, npe_tests = _cluster(client, client, logs=(npe, npe))
    assert cluster_signature(npe_only, npe_tests) == cluster_signature(same, same_tests)
    assert _decide(npe_only, npe_tests, [record], _sources(client)) is None
    # Когда авторазбор опирается на сервисный лог (log_digest != "none"), участник без
    # собственного лога не получает запись молча — однородность группы проверяет модель.
    partial, partial_tests = _cluster(client, client, logs=("", pool))
    assert log_errors_digest(cluster_log_errors(partial, partial_tests)) == pool_log
    assert _decide(partial, partial_tests, [_record(cluster_signature(partial, partial_tests),
                                                    error_example="submit failed",
                                                    confirmed_logs=[pool_log])],
                   _sources(client)) is None
    # Если у самого кластера ошибок в логе нет (NO_LOG_ERRORS), пустые логи участников совпадают.
    no_logs, no_log_tests = _cluster(client, client, logs=("", ""))
    assert log_errors_digest(cluster_log_errors(no_logs, no_log_tests)) == NO_LOG_ERRORS
    assert _decide(no_logs, no_log_tests, [_record(cluster_signature(no_logs, no_log_tests),
                                                   error_example="submit failed",
                                                   confirmed_logs=[NO_LOG_ERRORS])],
                   _sources(client))


def test_quote_falls_back_to_the_error_line_and_needs_text() -> None:
    cluster, tests = _cluster(POOL)
    record = _record(cluster_signature(cluster, tests), error_example="признака в данных нет")

    assert _decide(cluster, tests, [record]) == {"id": record.id, "quote": ["S1", POOL]}
    only_image = {"S1": {"kind": "image", "text": ""}}
    assert _decide(cluster, tests, [record], only_image) is None


def test_quote_without_guillemets_is_found_in_its_source() -> None:
    message = "Ошибка сервиса: «HikariPool-1 - Connection is not available» после 30 с"
    cluster, tests = _cluster(message)
    record = _record(cluster_signature(cluster, tests))
    sources = _sources(message)

    decision = _decide(cluster, tests, [record], sources)
    assert decision is not None and "«" not in decision["quote"][1]
    text = known_issue_analysis(record, (decision["quote"][0], decision["quote"][1]))
    analysis = parse_analysis(text)
    assert validate_analysis(analysis, Path("."), frozenset({record.id}), observed=True,
                             sources=sources, exact_kb={record.id: "приложение"}) == []


def test_analysis_from_a_record_passes_the_usual_check() -> None:
    cluster, tests = _cluster(POOL, POOL)
    record = _record(cluster_signature(cluster, tests))

    text = known_issue_analysis(record, ("S1", POOL), examples=2)
    analysis = parse_analysis(text)
    assert validate_analysis(analysis, Path("."), frozenset({record.id}), observed=True,
                             sources=_sources(POOL), examples=2,
                             exact_kb={record.id: "приложение"}) == []
    assert analysis.category == "приложение" and analysis.kb_ref == record.id
    assert analysis.consistency_kind == "same"
    assert analysis.cause_reason == record.description
    assert analysis.fix.splitlines() == ["1. Увеличить пул", "2. Найти утечку соединений"]


def test_kb_ownership_recovery_requires_script_template_and_matching_record() -> None:
    record = _record(None)
    text = known_issue_analysis(record, ("S1", POOL))
    entry = {"kb_auto": {"id": record.id}}
    assert kb_auto_written({}, "01", text, entry)
    assert kb_auto_written({KB_AUTO_STATE: {"02": "other"}}, "01", text, entry)
    assert not kb_auto_written({}, "01", text)
    assert not kb_auto_written({}, "01", text, {"kb_auto": {"id": "other"}})
    assert not kb_auto_written({}, "01", VALID_ANALYSIS + f"БАЗА ЗНАНИЙ: {record.id}\n", entry)
    assert not kb_auto_written({KB_AUTO_STATE: {"01": "other"}}, "01", text, entry)


# --- сквозные сценарии -------------------------------------------------------


def _remember_both(project: Path, capsys: pytest.CaptureFixture[str]) -> tuple[Path, str, str]:
    """Первый прогон: инженер подтвердил обе проблемы с данными."""
    run_dir, run, _ = _prepare(project, capsys)
    order, login = [entry["file_id"] for entry in run["clusters"] if not entry["auto"]]
    _finish(run_dir, capsys, {order: VALID_ANALYSIS, login: MARKDOWN_ANALYSIS})
    (run_dir / "feedback" / f"{order}.md").write_text(FEEDBACK, encoding="utf-8")
    assert _run(["remember", order, "--run", str(run_dir)], capsys)[1].startswith("STATUS: saved")
    out = _run(["remember", login, "--run", str(run_dir), "--from-analysis"], capsys)[1]
    assert out.startswith("STATUS: saved"), out
    return run_dir, order, login


def test_all_known_problems_finish_without_the_model(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _remember_both(project, capsys)

    FakeTestOps(default_launch(778)).install(monkeypatch)
    run_dir, run, out = _prepare(project, capsys, launch_id=778)

    # Все проблемы с данными известны: ни разборов, ни сводки модель не пишет.
    assert out.startswith("STATUS: done"), out
    assert sum(1 for entry in run["clusters"] if entry.get("kb_auto")) == 2
    assert not (run_dir / "summary_task.md").exists()
    summary = (run_dir / "summary.md").read_text(encoding="utf-8")
    assert summary.startswith("Все проблемы прогона с данными об ошибке уже известны")
    assert "(2 проблемы). Ещё у 1 проблемы нет данных об ошибке" in summary
    assert "Что делать: Передавать customer в запросе создания заказа." in summary
    assert "По базе знаний без агента: 2 известные проблемы" in out
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    assert len(state[KB_AUTO_STATE]) == 2

    # Сводку пишет скрипт из текущих записей при каждом next, а не по хэшу данных сводки: рецепт
    # записи вне первых групп в эти данные не входит, и правку его первого шага хэш бы не заметил
    # (ревью Codex). Сводка не та при тех же данных — переписана.
    (run_dir / "summary.md").write_text("Старая сводка.\n", encoding="utf-8")
    assert _next(run_dir, capsys).startswith("STATUS: done")
    assert (run_dir / "summary.md").read_text(encoding="utf-8") == summary
    from alla_skill_lib.kb import ProjectKB

    kb = ProjectKB(project / "alla-kb")
    records, _ = kb.load()
    record = next(r for r in records if "Передавать customer в запросе создания заказа" in r.resolution_steps)
    record.resolution_steps = ["Заполнять customer в фикстуре заказа."]
    kb.save(record)
    assert _next(run_dir, capsys).startswith("STATUS: done")
    summary = (run_dir / "summary.md").read_text(encoding="utf-8")
    assert "Что делать: Заполнять customer в фикстуре заказа." in summary
    assert not (run_dir / "summary_task.md").exists()


@pytest.mark.parametrize("state_content", [None, "", "{", "[]", "{}"])
@pytest.mark.parametrize("change", ["unchanged", "reject", "deleted", "updated"])
def test_scripted_kb_analysis_survives_state_loss(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], state_content: str | None, change: str,
) -> None:
    from alla_skill_lib import extension_data
    from alla_skill_lib import workspace as ws
    from alla_skill_lib.kb import ProjectKB
    from alla_skill_lib.problem_state import current_state

    _remember_both(project, capsys)
    FakeTestOps(default_launch(778)).install(monkeypatch)
    run_dir, run, out = _prepare(project, capsys, launch_id=778)
    assert out.startswith("STATUS: done"), out
    paths = ws.RunPaths(run_dir)
    entry = next(e for e in run["clusters"] if e.get("kb_auto"))
    file_id, entry_id = entry["file_id"], entry["kb_auto"]["id"]
    if state_content is None:
        paths.state_json.unlink()
    else:
        paths.state_json.write_text(state_content, encoding="utf-8")
    if change == "reject":
        code, out = _run(["reject", file_id, entry_id, "--run", str(run_dir)], capsys)
        assert code == 0, out
    elif change == "deleted":
        (Path(entry["kb_dir"]) / f"{entry_id}.json").unlink()
    elif change == "updated":
        kb = ProjectKB(Path(entry["kb_dir"]))
        record = kb.get(entry_id)
        assert record is not None
        record.resolution_steps = ["Уточнить настройки сервиса перед повторным запуском."]
        kb.save(record)

    # Снимок до next выбирает тот же диагноз, но ничего не пишет.
    before = paths.analysis(file_id).read_bytes()
    before_state = paths.state_json.read_bytes() if paths.state_json.exists() else None
    current = current_state(paths)
    problem = next(item for item in extension_data.snapshot(paths, {})["problems"]
                   if item["number"] == int(file_id))
    invalidated = change in {"reject", "deleted"}
    assert (file_id in current.known.auto) == (not invalidated)
    assert current.diagnoses[file_id].accepted == (not invalidated)
    assert problem["valid"] == (not invalidated)
    assert problem["category"] == current.diagnoses[file_id].category
    assert problem["cause"] == current.diagnoses[file_id].cause
    assert problem["fix"] == current.diagnoses[file_id].fix
    assert paths.analysis(file_id).read_bytes() == before
    assert (paths.state_json.read_bytes() if paths.state_json.exists() else None) == before_state
    if change == "updated":
        assert "Уточнить настройки" in current.diagnoses[file_id].fix

    out = _next(run_dir, capsys)
    if invalidated:
        assert out.startswith("STATUS: analyze"), out
        assert not paths.analysis(file_id).exists()
        assert str(paths.cluster_task(file_id)) in out
    else:
        assert out.startswith("STATUS: done"), out
        assert "разобрано по базе знаний" in paths.report.read_text(encoding="utf-8").lower()
        state = json.loads(paths.state_json.read_text(encoding="utf-8"))
        assert file_id in state[KB_AUTO_STATE]
        if change == "updated":
            assert "Уточнить настройки" in paths.analysis(file_id).read_text(encoding="utf-8")


def test_scripted_kb_hand_edit_with_saved_hash_is_not_overwritten(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from alla_skill_lib import workspace as ws
    from alla_skill_lib.problem_state import current_state

    _remember_both(project, capsys)
    FakeTestOps(default_launch(778)).install(monkeypatch)
    run_dir, run, _ = _prepare(project, capsys, launch_id=778)
    paths = ws.RunPaths(run_dir)
    entry = next(e for e in run["clusters"] if e.get("kb_auto"))
    path = paths.analysis(entry["file_id"])
    edited = path.read_text(encoding="utf-8").replace(
        "\nКАК ИСПРАВИТЬ:\n", "\nКАК ИСПРАВИТЬ:\n1. Проверить текущую версию сервиса.\n")
    path.write_text(edited, encoding="utf-8")
    assert entry["file_id"] not in current_state(paths).known.auto
    assert _next(run_dir, capsys).startswith("STATUS: summary")
    assert path.read_text(encoding="utf-8") == edited


def test_updated_record_rewrites_the_analysis_and_a_hand_edit_stays(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _, order, login = _remember_both(project, capsys)
    entry_id = next(path.stem for path in (project / "alla-kb").glob("*.json")
                    if "customer" in path.read_text(encoding="utf-8"))
    FakeTestOps(default_launch(778)).install(monkeypatch)
    run_dir, _, out = _prepare(project, capsys, launch_id=778)
    assert out.startswith("STATUS: done"), out

    # Инженер уточнил рецепт записи — разбор по ней переписывается, сводка тоже.
    (run_dir / "feedback" / f"{order}.md").write_text(
        FEEDBACK.replace("Передавать customer", "Заполнять customer"), encoding="utf-8")
    code, out = _run(["remember", order, "--entry", entry_id, "--run", str(run_dir)], capsys)
    assert code == 0 and out.startswith("STATUS: saved") and f"next {run_dir}" in out, out
    out = _next(run_dir, capsys)
    assert out.startswith("STATUS: done"), out
    analysis = (run_dir / "analyses" / f"{order}.md").read_text(encoding="utf-8")
    assert "1. Заполнять customer в запросе создания заказа" in analysis
    assert "Заполнять customer" in (run_dir / "summary.md").read_text(encoding="utf-8")

    # Разбор, который написал не скрипт, не перезаписывается — это уже разбор агента.
    edited = VALID_ANALYSIS + f"БАЗА ЗНАНИЙ: {entry_id}\n"
    (run_dir / "analyses" / f"{order}.md").write_text(edited, encoding="utf-8")
    out = _next(run_dir, capsys)
    assert out.startswith("STATUS: summary"), out  # уже не все проблемы разобраны по записям
    (run_dir / "summary.md").write_text("Итог.", encoding="utf-8")
    out = _next(run_dir, capsys)
    assert out.startswith("STATUS: done"), out
    assert (run_dir / "analyses" / f"{order}.md").read_text(encoding="utf-8") == edited
    assert "По базе знаний без агента: 1 известная проблема" in out


def test_fingerprint_match_is_analysed_by_the_model(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _, order, _ = _remember_both(project, capsys)
    for path in (project / "alla-kb").glob("*.json"):  # подтверждённых сигнатур и тестов нет
        data = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**data, "confirmed_signatures": [], "confirmed_tests": []}),
                        encoding="utf-8")

    FakeTestOps(default_launch(778)).install(monkeypatch)
    run_dir, run, out = _prepare(project, capsys, launch_id=778)
    entry = next(e for e in run["clusters"] if e["file_id"] == order)
    assert [m["origin"] for m in entry["kb"]] == ["fingerprint"] and "kb_auto" not in entry
    assert out.startswith("STATUS: analyze") and "по базе знаний" not in out
    assert "ПРИЗНАК НАЙДЕН" in (run_dir / "clusters" / f"{order}.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("lost_state", [False, True])
def test_review_counts_analyses_from_records_as_script_work(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    lost_state: bool,
) -> None:
    from alla_skill_lib import review
    from alla_skill_lib import workspace as ws
    from alla_skill_lib.review_model import select_problems

    _remember_both(project, capsys)
    FakeTestOps(default_launch(778)).install(monkeypatch)
    run_dir, _, _ = _prepare(project, capsys, launch_id=778)
    if lost_state:
        (run_dir / "state.json").unlink()

    facts = review.collect_facts(ws.RunPaths(run_dir))
    assert facts["size"]["manual"] == 0 and facts["size"]["kb_auto"] == 2
    assert facts["quality"]["analysed"] == 0 and select_problems(facts) == []
    assert "из них по базе знаний — 2" in review.render_report(facts)


# --- ответ инженера после отчёта -------------------------------------------------


def test_done_asks_once_which_analyses_are_right_and_saves_them_in_one_command(
    project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, run, _ = _prepare(project, capsys)
    order, login = [entry["file_id"] for entry in run["clusters"] if not entry["auto"]]
    out = _finish(run_dir, capsys, {order: VALID_ANALYSIS, login: MARKDOWN_ANALYSIS})
    assert "«Какие разборы верны? Сохраню их в базу знаний" in out
    assert f"Проблемы: {int(order)}, {int(login)}." in out
    # Команда — с местом для верных номеров: готовая со всеми сохранила бы и неверный разбор.
    assert f"remember N1 N2 --run {run_dir} --from-analysis" in out
    assert f"«верны все» — {int(order)} {int(login)}." in out
    # Вопрос — первым после отчёта, до правок и перезапуска.
    after = out.split("После отчёта:", 1)[1]
    assert after.lstrip().startswith("- Сохранить разборы в базу знаний")

    code, out = _run(["remember", str(int(order)), str(int(login)), "--run", str(run_dir),
                      "--from-analysis"], capsys)
    assert code == 0 and out.startswith("STATUS: saved"), out
    assert "Запомнено в базе знаний проблем: 2 из 2." in out
    assert "напомни закоммитить папку alla-kb/" in out
    records = [json.loads(path.read_text(encoding="utf-8")) for path in (project / "alla-kb").glob("*.json")]
    assert len(records) == 2
    # Какой лог видел инженер, подтверждая: без того же лога разбора без модели не будет.
    digests = {entry["log_digest"] for entry in run["clusters"] if not entry["auto"]}
    assert {log for record in records for log in record["confirmed_logs"]} == digests
    # Сохранённое второй раз не спрашиваем.
    out = _next(run_dir, capsys)
    assert out.startswith("STATUS: done") and "Какие разборы верны?" not in out


def test_remember_many_saves_what_it_can_and_names_the_rest(
    project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, run, _ = _prepare(project, capsys)
    order, login = [entry["file_id"] for entry in run["clusters"] if not entry["auto"]]
    _finish(run_dir, capsys, {order: VALID_ANALYSIS, login: MARKDOWN_ANALYSIS})
    (run_dir / "analyses" / f"{login}.md").write_text("ПРИЧИНА: окружение — стенд\n", encoding="utf-8")

    code, out = _run(["remember", order, login, "--run", str(run_dir), "--from-analysis"], capsys)
    assert code == 0 and out.startswith("STATUS: saved"), out
    assert "Запомнено в базе знаний проблем: 1 из 2." in out
    assert f"Не сохранены проблемы {int(login)}" in out and "без --from-analysis" in out
    assert f"- Проблема {int(login)}: разбор проблемы не прошёл проверку формата" in out
    assert "Затем выполни" not in out  # команды отказа по одной проблеме не вкладываются

    # Разбор уже сохранён в записи, но на неё не ссылается: отказ «уже подтверждали» — без
    # команды обновления записи (ревью Codex: без оговорки рядом модель выполнила бы её).
    code, out = _run(["remember", order, login, "--run", str(run_dir), "--from-analysis"], capsys)
    assert code == 1 and out.startswith("STATUS: error"), out
    assert f"- Проблема {int(order)}: Эту ошибку уже подтверждали в записи «" in out
    assert "--entry" not in out and "Чтобы обновить" not in out

    # Не сохранилось ничего — отказ со списком замечаний, без команд.
    (run_dir / "analyses" / f"{order}.md").write_text("ПРИЧИНА: тест — ожидание\n", encoding="utf-8")
    code, out = _run(["remember", login, order, "--run", str(run_dir), "--from-analysis"], capsys)
    assert code == 1 and out.startswith("STATUS: error"), out
    assert "Затем выполни" not in out and out.count("- Проблема ") == 2

    code, out = _run(["remember", order, login, "--run", str(run_dir)], capsys)
    assert code == 1 and out.startswith("STATUS: error") and "только с --from-analysis" in out
    code, out = _run(["remember", order, "9", "--run", str(run_dir), "--from-analysis"], capsys)
    assert code == 1 and "нет проблем №9" in out


def _known_by_fingerprint(project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
                          category: str = "service") -> tuple[Path, str, Path]:
    """Запись базы знаний, которая узнаёт проблему заказа только по признаку."""
    _, run, _ = _prepare(project, capsys)
    order = next(entry for entry in run["clusters"] if not entry["auto"])
    record = {
        "id": "order_npe_1a2b3c4d", "title": "NPE в OrderService", "category": category,
        "description": "Сервис заказов не проверяет customer.",
        "resolution_steps": ["Передавать customer"], "error_example": order["fingerprint"],
    }
    path = project / "alla-kb" / f"{record['id']}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    FakeTestOps(default_launch(778)).install(monkeypatch)
    run_dir, run2, _ = _prepare(project, capsys, launch_id=778)
    entry = next(e for e in run2["clusters"] if e["file_id"] == order["file_id"])
    assert [(m["id"], m["origin"]) for m in entry["kb"]] == [(record["id"], "fingerprint")]
    return run_dir, order["file_id"], path


def test_confirmed_analysis_of_a_known_problem_confirms_its_record(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, order, path = _known_by_fingerprint(project, capsys, monkeypatch)
    before = json.loads(path.read_text(encoding="utf-8"))
    login = next(e["file_id"] for e in json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["clusters"]
                 if not e["auto"] and e["file_id"] != order)
    _finish(run_dir, capsys, {order: VALID_ANALYSIS + f"БАЗА ЗНАНИЙ: {before['id']}\n",
                              login: MARKDOWN_ANALYSIS})

    code, out = _run(["remember", order, "--run", str(run_dir), "--from-analysis"], capsys)
    assert code == 0 and out.startswith("STATUS: saved"), out
    assert f"(запись подтверждена): {before['id']}" in out
    after = json.loads(path.read_text(encoding="utf-8"))
    entry = next(e for e in json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["clusters"]
                 if e["file_id"] == order)
    assert after["confirmed_signatures"] == [entry["signature"]] and after["confirmed_tests"]
    # Текст записи — слова инженера, а не разбора; дубля нет.
    assert {key: after[key] for key in ("title", "description", "resolution_steps", "error_example")} == {
        key: before[key] for key in ("title", "description", "resolution_steps", "error_example")}
    assert [p.name for p in (project / "alla-kb").glob("*.json")] == [path.name]


def test_known_record_with_another_category_is_not_confirmed(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, order, path = _known_by_fingerprint(project, capsys, monkeypatch, category="env")
    (run_dir / "analyses" / f"{order}.md").write_text(
        VALID_ANALYSIS + "БАЗА ЗНАНИЙ: order_npe_1a2b3c4d\n", encoding="utf-8")

    code, out = _run(["remember", order, "--run", str(run_dir), "--from-analysis"], capsys)
    assert code == 0 and out.startswith("STATUS: fix"), out
    assert "ссылается на известную проблему «order_npe_1a2b3c4d» с категорией «окружение»" in out
    assert json.loads(path.read_text(encoding="utf-8")).get("confirmed_signatures", []) == []


def test_question_lists_merged_problems_apart() -> None:
    from alla_skill_lib import cli
    from alla_skill_lib.workspace import RunPaths

    lines = cli._kb_question(RunPaths(Path("/r")), ["01", "03"], [["04", "05", "08"]])
    assert "Проблемы: 1, 3 и «Проблема 4 и 5 и 8»." in lines[0]
    assert any("remember N1 N2 --run /r --from-analysis" in line and "«верны все» — 1 3." in line
               for line in lines)
    assert any("«Проблема 4 и 5 и 8» (объединил агент) — не --from-analysis" in line for line in lines)
    assert cli._kb_question(RunPaths(Path("/r")), [], []) == []


def test_question_keeps_problems_with_a_fix_apart() -> None:
    from alla_skill_lib import cli
    from alla_skill_lib.known_issues import KnownIssues
    from alla_skill_lib.related import Related, RelatedGroup
    from alla_skill_lib.workspace import RunPaths

    run = {"project_root": ".", "clusters": [{"file_id": f"0{n}", "auto": False} for n in (1, 2, 3)]}
    analyses = {f"0{n}": parse_analysis(VALID_ANALYSIS) for n in (1, 2, 3)}
    related = Related([RelatedGroup(["01", "02", "03"], "пул", 3)])
    paths = RunPaths(Path("/r"))

    def offer(separate: set[str]) -> tuple[list[str], list[list[str]]]:
        return cli._kb_offer(paths, run, analyses, set(), KnownIssues(), set(), related, separate)

    assert offer(set()) == ([], [["01", "02", "03"]])
    # У проблем с правкой агента в отчёте свой пункт и своя команда apply — вопрос называет их
    # так же, отдельно (ревью Codex).
    assert offer({"02"}) == (["02"], [["01", "03"]])
    assert offer({"01", "02"}) == (["01", "02", "03"], [])


def test_remember_many_names_a_problem_without_analysis(
    project: Path, testops: FakeTestOps, capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir, run, _ = _prepare(project, capsys)
    order, login = [entry["file_id"] for entry in run["clusters"] if not entry["auto"]]
    (run_dir / "analyses" / f"{order}.md").write_text(VALID_ANALYSIS, encoding="utf-8")

    code, out = _run(["remember", order, login, "--run", str(run_dir), "--from-analysis"], capsys)
    assert code == 0 and out.startswith("STATUS: saved"), out
    assert "Запомнено в базе знаний проблем: 1 из 2." in out
    assert f"- Проблема {int(login)}: У проблемы №{int(login)} ещё нет разбора агента" in out


def test_known_problem_with_an_unseen_log_is_asked_and_learns_it(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _, order, _ = _remember_both(project, capsys)
    path = next(path for path in (project / "alla-kb").glob("*.json")
                if "customer" in path.read_text(encoding="utf-8"))
    data = json.loads(path.read_text(encoding="utf-8"))
    # Запись подтверждали до отпечатков лога (или на другом логе): точно, но не без модели.
    path.write_text(json.dumps({**data, "confirmed_logs": []}, ensure_ascii=False), encoding="utf-8")

    FakeTestOps(default_launch(778)).install(monkeypatch)
    run_dir, run, out = _prepare(project, capsys, launch_id=778)
    entry = next(e for e in run["clusters"] if e["file_id"] == order)
    assert entry["kb"][0]["origin"] == "exact" and "kb_auto" not in entry
    assert out.startswith("STATUS: analyze") and f"clusters/{order}.md" in out
    out = _finish(run_dir, capsys, {order: VALID_ANALYSIS + f"БАЗА ЗНАНИЙ: {data['id']}\n"})
    assert f"Проблемы: {int(order)}." in out  # спрашиваем: подтверждение добавит этот лог

    code, out = _run(["remember", order, "--run", str(run_dir), "--from-analysis"], capsys)
    assert code == 0 and "(запись подтверждена)" in out, out
    assert json.loads(path.read_text(encoding="utf-8"))["confirmed_logs"] == [entry["log_digest"]]
    FakeTestOps(default_launch(779)).install(monkeypatch)
    _, run3, out = _prepare(project, capsys, launch_id=779)
    assert next(e for e in run3["clusters"] if e["file_id"] == order)["kb_auto"]["id"] == data["id"]


def test_representative_is_checked_by_its_own_test_after_a_version_change() -> None:
    # Хэш записи — прежней версии: точное узнавание держится на тесте. В записи тест второго
    # участника, а не представителя — кластер узнаётся «точно», но представитель — нет.
    cluster, tests = _cluster(POOL, POOL)
    old = f"v{SIGNATURE_VERSION - 1}:{'0' * 64}"
    other = _record(None, confirmed_signatures=[old], confirmed_tests=["ru.company.OrderTest.test2"])
    both = _record(None, confirmed_signatures=[old],
                   confirmed_tests=["ru.company.OrderTest.test1", "ru.company.OrderTest.test2"])

    signature = cluster_signature(cluster, tests)
    evidence = "\n".join(part for part in cluster_evidence(cluster, tests) if part)
    assert [m["origin"] for m in match_cluster([other], signature, evidence,
                                                cluster_tests(cluster, tests))] == ["exact"]
    assert _decide(cluster, tests, [other]) is None
    assert _decide(cluster, tests, [both]) is not None


def test_next_drops_the_resolution_when_a_member_signature_is_rejected(tmp_path: Path) -> None:
    from alla_skill_lib.kb import ProjectKB
    from alla_skill_lib.known_issues import _exact_now

    kb = ProjectKB(tmp_path / "alla-kb")
    record = _record("v11:rep", confirmed_logs=["none"])
    record.confirmed_signatures.append("v11:other")
    kb.save(record)
    entry = {"file_id": "01", "cluster_id": "c1", "kb_dir": str(kb.directory), "signature": "v11:rep",
             "log_digest": "none",
             "kb_auto": {"id": record.id, "quote": ["S1", POOL], "fingerprint": record.error_example,
                         "members": [["v11:other", "ru.T.other", False], ["v11:rep", "ru.T.rep", True]]}}
    assert _exact_now(entry, record.id) is not None
    # Признак правили руками: подтверждённым сигнатурам он не нужен — разбор остаётся.
    record.error_example = "Connection is not available"
    kb.save(record)
    assert _exact_now(entry, record.id) is not None

    # Сигнатуру другого теста группы отвергли (разбор другой проблемы): разбор группы снимается.
    record.reject("v11:other")
    kb.save(record)
    assert _exact_now(entry, record.id) is None


def test_next_checks_each_member_by_its_own_test_after_a_version_change(tmp_path: Path) -> None:
    from alla_skill_lib.kb import ProjectKB
    from alla_skill_lib.known_issues import _exact_now

    # Хэши записи — прежней версии: точное узнавание держится на тестах участников.
    old = f"v{SIGNATURE_VERSION - 1}:{'0' * 64}"
    kb = ProjectKB(tmp_path / "alla-kb")
    record = _record(None, confirmed_signatures=[old], confirmed_tests=["ru.T.first", "ru.T.second"])
    kb.save(record)
    entry = {"file_id": "01", "cluster_id": "c1", "kb_dir": str(kb.directory), "signature": "v11:a",
             "log_digest": "none",
             "kb_auto": {"id": record.id, "quote": ["S1", POOL], "fingerprint": record.error_example,
                         "members": [["v11:a", "ru.T.first", True], ["v11:a", "ru.T.second", True]]}}
    assert _exact_now(entry, record.id) is not None

    # Один тест переназначили другой записи (remember --entry в другом разборе): тест второго
    # участника не подтверждает первого (ревью Codex).
    record.confirmed_tests = ["ru.T.second"]
    kb.save(record)
    assert _exact_now(entry, record.id) is None


def test_next_drops_a_resolution_by_tests_when_the_fingerprint_is_edited(tmp_path: Path) -> None:
    from alla_skill_lib.kb import ProjectKB
    from alla_skill_lib.known_issues import _exact_now

    # Узнавание по тестам держится на признаке в данных каждого теста. Признак правили руками
    # (например, кадр стека только первого теста): у next — данные одного представителя, сверить
    # остальных не с чем — разбор снимается, его делает модель (ревью Codex).
    old = f"v{SIGNATURE_VERSION - 1}:{'0' * 64}"
    kb = ProjectKB(tmp_path / "alla-kb")
    record = _record(None, confirmed_signatures=[old], confirmed_tests=["ru.T.first", "ru.T.second"])
    kb.save(record)
    entry = {"file_id": "01", "cluster_id": "c1", "kb_dir": str(kb.directory), "signature": "v11:a",
             "log_digest": "none",
             "kb_auto": {"id": record.id, "quote": ["S1", POOL], "fingerprint": record.error_example,
                         "members": [["v11:a", "ru.T.first", True], ["v11:a", "ru.T.second", True]]}}
    assert _exact_now(entry, record.id) is not None
    record.error_example = "HikariPool-1 - Connection is not available\nat ru.T.first(T.java:6)"
    kb.save(record)
    assert _exact_now(entry, record.id) is None

    # Признака не было в данных одного из тестов при prepare — по тесту он и не узнаётся.
    record.error_example = str(entry["kb_auto"]["fingerprint"])
    kb.save(record)
    entry["kb_auto"]["members"][1][2] = False
    assert _exact_now(entry, record.id) is None


def test_analysis_from_a_record_names_the_missing_operation_log() -> None:
    cluster, tests = _cluster(POOL)
    record = _record(cluster_signature(cluster, tests))
    analysis = parse_analysis(known_issue_analysis(record, ("S1", POOL), log_not_found=True))
    assert validate_analysis(analysis, Path("."), frozenset({record.id}), observed=True,
                             sources=_sources(POOL), log_not_found=True,
                             exact_kb={record.id: "приложение"}) == []


def _http(error: str, request: str) -> str:
    return (f"--- [HTTP: response.json] ---\nКорреляция: rqUID={request}\nHTTP статус: 500\n"
            f"errorMessage: {error}\n")


def test_other_http_response_behind_the_same_error_is_left_to_the_model() -> None:
    # Ошибка называет причину сама — сигнатура не берёт ни лог, ни HTTP-ответ, и у «счёт
    # закрыт» и «не хватает средств» она одна; отличает их отпечаток лога (ревью Codex).
    error = "ru.bank.payments.TransferRejectedException: transfer rejected"
    closed, closed_tests = _cluster(error, error, logs=(_http("account is closed", "rq-1001"),
                                                        _http("account is closed", "rq-2002")))
    record = _record(cluster_signature(closed, closed_tests), error_example=error,
                     confirmed_logs=[log_errors_digest(cluster_log_errors(closed, closed_tests))])
    # Корреляция у каждого запроса своя — она отпечаток не меняет.
    assert _decide(closed, closed_tests, [record], _sources(error))

    funds, funds_tests = _cluster(error, error, logs=(_http("insufficient funds", "rq-3003"),
                                                      _http("insufficient funds", "rq-4004")))
    assert cluster_signature(funds, funds_tests) == cluster_signature(closed, closed_tests)
    assert _decide(funds, funds_tests, [record], _sources(error)) is None
    mixed, mixed_tests = _cluster(error, error, logs=(_http("account is closed", "rq-5005"),
                                                      _http("insufficient funds", "rq-6006")))
    assert _decide(mixed, mixed_tests, [record], _sources(error)) is None

    # Общий ассерт кода — симптом: с v12 ответ различает уже сигнатура.
    status = "java.lang.AssertionError: expected: <200> but was: <500>"
    assert (cluster_signature(*_cluster(status, logs=(_http("account is closed", "rq-1"),)))
            != cluster_signature(*_cluster(status, logs=(_http("insufficient funds", "rq-1"),))))


def test_each_member_is_checked_without_rereading_every_log(monkeypatch: pytest.MonkeyPatch) -> None:
    from alla_skill_lib import signature as signature_module
    from alla_skill_lib.signature import as_representatives

    # Тест без своего лога во главе берёт лог у участников: лог признака — первый, лог
    # сигнатуры — самый содержательный. Кластер из теста и этих участников даёт то же, что
    # вся группа; тест со своим логом — только он сам.
    status = "java.lang.AssertionError: expected: <200> but was: <500>"
    plain = "2026-10-03 11:10:00 [INFO] OrderService: order accepted\n"
    pool = "2026-10-03 11:10:00 [ERROR] OrderRepository: HikariPool-7 - Connection is not available\n"
    cluster, tests = _cluster(status, status, status, status, logs=("", plain, pool, ""))
    views = list(as_representatives(cluster, tests))
    assert [view.member_test_ids for view in views] == [[1, 2, 3], [2], [3], [4, 2, 3]]
    for alone in views:
        whole = cluster.model_copy(update={"representative_test_id": alone.representative_test_id})
        assert cluster_signature(alone, tests) == cluster_signature(whole, tests)
        assert cluster_evidence(alone, tests) == cluster_evidence(whole, tests)

    # Большая известная группа: логи очищаются линейно, а не для каждого теста — все (ревью
    # Codex: 600 тестов — 3 с на кластер).
    big, big_tests = _cluster(*[POOL] * 40, logs=(pool,) * 40)
    record = _record(cluster_signature(big, big_tests),
                     confirmed_logs=[log_errors_digest(cluster_log_errors(big, big_tests))])
    calls = 0
    evidence_of = signature_module._log_evidence

    def counted(summary: FailedTestSummary) -> str:
        nonlocal calls
        calls += 1
        return evidence_of(summary)

    monkeypatch.setattr(signature_module, "_log_evidence", counted)
    assert _decide(big, big_tests, [record])
    assert calls < 20 * len(big_tests)
