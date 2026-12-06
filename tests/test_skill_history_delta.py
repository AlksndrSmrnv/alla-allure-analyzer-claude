"""Сравнение прогонов по локальной истории: новые, повторяющиеся, выросшие и ушедшие проблемы."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from skill_fake_testops import FakeTestOps, default_launch, green_launch
from skill_fixtures import project_fixture, testops_fixture  # noqa: F401
from test_skill_flow import (
    MARKDOWN_ANALYSIS,
    VALID_ANALYSIS,
    _finish,
    _full_report,
    _next,
    _prepare,
    _run,
)
from test_skill_report import (
    APP,
    DATA,
    ENV,
    TEST,
    UNKNOWN,
    _proposal,
    _render,
    _run as make_report_run,
    _section,
)

from alla_skill_lib import history, report
from alla_skill_lib.analysis_format import parse_analysis
from alla_skill_lib.workspace import RunPaths


def _hist_row(
    launch_id: int,
    file_id: str = "01",
    *,
    date: str = "2026-10-01",
    created_at: str | None = None,
    run: str | None = None,
    signature: str | None = "v13:sig1",
    module: str = "",
    project_id: int | None = 5,
    label: str = "OrderService NPE",
    category: str | None = "приложение",
    cause: str | None = "СЕКРЕТНАЯ_ДОГАДКА_МОДЕЛИ_ИЗ_ПРОШЛОГО",
    members: int = 3,
    kb_entry: str | None = None,
    green: bool = False,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "date": date,
        "launch_id": launch_id,
        "run": run or f"{launch_id}-{date}",
        "file_id": history.GREEN_FILE_ID if green else file_id,
        "signature": None if green else signature,
        "module": module,
        "label": label,
        "category": None if green else category,
        "cause": None if green else cause,
        "members": 0 if green else members,
        "kb_entry": None if green else kb_entry,
    }
    if project_id is not None:
        row["project_id"] = project_id
    if created_at is not None:
        row["created_at"] = created_at
    if green:
        row["green"] = True
    return row


def _cluster_entry(
    file_id: str,
    *,
    signature: str | None = "v13:sig1",
    member_count: int = 3,
    module: str = "",
    auto: bool = False,
    kb: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "signature": signature,
        "member_count": member_count,
        "module": module,
        "auto": auto,
        "kb": kb or [],
    }


# --- history.py: project_id, green runs, launch_delta -------------------------------


def test_history_project_id_isolation_and_backward_compatibility(tmp_path: Path) -> None:
    legacy_row = _hist_row(100, date="2026-10-01", signature="v13:a", project_id=None)
    assert "project_id" not in legacy_row
    proj5_row = _hist_row(101, date="2026-10-02", signature="v13:a", project_id=5)
    proj7_row = _hist_row(102, date="2026-10-03", signature="v13:a", project_id=7)
    green_row = _hist_row(103, date="2026-10-04", project_id=5, green=True)
    history.append_run(tmp_path, [legacy_row, proj5_row, proj7_row, green_row])

    loaded = history.load_history(tmp_path)
    assert len(loaded) == 4

    # Проект 5 видит старую строку без project_id и проект 5, но НЕ проект 7 и НЕ зелёный прогон.
    rec5 = history.recurrence(loaded, launch_id=200, signature="v13:a", kb_ids=set(), project_id=5)
    assert rec5 == {"launches": 2, "first_date": "2026-10-01", "last_date": "2026-10-02"}

    # Проект 7 видит старую строку без project_id и проект 7, но НЕ проект 5.
    rec7 = history.recurrence(loaded, launch_id=200, signature="v13:a", kb_ids=set(), project_id=7)
    assert rec7 == {"launches": 2, "first_date": "2026-10-01", "last_date": "2026-10-03"}

    # Без project_id (обратная совместимость) считаются все незелёные.
    rec_any = history.recurrence(loaded, launch_id=200, signature="v13:a", kb_ids=set())
    assert rec_any is not None and rec_any["launches"] == 3


def test_run_records_and_green_run_records_include_project_id(tmp_path: Path) -> None:
    failed_run = {
        "launch_id": 10,
        "launch_name": "Nightly",
        "created_at": "2026-10-05T09:00:00",
        "project_id": 42,
        "clusters": [
            {"file_id": "01", "signature": "v13:x", "module": "orders", "label": "NPE", "member_count": 2},
        ],
    }
    recs = history.run_records(failed_run, {}, set(), "10-20261005-090000")
    assert len(recs) == 1
    assert recs[0]["project_id"] == 42
    assert recs[0]["created_at"] == "2026-10-05T09:00:00"
    assert history.green_run_records(failed_run, "10-20261005-090000") == []

    green_run = {
        "launch_id": 11,
        "launch_name": "Nightly",
        "created_at": "2026-10-06T09:00:00",
        "project_id": 42,
        "project_module": "orders",
        "clusters": [],
    }
    grecs = history.green_run_records(green_run, "11-20261006-090000")
    assert len(grecs) == 1
    assert grecs[0]["green"] is True
    assert grecs[0]["project_id"] == 42
    assert grecs[0]["module"] == "orders"
    assert grecs[0]["file_id"] == history.GREEN_FILE_ID

    history.append_changed_run(tmp_path, grecs)
    size_after_first = (tmp_path / history.HISTORY_FILE).stat().st_size
    history.append_changed_run(tmp_path, grecs)
    assert (tmp_path / history.HISTORY_FILE).stat().st_size == size_after_first
    assert len(history.load_history(tmp_path)) == 1


def test_launch_delta_classifies_new_recurring_grown_and_resolved() -> None:
    rows = [
        _hist_row(100, "01", date="2026-10-01", signature="v13:stay", members=3, label="Order NPE"),
        _hist_row(100, "02", date="2026-10-01", signature="v13:grow", members=3, label="DB pool"),
        _hist_row(
            100, "03", date="2026-10-01", signature="v13:gone", members=5,
            label="Auth 503", category="окружение", kb_entry="auth_down",
        ),
        _hist_row(99, "01", date="2026-09-25", signature="v13:grow", members=2, label="DB pool"),
    ]
    clusters = [
        _cluster_entry("01", signature="v13:stay", member_count=3),
        _cluster_entry("02", signature="v13:grow", member_count=12),
        _cluster_entry("03", signature="v13:fresh", member_count=4),
        _cluster_entry("04", signature=None, member_count=1, auto=True),
    ]

    delta = history.launch_delta(rows, launch_id=101, clusters=clusters, project_id=5)
    assert delta is not None
    assert delta["baseline_launch_id"] == 100
    assert delta["baseline_date"] == "2026-10-01"
    assert delta["baseline_green"] is False
    assert delta["explicit"] is False
    assert delta["counts"] == {"new": 1, "recurring": 2, "grown": 1, "resolved": 1}

    assert delta["clusters"]["01"] == {
        "status": "recurring", "launches": 1, "first_date": "2026-10-01",
        "prev_members": 3, "baseline_members": {"01": 3}, "members": 3, "grown": False,
    }
    assert delta["clusters"]["02"] == {
        "status": "recurring", "launches": 2, "first_date": "2026-09-25",
        "prev_members": 3, "baseline_members": {"02": 3}, "members": 12, "grown": True,
    }
    assert delta["clusters"]["03"] == {"status": "new", "members": 4}
    # Кластер без данных (auto) не помечается ложно как «новый» против незелёного прогона.
    assert "04" not in delta["clusters"]

    assert delta["resolved"] == [{
        "file_id": "03",
        "label": "Auth 503",
        "members": 5,
        "category": "окружение",
        "kb_entry": "auth_down",
    }]
    # Прошлый вывод модели cause в дельту не попадает.
    assert "СЕКРЕТНАЯ_ДОГАДКА" not in json.dumps(delta, ensure_ascii=False)


def test_launch_delta_does_not_skip_green_launch_and_isolates_projects() -> None:
    rows = [
        _hist_row(100, "01", date="2026-10-01", signature="v13:a", module="orders", project_id=5),
        # Зелёный прогон того же проекта 5 (module="" потому что 0 упавших тестов).
        _hist_row(101, date="2026-10-02", module="", project_id=5, green=True),
        # Чужой проект 7 — не должен сбивать сравнение проекта 5.
        _hist_row(102, "01", date="2026-10-03", signature="v13:other", module="orders", project_id=7),
    ]
    delta = history.launch_delta(
        rows,
        launch_id=103,
        clusters=[
            _cluster_entry("01", signature="v13:a", member_count=2, module="orders"),
            _cluster_entry("02", signature=None, member_count=1, module="orders", auto=True),
        ],
        project_id=5,
    )
    assert delta is not None
    assert delta["baseline_launch_id"] == 101
    assert delta["baseline_green"] is True
    assert delta["counts"] == {"new": 2, "recurring": 0, "grown": 0, "resolved": 0}
    assert delta["clusters"]["01"]["status"] == "new"
    assert delta["clusters"]["02"]["status"] == "new"

    # Явный --compare 100 перескакивает зелёный #101 и сравнивает с #100.
    explicit = history.launch_delta(
        rows,
        launch_id=103,
        clusters=[_cluster_entry("01", signature="v13:a", member_count=6, module="orders")],
        project_id=5,
        compare_launch_id=100,
    )
    assert explicit is not None
    assert explicit["baseline_launch_id"] == 100
    assert explicit["baseline_green"] is False
    assert explicit["explicit"] is True
    assert explicit["clusters"]["01"]["status"] == "recurring"
    assert explicit["clusters"]["01"]["grown"] is True


def test_launch_delta_matches_confirmed_kb_entry_only_and_ignores_fingerprint_guess() -> None:
    rows = [
        _hist_row(100, "01", date="2026-10-01", signature="v12:old", kb_entry="db_pool", members=2),
        _hist_row(100, "02", date="2026-10-01", signature="v12:old2", kb_entry="other_kb", members=4),
    ]
    clusters = [
        _cluster_entry(
            "01", signature="v13:new_sig", member_count=5,
            kb=[{"id": "db_pool", "origin": "exact"}],
        ),
        _cluster_entry(
            "02", signature="v13:another_sig", member_count=1,
            kb=[{"id": "other_kb", "origin": "fingerprint"}],  # неподтверждённое совпадение
        ),
    ]
    delta = history.launch_delta(rows, launch_id=101, clusters=clusters, project_id=5)
    assert delta is not None
    assert delta["clusters"]["01"]["status"] == "recurring"
    assert delta["clusters"]["01"]["grown"] is True
    assert delta["clusters"]["01"]["prev_members"] == 2
    assert delta["clusters"]["02"]["status"] == "new"
    assert [item["kb_entry"] for item in delta["resolved"]] == ["other_kb"]


def test_launch_delta_redacts_secrets_in_resolved_labels_and_picks_latest_run() -> None:
    rows = [
        # Старый прогон 100, два запуска (второй --fresh заменяет первый).
        _hist_row(
            100, "01", date="2026-10-01", created_at="2026-10-01T10:00:00",
            run="100-first", signature="v13:stale", label="Stale from first run",
        ),
        _hist_row(
            100, "01", date="2026-10-01", created_at="2026-10-01T11:00:00",
            run="100-second", signature="v13:secret",
            label="HTTP 401 Authorization: Bearer top_secret_token_999",
            members=4, category="приложение",
        ),
        _hist_row(
            100, "02", date="2026-10-01", created_at="2026-10-01T11:00:00",
            run="100-second", signature="v13:pw",
            label="DB error password=hunter2 on connect",
            members=2, category="окружение",
        ),
        # Прогон 101 новее (12:00), но потом запись 100 обновили в конце файла — 101 должен остаться базой!
        _hist_row(
            101, "01", date="2026-10-01", created_at="2026-10-01T12:00:00",
            run="101-main", signature="v13:latest",
            label="GET https://admin:superpass@db.internal/orders failed",
            members=3,
        ),
    ]
    # Допишем обновлённую строку 100 в конец списка (как после remember/reject).
    rows.append(_hist_row(
        100, "01", date="2026-10-01", created_at="2026-10-01T11:00:00",
        run="100-second", signature="v13:secret",
        label="HTTP 401 Authorization: Bearer top_secret_token_999",
        members=4, kb_entry="auth_401",
    ))

    delta_auto = history.launch_delta(
        rows, launch_id=102, clusters=[_cluster_entry("01", signature="v13:new")], project_id=5
    )
    assert delta_auto is not None
    assert delta_auto["baseline_launch_id"] == 101
    assert delta_auto["resolved"][0]["label"] == history.REDACTED_LABEL
    assert "superpass" not in json.dumps(delta_auto, ensure_ascii=False)

    delta_100 = history.launch_delta(
        rows, launch_id=102, clusters=[_cluster_entry("01", signature="v13:new")],
        project_id=5, compare_launch_id=100,
    )
    assert delta_100 is not None
    assert len(delta_100["resolved"]) == 2  # только из 100-second, не из 100-first
    dumped = json.dumps(delta_100, ensure_ascii=False)
    assert "top_secret_token_999" not in dumped
    assert "hunter2" not in dumped
    assert "Stale from first run" not in dumped
    assert all(item["label"] == history.REDACTED_LABEL for item in delta_100["resolved"])


def test_launch_delta_returns_none_when_no_baseline_or_missing_compare() -> None:
    rows = [_hist_row(100, "01", signature="v13:a", project_id=5, module="orders")]
    assert history.launch_delta([], launch_id=101, clusters=[_cluster_entry("01")]) is None
    assert history.launch_delta(
        rows, launch_id=101, clusters=[_cluster_entry("01", module="auth")], project_id=5
    ) is None
    assert history.launch_delta(
        rows, launch_id=101, clusters=[_cluster_entry("01", module="orders")], project_id=7
    ) is None
    assert history.launch_delta(
        rows, launch_id=101, clusters=[_cluster_entry("01")], compare_launch_id=999
    ) is None
    assert history.launch_delta(
        rows, launch_id=100, clusters=[_cluster_entry("01")], compare_launch_id=100
    ) is None


# --- report.py: header, tags, sorting, resolved section, summary_task.md ------------


def test_report_renders_delta_header_tags_sorting_and_resolved_only_in_file(tmp_path: Path) -> None:
    # 5 проблем:
    # 01 (10 тестов, APP, recurring, не выросла)
    # 02 (2 теста, APP, NEW — должна стать ВЫШЕ 01 в «Требуют вашего внимания»!)
    # 03 (1 тест, UNKNOWN, NEW — выше recurring 01, но ниже new APP 02!)
    # 04 (12 тестов, ENV, recurring, выросла 3 → 12)
    # 05 (1 тест, TEST, NEW, с правкой агента)
    run = make_report_run([10, 2, 1, 12, 1])
    run["clusters"][0]["history"] = {"launches": 2, "first_date": "2026-09-20", "last_date": "2026-10-01"}
    run["clusters"][3]["history"] = {"launches": 3, "first_date": "2026-09-15", "last_date": "2026-10-01"}
    delta = {
        "baseline_launch_id": 4,
        "baseline_date": "2026-10-01",
        "baseline_launch_name": "Nightly",
        "baseline_green": False,
        "explicit": False,
        "clusters": {
            "01": {"status": "recurring", "launches": 2, "first_date": "2026-09-20",
                   "prev_members": 10, "members": 10, "grown": False},
            "02": {"status": "new", "members": 2},
            "03": {"status": "new", "members": 1},
            "04": {"status": "recurring", "launches": 3, "first_date": "2026-09-15",
                   "prev_members": 3, "members": 12, "grown": True},
            "05": {"status": "new", "members": 1},
        },
        "counts": {"new": 3, "recurring": 2, "grown": 1, "resolved": 2},
        "resolved": [
            {"file_id": "01", "label": "Timeout в PaymentGateway", "members": 6,
             "category": "окружение", "kb_entry": "pay_timeout"},
            {"file_id": "02", "label": "Старый локатор кнопки", "members": 1,
             "category": "тест", "kb_entry": None},
        ],
    }

    console, full = _render(
        tmp_path,
        run,
        [APP, APP, UNKNOWN, ENV, TEST],
        proposals={"05": _proposal()},
        apply_states={"05": "not_applied"},
        delta=delta,
    )

    # Шапка брифа и report.md
    assert "По сравнению с #4 (01.10): новых 3, повторяются 2 (выросли: 1), ушли 2\n" in console
    assert "По сравнению с #4 (01.10): новых 3, повторяются 2 (выросли: 1), ушли 2.\n" in full

    # Разделы срочности сохранены, новые отсортированы выше повторяющихся (02 -> 03 -> 01).
    for text in (console, full):
        attention = _section(text, "Требуют вашего внимания")
        assert attention.index("Проблема 2") < attention.index("Проблема 3") < attention.index("Проблема 1")

    # Метки в брифе
    assert "**Проблема 2** · 2 теста · [новая]" in console
    assert "**Проблема 4** · 12 тестов · [повторяется: уже была в 3 других прогонах] · [выросла: 3 → 12]" in console
    assert "**Проблема 5** · 1 тест · [новая]" in console

    # Метки в report.md
    assert "**Проблема 2** — 2 теста · новая" in full
    assert "**Проблема 1** — 10 тестов · повторяется · 2 прогона" in full
    assert "**Проблема 4** — 12 тестов · повторяется · 3 прогона · выросла: 3 → 12" in full
    assert "**Проблема 5** — `src/OrderTest.java:6` · 1 тест · новая" in full
    assert "(выросла: 3 → 12)" in full

    # Раздел «Ушли» есть в report.md и отсутствует в терминальном брифе!
    assert "### Ушли с прогона #4 (2)" in full
    assert "- Timeout в PaymentGateway (было 6 тестов; проблема стенда или окружения; база знаний: pay_timeout)" in full
    assert "- Старый локатор кнопки (было 1 тест; ошибка в автотесте)" in full
    assert "### Ушли с прогона" not in console
    assert "Timeout в PaymentGateway" not in console

    # Без эмодзи в report.md и без жаргона.
    emoji = re.compile(r"[\U0001F300-\U0001FAFF☀-➿\uFE0F]")
    assert not emoji.search(full)
    for text in (console, full):
        for jargon in ("кластер", "Кластер", "сигнатур", "KB"):
            assert jargon not in text


def test_report_brief_budget_holds_with_large_delta(tmp_path: Path) -> None:
    count = 300
    run = make_report_run([2] * count)
    delta = {
        "baseline_launch_id": 4,
        "baseline_date": "2026-10-01",
        "baseline_green": False,
        "explicit": False,
        "clusters": {
            entry["file_id"]: (
                {"status": "new", "members": 2}
                if idx % 2 == 0
                else {"status": "recurring", "launches": 5, "first_date": "2026-09-01",
                      "prev_members": 1, "members": 2, "grown": True}
            )
            for idx, entry in enumerate(run["clusters"])
        },
        "counts": {"new": 150, "recurring": 150, "grown": 150, "resolved": 50},
        "resolved": [
            {"file_id": str(i), "label": f"Resolved issue {i}", "members": 2,
             "category": "приложение", "kb_entry": None}
            for i in range(1, 51)
        ],
    }
    console, full = _render(tmp_path, run, [APP] * count, delta=delta)
    assert len(console) < report.BRIEF_CARD_BUDGET + 1_500
    assert "### Ушли с прогона #4 (50)" in full
    assert f"- … и ещё {50 - report.MAX_REPORT_RESOLVED}" in full
    assert "### Ушли с прогона" not in console


def test_summary_data_includes_only_objective_delta_facts_and_no_past_cause(tmp_path: Path) -> None:
    run = make_report_run([3, 12, 2])
    analyses = {
        "01": parse_analysis(APP),
        "02": parse_analysis(ENV),
        "03": parse_analysis(DATA),
    }
    delta = {
        "baseline_launch_id": 4,
        "baseline_date": "2026-10-01",
        "baseline_green": False,
        "explicit": False,
        "clusters": {
            "01": {"status": "new", "members": 3},
            "02": {"status": "recurring", "launches": 4, "first_date": "2026-09-10",
                   "prev_members": 3, "members": 12, "grown": True},
            "03": {"status": "new", "members": 2},
        },
        "counts": {"new": 2, "recurring": 1, "grown": 1, "resolved": 1},
        "resolved": [
            {"file_id": "09", "label": "Прошлая ошибка", "members": 4,
             "category": "приложение", "kb_entry": None},
        ],
    }
    without_delta = report.build_summary_data(run, analyses, set())
    with_delta = report.build_summary_data(run, analyses, set(), delta=delta)

    assert "--- Сравнение с прогоном #4 (01.10) ---" in with_delta
    assert "Новых проблем: 2, повторяются: 1 (выросли по числу тестов: 1), ушли: 1." in with_delta
    assert "Новые проблемы: проблемы 1, 3." in with_delta
    assert "Выросли по числу тестов: проблема 2 (3 → 12 тестов)." in with_delta
    assert "Прошлая ошибка" not in with_delta  # в сводку только факты/счётчики, не прошлые тексты
    assert with_delta != without_delta

    task = report.build_summary_task(run, analyses, set(), RunPaths(tmp_path), delta=delta)
    assert "--- Сравнение с прогоном #4 (01.10) ---" in task
    assert "Сравнение с прогоном" in report.SUMMARY_TASK


# --- CLI end-to-end: green run history, auto delta, --compare -----------------------


def test_cli_end_to_end_green_run_history_auto_delta_and_compare_flag(
    project: Path, testops: FakeTestOps, monkeypatch, capsys
) -> None:
    # 1. Прогон 777 падает и сохраняется в историю с project_id.
    run_dir_777, run_777, _ = _prepare(project, capsys, launch_id=777)
    assert run_777["delta"] is None
    order_777, login_777 = [e["file_id"] for e in run_777["clusters"] if not e["auto"]]
    out_777 = _finish(run_dir_777, capsys, {order_777: VALID_ANALYSIS, login_777: MARKDOWN_ANALYSIS})
    assert "По сравнению с #" not in out_777  # первый прогон — без шума

    history_path = project / "alla-reports" / "history.jsonl"
    rows_777 = history.load_history(project / "alla-reports")
    assert len(rows_777) == 2
    assert all("project_id" in row for row in rows_777)

    # 2. Прогон 778 зелёный: записывает green-запись в историю, а в report.md показывает ушедшие с #777.
    FakeTestOps(green_launch()).install(monkeypatch)
    run_dir_778, run_778, out_778 = _prepare(project, capsys, launch_id=778)
    assert out_778.startswith("STATUS: done")
    assert run_778["delta"] is not None
    assert run_778["delta"]["baseline_launch_id"] == 777
    assert run_778["delta"]["counts"]["resolved"] == 2
    assert "По сравнению с #777" in out_778
    assert "### Ушли с прогона #777 (2)" not in out_778
    assert "### Ушли с прогона #777 (2)" in _full_report(run_dir_778)

    loaded_after_green = history.load_history(project / "alla-reports")
    assert any(row.get("green") and row["launch_id"] == 778 for row in loaded_after_green)
    lines_after_green = history_path.read_text(encoding="utf-8").splitlines()
    _next(run_dir_778, capsys)  # повторный next идемпотентен
    assert history_path.read_text(encoding="utf-8").splitlines() == lines_after_green

    # 3. Прогон 779 снова падает: база — зелёный #778 (не перескакиваем к #777!), все падения «новые».
    FakeTestOps(default_launch(779)).install(monkeypatch)
    run_dir_779, run_779, _ = _prepare(project, capsys, launch_id=779)
    assert run_779["delta"] is not None
    assert run_779["delta"]["baseline_launch_id"] == 778
    assert run_779["delta"]["baseline_green"] is True
    assert run_779["delta"]["counts"]["new"] == len(run_779["clusters"])
    order_779, login_779 = [e["file_id"] for e in run_779["clusters"] if not e["auto"]]
    # Завершим и проверим summary_task.md и итоговый отчёт.
    (run_dir_779 / "analyses" / f"{order_779}.md").write_text(VALID_ANALYSIS, encoding="utf-8")
    (run_dir_779 / "analyses" / f"{login_779}.md").write_text(MARKDOWN_ANALYSIS, encoding="utf-8")
    assert _next(run_dir_779, capsys).startswith("STATUS: summary")
    summary_task = (run_dir_779 / "summary_task.md").read_text(encoding="utf-8")
    assert "--- Сравнение с прогоном #778" in summary_task
    assert "был зелёным" in summary_task
    # Прошлый текст cause из #777 не должен попадать в summary_task.md.
    assert "OrderService.create падает на пустом customer." in summary_task  # из текущего разбора
    (run_dir_779 / "summary.md").write_text("Новые падения после зелёного прогона.", encoding="utf-8")
    out_779 = _next(run_dir_779, capsys)
    assert out_779.startswith("STATUS: done")
    assert "прошлый прогон был зелёным" in out_779
    assert "[новая]" in out_779

    # 4. --compare 777 (принимает URL!) сравнивает с #777 напрямую.
    FakeTestOps(default_launch(780)).install(monkeypatch)
    code, out_cmp = _run(
        [
            "prepare", "780",
            "--compare", "https://testops.example/launch/777",
            "--project-root", str(project),
        ],
        capsys,
    )
    assert code == 0 and out_cmp.startswith("STATUS: analyze"), out_cmp
    run_dir_780 = Path(
        next(line for line in out_cmp.splitlines() if line.startswith("Папка разбора:"))
        .split(":", 1)[1].strip()
    )
    run_780 = json.loads((run_dir_780 / "run.json").read_text(encoding="utf-8"))
    assert run_780["compare_launch_id"] == 777
    assert run_780["delta"] is not None
    assert run_780["delta"]["baseline_launch_id"] == 777
    assert run_780["delta"]["counts"]["recurring"] == 2
    assert run_780["delta"]["counts"]["new"] == 0

    # Повторный prepare 780 с тем же --compare 777 продолжает неоконченный разбор.
    code, out_resume = _run(
        ["prepare", "780", "--compare", "777", "--project-root", str(project)], capsys
    )
    assert code == 0 and "Продолжаю неоконченный разбор" in out_resume

    # А prepare 780 с другим --compare 778 НЕ игнорирует новый флаг и начинает новый разбор.
    code, out_other = _run(
        ["prepare", "780", "--compare", "778", "--project-root", str(project)], capsys
    )
    assert code == 0 and "Продолжаю неоконченный разбор" not in out_other

    # 5. Несуществующий --compare 999999 и --compare на самого себя — нефатальное предупреждение.
    FakeTestOps(default_launch(781)).install(monkeypatch)
    code, out_missing = _run(
        ["prepare", "781", "--compare", "999999", "--project-root", str(project)], capsys
    )
    assert code == 0 and out_missing.startswith("STATUS: analyze")
    assert "Прогон #999999 не найден в локальной истории" in out_missing
    run_dir_781 = Path(
        next(line for line in out_missing.splitlines() if line.startswith("Папка разбора:"))
        .split(":", 1)[1].strip()
    )
    assert json.loads((run_dir_781 / "run.json").read_text(encoding="utf-8"))["delta"] is None

    code, out_self = _run(
        ["prepare", "781", "--compare", "781", "--fresh", "--project-root", str(project)], capsys
    )
    assert code == 0 and out_self.startswith("STATUS: analyze")
    assert "Сравнение с прогоном #781 пропущено: это тот же самый прогон." in out_self


# --- Регрессионные тесты на замечания ревью -----------------------------------------


def test_incomplete_fetch_is_not_recorded_green_and_does_not_mark_resolved(
    tmp_path: Path,
) -> None:
    prev_rows = [_hist_row(100, "01", signature="v13:a", members=4, project_id=5)]

    base_green = make_report_run([])
    base_green.update(launch_id=101, created_at="2026-10-02T10:00:00", project_id=5)
    unclosed_green = {
        **base_green,
        "triage": {
            **base_green["triage"],
            "fetch": {"launch_closed": False, "results_reported": 10, "results_received": 10},
        },
    }
    truncated_green = {
        **base_green,
        "triage": {
            **base_green["triage"],
            "fetch": {"launch_closed": True, "results_reported": 50, "results_received": 10},
        },
    }
    for incomplete in (unclosed_green, truncated_green):
        assert not history.is_fetch_complete(incomplete)
        assert history.green_run_records(incomplete, "101-run") == []
        assert history.launch_delta(
            prev_rows, launch_id=101, clusters=[], project_id=5, complete_fetch=False
        ) is None
        fake_delta = {
            "baseline_launch_id": 100,
            "baseline_date": "2026-10-01",
            "baseline_green": False,
            "counts": {"new": 0, "recurring": 0, "grown": 0, "resolved": 1},
            "resolved": [{"file_id": "01", "label": "Order NPE", "members": 4,
                          "category": "приложение", "kb_entry": None}],
        }
        console, full = report.render_green_report(incomplete, RunPaths(tmp_path), delta=fake_delta)
        assert "По сравнению с #100" not in console
        assert "### Ушли с прогона" not in full

    # Для неполного прогона с падениями список ушедших (resolved) также не заявляется.
    partial_failed = history.launch_delta(
        prev_rows,
        launch_id=102,
        clusters=[_cluster_entry("01", signature="v13:other", member_count=1)],
        project_id=5,
        complete_fetch=False,
    )
    assert partial_failed is not None
    assert partial_failed["resolved"] == []
    assert partial_failed["counts"]["resolved"] == 0


def test_delta_refreshes_in_next_after_kb_feedback_and_reject(
    project: Path, testops: FakeTestOps, monkeypatch, capsys
) -> None:
    from alla_skill_lib import kb

    # 1. Сохраним в локальную историю базовый прогон #700 с другой сигнатурой, но записью KB.
    reports = project / "alla-reports"
    reports.mkdir(parents=True, exist_ok=True)
    kb_dir = project / "alla-kb"
    record = kb.KBRecord(
        id="order_npe_known",
        title="NPE в OrderService",
        category="service",
        description="customer не передаётся",
        resolution_steps=["Передавать customer"],
        error_example="NullPointerException",
        confirmed_signatures=["v12:older_signature"],
    )
    kb.ProjectKB(kb_dir).save(record)
    history.append_run(reports, [
        _hist_row(
            700, "01", date="2026-10-01", signature="v12:older_signature",
            kb_entry="order_npe_known", project_id=None, members=2, label="Order NPE",
        ),
    ])

    # 2. prepare 777: у кластера новая сигнатура и только fingerprint-совпадение (не exact),
    #    поэтому на этапе prepare дельта считает проблему новой, а #700/01 ушедшей.
    run_dir, run, _ = _prepare(project, capsys, launch_id=777)
    order, login = [e["file_id"] for e in run["clusters"] if not e["auto"]]
    assert run["delta"] is not None
    assert run["delta"]["baseline_launch_id"] == 700
    assert run["delta"]["clusters"][order]["status"] == "new"
    assert run["delta"]["counts"]["resolved"] == 1

    # 3. Разбор называет БАЗА ЗНАНИЙ: order_npe_known → next пересчитывает дельту с known_refs!
    (run_dir / "analyses" / f"{order}.md").write_text(
        VALID_ANALYSIS + "БАЗА ЗНАНИЙ: order_npe_known\n", encoding="utf-8"
    )
    (run_dir / "analyses" / f"{login}.md").write_text(MARKDOWN_ANALYSIS, encoding="utf-8")
    assert _next(run_dir, capsys).startswith("STATUS: summary")
    summary_task = (run_dir / "summary_task.md").read_text(encoding="utf-8")
    assert "Новых проблем: 1, повторяются: 1, ушли: 0." in summary_task
    (run_dir / "summary.md").write_text("Сводка после подтверждения записи.", encoding="utf-8")
    out_done = _next(run_dir, capsys)
    assert out_done.startswith("STATUS: done")
    assert "По сравнению с #700 (01.10): новых 1, повторяются 1, ушли 0" in out_done
    assert "### Ушли с прогона #700" not in _full_report(run_dir)

    # 4. Пользователь отвергает запись (reject) → дельта снова обновляется обратно (ушли 1, новых 2)!
    code, out_rej = _run(["reject", str(int(order)), "order_npe_known", "--run", str(run_dir)], capsys)
    assert code == 0 and out_rej.startswith("STATUS: saved")
    assert _next(run_dir, capsys).startswith("STATUS: summary")
    (run_dir / "summary.md").write_text("Сводка после reject.", encoding="utf-8")
    out_after_reject = _next(run_dir, capsys)
    assert out_after_reject.startswith("STATUS: done")
    assert "По сравнению с #700 (01.10): новых 2, повторяются 0, ушли 1" in out_after_reject
    assert "### Ушли с прогона #700 (1)" in _full_report(run_dir)


def test_delta_unions_sig_and_kb_matches_for_prev_members_and_keeps_compare_isolation() -> None:
    # Finding 3: объединение sig_matches + kb_matches даёт prev_members = 3 + 8 = 11, а не 3.
    rows = [
        _hist_row(100, "01", signature="v13:s1", kb_entry="kb1", members=3, project_id=5),
        _hist_row(100, "02", signature="v13:s2", kb_entry="kb1", members=8, project_id=5),
        # Finding 5: чужой проект 7 с той же сигнатурой не должен раздувать launches при --compare.
        _hist_row(90, "01", date="2026-09-01", signature="v13:s1", members=1, project_id=7),
        _hist_row(91, "01", date="2026-09-02", signature="v13:s1", members=1, project_id=7),
    ]
    delta = history.launch_delta(
        rows,
        launch_id=101,
        clusters=[
            _cluster_entry(
                "01", signature="v13:s1", member_count=6,
                kb=[{"id": "kb1", "origin": "exact"}],
            ),
        ],
        project_id=5,
        compare_launch_id=100,
    )
    assert delta is not None
    c1 = delta["clusters"]["01"]
    assert c1["status"] == "recurring"
    assert c1["prev_members"] == 11
    assert c1["grown"] is False  # 11 → 6: уменьшилась, не выросла!
    assert c1["launches"] == 1   # проект 7 не подмешан!
    assert c1["first_date"] == "2026-10-01"
    assert delta["resolved"] == []

    # Finding 4: --compare не смешивает разные модули с одинаковым kb_entry.
    cross_mod_rows = [
        _hist_row(100, "01", signature="v13:ord", kb_entry="shared_kb", module="orders", project_id=5),
    ]
    cross = history.launch_delta(
        cross_mod_rows,
        launch_id=101,
        clusters=[
            _cluster_entry(
                "01", signature="v13:pay", member_count=2, module="payments",
                kb=[{"id": "shared_kb", "origin": "exact"}],
            ),
        ],
        project_id=5,
        compare_launch_id=100,
    )
    assert cross is not None
    assert cross["clusters"]["01"]["status"] == "new"
    assert cross["resolved"] == []


def test_green_run_matches_failing_launch_with_unresolved_module_via_project_module() -> None:
    # Finding 6: зелёный прогон хранит project_module="orders", а у следующего упавшего
    # прогона исходники тестов не определились (cluster module=""), но project_module="orders".
    rows = [
        _hist_row(100, "01", date="2026-10-01", signature="v13:a", module="", project_id=5),
        _hist_row(101, date="2026-10-02", module="orders", project_id=5, green=True),
    ]
    delta = history.launch_delta(
        rows,
        launch_id=102,
        clusters=[_cluster_entry("01", signature="v13:a", member_count=2, module="")],
        project_id=5,
        project_module="orders",
    )
    assert delta is not None
    assert delta["baseline_launch_id"] == 101
    assert delta["baseline_green"] is True
    assert delta["clusters"]["01"]["status"] == "new"


def test_background_prepare_job_slot_separates_compare_targets(
    project: Path, monkeypatch, capsys
) -> None:
    # Finding 7: слот фонового задания учитывает --compare, чтобы разные --compare не слипались.
    from alla_skill_lib import cli, jobs

    seen_slots: list[str] = []

    def fake_job_slot(reports_dir: Path, name: str) -> jobs.JobSlot:
        seen_slots.append(name)
        return jobs.JobSlot(reports_dir / ".jobs" / name)

    monkeypatch.setattr(cli, "RUN_IN_BACKGROUND", True)
    monkeypatch.setattr(jobs, "job_slot", fake_job_slot)
    monkeypatch.setattr(jobs, "start", lambda slot, cmd: jobs.JobFiles(slot.root / "fake"))
    monkeypatch.setattr(
        cli, "_finish_job", lambda *args, **kwargs: 0
    )

    reports = project / "alla-reports"
    assert cli.cmd_prepare(780, project, reports, fresh=True) == 0
    assert cli.cmd_prepare(780, project, reports, fresh=True, compare=777) == 0
    assert cli.cmd_prepare(780, project, reports, fresh=True, compare=778) == 0
    assert seen_slots == ["prepare-780", "prepare-780-cmp-777", "prepare-780-cmp-778"]


def test_merged_header_clarifies_pre_merge_counts_and_shrinking_unit_is_not_labeled_grown(
    tmp_path: Path,
) -> None:
    # Findings 8 & 9:
    # 01 (было 10 → стало 5) + 02 (было 1 → стало 2) объединены в одну проблему: суммарно 11 → 7 (уменьшилась!).
    from alla_skill_lib.related import Related, RelatedGroup

    run = make_report_run([5, 2])
    related = Related([RelatedGroup(["01", "02"], "общая причина", 7)])
    delta = {
        "baseline_launch_id": 4,
        "baseline_date": "2026-10-01",
        "baseline_green": False,
        "explicit": False,
        "clusters": {
            "01": {"status": "recurring", "launches": 2, "first_date": "2026-09-20",
                   "prev_members": 10, "members": 5, "grown": False},
            "02": {"status": "recurring", "launches": 2, "first_date": "2026-09-20",
                   "prev_members": 1, "members": 2, "grown": True},
        },
        "counts": {"new": 0, "recurring": 2, "grown": 1, "resolved": 0},
        "resolved": [],
    }
    console, full = _render(tmp_path, run, [APP, APP], related=related, delta=delta)
    # Шапка уточняет, что числа дельты — до объединения похожих.
    assert "(до объединения похожих)" in console
    assert "(до объединения похожих)." in full
    # Объединённая карточка суммарно уменьшилась (11 → 7): метки «выросла» быть не должно!
    merged_brief_line = next(line for line in console.splitlines() if line.startswith("**Проблема 1 и 2**"))
    assert "выросла:" not in merged_brief_line
    merged_full_line = next(line for line in full.splitlines() if line.startswith("**Проблема 1 и 2**"))
    assert "выросла:" not in merged_full_line

    summary_data = report.build_summary_data(
        run, {"01": parse_analysis(APP), "02": parse_analysis(APP)}, set(),
        related=related, separate=set(), delta=delta,
    )
    assert "(до объединения похожих)." in summary_data


def test_run_records_prefers_confirmed_category_over_model_category() -> None:
    # Finding 10: подтверждённая инженером категория попадает в историю и будущий resolved.
    run = {
        "launch_id": 10,
        "launch_name": "Nightly",
        "created_at": "2026-10-05T09:00:00",
        "project_id": 5,
        "clusters": [
            {"file_id": "01", "signature": "v13:x", "module": "", "label": "Auth error", "member_count": 3},
        ],
    }
    analyses = {"01": parse_analysis(ENV)}  # модель считала «окружение»
    confirmed = {"01": {"category": "приложение", "cause": "Баг в AuthController"}}
    recs = history.run_records(run, analyses, set(), "10-run", confirmed=confirmed)
    assert recs[0]["category"] == "приложение"


def test_explicit_compare_enforces_project_isolation_in_delta_and_cli(
    project: Path, testops: FakeTestOps, monkeypatch: Any, capsys: Any,
) -> None:
    """[P1] --compare между разными проектами TestOps отклоняется и даёт явное предупреждение."""
    rows = [_hist_row(100, "01", signature="v13:same", project_id=2, members=4)]
    clusters = [_cluster_entry("01", signature="v13:same", member_count=4)]
    assert history.launch_delta(
        rows, launch_id=101, clusters=clusters, project_id=1, compare_launch_id=100
    ) is None
    assert history.baseline_project_mismatch(rows, 100, 1) == 2

    # Сквозной вызов prepare --compare против прогона другого проекта.
    env_file = project / ".qwen" / "alla.env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text(
        "ALLURE_ENDPOINT=https://testops.example\nALLURE_PROJECT_ID=1\n",
        encoding="utf-8",
    )
    reports = project / "alla-reports"
    reports.mkdir(parents=True, exist_ok=True)
    history.append_run(reports, rows)

    from alla_skill_lib import cli

    FakeTestOps(default_launch(785)).install(monkeypatch)
    rc = cli.cmd_prepare(785, project, reports, fresh=True, compare=100)
    assert rc == 0
    out = capsys.readouterr().out
    assert "относится к другому проекту TestOps (2)" in out
    run_dirs = sorted(p for p in reports.iterdir() if p.is_dir() and p.name.startswith("785-"))
    assert run_dirs
    run = json.loads((run_dirs[-1] / "run.json").read_text(encoding="utf-8"))
    assert run["delta"] is None


def test_failing_run_retains_project_module_so_subsequent_green_run_reports_resolved() -> None:
    """[P2] Неразрешённый module='' кластера не мешает следующему зелёному прогону модуля orders."""
    failed_run = {
        "launch_id": 200,
        "launch_name": "Orders",
        "created_at": "2026-10-05T09:00:00",
        "project_id": 5,
        "project_module": "orders",
        "clusters": [
            {"file_id": "01", "signature": "v13:x", "module": "", "label": "Orders 500", "member_count": 3},
        ],
    }
    recs = history.run_records(failed_run, {}, set(), "200-run")
    assert recs[0]["project_module"] == "orders"

    delta = history.launch_delta(
        recs,
        launch_id=201,
        clusters=[],
        project_id=5,
        project_module="orders",
    )
    assert delta is not None
    assert delta["baseline_launch_id"] == 200
    assert delta["counts"]["resolved"] == 1
    assert delta["resolved"][0]["label"] == "Orders 500"


def test_merged_card_deduplicates_shared_baseline_row_for_growth(tmp_path: Path) -> None:
    """[P2] Если 1 базовая проблема (3 теста) распалась на 2 кластера по 4 теста, рост 3 → 8, а не 6 → 8."""
    from alla_skill_lib.related import Related, RelatedGroup

    rows = [_hist_row(100, "01", signature="v13:shared", members=3, label="Order NPE")]
    clusters = [
        _cluster_entry("01", signature="v13:shared", member_count=4),
        _cluster_entry("02", signature="v13:shared", member_count=4),
    ]
    delta = history.launch_delta(rows, launch_id=101, clusters=clusters, project_id=5)
    assert delta is not None
    assert delta["clusters"]["01"]["baseline_members"] == {"01": 3}
    assert delta["clusters"]["02"]["baseline_members"] == {"01": 3}

    run = make_report_run([4, 4])
    related = Related([RelatedGroup(["01", "02"], "общая причина", 8)])
    console, full = _render(tmp_path, run, [APP, APP], related=related, delta=delta)
    merged_brief = next(line for line in console.splitlines() if line.startswith("**Проблема 1 и 2**"))
    assert "выросла: 3 → 8" in merged_brief
    assert "выросла: 6 → 8" not in merged_brief
    merged_full = next(line for line in full.splitlines() if line.startswith("**Проблема 1 и 2**"))
    assert "выросла: 3 → 8" in merged_full


def test_failing_run_baseline_is_not_superseded_by_other_module_sharing_project_module() -> None:
    """[P2] Новый падающий прогон payments не перебивает старую базу orders с тем же project_module."""
    rows = [
        {
            **_hist_row(100, "01", date="2026-10-01", signature="v13:ord", module="orders", members=3),
            "project_module": "orders",
        },
        {
            **_hist_row(101, "01", date="2026-10-02", signature="v13:pay", module="payments", members=2),
            "project_module": "orders",
        },
    ]
    clusters = [_cluster_entry("01", signature="v13:ord", module="orders", member_count=3)]
    delta = history.launch_delta(
        rows, launch_id=102, clusters=clusters, project_id=5, project_module="orders"
    )
    assert delta is not None
    assert delta["baseline_launch_id"] == 100
    assert delta["clusters"]["01"]["status"] == "recurring"


def test_merged_card_shows_growth_when_split_clusters_individually_shrank(tmp_path: Path) -> None:
    """[P2] База 5 тестов распалась на 2 связанных кластера по 3 теста (3<=5 у каждого), но суммарно 5 → 6."""
    from alla_skill_lib.related import Related, RelatedGroup

    rows = [_hist_row(100, "01", signature="v13:shared", members=5, label="Order NPE")]
    clusters = [
        _cluster_entry("01", signature="v13:shared", member_count=3),
        _cluster_entry("02", signature="v13:shared", member_count=3),
    ]
    delta = history.launch_delta(rows, launch_id=101, clusters=clusters, project_id=5)
    assert delta is not None
    assert delta["clusters"]["01"]["grown"] is False
    assert delta["clusters"]["02"]["grown"] is False

    run = make_report_run([3, 3])
    related = Related([RelatedGroup(["01", "02"], "общая причина", 6)])
    console, full = _render(tmp_path, run, [APP, APP], related=related, delta=delta)
    merged_brief = next(line for line in console.splitlines() if line.startswith("**Проблема 1 и 2**"))
    assert "выросла: 5 → 6" in merged_brief
    merged_full = next(line for line in full.splitlines() if line.startswith("**Проблема 1 и 2**"))
    assert "выросла: 5 → 6" in merged_full
