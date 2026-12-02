"""Протокол ``STATUS:``, возобновление ``prepare``, ``skip``, ``check``, ``clean``, подсказки об ошибках."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import httpx
import pytest
from skill_fake_testops import TOKEN, FakeTestOps, LaunchFixture, default_launch, green_launch
from skill_fixtures import (  # noqa: F401
    allow_testops,
    project_fixture,
    testops_fixture,
    use_memory_keyring,
)
from test_skill_flow import (
    MARKDOWN_ANALYSIS,
    PROPOSAL,
    TEST_ANALYSIS,
    VALID_ANALYSIS,
    _finish,
    _next,
    _prepare,
    _run,
)

from alla_core.config import Settings
from alla_core.exceptions import AllureApiError, PaginationLimitError
from alla_skill_lib import cli
from alla_skill_lib import workspace as ws
from alla_skill_lib.errors import fetch_error_hint


def _clusters(run: dict) -> tuple[str, str]:
    order, login = [entry["file_id"] for entry in run["clusters"] if not entry["auto"]]
    return order, login


# --- каждый вывод начинается со STATUS ------------------------------------------


def test_next_output_names_the_launch(project: Path, testops: FakeTestOps, capsys) -> None:
    run_dir, _, _ = _prepare(project, capsys)

    lines = _next(run_dir, capsys).splitlines()
    assert lines[0] == "STATUS: analyze"
    assert lines[1] == f"Прогон #777 «Regression nightly» · папка {run_dir}"

    code, out = _run(["next", "--project-root", str(project)], capsys)
    assert code == 0 and "взят последний разбор" in out
    code, out = _run(["next", "--run", str(run_dir), "--project-root", str(project)], capsys)
    assert code == 0 and "взят последний разбор" not in out


def test_argument_errors_start_with_status(project: Path, capsys) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["prepare", "не-номер", "--project-root", str(project)])
    assert raised.value.code == 2
    out = capsys.readouterr().out
    assert out.startswith("STATUS: error") and "не вижу номера запуска" in out


def test_unexpected_exception_becomes_error_status(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def boom(argv: list[str] | None) -> int:
        raise RuntimeError("что-то сломалось")

    monkeypatch.setattr(cli, "_dispatch", boom)
    code, out = _run(["next"], capsys)
    assert code == 1
    assert out.startswith("STATUS: error") and "RuntimeError: что-то сломалось" in out
    assert "остановись" in out


def test_prepare_accepts_launch_url_and_hash(project: Path, testops: FakeTestOps, capsys) -> None:
    for reference in ("https://testops.example/project/5/launch/777/tree", "#777", "777"):
        code, out = _run(["prepare", reference, "--fresh", "--project-root", str(project)], capsys)
        assert code == 0 and out.startswith("STATUS: analyze"), (reference, out)
        assert "Прогон #777" in out


def test_prepare_progress_goes_to_stderr(project: Path, testops: FakeTestOps, capsys) -> None:
    code = cli.main(["prepare", "777", "--project-root", str(project)])
    captured = capsys.readouterr()
    assert code == 0 and captured.out.startswith("STATUS: ")
    assert "Получаю результаты прогона #777" in captured.err
    assert "Кластеризую 4 падений" in captured.err


# --- возобновление prepare -------------------------------------------------------


def test_prepare_resumes_unfinished_run(project: Path, testops: FakeTestOps, capsys) -> None:
    run_dir, run, _ = _prepare(project, capsys)
    order, _ = _clusters(run)
    (run_dir / "analyses" / f"{order}.md").write_text(VALID_ANALYSIS, encoding="utf-8")
    requests_before = len(testops.requests)

    code, out = _run(["prepare", "777", "--project-root", str(project)], capsys)
    assert code == 0 and out.startswith("STATUS: analyze")
    assert "Продолжаю неоконченный разбор прогона #777" in out
    assert f"Папка разбора: {run_dir}" in out and "--fresh" in out
    assert len(testops.requests) == requests_before  # TestOps заново не опрашивался
    assert len(list((project / "alla-reports").glob("777-*"))) == 1

    code, out = _run(["prepare", "777", "--fresh", "--project-root", str(project)], capsys)
    assert code == 0 and "Продолжаю" not in out
    assert len(list((project / "alla-reports").glob("777-*"))) == 2


def test_prepare_starts_new_run_after_finished_or_stale(
    project: Path, testops: FakeTestOps, capsys
) -> None:
    run_dir, run, _ = _prepare(project, capsys)
    order, login = _clusters(run)
    _finish(run_dir, capsys, {order: VALID_ANALYSIS, login: MARKDOWN_ANALYSIS})
    _, again, _ = _prepare(project, capsys)  # прошлый разбор закончен — новый
    assert len(list((project / "alla-reports").glob("777-*"))) == 2

    old = time.time() - 3 * 86400  # неоконченный, но давний — тоже новый
    for path in (project / "alla-reports").glob("777-*"):
        if not (path / "report.md").exists():
            os.utime(path / "run.json", (old, old))
    _prepare(project, capsys)
    assert len(list((project / "alla-reports").glob("777-*"))) == 3


@pytest.mark.parametrize("green", [False, True])
@pytest.mark.parametrize("existing", [False, True])
def test_failed_report_publication_never_leaves_a_partial_completion_marker(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys,
    green: bool, existing: bool,
) -> None:
    if green:
        FakeTestOps(green_launch()).install(monkeypatch)
    launch_id = 778 if green else 777
    run_dir, run, _ = _prepare(project, capsys, launch_id=launch_id)
    if not green:
        order, login = _clusters(run)
        _finish(run_dir, capsys, {order: VALID_ANALYSIS, login: MARKDOWN_ANALYSIS})
    paths = ws.RunPaths(run_dir)
    original = paths.report.read_bytes()
    if not existing:
        paths.report.unlink()
    saved = {p: p.read_bytes() for p in paths.analyses_dir.glob("*.md")}
    if paths.summary.exists():
        saved[paths.summary] = paths.summary.read_bytes()
    real_write, real_replace = ws.write_text, os.replace

    def broken_write(path: Path, text: str) -> None:
        if path == paths.report:
            path.write_bytes(text.encode()[:20])
            raise OSError("disk full")
        real_write(path, text)

    def broken_replace(src, dst) -> None:
        if Path(dst) == paths.report:
            Path(src).write_bytes(Path(src).read_bytes()[:20])
            raise OSError("disk full")
        real_replace(src, dst)

    with monkeypatch.context() as patcher:
        patcher.setattr(ws, "write_text", broken_write)
        patcher.setattr(os, "replace", broken_replace)
        code, out = _run(["next", str(run_dir)], capsys)
        assert code == 1 and out.startswith("STATUS: error"), out
        if existing:
            assert paths.report.read_bytes() == original
        else:
            assert not paths.report.exists()
        assert not list(run_dir.glob("report.md.*.tmp"))

    assert all(path.read_bytes() == content for path, content in saved.items())
    if not existing:
        requests_before = len(testops.requests)
        code, out = _run(["prepare", str(launch_id), "--project-root", str(project)], capsys)
        assert code == 0 and out.startswith("STATUS: done"), out
        assert "Продолжаю неоконченный разбор" in out
        assert len(testops.requests) == requests_before
        assert len(list(run_dir.parent.glob(f"{launch_id}-*"))) == 1
    else:
        assert _next(run_dir, capsys).startswith("STATUS: done")
    assert paths.report.read_bytes() == original


def test_invalid_utf8_history_does_not_block_prepare_or_done(
    project: Path, testops: FakeTestOps, capsys,
) -> None:
    reports = project / "alla-reports"
    reports.mkdir()
    history = reports / "history.jsonl"
    history.write_bytes(b"\xff\xfe\n")
    run_dir, run, out = _prepare(project, capsys)
    assert out.startswith("STATUS: analyze"), out
    order, login = _clusters(run)
    _finish(run_dir, capsys, {order: VALID_ANALYSIS, login: MARKDOWN_ANALYSIS})
    assert _next(run_dir, capsys).startswith("STATUS: done")
    from alla_skill_lib.history import load_history

    assert len(load_history(reports)) == 2
    assert history.read_bytes().startswith(b"\xff\xfe\n")


def _run_dir_of(out: str) -> Path:
    line = next(line for line in out.splitlines() if line.startswith("Папка разбора:"))
    return Path(line.split(":", 1)[1].strip())


def _last_run(project: Path) -> str:
    return (project / "alla-reports" / ".last_run").read_text(encoding="utf-8").strip()


# Сбой записи оставляет run.json пустым или оборванным: такой разбор не продолжить.
BROKEN_RUN_JSON = ["", "  \n", '{"clusters": [', "[]", '{"launch_id": 777}']


@pytest.mark.parametrize("content", BROKEN_RUN_JSON)
def test_prepare_skips_unreadable_run_json(
    project: Path, testops: FakeTestOps, capsys, content: str
) -> None:
    broken, _, _ = _prepare(project, capsys)
    (broken / "run.json").write_text(content, encoding="utf-8")
    requests_before = len(testops.requests)

    code, out = _run(["prepare", "777", "--project-root", str(project)], capsys)
    assert code == 0 and out.startswith("STATUS: analyze"), out
    assert "Продолжаю" not in out
    assert len(testops.requests) > requests_before  # данные получены заново
    fresh = _run_dir_of(out)
    assert fresh != broken and (fresh / "run.json").stat().st_size > 0
    assert _last_run(project) == str(fresh)
    assert len(list((project / "alla-reports").glob("777-*"))) == 2  # битая папка не удалена


def test_prepare_resumes_older_run_when_newest_is_broken(
    project: Path, testops: FakeTestOps, capsys
) -> None:
    good, _, _ = _prepare(project, capsys)
    _, out = _run(["prepare", "777", "--fresh", "--project-root", str(project)], capsys)
    newest = _run_dir_of(out)
    old = time.time() - 100
    os.utime(good / "run.json", (old, old))
    (newest / "run.json").write_bytes(b"")
    requests_before = len(testops.requests)

    code, out = _run(["prepare", "777", "--project-root", str(project)], capsys)
    assert code == 0 and out.startswith("STATUS: analyze")
    assert "Продолжаю неоконченный разбор прогона #777" in out
    assert f"Папка разбора: {good}" in out
    assert len(testops.requests) == requests_before
    assert _last_run(project) == str(good)
    assert len(list((project / "alla-reports").glob("777-*"))) == 2


def test_commands_explain_a_broken_run_json(project: Path, testops: FakeTestOps, capsys) -> None:
    run_dir, _, _ = _prepare(project, capsys)
    (run_dir / "run.json").write_bytes(b"")

    for argv in (["next"], ["next", str(run_dir)], ["verify", "1", "--run", str(run_dir)]):
        code, out = _run([*argv, "--project-root", str(project)], capsys)
        assert code == 1 and out.startswith("STATUS: error"), (argv, out)
        assert "пуст" in out and "prepare 777 --fresh" in out, (argv, out)
        assert "Внутренняя ошибка" not in out


def test_run_of_another_version_is_not_resumed(
    project: Path, testops: FakeTestOps, capsys
) -> None:
    """Поддерживается только текущий формат папки: прежнюю не продолжить, prepare начнёт новую."""
    run_dir, run, _ = _prepare(project, capsys)
    ws.write_json(run_dir / "run.json", {**run, "schema": ws.RUN_SCHEMA - 1})

    for argv in (["next", str(run_dir)], ["verify", "1", "--run", str(run_dir)]):
        code, out = _run([*argv, "--project-root", str(project)], capsys)
        assert code == 1 and out.startswith("STATUS: error"), (argv, out)
        assert "прежней версией скилла" in out and "prepare 777 --fresh" in out, (argv, out)

    code, out = _run(["prepare", "777", "--project-root", str(project)], capsys)
    assert code == 0 and "Продолжаю неоконченный разбор" not in out, out
    assert len(list((project / "alla-reports").glob("777-*"))) == 2


@pytest.mark.parametrize("content", ["", "{", "[]"])
def test_next_survives_unreadable_state_json(
    project: Path, testops: FakeTestOps, capsys, content: str
) -> None:
    run_dir, _, _ = _prepare(project, capsys)
    (run_dir / "state.json").write_text(content, encoding="utf-8")

    assert _next(run_dir, capsys).startswith("STATUS: analyze")


def test_write_atomic_syncs_file_before_replace(tmp_path: Path, monkeypatch) -> None:
    synced: list[int] = []
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        synced.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    target = tmp_path / "run.json"
    ws.write_atomic(target, "строка\n")

    assert synced
    assert target.read_bytes() == "строка\n".encode()
    assert list(tmp_path.iterdir()) == [target]


# --- ошибки получения прогона ----------------------------------------------------


def test_empty_launch_is_an_error(project: Path, monkeypatch, capsys) -> None:
    empty = LaunchFixture(launch={"id": 780, "name": "Пустой", "projectId": 5}, results=[])
    FakeTestOps(empty).install(monkeypatch)
    code, out = _run(["prepare", "780", "--project-root", str(project)], capsys)
    assert code == 1
    assert out.startswith("STATUS: error") and "нет ни одного результата" in out
    assert not (project / "alla-reports").exists()


def test_bad_token_gets_a_hint(project: Path, monkeypatch, capsys) -> None:
    FakeTestOps(default_launch(), auth_status=401).install(monkeypatch)
    code, out = _run(["prepare", "777", "--project-root", str(project)], capsys)
    assert code == 1 and "Проверь ALLURE_TOKEN" in out and TOKEN not in out


def test_unknown_launch_gets_a_hint(project: Path, testops: FakeTestOps, capsys) -> None:
    # По MCP несуществующий прогон не отличить от пустого: оба — без результатов.
    code, out = _run(["prepare", "999", "--project-root", str(project)], capsys)
    assert code == 1 and "нет ни одного результата" in out and "Проверь номер запуска" in out


def _settings() -> Settings:
    return Settings(endpoint="https://testops.example", token="t", max_pages=7, request_timeout=11)


def _wrapped(cause: BaseException, endpoint: str = "mcp") -> AllureApiError:
    error = AllureApiError(0, str(cause), endpoint)
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_wrapped(httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] bad")), "SSL_CERT_FILE"),
        (_wrapped(httpx.ReadTimeout("slow")), "ALLURE_REQUEST_TIMEOUT (сейчас 11 с)"),
        (_wrapped(httpx.ConnectError("refused")),
         "Нет соединения с https://testops.example/api/mcp. Проверь ALLURE_ENDPOINT"),
        (PaginationLimitError("много"), "ALLURE_MAX_PAGES (сейчас 7)"),
        (AllureApiError(404, "нет", "/api/launch/1"), "Запуск не найден"),
        (AllureApiError(403, "нельзя", "/api/launch/1"), "Проверь ALLURE_TOKEN"),
        (AllureApiError(401, "unauthorized", "mcp"), "Проверь ALLURE_TOKEN"),
        (RuntimeError("непонятно"), ""),
    ],
)
def test_fetch_error_hints(exc: BaseException, expected: str) -> None:
    hint = fetch_error_hint(exc, _settings(), Path("/skill/.env"))
    assert (expected in hint) if expected else hint == ""



def test_connect_hint_names_the_own_mcp_url() -> None:
    settings = Settings(endpoint="https://testops.example", token="t", mcp_url="https://mcp.example/x")
    hint = fetch_error_hint(_wrapped(httpx.ConnectError("refused")), settings, Path("/skill/.env"))
    assert "Нет соединения с https://mcp.example/x. Проверь ALLURE_MCP_URL" in hint


def test_tls_hint_offers_trusting_the_proxy_and_never_disabling_verification() -> None:
    error = _wrapped(httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] bad"))
    hint = fetch_error_hint(error, _settings(), Path("/skill/.env"))
    assert "SSL_CERT_FILE" in hint
    assert "SSL_VERIFY" not in hint
    assert "отключить нельзя" in hint

# --- зависшая модель, файлы модели, битые кластеры ---------------------------------


def test_unchanged_invalid_file_is_eventually_flagged(
    project: Path, testops: FakeTestOps, capsys
) -> None:
    run_dir, run, _ = _prepare(project, capsys)
    order, _ = _clusters(run)
    (run_dir / "analyses" / f"{order}.md").write_text("ПРИЧИНА: баг\nбез формата", encoding="utf-8")

    statuses = [_next(run_dir, capsys).splitlines()[0] for _ in range(5)]
    assert statuses[:4] == ["STATUS: fix"] * 4
    assert statuses[4] == "STATUS: analyze"  # третья засчитанная попытка — принято с пометкой


def test_model_file_with_bom_and_bad_bytes_does_not_crash(
    project: Path, testops: FakeTestOps, capsys
) -> None:
    run_dir, run, _ = _prepare(project, capsys)
    order, _ = _clusters(run)
    (run_dir / "analyses" / f"{order}.md").write_bytes(
        b"\xef\xbb\xbf" + VALID_ANALYSIS.encode("utf-8") + b"\n\xff\xfe\n"
    )
    out = _next(run_dir, capsys)
    assert out.startswith("STATUS: analyze")  # разбор принят, дальше — второй кластер


def test_broken_cluster_degrades_to_unknown(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def boom(**kwargs: object) -> str:
        raise ValueError("битый кластер")

    monkeypatch.setattr(cli, "build_cluster_task_with_sources", boom)
    run_dir, run, out = _prepare(project, capsys)

    assert all(entry["auto"] for entry in run["clusters"])
    assert any("задание не подготовлено (ValueError: битый кластер)" in w for w in run["warnings"])
    assert "Внимание: Проблема 1: задание не подготовлено" in out
    assert out.startswith("STATUS: summary")
    first = (run_dir / "analyses" / f"{run['clusters'][0]['file_id']}.md").read_text(encoding="utf-8")
    assert "Не удалось подготовить данные этой проблемы (ValueError)" in first


# --- skip ---------------------------------------------------------------------------


def test_skip_writes_stub_and_reports_it(project: Path, testops: FakeTestOps, capsys) -> None:
    run_dir, run, _ = _prepare(project, capsys)
    order, login = _clusters(run)

    code, out = _run(["skip", str(int(order)), "--reason", "чужой сервис", "--run", str(run_dir)], capsys)
    assert code == 0 and out.startswith("STATUS: saved")
    stub = (run_dir / "analyses" / f"{order}.md").read_text(encoding="utf-8")
    assert "Причина пропуска: чужой сервис." in stub

    out = _finish(run_dir, capsys, {login: MARKDOWN_ANALYSIS})
    assert f"Пропущено без разбора по просьбе пользователя: {int(order)}." in out
    assert "### Замечания" in out

    auto = next(entry["file_id"] for entry in run["clusters"] if entry["auto"])
    code, out = _run(["skip", str(int(auto)), "--run", str(run_dir)], capsys)
    assert code == 1 and out.startswith("STATUS: error") and "разобрана автоматически" in out


def test_analyze_progress_counts_only_clusters_with_data(
    project: Path, testops: FakeTestOps, capsys
) -> None:
    run_dir, _, out = _prepare(project, capsys)
    assert "Готово разборов: 0 из 2 (ещё 1 без данных об ошибке разобраны автоматически)" in out


# --- check и clean ------------------------------------------------------------------


def test_check_reports_ready_without_leaking_token(project: Path, testops: FakeTestOps, capsys) -> None:
    code, out = _run(["check", "--project-root", str(project)], capsys)
    assert code == 0 and out.startswith("STATUS: ready")
    assert "ALLURE_ENDPOINT: https://testops.example" in out and "токен принят" in out
    assert TOKEN not in out
    assert not (project / "alla-reports").exists()  # check ничего не создаёт


def test_check_reports_missing_config_and_bad_token(project: Path, monkeypatch, capsys) -> None:
    FakeTestOps(default_launch(), auth_status=401).install(monkeypatch)
    code, out = _run(["check", "--project-root", str(project)], capsys)
    assert code == 1 and out.startswith("STATUS: error") and "Проверь ALLURE_TOKEN" in out

    use_memory_keyring(monkeypatch, None)
    code, out = _run(["check", "--project-root", str(project)], capsys)
    assert code == 2 and "ALLURE_TOKEN" in out


def test_shared_settings_live_outside_the_extension_folder(
    project: Path, testops: FakeTestOps, monkeypatch, capsys
) -> None:
    """Общие настройки — <QWEN_HOME>/alla.env; <extension>/.env (его перезаписывает Qwen) не читается."""
    from alla_skill_lib import workspace

    allow_testops(project, "https://testops.example")
    legacy = workspace.SKILL_DIR / ".env"
    legacy.write_text("ALLURE_ENDPOINT=https://testops.example\nALLURE_PROJECT_ID=5\n", encoding="utf-8")
    code, out = _run(["check", "--project-root", str(project)], capsys)
    assert code == 2 and out.startswith("STATUS: error"), out
    assert f"Внимание: {legacy} больше не читается" in out
    assert "ALLURE_ENDPOINT, ALLURE_PROJECT_ID" in out

    user_env = workspace.user_env_file()
    user_env.parent.mkdir(parents=True, exist_ok=True)
    user_env.write_text("ALLURE_ENDPOINT=https://testops.example\n", encoding="utf-8")
    code, out = _run(["check", "--project-root", str(project)], capsys)
    assert code == 0 and out.startswith("STATUS: ready"), out
    assert f"Файл настроек: {user_env} — есть (общий для пользователя" in out


def test_user_env_file_follows_qwen_home(tmp_path: Path, monkeypatch) -> None:
    from alla_skill_lib import workspace

    monkeypatch.undo()  # без подмены из фикстур: проверяется сама функция
    monkeypatch.setenv("QWEN_HOME", str(tmp_path / "qh"))
    assert workspace.user_env_file() == tmp_path / "qh" / "alla.env"
    monkeypatch.delenv("QWEN_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert workspace.user_env_file() == tmp_path / "home" / ".qwen" / "alla.env"
    assert workspace.SKILL_DIR not in workspace.user_env_file().parents


def test_clean_removes_only_old_runs(project: Path, testops: FakeTestOps, capsys) -> None:
    old_dir, run_data, _ = _prepare(project, capsys, launch_id=777)
    reports = project / "alla-reports"
    (reports / "history.jsonl").write_text("{}\n", encoding="utf-8")
    fresh = reports / "555-20260101-000000"
    fresh.mkdir()
    (fresh / "clusters").mkdir()
    (fresh / "analyses").mkdir()
    fresh_run = {
        **run_data,
        "launch_id": 555,
        "launch_url": "https://testops.example/launch/555",
    }
    (fresh / "run.json").write_text(json.dumps(fresh_run), encoding="utf-8")
    long_ago = time.time() - 30 * 86400
    os.utime(old_dir / "run.json", (long_ago, long_ago))

    code, out = _run(["clean", "--dry-run", "--project-root", str(project)], capsys)
    assert code == 0 and "Будут удалены" in out and str(old_dir) in out
    assert str(fresh) not in out
    assert old_dir.exists()

    code, out = _run(["clean", "--project-root", str(project)], capsys)
    assert code == 0 and "Удалены" in out
    assert not old_dir.exists() and fresh.exists() and (reports / "history.jsonl").exists()


def test_clean_ignores_foreign_broken_and_symlinked_dirs_but_removes_old_schema(
    project: Path, testops: FakeTestOps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    old_dir, run_data, _ = _prepare(project, capsys, launch_id=777)
    long_ago = time.time() - 30 * 86400

    # Папка прежней версии RUN_SCHEMA должна удаляться clean.
    legacy = project / "alla-reports" / "888-20260101-000000"
    legacy.mkdir()
    (legacy / "clusters").mkdir()
    (legacy / "analyses").mkdir()
    legacy_run = {
        **run_data,
        "schema": 1,
        "launch_id": 888,
        "launch_url": "https://testops.example/launch/888",
    }
    (legacy / "run.json").write_text(json.dumps(legacy_run), encoding="utf-8")
    os.utime(legacy / "run.json", (long_ago, long_ago))

    # Чужая папка с run.json произвольного формата (например, --reports-dir указан мимо).
    foreign = project / "alla-reports" / "experiment-1"
    foreign.mkdir()
    (foreign / "run.json").write_text('{"tool": "other"}', encoding="utf-8")
    os.utime(foreign / "run.json", (long_ago, long_ago))

    # Папка с похожим именем и структурой, но чужим содержимым run.json.
    spoofed = project / "alla-reports" / "999-20260101-000000"
    spoofed.mkdir()
    (spoofed / "clusters").mkdir()
    (spoofed / "analyses").mkdir()
    (spoofed / "run.json").write_text('{"schema": 1, "launch_id": 111}', encoding="utf-8")
    os.utime(spoofed / "run.json", (long_ago, long_ago))

    # Битый/пустой run.json в папке с похожим именем — не удаляется.
    broken = project / "alla-reports" / "444-20260101-000000"
    broken.mkdir()
    (broken / "clusters").mkdir()
    (broken / "analyses").mkdir()
    (broken / "run.json").write_text("{broken", encoding="utf-8")
    os.utime(broken / "run.json", (long_ago, long_ago))

    # Чрезмерно глубокий JSON (RecursionError в json.loads) не роняет и не останавливает clean.
    deep = project / "alla-reports" / "333-20260101-000000"
    deep.mkdir()
    (deep / "clusters").mkdir()
    (deep / "analyses").mkdir()
    (deep / "run.json").write_text("[" * 2000 + "0" + "]" * 2000, encoding="utf-8")
    os.utime(deep / "run.json", (long_ago, long_ago))

    # Симлинк на настоящую старую папку вне reports_dir — не удаляется и не числится удалённым.
    outside = tmp_path / "outside-run"
    shutil.copytree(old_dir, outside)
    os.utime(outside / "run.json", (long_ago, long_ago))
    linked_dir = project / "alla-reports" / old_dir.name
    shutil.rmtree(old_dir)
    linked_dir.symlink_to(outside, target_is_directory=True)

    # Обычная папка с симлинком run.json на старый валидный файл — не удаляется,
    # в том числе без O_NOFOLLOW (как на Windows).
    linked_json_dir = project / "alla-reports" / "777-20260102-000000"
    linked_json_dir.mkdir()
    (linked_json_dir / "clusters").mkdir()
    (linked_json_dir / "analyses").mkdir()
    (linked_json_dir / "run.json").symlink_to(outside / "run.json")
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)

    code, out = _run(
        ["clean", "--reports-dir", str(project / "alla-reports"), "--older-than-days", "14"],
        capsys,
    )
    assert code == 0, out
    assert out.startswith("STATUS: done")
    assert f"Удалены папки разборов старше 14 дн.: 1\n- {legacy}" in out
    assert not legacy.exists()
    assert foreign.exists() and spoofed.exists() and broken.exists() and deep.exists()
    assert linked_dir.is_symlink() and outside.exists()
    assert linked_json_dir.exists()


def test_clean_rejects_negative_days_and_reports_rmtree_failure(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _run(["clean", "--older-than-days", "-1", "--project-root", str(project)], capsys)
    assert exc_info.value.code == 2
    assert capsys.readouterr().out.startswith("STATUS: error")

    old_dir, _, _ = _prepare(project, capsys, launch_id=777)
    long_ago = time.time() - 30 * 86400
    os.utime(old_dir / "run.json", (long_ago, long_ago))

    def fail_rmtree(_path: Path) -> None:
        raise PermissionError("access denied")

    monkeypatch.setattr(cli.shutil, "rmtree", fail_rmtree)
    code, out = _run(["clean", "--project-root", str(project)], capsys)
    assert code == 1 and out.startswith("STATUS: error")
    assert "Удалены папки разборов старше 14 дн.: 0" in out
    assert "Не удалось удалить папки разборов: 1" in out
    assert str(old_dir) in out and "access denied" in out
    assert old_dir.exists()


# --- обёртка setup ---------------------------------------------------------------------


@pytest.mark.parametrize("args", [["--wheelhouse", "/local/wheels"], ["--python", "/opt/py311"], ["--unknown"]])
def test_setup_rejects_installation_arguments(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    import alla_skill

    assert alla_skill.setup(args) == 2
    assert capsys.readouterr().out.startswith("STATUS: error")


def test_unknown_fix_state_is_reported_and_blocks_reapply(project: Path, testops: FakeTestOps, capsys) -> None:
    run_dir, run, _ = _prepare(project, capsys)
    order, login = _clusters(run)
    test_file = project / "src/test/java/ru/company/orders/OrderTest.java"
    (run_dir / "analyses" / f"{order}.md").write_text(TEST_ANALYSIS, encoding="utf-8")
    assert _next(run_dir, capsys).startswith("STATUS: propose")
    (run_dir / "proposals" / f"{order}.md").write_text(PROPOSAL, encoding="utf-8")
    _finish(run_dir, capsys, {login: MARKDOWN_ANALYSIS})

    _, diff = _run(["apply", "1", "--run", str(run_dir)], capsys)
    digest = next(line for line in diff.splitlines() if "--yes --diff" in line).split("--diff ")[1].split()[0]
    assert _run(["apply", "1", "--run", str(run_dir), "--yes", "--diff", digest], capsys)[1].startswith("STATUS: applied")

    # Строку правки потом изменили иначе, чем откатом: ни «применена», ни «нет» сказать нельзя.
    edited = test_file.read_text(encoding="utf-8").replace("assertEquals(201", "assertEquals(202")
    test_file.write_text(edited, encoding="utf-8")
    out = _next(run_dir, capsys)
    assert "уже применено" not in out
    # Отчёт не обещает правку, которую apply откажется применять, и модели её не предлагает.
    assert "ждёт вашего «да»" not in out and "### Агент может поправить сам" not in out
    assert "### 🟡 Автотест сломан, но править вручную (1)" in out
    assert "Правка автотеста для проблемы" not in out
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "стоит ли она, неизвестно" in report and "ждёт вашего «да»" not in report

    code, out = _run(["apply", "1", "--run", str(run_dir), "--yes", "--diff", digest], capsys)
    assert code == 1 and out.startswith("STATUS: error") and "Не удалось определить" in out
    assert test_file.read_text(encoding="utf-8") == edited


def test_repeat_flag_is_the_only_way_to_reapply_an_unknown_fix(project: Path, testops: FakeTestOps, capsys) -> None:
    run_dir, run, _ = _prepare(project, capsys)
    order, login = _clusters(run)
    test_file = project / "src/test/java/ru/company/orders/OrderTest.java"
    original = test_file.read_text(encoding="utf-8")
    (run_dir / "analyses" / f"{order}.md").write_text(TEST_ANALYSIS, encoding="utf-8")
    assert _next(run_dir, capsys).startswith("STATUS: propose")
    (run_dir / "proposals" / f"{order}.md").write_text(PROPOSAL, encoding="utf-8")
    _finish(run_dir, capsys, {login: MARKDOWN_ANALYSIS})

    _, diff = _run(["apply", "1", "--run", str(run_dir)], capsys)
    digest = next(line for line in diff.splitlines() if "--yes --diff" in line).split("--diff ")[1].split()[0]
    assert _run(["apply", "1", "--run", str(run_dir), "--yes", "--diff", digest], capsys)[1].startswith("STATUS: applied")

    # Правку откатили вручную и заодно добавили другую строку: скрипт не может доказать ни то, ни другое.
    test_file.write_text(original + "// другая правка\n", encoding="utf-8")
    code, out = _run(["apply", "1", "--run", str(run_dir)], capsys)
    assert code == 1 and out.startswith("STATUS: error") and "--repeat" in out
    assert test_file.read_text(encoding="utf-8") == original + "// другая правка\n"

    code, out = _run(["apply", "1", "--run", str(run_dir), "--repeat"], capsys)
    assert code == 0 and out.startswith("STATUS: diff") and "пользователь разрешил его флагом --repeat" in out
    hint = next(line for line in out.splitlines() if "--yes --diff" in line)
    assert "--repeat" in hint  # готовая команда сохраняет разрешение
    new_digest = hint.split("--diff ")[1].split()[0]

    code, out = _run(["apply", "1", "--run", str(run_dir), "--repeat", "--yes", "--diff", new_digest], capsys)
    assert code == 0 and out.startswith("STATUS: applied")
    assert "assertEquals(201" in test_file.read_text(encoding="utf-8")
    assert (run_dir / "proposals" / f"{order}.orig.1").is_file()


def test_prepare_returns_nonzero_when_next_step_errors(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    monkeypatch.setattr(cli, "next_step", lambda paths: ("error", "диск заполнен"))
    code, out = _run(["prepare", "777", "--project-root", str(project)], capsys)
    assert code == 1 and out.startswith("STATUS: error") and "диск заполнен" in out


def test_next_persists_state_when_fix_facts_sync_raises(
    project: Path, testops: FakeTestOps, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    """Если fix_facts.sync обновил state до SyncError, частичный state сохраняется в state.json."""
    from alla_skill_lib import fix_facts

    run_dir, _, _ = _prepare(project, capsys)

    def partial_sync(paths: ws.RunPaths, run: dict, state: dict) -> set[str]:
        state[fix_facts.FIX_AUTO_STATE] = {"01": {"analysis": "abc"}}
        raise fix_facts.SyncError("нет места на диске")

    monkeypatch.setattr(cli.fix_facts, "sync", partial_sync)
    code, out = _run(["next", "--run", str(run_dir)], capsys)
    assert code == 1 and out.startswith("STATUS: error") and "нет места на диске" in out
    saved = ws.read_json(ws.RunPaths(run_dir).state_json)
    assert saved[fix_facts.FIX_AUTO_STATE] == {"01": {"analysis": "abc"}}


def test_done_does_not_offer_apply_when_confirmed_non_test(
    project: Path, testops: FakeTestOps, capsys,
) -> None:
    """Если инженер подтвердил проблему с правкой агента не как «тест», done не предлагает apply."""
    run_dir, run, _ = _prepare(project, capsys)
    order, login = _clusters(run)
    (run_dir / "analyses" / f"{order}.md").write_text(TEST_ANALYSIS, encoding="utf-8")
    assert _next(run_dir, capsys).startswith("STATUS: propose")
    (run_dir / "proposals" / f"{order}.md").write_text(PROPOSAL, encoding="utf-8")
    out = _finish(run_dir, capsys, {login: MARKDOWN_ANALYSIS})
    assert f"Правка автотеста для проблемы {int(order)}:" in out

    confirmed_path = ws.RunPaths(run_dir).confirmed(order)
    confirmed_path.parent.mkdir(parents=True, exist_ok=True)
    ws.write_json(confirmed_path, {
        "extension": "sut-code", "problem": int(order), "category": "приложение",
        "title": "Ошибка сервиса", "cause": "баг в контроллере", "fix": ["Поправить сервис"],
        "details": [], "kb_id": "kb-1",
    })
    out = _next(run_dir, capsys)
    if out.startswith("STATUS: summary"):
        (run_dir / "summary.md").write_text("Краткая сводка после подтверждения.\n", encoding="utf-8")
        out = _next(run_dir, capsys)
    assert out.startswith("STATUS: done"), out
    assert f"Правка автотеста для проблемы {int(order)}:" not in out

    # Если подтверждённая категория — «тест», правка по-прежнему предлагается.
    ws.write_json(confirmed_path, {
        "extension": "sut-code", "problem": int(order), "category": "тест",
        "title": "Устаревший автотест", "cause": "тест ждёт старый код", "fix": ["Обновить код в тесте"],
        "details": [], "kb_id": "kb-2",
    })
    out = _next(run_dir, capsys)
    if out.startswith("STATUS: summary"):
        (run_dir / "summary.md").write_text("Краткая сводка после подтверждения теста.\n", encoding="utf-8")
        out = _next(run_dir, capsys)
    assert out.startswith("STATUS: done"), out
    assert f"Правка автотеста для проблемы {int(order)}:" in out


def test_skip_and_feedback_blocked_use_problem_terminology(
    project: Path, testops: FakeTestOps, capsys,
) -> None:
    from alla_skill_lib import feedback

    run_dir, run, _ = _prepare(project, capsys)
    order, _ = _clusters(run)
    code, out = _run(["skip", str(int(order)), "--run", str(run_dir)], capsys)
    assert code == 0 and f"Проблема №{int(order)} пропущена" in out
    assert "Кластер №" not in out

    auto_entry = next(entry for entry in run["clusters"] if entry["auto"])
    blocked = feedback._blocked(ws.RunPaths(run_dir), auto_entry)
    assert blocked is not None and "У этой проблемы нет данных об ошибке" in blocked
    assert "кластер" not in blocked.lower()
