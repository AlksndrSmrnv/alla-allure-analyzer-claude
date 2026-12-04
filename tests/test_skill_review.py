"""Проверка законченного разбора для пилота: ``review``."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest
from skill_fake_testops import FakeTestOps, tiny_png
from skill_fixtures import project_fixture, testops_fixture  # noqa: F401
from skill_journal import SKILL, Clock, Journal, qwen_dirs, save_main, save_subagent
from test_skill_flow import MARKDOWN_ANALYSIS, VALID_ANALYSIS, _finish, _prepare, _run

from alla_skill_lib import review, review_model
from alla_skill_lib import workspace as ws

LEAK = "УТЕЧКА"  # маркер данных прогона: в сводке для разработчика его быть не должно


def _report_block(out: str) -> str:
    match = re.search(r"===ОТЧЁТ===\n(.*?)\n===КОНЕЦ===", out, re.DOTALL)
    assert match, out
    return match.group(1)


def _finished_run(project: Path, capsys, monkeypatch: pytest.MonkeyPatch,
                  tmp_path: Path) -> tuple[Path, str, Path]:
    """Разбор до done из «сеанса Qwen»: (папка разбора, вывод done, папка журналов)."""
    qdir = qwen_dirs(tmp_path, project)
    monkeypatch.setenv("QWEN_CODE_SESSION_ID", "pilot-1")
    monkeypatch.setenv("QWEN_CODE_PROJECT_DIR", str(qdir))
    run_dir, run, _ = _prepare(project, capsys)
    order, login = [entry["file_id"] for entry in run["clusters"] if not entry["auto"]]
    done = _finish(run_dir, capsys, {order: VALID_ANALYSIS, login: MARKDOWN_ANALYSIS})
    for name in ("QWEN_CODE_SESSION_ID", "QWEN_CODE_PROJECT_DIR"):
        monkeypatch.delenv(name)
    monkeypatch.setenv("QWEN_HOME", str(tmp_path / "qwen-home"))
    monkeypatch.setenv(review_model.QWEN_ENV, str(tmp_path / "нет-такого-qwen"))
    return run_dir, done, qdir


def _journal(project: Path, run_dir: Path, done: str, final: str | None = None) -> Journal:
    j = Journal("pilot-1", project)
    j.user("/allure-alla-extension:launch 777")
    j.skill("prepare 777", f"STATUS: analyze\nПапка разбора: {run_dir}")
    j.call("read_file", {"file_path": str(run_dir / "clusters" / "01.md")}, "# Кластер 1")
    j.call("write_file", {"file_path": str(run_dir / "analyses" / "01.md"), "content": "…"}, "ok")
    j.skill(f"next {run_dir}", done)
    j.text(_report_block(done) if final is None else final)
    return j


# --- сквозной путь ------------------------------------------------------------------------


def test_review_of_clean_run(project: Path, testops: FakeTestOps, capsys,
                             monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run_dir, done, qdir = _finished_run(project, capsys, monkeypatch, tmp_path)
    save_main(_journal(project, run_dir, done), qdir)
    state_before = (run_dir / "state.json").read_text(encoding="utf-8")

    monkeypatch.setenv("QWEN_CODE_SESSION_ID", "review-session")  # проверка из нового сеанса
    code, out = _run(["review", "--run", str(run_dir), "--no-model"], capsys)

    assert code == 0 and out.startswith("STATUS: reviewed"), out
    block = _report_block(out)
    assert "Ход разбора: чисто" in block
    assert "Качество диагнозов: не оценено" in block
    assert "Правила исполнителя: соблюдено 6 из 6" in block
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["journal"]["found"] and facts["journal"]["reached_done"]
    assert facts["quality"]["analysed"] == 2
    assert facts["quality"]["categories"] == {"окружение": 1, "приложение": 1}
    report = (run_dir / "review" / "report.md").read_text(encoding="utf-8")
    assert "## Правила исполнителя" in report and "**нарушено**" not in report
    # проверка — не часть разбора: её сеанс в state.json не попадает
    assert (run_dir / "state.json").read_text(encoding="utf-8") == state_before
    assert "Сжатий истории" not in block
    assert "- Наибольший контекст запроса: 100 токенов; сжатий истории: 0." in report


def test_review_shows_context_peak_and_compressions(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Пик контекста и сжатия истории — в отчёте, сводке для разработчика и кратком итоге."""
    run_dir, done, qdir = _finished_run(project, capsys, monkeypatch, tmp_path)
    clock = Clock()
    main = Journal("pilot-1", project, clock)
    main.user("/allure-alla-extension:launch 777")
    main.skill("prepare 777", f"STATUS: analyze_batch\nПапка разбора: {run_dir}", tokens=20_000)
    sub = Journal("sub", project, clock)
    sub.call("read_file", {"file_path": str(run_dir / "batches" / "1.md")}, "пакет", tokens=24_000)
    main.call("agent", {"subagent_type": "alla-batch", "prompt": "пакет 1"}, "Готово.",
              tokens=181_000)
    main.compression(before=181_000, after=50_000)
    main.skill(f"next {run_dir}", done, tokens=60_000)
    main.text(_report_block(done), tokens=61_000)
    save_main(main, qdir)
    save_subagent(sub, qdir, "pilot-1", "alla-batch-1")

    code, out = _run(["review", "--run", str(run_dir), "--no-model"], capsys)

    assert code == 0
    assert "Сжатий истории у модели: 1 — контекст доходил до предела окна." in _report_block(out)
    report = (run_dir / "review" / "report.md").read_text(encoding="utf-8")
    assert ("- Наибольший контекст запроса: 181000 токенов (у субагентов — 24000); "
            "сжатий истории: 1.") in report
    summary = (run_dir / "review" / "pilot-summary.md").read_text(encoding="utf-8")
    assert ("- пик контекста: основной агент 181000, субагенты 24000; сжатий истории: "
            "основной агент 1, субагенты 0") in summary


def test_review_finds_rule_violations_and_failures(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_dir, done, qdir = _finished_run(project, capsys, monkeypatch, tmp_path)
    j = Journal("pilot-1", project)
    j.skill("prepare 777", f"STATUS: analyze\nПапка разбора: {run_dir}")
    j.call("glob", {"pattern": "**/OrderTest.java"}, "Found 1 file")
    j.skill(f"verify 01 --run {run_dir}", f"STATUS: error\nНе найден файл разбора {run_dir}")
    j.skill(f"next {run_dir}", f"Traceback (most recent call last):\nKeyError: 'x' {run_dir}")
    j.skill(f"next {run_dir}", "")  # тайм-аут инструмента: ни STATUS, ни traceback
    j.call("read_file", {"file_path": str(project / "missing.txt")}, "File not found", error=True)
    j.skill(f"next {run_dir}", done)
    j.text("Отчёт готов: две проблемы.")  # пересказ вместо отчёта
    save_main(j, qdir)
    (run_dir / "skill-problems.md").write_text("Проблемы скилла:\n1. verify не видит файл\n",
                                               encoding="utf-8")

    code, out = _run(["review", "--run", str(run_dir), "--no-model"], capsys)

    assert code == 0
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["grades"]["process"] == review.PROCESS_FAILED
    codes = {code for code, _ in facts["grades"]["process_reasons"]}
    assert {"status_error", "exception", "no_status", "rule:no_code_search", "rule:report_verbatim",
            "skill_problems", "tool_errors"} <= codes
    assert facts["journal"]["tool_errors"] == {"read_file": 1}
    assert facts["process"]["skill_problems"] == ["verify не видит файл"]
    assert "- модель записала: verify не видит файл" in (run_dir / "review" / "report.md").read_text(
        encoding="utf-8")
    summary = (run_dir / "review" / "pilot-summary.md").read_text(encoding="utf-8")
    assert "- status_error ×1" in summary and "- no_code_search: fail" in summary
    assert "- exception ×1" in summary and "- no_status ×1" in summary
    report_text = (run_dir / "review" / "report.md").read_text(encoding="utf-8")
    assert "`next` упала с исключением: KeyError" in report_text
    assert "`next` оборвалась без STATUS: вывода нет" in report_text
    assert "traceback)" not in report_text


def test_review_without_journal(project: Path, testops: FakeTestOps, capsys,
                                monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run_dir, _, _ = _finished_run(project, capsys, monkeypatch, tmp_path)

    code, out = _run(["review", "--run", str(run_dir), "--no-model"], capsys)

    assert code == 0 and "журнал сеанса Qwen не найден" in out
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["grades"]["process"] == review.PROCESS_CLEAN
    assert "Не проверены:" in (run_dir / "review" / "report.md").read_text(encoding="utf-8")


def test_review_reads_skill_problems_file_without_journal(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_dir, _, _ = _finished_run(project, capsys, monkeypatch, tmp_path)
    (run_dir / "skill-problems.md").write_text(
        "Проблемы скилла:\n1. справочник не открылся\n   Где: references/x.md\n", encoding="utf-8")

    code, out = _run(["review", "--run", str(run_dir), "--no-model"], capsys)

    assert code == 0 and "Проблем скилла записано: 1" in out
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["grades"]["process"] == review.PROCESS_NOTES
    assert ["skill_problems", "1"] in facts["grades"]["process_reasons"]
    report = (run_dir / "review" / "report.md").read_text(encoding="utf-8")
    assert "- модель записала: справочник не открылся\n  Где: references/x.md" in report


def test_review_of_unknown_run_is_error(project: Path, capsys) -> None:
    code, out = _run(["review", "--run", str(project / "alla-reports" / "nope")], capsys)
    assert code == 1 and out.startswith("STATUS: error")


# --- сводка для разработчика без данных прогона -------------------------------------------


def test_pilot_summary_has_no_run_data(project: Path, testops: FakeTestOps, capsys,
                                       monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run_dir, done, qdir = _finished_run(project, capsys, monkeypatch, tmp_path)
    j = Journal("pilot-1", project)
    j.skill("prepare 777", f"STATUS: analyze\nПапка разбора: {run_dir}")
    j.skill(f"verify 01 --run {run_dir}", f"STATUS: error\n{LEAK}-ошибка {run_dir}")
    j.call("read_file", {"file_path": f"/{LEAK}/x"}, f"{LEAK}", error=True)
    j.skill(f"next {run_dir}", done)
    j.text(_report_block(done))
    j.call("agent", {"prompt": "пакет 1"}, f"Готово.\nПроблема скилла: {LEAK}-субагент\n")
    for record in j.records:
        if record["type"] == "assistant":
            record["model"] = f"evil {LEAK} model"
    save_main(j, qdir)
    (run_dir / "skill-problems.md").write_text(f"Проблемы скилла:\n1. {LEAK}-проблема\n",
                                               encoding="utf-8")
    run = ws.read_json(run_dir / "run.json")
    facts = review.collect_facts(ws.RunPaths(run_dir))
    facts["assessment"] = {
        "problems": [{"number": 1, "cause": "частично", "category": "не согласен",
                      "category_expected": "тест", "actions": "общие", "note": f"{LEAK}-замечание"}],
        "summary": f"{LEAK}-итог", "tests_covered": 2, "usage": {"total": 10}, "seconds": 3,
    }
    facts["grades"] = review.grades(facts)

    summary = review.render_pilot_summary(facts)

    forbidden = [LEAK, str(project), run_dir.name, "Regression", "OrderTest", "LoginTest",
                 "customer is null", "auth-service", "Connection refused", "777"]
    forbidden += [entry["label"] for entry in run["clusters"] if entry.get("label")]
    forbidden += [str(item.get("cause")) for item in facts["clusters"] if item.get("cause")]
    for text in forbidden:
        assert text not in summary, text
    assert "модель: ?" in summary and "причина: частично ×1" in summary


def test_pilot_summary_counts_near_problems_by_reason_only(
        project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path) -> None:
    """Близкие проблемы — только числа по кодам причин; чужой код не попадает в сводку."""
    run_dir, _, _ = _finished_run(project, capsys, monkeypatch, tmp_path)
    run = ws.read_json(run_dir / "run.json")
    ids = [entry["cluster_id"] for entry in run["clusters"]]
    run["clustering"]["gates"] = {"pairs": 10, "pairs_in_one_problem": 3, "step_split": 4,
                                  "log_split": 1, "log_pairs": 5, "log_held_by_key": 2,
                                  "log_held_merged": 2, "log_override": 0}
    run["clustering"]["near_pairs"] = [
        {"cluster_a": ids[0], "cluster_b": ids[1], "reason": "step", "pairs": 2},
        {"cluster_a": ids[0], "cluster_b": ids[1], "reason": "step", "pairs": 1},
        {"cluster_a": ids[0], "cluster_b": ids[1], "reason": f"{LEAK}", "pairs": 1},
    ]
    ws.write_json(run_dir / "run.json", run)
    state = ws.read_json(run_dir / "state.json")
    state["related"] = {"groups": 2, "problems": 5, "edges": {"near": 1, "text": 4, LEAK: 9},
                        "confirmed_groups": 1, "confirmed_problems": 2, LEAK: 1}
    ws.write_json(run_dir / "state.json", state)
    facts = review.collect_facts(ws.RunPaths(run_dir))

    summary = review.render_pilot_summary(facts)

    assert facts["clustering"]["near_pairs"] == {"step": 2}
    assert "## Кластеризация" in summary
    assert "что развело: step ×2" in summary and LEAK not in summary
    assert "- развели правила: step_split ×4, log_split ×1\n" in summary
    assert ("- лог и log override (пары, удержанные, объединённые): log_pairs ×5, "
            "log_held_by_key ×2, log_held_merged ×2\n") in summary
    assert ("- похожие после разбора: групп 2 (проблем 5; связи: near ×1, text ×4), "
            "одна причина: групп 1 (проблем 2)") in summary


# --- оценки -------------------------------------------------------------------------------


@pytest.mark.parametrize(("causes", "disagree", "grade"), [
    (["подтверждена"] * 9 + ["частично"], 1, review.QUALITY_GOOD),
    (["подтверждена"] * 9 + ["частично"], 2, review.QUALITY_FAIR),
    (["подтверждена"] * 5 + ["не подтверждена"] * 5, 0, review.QUALITY_FAIR),
    (["подтверждена"] * 4 + ["не подтверждена"] * 6, 0, review.QUALITY_POOR),
])
def test_quality_grade_thresholds(causes: list[str], disagree: int, grade: str) -> None:
    problems = [{"cause": cause, "category": "не согласен" if i < disagree else "согласен"}
                for i, cause in enumerate(causes)]
    assert review.quality_grade({"problems": problems})[0] == grade


def test_partial_assessment_is_never_good() -> None:
    """Модель вернула одну оценку из десяти: пропущенные — не подтверждения."""
    one = {"problems": [{"cause": "подтверждена", "category": "согласен"}], "requested": 10}
    grade, note = review.quality_grade(one)
    assert grade == review.QUALITY_POOR and "оценка частичная" in note
    nine = {"problems": [{"cause": "подтверждена", "category": "согласен"}] * 9, "requested": 10}
    assert review.quality_grade(nine)[0] == review.QUALITY_FAIR


def test_quality_without_assessment() -> None:
    assert review.quality_grade(None) == (review.QUALITY_NONE, "оценка модели не получена")
    assert review.quality_grade({"error": "qwen не найден"}) == (review.QUALITY_NONE, "qwen не найден")


# --- проверяющая модель -------------------------------------------------------------------


FAKE_QWEN = """#!{python}
import json, os, sys
argv = sys.argv[1:]
prompt = sys.stdin.read()
log = {{"argv": argv, "env": sorted(os.environ),
       "cwd": os.getcwd(), "files": sorted(os.listdir(".")), "prompt": prompt}}
open({log!r}, "w", encoding="utf-8").write(json.dumps(log, ensure_ascii=False))
mode = {mode!r}
if mode == "fail":
    print("wall-clock budget exceeded", file=sys.stderr); sys.exit(55)
if mode == "garbage":
    print("не json"); sys.exit(0)
answer = {{"problems": [
    {{"number": 1, "cause": "подтверждена", "category": "согласен", "category_expected": "",
     "actions": "полезны", "note": "NPE есть в логе"}},
    {{"number": 3, "cause": "частично", "category": "не согласен", "category_expected": "окружение",
     "actions": "общие", "note": "лог сервиса не приложен"}},
    {{"number": 99, "cause": "подтверждена", "category": "согласен", "category_expected": "",
     "actions": "полезны", "note": "лишняя"}}],
    "summary": "Разборам можно доверять."}}
events = [{{"type": "system", "subtype": "init"}},
          {{"type": "result", "subtype": "success", "usage": {{"input_tokens": 900, "output_tokens": 100}},
           "structured_output": answer, "result": ""}}]
print(json.dumps(events, ensure_ascii=False))
"""


def _fake_qwen(tmp_path: Path, mode: str) -> tuple[Path, Path]:
    log = tmp_path / f"qwen-{mode}.json"
    script = tmp_path / f"qwen-{mode}"
    script.write_text(FAKE_QWEN.format(python=sys.executable, log=str(log), mode=mode), encoding="utf-8")
    script.chmod(0o755)
    return script, log


def test_model_assessment_with_clean_context(project: Path, testops: FakeTestOps, capsys,
                                             monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run_dir, done, qdir = _finished_run(project, capsys, monkeypatch, tmp_path)
    save_main(_journal(project, run_dir, done), qdir)
    script, log = _fake_qwen(tmp_path, "ok")
    monkeypatch.setenv(review_model.QWEN_ENV, str(script))
    monkeypatch.setenv("QWEN_CODE_SESSION_ID", "parent-session")

    code, out = _run(["review", "--run", str(run_dir)], capsys)

    assert code == 0, out
    call = json.loads(log.read_text(encoding="utf-8"))
    assert not [key for key in call["env"] if key.startswith("QWEN_CODE_")]  # сеанс родителя
    assert not Path(call["cwd"]).is_relative_to(project)  # без контекста проекта
    assert "--json-schema" in call["argv"] and "plan" in call["argv"]
    assert "=== ПРОБЛЕМА 1" in call["prompt"] and "----- РАЗБОР АГЕНТА -----" in call["prompt"]
    assert "customer is null" in call["prompt"]  # разбор и данные задания
    assert "public class OrderTest" in call["prompt"]  # код из «Где искать код автотеста»
    assert call["files"] == [] and review_model.SHOTS_HEADER not in call["prompt"]  # скриншотов нет
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assessment = facts["assessment"]
    # модель разбирала проблемы 1 и 3 (2 — скрипт); 99 не запрашивалась
    assert [p["number"] for p in assessment["problems"]] == [1, 3]
    assert assessment["usage"] == {"input": 900, "output": 100, "total": 1000}
    assert facts["grades"]["quality"] == review.QUALITY_FAIR
    report = (run_dir / "review" / "report.md").read_text(encoding="utf-8")
    assert "скорее «окружение»" in report and "Разборам можно доверять." in report


def test_reviewer_gets_short_environment(project: Path, testops: FakeTestOps, capsys,
                                         monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No settings reads or credential discovery; exported model environment is inherited."""
    run_dir, _, _ = _finished_run(project, capsys, monkeypatch, tmp_path)
    script, log = _fake_qwen(tmp_path, "ok")
    monkeypatch.setenv(review_model.QWEN_ENV, str(script))
    denied = ("ALLURE_TOKEN", "TRACKER_TOKEN", "QWEN_CODE_SESSION_ID", "QWEN_CODE_KEY",
              "GH_TOKEN", "GITHUB_TOKEN", "GIT_ASKPASS", "SSH_AUTH_SOCK", "NODE_OPTIONS",
              "PYTHONPATH")
    for name in (*denied, "MY_MODEL_KEY", "HTTPS_PROXY", "CUSTOM_CLI_SETTING"):
        monkeypatch.setenv(name, "canary-" + name)
    settings = Path(os.environ["QWEN_HOME"]) / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("{not valid JSON", encoding="utf-8")
    original_read = Path.read_text

    def read(path: Path, *args, **kwargs):
        assert path != settings, "reviewer must not read personal model settings"
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    assert _run(["review", "--run", str(run_dir)], capsys)[0] == 0
    env = set(json.loads(log.read_text(encoding="utf-8"))["env"])
    assert {"PATH", "MY_MODEL_KEY", "HTTPS_PROXY", "QWEN_HOME", "CUSTOM_CLI_SETTING"} <= env
    assert not env & set(denied)


def test_reviewer_gets_screenshots_of_reviewed_problems_only(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    run_dir, _, _ = _finished_run(project, capsys, monkeypatch, tmp_path)
    run_json = run_dir / "run.json"
    run = json.loads(run_json.read_text(encoding="utf-8"))
    order, auto = run["clusters"][0], run["clusters"][1]
    assert not order["auto"] and auto["auto"]
    for entry, width in ((order, 3), (auto, 4)):
        (run_dir / "images" / entry["file_id"]).mkdir(parents=True, exist_ok=True)
        (run_dir / "images" / entry["file_id"] / "1.png").write_bytes(tiny_png(width, width))
    (run_dir / "images" / order["file_id"] / "2.png").write_text("не картинка", encoding="utf-8")
    order["images"] = [
        {"source_id": "S7", "file": f"images/{order['file_id']}/1.png"},
        {"source_id": "S8", "file": f"images/{auto['file_id']}/1.png"},  # чужой проблемы
        {"source_id": "S9", "file": f"images/{order['file_id']}/2.png"},  # не изображение
        {"source_id": "../S1", "file": f"images/{order['file_id']}/1.png"},
    ]
    auto["images"] = [{"source_id": "S3", "file": f"images/{auto['file_id']}/1.png"}]
    run_json.write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
    script, log = _fake_qwen(tmp_path, "ok")
    monkeypatch.setenv(review_model.QWEN_ENV, str(script))

    code, out = _run(["review", "--run", str(run_dir)], capsys)

    assert code == 0, out
    call = json.loads(log.read_text(encoding="utf-8"))
    # в рабочей папке проверяющего — только скриншот оцениваемой проблемы 1, байты те же
    assert call["files"] == ["p01-S7.png"]
    assert (Path(call["cwd"]) / "p01-S7.png").exists() is False  # папка убрана после проверки
    block = call["prompt"].split("=== ПРОБЛЕМА 1 ")[1].split("=== КОНЕЦ ПРОБЛЕМЫ 1")[0]
    assert f"----- {review_model.SHOTS_HEADER}" in block
    assert "S7 — @p01-S7.png\n" in block  # «@имя» qwen подставит изображением
    assert "S8 — изображение не приложено" in block and "S9 — изображение не приложено" in block
    assert "../S1" not in call["prompt"] and call["prompt"].count("@p") == 1
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["assessment"]["images"] == 1


def test_staged_screenshot_keeps_bytes(tmp_path: Path) -> None:
    paths = ws.RunPaths(tmp_path / "run")
    (paths.images("02")).mkdir(parents=True)
    (paths.images("02") / "5.jpg").write_bytes(b"\xff\xd8\xff" + b"0" * 10)
    workdir = tmp_path / "work"
    workdir.mkdir()
    entry = {"file_id": "02", "images": [{"source_id": "S4", "file": "images/02/5.jpg"},
                                          {"source_id": "S5", "file": "images/02/../../x.png"}]}
    assert review_model.stage_images(paths, entry, 12, workdir) == [("S4", "p12-S4.jpg"), ("S5", None)]
    assert (workdir / "p12-S4.jpg").read_bytes() == b"\xff\xd8\xff" + b"0" * 10


@pytest.mark.parametrize("failing", ["read", "write"])
def test_screenshot_copy_failure_is_not_attached_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str,
) -> None:
    """Нет доступа к оригиналу или места для копии — «изображение не приложено», без
    неполной копии; review из-за этого не падает."""
    paths = ws.RunPaths(tmp_path / "run")
    paths.images("02").mkdir(parents=True)
    (paths.images("02") / "5.png").write_bytes(tiny_png())
    workdir = tmp_path / "work"
    workdir.mkdir()
    real_write = Path.write_bytes

    def broken_read(self: Path) -> bytes:
        raise PermissionError(13, "Permission denied")

    def half_write(self: Path, data: bytes) -> int:
        real_write(self, data[:3])
        raise OSError(28, "No space left on device")

    if failing == "read":
        monkeypatch.setattr(Path, "read_bytes", broken_read)
    else:
        monkeypatch.setattr(Path, "write_bytes", half_write)
    entry = {"file_id": "02", "images": [{"source_id": "S4", "file": "images/02/5.png"}]}
    assert review_model.stage_images(paths, entry, 1, workdir) == [("S4", None)]
    assert list(workdir.iterdir()) == []


@pytest.mark.parametrize(("mode", "error_code"), [("fail", "timeout"), ("garbage", "bad_output")])
def test_model_failures_leave_report_without_assessment(
    mode: str, error_code: str, project: Path, testops: FakeTestOps, capsys,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    run_dir, _, _ = _finished_run(project, capsys, monkeypatch, tmp_path)
    script, _ = _fake_qwen(tmp_path, mode)
    monkeypatch.setenv(review_model.QWEN_ENV, str(script))

    code, out = _run(["review", "--run", str(run_dir)], capsys)

    assert code == 0 and "Качество диагнозов: не оценено" in out
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["assessment"]["error_code"] == error_code
    summary = (run_dir / "review" / "pilot-summary.md").read_text(encoding="utf-8")
    assert f"- нет ({error_code})" in summary


def test_missing_qwen_is_reported(project: Path, testops: FakeTestOps, capsys,
                                  monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run_dir, _, _ = _finished_run(project, capsys, monkeypatch, tmp_path)
    monkeypatch.delenv(review_model.QWEN_ENV)
    monkeypatch.setattr(review_model.shutil, "which", lambda name: None)

    _run(["review", "--run", str(run_dir)], capsys)

    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["assessment"]["error_code"] == "qwen_not_found"


def test_categories_come_from_analysis_reference() -> None:
    rows = review_model.categories_table().splitlines()
    assert [row.split("`")[1] for row in rows] == list(review_model.CATEGORIES)


def test_largest_problems_are_reviewed_first() -> None:
    clusters = [{"number": n, "tests": t, "auto": a, "analysed": True}
                for n, t, a in [(1, 2, False), (2, 9, False), (3, 9, False), (4, 50, True)]]
    clusters += [{"number": 10 + n, "tests": 1, "auto": False, "analysed": True} for n in range(12)]
    selected = review_model.select_problems({"clusters": clusters})
    assert [item["number"] for item in selected[:3]] == [2, 3, 1]
    assert len(selected) == review_model.MAX_REVIEWED and all(not item["auto"] for item in selected)


def test_parse_output_reads_tool_use_and_text_result() -> None:
    answer = {"problems": [], "summary": "ок"}
    tool_use = [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "structured_output", "input": answer}]}},
        {"type": "result", "usage": {"input_tokens": 1, "output_tokens": 2}}]
    assert review_model.parse_output(json.dumps(tool_use)) == (answer, {"input": 1, "output": 2, "total": 3})
    text = {"type": "result", "result": "Ответ: " + json.dumps(answer, ensure_ascii=False)}
    assert review_model.parse_output(json.dumps(text))[0] == answer
    assert review_model.parse_output("мусор") == (None, {})


def test_long_note_is_cut_with_ellipsis() -> None:
    cell = review._cell("слово " * 100)
    assert len(cell) == 300 and cell.endswith("…") and "|" not in cell.replace("\\|", "")


def test_review_model_prompt_uses_kak_ispravit_header() -> None:
    assert "КАК ИСПРАВИТЬ" in review_model.SYSTEM_PROMPT
    assert "ЧТО ДЕЛАТЬ" not in review_model.SYSTEM_PROMPT


def _minimal_problem(tmp_path: Path, file_id: str = "01") -> tuple[ws.RunPaths, list[dict[str, object]], Path]:
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    paths = ws.RunPaths(tmp_path / "run")
    paths.clusters_dir.mkdir(parents=True, exist_ok=True)
    paths.analyses_dir.mkdir(parents=True, exist_ok=True)
    (paths.root / "evidence").mkdir(parents=True, exist_ok=True)
    ws.write_text(paths.cluster_task(file_id), "# Кластер 1\n--- [S1 · сообщение об ошибке] ---\nAssertionError")
    ws.write_text(paths.analysis(file_id), "ЧТО СЛОМАЛОСЬ: сбой\nПРИЧИНА: приложение — ошибка")
    selected: list[dict[str, object]] = [{"number": 1, "tests": 2, "file_id": file_id}]
    return paths, selected, project


def test_build_prompt_includes_drilldown_log_chunks(tmp_path: Path) -> None:
    paths, selected, project = _minimal_problem(tmp_path)
    ws.write_json(paths.logs_store("01"), {
        "version": 1,
        "fetched_ids": ["S4", "S5", "S4", "../S1", "S99", "S6"],
    })
    ws.write_json(paths.sources("01"), {
        "S1": {"kind": "message", "text": "AssertionError"},
        "S4": {
            "kind": "log",
            "test_result_id": 101,
            "test_name": "testCreateOrder",
            "section": "лог",
            "attachment": "app.log",
            "lines": "строки 120–130",
            "text": "2026-10-14 ERROR Database deadlock on orders",
        },
        "S5": {
            "kind": "log",
            "test_result_id": 101,
            "test_name": "testCreateOrder",
            "section": "журнал",
            "attachment": "service.json",
            "lines": "строка 42",
            "text": '{"level":"ERROR","msg":"tx rolled back"}',
        },
        "S6": {"kind": "image", "text": ""},
    })

    prompt = review_model.build_prompt(paths, selected, project)

    assert f"----- {review_model.DRILLDOWN_HEADER} -----\n" in prompt
    section = prompt.split(f"----- {review_model.DRILLDOWN_HEADER} -----\n")[1].split(
        "----- КОД АВТОТЕСТА ИЗ ЗАДАНИЯ -----"
    )[0]
    assert "--- [S4 · лог app.log · строки 120–130 · тест testCreateOrder] ---\n" \
           "2026-10-14 ERROR Database deadlock on orders" in section
    assert "--- [S5 · журнал service.json · строка 42 · тест testCreateOrder] ---\n" \
           '{"level":"ERROR","msg":"tx rolled back"}' in section
    assert section.count("--- [S4 ") == 1  # без дублей
    assert "[S1 " not in section and "[S6 " not in section and "S99" not in section and "../S1" not in section


def test_build_prompt_unchanged_without_drilldown(tmp_path: Path) -> None:
    paths, selected, project = _minimal_problem(tmp_path)
    without_logs = review_model.build_prompt(paths, selected, project)
    assert review_model.DRILLDOWN_HEADER not in without_logs

    ws.write_json(paths.logs_store("01"), {"version": 1, "fetched_ids": []})
    with_empty_fetched = review_model.build_prompt(paths, selected, project)
    assert with_empty_fetched == without_logs


@pytest.mark.parametrize("case", [
    "corrupted_logs_json",
    "non_dict_logs_json",
    "non_list_fetched_ids",
    "missing_sources_json",
    "corrupted_sources_json",
])
def test_build_prompt_drilldown_ignores_corrupted_or_missing_files(tmp_path: Path, case: str) -> None:
    paths, selected, project = _minimal_problem(tmp_path)
    baseline = review_model.build_prompt(paths, selected, project)

    if case == "corrupted_logs_json":
        paths.logs_store("01").write_text("{broken json", encoding="utf-8")
    elif case == "non_dict_logs_json":
        paths.logs_store("01").write_text("[]", encoding="utf-8")
    elif case == "non_list_fetched_ids":
        ws.write_json(paths.logs_store("01"), {"fetched_ids": "S4"})
    elif case == "missing_sources_json":
        ws.write_json(paths.logs_store("01"), {"fetched_ids": ["S4"]})
    elif case == "corrupted_sources_json":
        ws.write_json(paths.logs_store("01"), {"fetched_ids": ["S4"]})
        paths.sources("01").write_text("{broken sources", encoding="utf-8")

    assert review_model.build_prompt(paths, selected, project) == baseline


def test_build_prompt_drilldown_handles_bad_metadata_and_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, selected, project = _minimal_problem(tmp_path)
    ws.write_json(paths.logs_store("01"), {"version": 1, "fetched_ids": ["S4", "S5"]})
    ws.write_json(paths.sources("01"), {
        "S4": {
            "kind": 123,
            "test_result_id": True,
            "test_name": {"bad": 1},
            "section": ["bad"],
            "attachment": 999,
            "lines": 42,
            "text": "A" * 180,
        },
        "S5": {
            "kind": "log",
            "attachment": "app.log",
            "text": "B" * 180,
        },
    })
    monkeypatch.setattr(review_model, "MAX_DRILLDOWN_CHARS", 200)

    prompt = review_model.build_prompt(paths, selected, project)

    section = prompt.split(f"----- {review_model.DRILLDOWN_HEADER} -----\n")[1].split(
        "\n----- КОД АВТОТЕСТА ИЗ ЗАДАНИЯ -----"
    )[0]
    assert "--- [S4 · лог] ---\n" in section
    assert section.endswith("… (обрезано)")
    assert len(section) <= 200
    assert "--- [S5 " not in section

    # И когда один кусок сам по себе больше MAX_DRILLDOWN_CHARS.
    monkeypatch.setattr(review_model, "MAX_DRILLDOWN_CHARS", 100)
    prompt_one = review_model.build_prompt(paths, selected, project)
    section_one = prompt_one.split(f"----- {review_model.DRILLDOWN_HEADER} -----\n")[1].split(
        "\n----- КОД АВТОТЕСТА ИЗ ЗАДАНИЯ -----"
    )[0]
    assert "--- [S4 · лог] ---\n" in section_one
    assert section_one.endswith("… (обрезано)")
    assert len(section_one) <= 100


def test_reviewer_receives_drilldown_chunks_and_prompt_rule(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    run_dir, _, _ = _finished_run(project, capsys, monkeypatch, tmp_path)
    run = ws.read_json(run_dir / "run.json")
    order_id = run["clusters"][0]["file_id"]
    paths = ws.RunPaths(run_dir)
    sources = ws.read_json(paths.sources(order_id))
    sources["S9"] = {
        "kind": "log",
        "test_result_id": 1001,
        "test_name": "OrderTest.createOrder",
        "section": "лог",
        "attachment": "order-service.log",
        "lines": "строки 210–215",
        "text": "2026-10-14 ERROR HikariPool-1 connection timeout",
    }
    ws.write_json(paths.sources(order_id), sources)
    ws.write_json(paths.logs_store(order_id), {"version": 1, "fetched_ids": ["S9"]})

    script, log = _fake_qwen(tmp_path, "ok")
    monkeypatch.setenv(review_model.QWEN_ENV, str(script))

    code, out = _run(["review", "--run", str(run_dir)], capsys)

    assert code == 0, out
    call = json.loads(log.read_text(encoding="utf-8"))
    sys_idx = call["argv"].index("--system-prompt") + 1
    assert review_model.DRILLDOWN_HEADER in call["argv"][sys_idx]
    assert "alla_skill.py log" in call["argv"][sys_idx]
    block1 = call["prompt"].split("=== ПРОБЛЕМА 1 ")[1].split("=== КОНЕЦ ПРОБЛЕМЫ 1")[0]
    block3 = call["prompt"].split("=== ПРОБЛЕМА 3 ")[1].split("=== КОНЕЦ ПРОБЛЕМЫ 3")[0]
    assert f"----- {review_model.DRILLDOWN_HEADER} -----" in block1
    assert "--- [S9 · лог order-service.log · строки 210–215 · тест OrderTest.createOrder] ---\n" \
           "2026-10-14 ERROR HikariPool-1 connection timeout" in block1
    assert review_model.DRILLDOWN_HEADER not in block3


# --- Code Mode (exec, Qwen Code ≥ 0.29) ---------------------------------------------------


def test_review_of_clean_code_mode_run(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """``review`` находит журнал и проверяет правила, если агент работал в Code Mode (``exec``),
    включая случай, когда JS не перепечатывал сырую строку ``STATUS:`` в ``text(...)``."""
    run_dir, done, qdir = _finished_run(project, capsys, monkeypatch, tmp_path)
    j = Journal("pilot-1", project)
    j.user("/allure-alla-extension:launch 777")
    j.exec_skill("prepare 777", f"STATUS: analyze\nПапка разбора: {run_dir}")
    j.exec_call(
        f"""
        const run = {json.dumps(str(run_dir))};
        await tools.read_file({{ file_path: `${{run}}/clusters/01.md` }});
        await tools.write_file({{ file_path: `${{run}}/analyses/01.md`, content: "…" }});
        const v = await tools.run_shell_command({{ command: {json.dumps(f"{SKILL} verify 01 --run {run_dir}")} }});
        text("verified 01");
        """,
        "verified 01",
    )
    j.exec_skill(f"next {run_dir}", done)
    j.text(_report_block(done))
    save_main(j, qdir)

    code, out = _run(["review", "--run", str(run_dir), "--no-model"], capsys)

    assert code == 0 and out.startswith("STATUS: reviewed"), out
    block = _report_block(out)
    assert "Ход разбора: чисто" in block
    assert "Правила исполнителя: соблюдено 6 из 6" in block
    assert "журнал сеанса Qwen не найден" not in block
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["journal"]["found"] and facts["journal"]["reached_done"]
    assert facts["journal"]["no_status"] == []
    assert facts["journal"]["skill_commands"]["verify:exec"] == 1
    summary = (run_dir / "review" / "pilot-summary.md").read_text(encoding="utf-8")
    assert "## Журнал сеанса\n\n- не найден" not in summary
    assert "verify:exec ×1" in summary


def test_review_finds_failures_and_rule_violations_in_code_mode(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Сбои команд скилла (STATUS: error с префиксом Script error, traceback, обрыв exec) и
    нарушения правил внутри ``exec`` попадают в отчёт ``review`` так же, как в прямом режиме."""
    run_dir, done, qdir = _finished_run(project, capsys, monkeypatch, tmp_path)
    j = Journal("pilot-1", project)
    j.exec_skill("prepare 777", f"STATUS: analyze\nПапка разбора: {run_dir}")
    j.exec_call('await tools.glob({ pattern: "**/OrderTest.java" }); text("found");', "found")
    j.exec_skill(
        f"verify 01 --run {run_dir}",
        f"Script error:\nSTATUS: error\nНе найден файл разбора {run_dir}",
        wrap_shell=False,
        error=True,
    )
    j.exec_skill(f"next {run_dir}", f"Traceback (most recent call last):\nKeyError: 'x' {run_dir}", error=True)
    j.exec_skill(f"next {run_dir}", "Script error:\nCommand timed out after 120s", wrap_shell=False, error=True)
    j.exec_skill(f"next {run_dir}", done)
    j.text("Пересказ вместо отчёта.")
    save_main(j, qdir)

    code, out = _run(["review", "--run", str(run_dir), "--no-model"], capsys)

    assert code == 0, out
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["journal"]["found"]
    assert facts["grades"]["process"] == review.PROCESS_FAILED
    codes = {code for code, _ in facts["grades"]["process_reasons"]}
    assert {"status_error", "exception", "no_status", "rule:no_code_search", "rule:report_verbatim"} <= codes
    assert facts["journal"]["status_errors"][0]["text"].startswith("Не найден файл разбора")


def test_review_supports_mixed_direct_and_code_mode_sessions(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Если первый сеанс шёл в прямом режиме, а продолжение — в Code Mode, оба хода входят
    в окно разбора и проверяются вместе."""
    run_dir, done, qdir = _finished_run(project, capsys, monkeypatch, tmp_path)
    state = ws.read_json(run_dir / "state.json")
    state["sessions"] = ["pilot-1", "pilot-2"]
    ws.write_json(run_dir / "state.json", state)

    clock = Clock()
    first = Journal("pilot-1", project, clock)
    first.user("/allure-alla-extension:launch 777")
    first.skill("prepare 777", f"STATUS: analyze\nПапка разбора: {run_dir}")
    second = Journal("pilot-2", project, clock)
    second.user("продолжи")
    second.exec_skill(f"next {run_dir}", done)
    second.text(_report_block(done))
    save_main(first, qdir)
    save_main(second, qdir)

    code, out = _run(["review", "--run", str(run_dir), "--no-model"], capsys)

    assert code == 0 and "Ход разбора: чисто" in _report_block(out), out
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["journal"]["skill_commands"] == {"next:done": 1, "prepare:analyze": 1}


def test_review_catches_partial_nested_and_multi_shell_exec_failures(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Ошибка ``exec`` не теряется ни при частичных ``code_mode_tool_result``, ни когда вторая
    команда скилла в одном ``exec`` оборвалась после успешной первой."""
    from skill_journal import shell_output_029

    run_dir, done, qdir = _finished_run(project, capsys, monkeypatch, tmp_path)
    j = Journal("pilot-1", project)
    j.exec_skill("prepare 777", f"STATUS: analyze\nПапка разбора: {run_dir}")
    # Частичный code_mode_tool_result: read_file успел записаться, verify упал по таймауту exec.
    j.exec_call(
        f"""
        await tools.read_file({{ file_path: {json.dumps(str(run_dir / "clusters" / "01.md"))} }});
        await tools.run_shell_command({{ command: {json.dumps(f"{SKILL} verify 01 --run {run_dir}")} }});
        """,
        "Script error:\nCommand timed out after 120s",
        nested_results=[("read_file", "# Кластер 1", False)],
        error=True,
    )
    # Две команды в одном exec без nested_results: первая STATUS: ok, вторая оборвалась.
    j.exec_call(
        f"""
        const r1 = await tools.run_shell_command({{ command: {json.dumps(f"{SKILL} verify 01 --run {run_dir}")} }});
        text(r1.output);
        const r2 = await tools.run_shell_command({{ command: {json.dumps(f"{SKILL} verify 02 --run {run_dir}")} }});
        text(r2.output);
        """,
        shell_output_029("STATUS: ok\n01", code_mode=True) + "\nScript error:\nCommand timed out",
        error=True,
    )
    j.exec_skill(f"next {run_dir}", done)
    j.text(_report_block(done))
    save_main(j, qdir)

    code, out = _run(["review", "--run", str(run_dir), "--no-model"], capsys)

    assert code == 0, out
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["grades"]["process"] == review.PROCESS_FAILED
    assert len(facts["journal"]["no_status"]) == 2
    assert all(item["command"] == "verify" for item in facts["journal"]["no_status"])


def test_review_records_exec_error_after_clean_unwrapped_status(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Если JS вывел очищенный ``STATUS: ok`` без shell-обёртки, а затем сам упал с ошибкой
    ``exec``, ошибка попадает в ``tool_errors['exec']`` и не теряется в ``review``."""
    run_dir, done, qdir = _finished_run(project, capsys, monkeypatch, tmp_path)
    j = Journal("pilot-1", project)
    j.exec_skill("prepare 777", f"STATUS: analyze\nПапка разбора: {run_dir}")
    j.exec_skill(
        f"verify 01 --run {run_dir}",
        "STATUS: ok\nScript error:\nTypeError: cannot read properties of undefined",
        wrap_shell=False,
        error=True,
    )
    j.exec_skill(f"next {run_dir}", done)
    j.text(_report_block(done))
    save_main(j, qdir)

    code, out = _run(["review", "--run", str(run_dir), "--no-model"], capsys)

    assert code == 0, out
    facts = json.loads((run_dir / "review" / "facts.json").read_text(encoding="utf-8"))
    assert facts["journal"]["tool_errors"] == {"exec": 1}
    assert facts["grades"]["process"] == review.PROCESS_NOTES
