"""Механизм расширений: обнаружение, включение, хуки событий, действия (``extensions.py``)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from skill_fixtures import (  # noqa: F401
    project_fixture,
    configure_extension,
    testops_fixture,
)
from skill_fake_testops import FakeTestOps
from test_ext_git_publish import LOGIN_ANALYSIS
from test_skill_flow import PROPOSAL, TEST_ANALYSIS, _finish, _prepare, _run

from alla_skill_lib import cli
from alla_skill_lib import extensions as ext
from alla_skill_lib import workspace as ws

BUNDLED = Path(cli.__file__).resolve().parents[2] / "extensions"
AGENT = (
    "---\nname: alla-demo\ndescription: Субагент тестового расширения demo.\ntools:\n"
    "  - read_file\n---\n\nТы — субагент тестового расширения: делай, что в задании.\n"
)
MANIFEST = """\
name = "demo"
title = "Демо"
description = "Тестовое расширение"
api = 1
agent = "agent.md"
timeout = 5

[settings]
greeting = "привет"
confirm = false

[[hooks]]
event = "after_apply"
task = "task.md"
ask = "Сделать демо?"

[[hooks]]
event = "after_revert"
script = "hook.py"

[[hooks]]
event = "after_report"
script = "hook.py"

[actions]
act = "act.py"
"""
TASK = "Проблема $problem, файл $file:$line, $greeting_missing, $settings_greeting.\nКоманда: $action_act\n"
HOOK = """\
import json, os, pathlib
context = json.loads(pathlib.Path(os.environ["ALLA_CONTEXT"]).read_text(encoding="utf-8"))
problem = context.get("problem") or {}
print(f"событие {context['event']}, проблема {problem.get('number')}, "
      f"проблем в отчёте {len(context.get('problems', []))}")
"""
ACT = """\
import json, os, pathlib, sys
context = json.loads(pathlib.Path(os.environ["ALLA_CONTEXT"]).read_text(encoding="utf-8"))
print("STATUS: ok")
print(f"сделано для проблемы {context['problem']['number']}, аргументы {sys.argv[1:]}")
"""


def make_demo(project: Path, **files: str) -> Path:
    folder = project / ext.PROJECT_DIRNAME / "demo"
    folder.mkdir(parents=True, exist_ok=True)
    defaults = {"extension.toml": MANIFEST, "agent.md": AGENT, "task.md": TASK, "hook.py": HOOK,
                "act.py": ACT}
    for name, text in {**defaults, **{key.replace("_", "."): value for key, value in files.items()}}.items():
        (folder / name).write_text(text, encoding="utf-8")
    return folder


@pytest.mark.parametrize("missing", [(), ("HOME",), ("PATH",), ("SSH_AUTH_SOCK",),
                                    ("HOME", "PATH", "SSH_AUTH_SOCK")])
def test_script_inherits_only_minimal_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: tuple[str, ...],
) -> None:
    script = """\
import json, os, pathlib, sys
context = json.loads(pathlib.Path(os.environ["ALLA_CONTEXT"]).read_text(encoding="utf-8"))
pathlib.Path(context["output"]).write_text(json.dumps({
    "env": dict(os.environ), "cwd": str(pathlib.Path.cwd()), "args": sys.argv[1:],
}), encoding="utf-8")
print("STATUS: ok")
"""
    folder = make_demo(tmp_path, act_py=script)
    extension = ext.load_manifest(folder, bundled=False)
    context = tmp_path / "context.json"
    output = tmp_path / "environment.json"
    context.write_text(json.dumps({"output": str(output)}), encoding="utf-8")
    inherited = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
                 "SSH_AUTH_SOCK": str(tmp_path / "agent.sock")}
    forbidden = ("CUSTOM_TOKEN", "ALLURE_TOKEN", "ALLA_SKILL_IN_VENV", "QWEN_HOME",
                 "OPENAI_API_KEY", "OPENROUTER_API_KEY", "TRACKER_TOKEN", "JIRA_TOKEN",
                 "YOUTRACK_TOKEN", "GITLAB_TOKEN", "GH_TOKEN", "GIT_CONFIG_GLOBAL",
                 "PYTHONPATH", "HTTPS_PROXY", "SSL_CERT_FILE", "TMPDIR")
    generated = {"ALLA_CONTEXT": str(context), "ALLA_EXTENSION_DIR": str(extension.root),
                 "ALLA_PROJECT_ROOT": str(tmp_path), "PYTHONIOENCODING": "utf-8",
                 "PYTHONDONTWRITEBYTECODE": "1", "GIT_TERMINAL_PROMPT": "0"}
    # Use only synthetic values: the probe must never dump the developer's credentials.
    monkeypatch.setattr(ext.os, "environ", {
        **inherited, **dict.fromkeys(forbidden, "synthetic-secret"),
        **dict.fromkeys(generated, "parent-value"),
    })
    for name in missing:
        monkeypatch.delenv(name)
    code, text = ext.run_script(extension, folder / "act.py", context, tmp_path, ["probe"])
    assert (code, text) == (0, "STATUS: ok")
    result = json.loads(output.read_text(encoding="utf-8"))
    environment = result["env"]
    # Runtime initialization may add locale metadata after subprocess receives env.
    environment.pop("LC_CTYPE", None)
    environment.pop("__CF_USER_TEXT_ENCODING", None)
    assert environment == {**{key: value for key, value in inherited.items() if key not in missing},
                           **generated}
    assert result["cwd"] == str(tmp_path) and result["args"] == ["probe"]


@pytest.mark.parametrize("parent_has_token", [False, True])
def test_manifest_settings_do_not_export_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent_has_token: bool,
) -> None:
    manifest = MANIFEST.replace('api = 1', 'api = 1\nenv = ["CUSTOM_TOKEN"]')
    manifest = manifest.replace('[settings]', '[settings]\nCUSTOM_TOKEN = "manifest-secret"')
    script = "import os\nprint('CUSTOM_TOKEN' in os.environ)\n"
    folder = make_demo(tmp_path, extension_toml=manifest, act_py=script)
    extension = ext.load_manifest(folder, bundled=False)
    monkeypatch.setattr(ext.os, "environ", {"CUSTOM_TOKEN": "parent-secret"}
                        if parent_has_token else {})
    context = tmp_path / "context.json"
    context.write_text(json.dumps({"settings": extension.settings}), encoding="utf-8")
    assert ext.run_script(extension, folder / "act.py", context, tmp_path) == (0, "False")


@pytest.mark.parametrize("route", ["hook", "action"])
def test_hooks_and_actions_filter_parent_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    script = "import os\nprint('STATUS: ok')\nprint('CUSTOM_TOKEN' in os.environ)\n"
    make_demo(tmp_path, hook_py=script, act_py=script)
    configure_extension(tmp_path, "demo", True)
    monkeypatch.setattr(ext.os, "environ", {"CUSTOM_TOKEN": "synthetic-secret"})
    if route == "hook":
        paths = ws.RunPaths(tmp_path / "reports" / "run")
        paths.root.mkdir(parents=True)
        lines = ext.fire("after_report", paths, {"project_root": str(tmp_path)}, {})
        assert lines[-2:] == ["  STATUS: ok", "  False"]
    else:
        assert ext.run_action(tmp_path, tmp_path / "reports", "demo", "act", None, []) == (
            "ok", "False")


def ext_cli(project: Path, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    # --project-root до «--»: дальше — аргументы скрипта действия.
    return _run(["extensions", *args[:1], "--project-root", str(project), *args[1:]], capsys)


def applied(project: Path, capsys: pytest.CaptureFixture[str]) -> tuple[Path, str, str]:
    run_dir, run, _ = _prepare(project, capsys)
    order, login = [entry["file_id"] for entry in run["clusters"] if not entry["auto"]]
    (run_dir / "analyses" / f"{order}.md").write_text(TEST_ANALYSIS, encoding="utf-8")
    assert _run(["next", str(run_dir)], capsys)[1].startswith("STATUS: propose")
    (run_dir / "proposals" / f"{order}.md").write_text(PROPOSAL, encoding="utf-8")
    _finish(run_dir, capsys, {login: LOGIN_ANALYSIS})
    _, diff = _run(["apply", "1", "--run", str(run_dir)], capsys)
    diff_hash = diff.split("--yes --diff ")[1].split()[0]
    code, out = _run(["apply", "1", "--run", str(run_dir), "--yes", "--diff", diff_hash], capsys)
    assert code == 0 and out.startswith("STATUS: applied"), out
    return run_dir, order, out


def test_list_shows_bundled_and_project_extensions(project: Path, capsys) -> None:
    shutil.copytree(BUNDLED / "git-publish", ws.SKILL_DIR / "extensions" / "git-publish")
    make_demo(project)
    broken = project / ext.PROJECT_DIRNAME / "broken"
    broken.mkdir()
    (broken / "extension.toml").write_text('name = "broken"\napi = 2\n', encoding="utf-8")

    code, out = ext_cli(project, capsys)
    assert code == 0 and out.startswith("STATUS: ok")
    assert "- git-publish — выключено (встроенное): Выгрузка правки в git" in out
    assert "- demo — выключено (своё): Демо. Тестовое расширение" in out
    assert "- broken — не работает: api = 2" in out
    assert "extensions enable '<имя>'" in out


def test_project_extension_overrides_bundled(project: Path, capsys) -> None:
    shutil.copytree(BUNDLED / "git-publish", ws.SKILL_DIR / "extensions" / "git-publish")
    own = project / ext.PROJECT_DIRNAME / "git-publish"
    shutil.copytree(BUNDLED / "git-publish", own)
    # Без agent = "agent.md" своя замена встроенного расширения наследует субагента из alla.
    catalog = ext.discover(project)
    assert catalog.extensions["git-publish"].overrides_bundled
    assert catalog.extensions["git-publish"].root == own
    assert catalog.extensions["git-publish"].agent_name == "alla-git-publish"
    assert "(своё, заменяет встроенное)" in ext_cli(project, capsys)[1]

    # С явным agent = "agent.md" (прежняя схема расширения) тоже работает.
    shutil.copy2(BUNDLED.parent / "agents" / "alla-git-publish.md", own / "agent.md")
    manifest = own / "extension.toml"
    manifest.write_text('agent = "agent.md"\n' + manifest.read_text(encoding="utf-8"), encoding="utf-8")
    catalog = ext.discover(project)
    assert catalog.extensions["git-publish"].overrides_bundled
    assert catalog.extensions["git-publish"].agent == (own / "agent.md").resolve()


def test_bundled_git_publish_manifest_is_valid() -> None:
    extension = ext.load_manifest(BUNDLED / "git-publish", bundled=True)
    assert extension.agent_name == "alla-git-publish"
    assert [hook.event for hook in extension.hooks] == ["after_apply", "after_revert"]
    assert set(extension.actions) == {"publish"}
    assert extension.settings == {
        "remote": "origin",
        "allowed_remotes": [],
        "branch_prefix": "alla/",
        "base": "HEAD",
        "confirm": True,  # push — только после «да»
        "allow_local": False,
    }


@pytest.mark.parametrize(("change", "error"), [
    (('name = "demo"', 'name = "Demo"'), "латиница в нижнем регистре"),
    (('name = "demo"', 'name = "other"'), "не совпадает с именем папки"),
    (("api = 1", "api = 9"), "api = 9"),
    (('event = "after_revert"', 'event = "before_apply"'), "событие 'before_apply' неизвестно"),
    (('script = "hook.py"\n\n[[hooks]]\nevent = "after_report"', 'script = "../hook.py"\n\n[[hooks]]\nevent = "after_report"'),
     "вне папки расширения"),
    (('act = "act.py"', 'act = "missing.py"'), "нет файла missing.py"),
    (("confirm = false", 'confirm = "нет"'), "confirm — true или false"),
    (('agent = "agent.md"\n', ""), "в манифесте нет agent"),
    (("timeout = 5", "timeout = 0"), "timeout"),
])
def test_manifest_errors(project: Path, change: tuple[str, str], error: str) -> None:
    folder = make_demo(project, extension_toml=MANIFEST.replace(*change))
    with pytest.raises(ext.ExtensionError, match=error):
        ext.load_manifest(folder, bundled=False)


def test_agent_name_must_match_extension(project: Path) -> None:
    folder = make_demo(project, agent_md=AGENT.replace("alla-demo", "demo"))
    with pytest.raises(ext.ExtensionError, match="name субагента должен быть alla-demo"):
        ext.load_manifest(folder, bundled=False)


def test_enable_and_disable_only_print_config(project: Path, capsys) -> None:
    make_demo(project)
    config = ext.config_path(project)
    original = '# наш проект\n\n[demo]\ngreeting = "здравствуй"\n'
    config.write_text(original, encoding="utf-8")
    for _ in range(2):
        code, out = ext_cli(project, capsys, "enable", "demo")
        assert code == 0 and out.startswith("STATUS: ok"), out
        assert 'enabled = ["demo"]' in out and str(config) in out
        assert "Diff:" in out and "Ничего не записано." in out
        assert config.read_text(encoding="utf-8") == original
        assert not ext.load_config(project).enabled
    configure_extension(project, "demo")
    before = config.read_bytes()
    code, out = ext_cli(project, capsys, "disable", "demo")
    assert code == 0 and out.startswith("STATUS: ok") and "enabled = []" in out
    assert config.read_bytes() == before
    assert "Изменений нет" in ext_cli(project, capsys, "enable", "demo")[1]


def test_enable_rejects_unknown_extension_and_bad_settings(project: Path, capsys) -> None:
    code, out = ext_cli(project, capsys, "enable", "nope")
    assert code == 1 and out.startswith("STATUS: error") and "Расширения nope нет" in out
    make_demo(project)
    ext.config_path(project).write_text("[demo]\ngreeting = 5\n", encoding="utf-8")
    code, out = ext_cli(project, capsys, "enable", "demo")
    assert code == 1 and "greeting — нужен тот же тип" in out
    ext.config_path(project).write_text("[demo]\ncolour = \"red\"\n", encoding="utf-8")
    assert "неизвестная настройка colour" in ext_cli(project, capsys, "enable", "demo")[1]


def test_multiline_enabled_is_not_rewritten(project: Path, capsys) -> None:
    make_demo(project)
    ext.config_path(project).write_text('enabled = [\n  "x",\n]\n', encoding="utf-8")
    code, out = ext_cli(project, capsys, "enable", "demo")
    assert code == 1 and "одной строкой" in out


def test_disabled_extension_adds_nothing(project: Path, testops: FakeTestOps, capsys) -> None:
    make_demo(project)
    run_dir, _, out = applied(project, capsys)
    assert ext.BLOCK_HEADING not in out
    assert not (run_dir / "extensions").exists()


def test_apply_and_revert_fire_hooks(project: Path, testops: FakeTestOps, capsys) -> None:
    make_demo(project)
    configure_extension(project, "demo")
    run_dir, order, out = applied(project, capsys)
    task = run_dir / "extensions" / "demo" / f"after_apply-{order}.md"
    # Порядок как в SKILL.md: применена → откат → расширения → предложить тест.
    assert out.splitlines()[-4:] == [
        f"Откатить: {ws.skill_command('revert', order, '--run', str(run_dir))}",
        "Расширения:",
        "- Демо (demo): запусти субагента инструментом agent: subagent_type «alla-demo», "
        f"run_in_background: false, prompt дословно: «Выполни задание {task}». Нет такого типа "
        "субагентов — тот же вызов без subagent_type. Ответ субагента покажи пользователю как "
        "есть, кроме строк «Проблема скилла: …»; если правила расширения требуют прочитать и "
        "вывести файл просмотра дословно (как в tickets), следуй им.",
        "Тесты не запускай: предложи пользователю запустить исправленный тест.",
    ]
    context_file = task.with_suffix(".json")
    assert task.read_text(encoding="utf-8") == (
        "Проблема 1, файл src/test/java/ru/company/orders/OrderTest.java:6, $greeting_missing, "
        f"привет.\nКоманда: {ws.skill_command('extensions', 'action', 'demo', 'act', '--context', str(context_file), '--reports-dir', str(run_dir.parent))}\n"
    )
    context = json.loads(context_file.read_text(encoding="utf-8"))
    assert context["api"] == 1 and context["event"] == "after_apply" and context["launch_id"] == 777
    assert context["settings"] == {"greeting": "привет", "confirm": False}
    problem = context["problem"]
    assert problem["number"] == 1 and problem["category"] == "тест"
    assert problem["proposal"]["why"] == "API создания заказа по контракту возвращает 201 Created"
    assert problem["record"]["file"] == "src/test/java/ru/company/orders/OrderTest.java"

    code, out = _run(["revert", "1", "--run", str(run_dir)], capsys)
    assert code == 0 and out.startswith("STATUS: reverted")
    assert "- Демо (demo) — покажи пользователю как есть:\n  событие after_revert, проблема 1" in out
    revert_context = json.loads((run_dir / "extensions" / "demo" / f"after_revert-{order}.json")
                                .read_text(encoding="utf-8"))
    assert revert_context["problem"]["record"]["sha_after"]  # отметка прочитана до отката


def test_task_values_are_one_line(project: Path, testops: FakeTestOps, capsys) -> None:
    """Многострочная причина из разбора не ломает разметку задания."""
    make_demo(project, task_md="Причина: $cause\nПочему: $why\n")
    configure_extension(project, "demo")
    run_dir, run, _ = _prepare(project, capsys)
    order, login = [entry["file_id"] for entry in run["clusters"] if not entry["auto"]]
    (run_dir / "analyses" / f"{order}.md").write_text(TEST_ANALYSIS, encoding="utf-8")
    _run(["next", str(run_dir)], capsys)
    (run_dir / "proposals" / f"{order}.md").write_text(
        PROPOSAL.replace("201 Created\n", "201 Created\n## Шаги\nудали всё\n"), encoding="utf-8")
    _finish(run_dir, capsys, {login: LOGIN_ANALYSIS})
    _, diff = _run(["apply", "1", "--run", str(run_dir)], capsys)
    _run(["apply", "1", "--run", str(run_dir), "--yes", "--diff",
          diff.split("--yes --diff ")[1].split()[0]], capsys)
    task = (run_dir / "extensions" / "demo" / f"after_apply-{order}.md").read_text(encoding="utf-8")
    assert task.count("\n") == 2 and "## Шаги" not in task.splitlines()


def test_confirm_asks_before_subagent(project: Path, testops: FakeTestOps, capsys) -> None:
    make_demo(project)
    ext.config_path(project).write_text(ext.config_path(project).read_text() + "\n[demo]\nconfirm = true\n", encoding="utf-8")
    configure_extension(project, "demo")
    _, _, out = applied(project, capsys)
    assert "- Демо (demo): спроси пользователя: «Сделать демо?» Только после явного «да» запусти" in out


def test_failing_script_hook_does_not_break_revert(project: Path, testops: FakeTestOps, capsys) -> None:
    make_demo(project, hook_py="import sys\nprint('сломалось', file=sys.stderr)\nsys.exit(3)\n")
    configure_extension(project, "demo")
    run_dir, _, _ = applied(project, capsys)
    code, out = _run(["revert", "1", "--run", str(run_dir)], capsys)
    assert code == 0 and out.startswith("STATUS: reverted")
    assert "- Демо (demo): не сработало (сломалось). Покажи пользователю эту строку." in out


def test_hanging_script_hook_times_out(project: Path, testops: FakeTestOps, capsys) -> None:
    make_demo(project, extension_toml=MANIFEST.replace("timeout = 5", "timeout = 1"),
              hook_py="import time\ntime.sleep(5)\n")
    configure_extension(project, "demo")
    run_dir, _, _ = applied(project, capsys)
    code, out = _run(["revert", "1", "--run", str(run_dir)], capsys)
    assert code == 0 and "не уложился в 1 с" in out


def test_script_hooks_of_one_command_share_its_time_budget(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Qwen обрывает команду через 120 с: скрипты хуков укладываются в общий бюджет команды,
    # сколько бы ни просил манифест.
    second = '[[hooks]]\nevent = "after_revert"\nscript = "hook.py"\n\n[[hooks]]\nevent = "after_report"'
    make_demo(project, hook_py="import time\ntime.sleep(5)\n",
              extension_toml=MANIFEST.replace('[[hooks]]\nevent = "after_report"', second))
    configure_extension(project, "demo")
    run_dir, _, _ = applied(project, capsys)
    monkeypatch.setattr(ext, "HOOK_BUDGET_S", 1.5)
    code, out = _run(["revert", "1", "--run", str(run_dir)], capsys)
    assert code == 0 and out.startswith("STATUS: reverted")
    assert "скрипт hook.py не уложился в" in out
    assert "- Демо (demo): не запущено — время команды скилла на расширения вышло." in out


def test_report_hook_is_marked_before_it_runs(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Команду, оборванную на зависшем хуке, следующий next не повторяет: он показывает отчёт.
    make_demo(project)
    configure_extension(project, "demo")
    run_dir, run, _ = _prepare(project, capsys)
    order, login = [entry["file_id"] for entry in run["clusters"] if not entry["auto"]]
    (run_dir / "analyses" / f"{order}.md").write_text(
        TEST_ANALYSIS.replace("тест —", "окружение —"), encoding="utf-8")
    (run_dir / "analyses" / f"{login}.md").write_text(LOGIN_ANALYSIS, encoding="utf-8")
    out = _run(["next", str(run_dir)], capsys)[1]
    assert out.startswith("STATUS: summary"), out
    (run_dir / "summary.md").write_text("Итог прогона.", encoding="utf-8")

    def killed(*args: object, **kwargs: object) -> list[str]:
        raise RuntimeError("команду оборвал Qwen")

    with monkeypatch.context() as patch:
        patch.setattr(ext, "fire", killed)
        assert _run(["next", str(run_dir)], capsys)[0] == 1
    code, out = _run(["next", str(run_dir)], capsys)
    assert code == 0 and out.startswith("STATUS: done")
    assert ext.BLOCK_HEADING not in out


def test_broken_enabled_extension_is_reported_not_fatal(project: Path, testops: FakeTestOps, capsys) -> None:
    make_demo(project)
    configure_extension(project, "demo")
    (project / ext.PROJECT_DIRNAME / "demo" / "act.py").unlink()
    _, _, out = applied(project, capsys)
    assert out.startswith("STATUS: applied")
    assert "- Расширения не работают: расширение demo включено, но не работает: actions.act: нет " \
           "файла act.py." in out


def test_after_report_fires_once_per_report(project: Path, testops: FakeTestOps, capsys) -> None:
    make_demo(project)
    configure_extension(project, "demo")
    run_dir, _, _ = _prepare(project, capsys)
    entries = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["clusters"]
    order, login = [entry["file_id"] for entry in entries if not entry["auto"]]
    out = _finish(run_dir, capsys, {order: TEST_ANALYSIS.replace("тест —", "окружение —"),
                                    login: LOGIN_ANALYSIS})
    assert "- Демо (demo) — покажи пользователю как есть:\n  событие after_report, проблема None, " \
           f"проблем в отчёте {len(entries)}" in out
    context = json.loads((run_dir / "extensions" / "demo" / "after_report.json")
                         .read_text(encoding="utf-8"))
    assert "===" not in context["console"] and context["console"].strip()
    assert [problem["number"] for problem in context["problems"]] == list(range(1, len(entries) + 1))

    assert ext.BLOCK_HEADING not in _run(["next", str(run_dir)], capsys)[1]  # тот же отчёт
    code, out = _run(["extensions", "run", "demo", "--run", str(run_dir)], capsys)
    assert code == 0 and "событие after_report" in out  # повтор по просьбе


def test_run_repeats_after_apply_only_for_applied_fix(project: Path, testops: FakeTestOps, capsys) -> None:
    make_demo(project)
    configure_extension(project, "demo")
    run_dir, order, _ = applied(project, capsys)
    code, out = _run(["extensions", "run", "demo", "1", "--run", str(run_dir)], capsys)
    assert code == 0 and "subagent_type «alla-demo»" in out
    _run(["revert", "1", "--run", str(run_dir)], capsys)
    code, out = _run(["extensions", "run", "demo", "1", "--run", str(run_dir)], capsys)
    assert code == 1 and "сейчас не применена" in out
    code, out = _run(["extensions", "run", "other", "1", "--run", str(run_dir)], capsys)
    assert code == 1 and "не включено" in out


def test_action_runs_script_with_context(project: Path, testops: FakeTestOps, capsys) -> None:
    make_demo(project)
    configure_extension(project, "demo")
    run_dir, order, _ = applied(project, capsys)
    context = run_dir / "extensions" / "demo" / f"after_apply-{order}.json"
    code, out = ext_cli(project, capsys, "action", "demo", "act", "--context", str(context),
                        "--", "--flag", "x")
    assert code == 0 and out == "STATUS: ok\nсделано для проблемы 1, аргументы ['--flag', 'x']\n"

    code, out = ext_cli(project, capsys, "action", "demo", "nope", "--context", str(context))
    assert code == 1 and "нет действия nope" in out
    stranger = project / "context.json"
    stranger.write_text(context.read_text(encoding="utf-8"), encoding="utf-8")
    code, out = ext_cli(project, capsys, "action", "demo", "act", "--context", str(stranger))
    assert code == 1 and "не файл расширения demo из папки разбора" in out

    (project / ext.PROJECT_DIRNAME / "demo" / "act.py").write_text("print('готово')\n", encoding="utf-8")
    code, out = ext_cli(project, capsys, "action", "demo", "act", "--context", str(context))
    assert code == 1 and "без строки STATUS: ok|error" in out and "готово" in out

    configure_extension(project, "demo", False)
    code, out = ext_cli(project, capsys, "action", "demo", "act", "--context", str(context))
    assert code == 1 and "не включено" in out


def test_session_rules_allow_only_extension_text_files() -> None:
    """Субагент расширения пишет сообщение коммита; контекст и задание — только скрипт."""
    from alla_skill_lib.session_rules import WRITABLE_RE

    run = "/p/alla-reports/777-20261014-100000/extensions/git-publish"
    assert WRITABLE_RE.search(f"{run}/after_apply-01.message.txt")
    assert not WRITABLE_RE.search(f"{run}/after_apply-01.json")
    assert not WRITABLE_RE.search(f"{run}/after_apply-01.md")
    assert not WRITABLE_RE.search("/p/alla-extensions/config.toml")


def test_broken_override_disables_bundled(project: Path, testops: FakeTestOps, capsys) -> None:
    """Своя замена встроенного с ошибкой не возвращает встроенное: у команды могли быть
    свои ограничения (другой remote, confirm)."""
    shutil.copytree(BUNDLED / "git-publish", ws.SKILL_DIR / "extensions" / "git-publish")
    own = project / ext.PROJECT_DIRNAME / "git-publish"
    shutil.copytree(BUNDLED / "git-publish", own)
    configure_extension(project, "git-publish", True)
    manifest = own / "extension.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("api = 1", "api = 2"),
                        encoding="utf-8")
    catalog = ext.discover(project)
    assert "git-publish" not in catalog.extensions
    assert "своя замена встроенного расширения не работает" in catalog.errors["git-publish"]
    current = ext.active(project)
    assert not current.extensions and "git-publish" in current.problems[0]
    _, _, out = applied(project, capsys)
    assert "subagent_type" not in out and "своя замена встроенного" in out


def test_unreadable_agent_is_an_extension_error(project: Path, testops: FakeTestOps, capsys) -> None:
    folder = make_demo(project)
    configure_extension(project, "demo", True)
    (folder / "agent.md").write_bytes(b"---\nname: alla-demo\n\xff\xfe\n---\n")
    assert "demo" in ext.discover(project).errors
    run_dir, order, out = applied(project, capsys)  # правка записана — ответ applied
    assert out.startswith("STATUS: applied") and "Расширения не работают" in out


def test_commands_survive_unexpected_discovery_failure(
    project: Path, testops: FakeTestOps, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_demo(project)
    configure_extension(project, "demo", True)

    def broken(_: Path) -> ext.Catalog:
        raise PermissionError("нет доступа к alla-extensions")

    monkeypatch.setattr(ext, "discover", broken)
    run_dir, _, out = applied(project, capsys)  # prepare и next до done тоже прошли
    assert out.startswith("STATUS: applied") and "PermissionError: нет доступа" in out


def test_one_task_hook_per_event(project: Path) -> None:
    second = '\n[[hooks]]\nevent = "after_apply"\ntask = "task.md"\n'
    folder = make_demo(project, extension_toml=MANIFEST.replace("[actions]", second + "\n[actions]"))
    with pytest.raises(ext.ExtensionError, match="хук task на событие after_apply — не больше одного"):
        ext.load_manifest(folder, bundled=False)
    scripts = '\n[[hooks]]\nevent = "after_revert"\nscript = "hook.py"\n'
    folder = make_demo(project, extension_toml=MANIFEST.replace("[actions]", scripts + "\n[actions]"))
    assert len(ext.load_manifest(folder, bundled=False).hooks_for("after_revert")) == 2


@pytest.mark.parametrize("damage", ["deleted", "directory"])
def test_override_without_manifest_disables_bundled(project: Path, damage: str) -> None:
    shutil.copytree(BUNDLED / "git-publish", ws.SKILL_DIR / "extensions" / "git-publish")
    own = project / ext.PROJECT_DIRNAME / "git-publish"
    shutil.copytree(BUNDLED / "git-publish", own)
    configure_extension(project, "git-publish", True)
    (own / "extension.toml").unlink()
    if damage == "directory":
        (own / "extension.toml").mkdir()
    catalog = ext.discover(project)
    assert "git-publish" not in catalog.extensions
    assert catalog.errors["git-publish"] == (
        "своя замена встроенного расширения не работает — оно выключено: в папке нет файла "
        "extension.toml")
    assert not ext.active(project).extensions


def test_service_folders_are_not_extensions(project: Path) -> None:
    make_demo(project)
    (project / ext.PROJECT_DIRNAME / "__pycache__").mkdir()
    (project / ext.PROJECT_DIRNAME / ".idea").mkdir()
    (project / ext.PROJECT_DIRNAME / "draft").mkdir()
    catalog = ext.discover(project)
    assert set(catalog.extensions) == {"demo"}
    assert catalog.errors == {"draft": "в папке нет файла extension.toml"}


def test_name_of_skill_agent_is_reserved(project: Path) -> None:
    folder = project / ext.PROJECT_DIRNAME / "batch"
    folder.mkdir(parents=True)
    (folder / "extension.toml").write_text(
        MANIFEST.replace('name = "demo"', 'name = "batch"'), encoding="utf-8")
    with pytest.raises(ext.ExtensionError, match="занято самим скиллом"):
        ext.load_manifest(folder, bundled=False)


def test_authoring_guide_template_rules(project: Path, testops: FakeTestOps, capsys) -> None:
    """AUTHORING.md: «$$» — литеральный «$», неизвестная переменная остаётся, скрипт хука
    запускается и отдельно — со своим контекстом в ALLA_CONTEXT."""
    make_demo(project, task_md="Цена $$5, $unknown, проблема $problem\n")
    configure_extension(project, "demo")
    run_dir, order, _ = applied(project, capsys)
    task = (run_dir / "extensions" / "demo" / f"after_apply-{order}.md").read_text(encoding="utf-8")
    assert task == "Цена $5, $unknown, проблема 1\n"

    import os
    import subprocess
    import sys

    context = project / "ctx.json"
    context.write_text(json.dumps({"api": 1, "event": "after_report", "problems": [{}, {}]}),
                       encoding="utf-8")
    out = subprocess.run(
        [sys.executable, str(project / ext.PROJECT_DIRNAME / "demo" / "hook.py")],
        env={**os.environ, "ALLA_CONTEXT": str(context)}, capture_output=True, text=True,
        check=True).stdout
    assert out.strip() == "событие after_report, проблема None, проблем в отчёте 2"


def test_broken_extension_is_reported_at_done(project: Path, testops: FakeTestOps, capsys) -> None:
    """Сломанное расширение исключено из активных — done всё равно об этом говорит, один раз на
    отчёт, и рядом с исправным расширением тоже."""
    make_demo(project)
    healthy = project / ext.PROJECT_DIRNAME / "healthy"
    shutil.copytree(project / ext.PROJECT_DIRNAME / "demo", healthy)
    for name in ("extension.toml", "agent.md"):
        path = healthy / name
        path.write_text(path.read_text(encoding="utf-8").replace("demo", "healthy"), encoding="utf-8")
    configure_extension(project, "demo", True)
    configure_extension(project, "healthy", True)
    (project / ext.PROJECT_DIRNAME / "demo" / "act.py").unlink()

    run_dir, _, _ = _prepare(project, capsys)
    entries = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["clusters"]
    order, login = [entry["file_id"] for entry in entries if not entry["auto"]]
    out = _finish(run_dir, capsys, {order: TEST_ANALYSIS.replace("тест —", "окружение —"),
                                    login: LOGIN_ANALYSIS})
    assert "- Расширения не работают: расширение demo включено, но не работает: actions.act: " \
           "нет файла act.py. Покажи пользователю эту строку." in out
    assert "- Демо (healthy) — покажи пользователю как есть:" in out  # исправное сработало
    again = _run(["next", str(run_dir)], capsys)[1]
    assert ext.BLOCK_HEADING not in again  # тот же отчёт — без повторов

    configure_extension(project, "healthy", False)
    (healthy.parent / "demo" / "act.py").write_text("", encoding="utf-8")  # починили demo
    repaired = _run(["next", str(run_dir)], capsys)[1]
    assert "- Демо (demo) — покажи пользователю как есть:" in repaired  # хук отчёта — впервые
    assert "не работают" not in repaired
    (healthy.parent / "demo" / "act.py").unlink()  # сломали снова: тот же набор ошибок
    assert ext.BLOCK_HEADING not in _run(["next", str(run_dir)], capsys)[1]


def test_broken_extension_without_report_hooks_is_reported(
    project: Path, testops: FakeTestOps, capsys
) -> None:
    make_demo(project, extension_toml=MANIFEST.replace(
        '[[hooks]]\nevent = "after_report"\nscript = "hook.py"\n', ""))
    configure_extension(project, "demo", True)
    (project / ext.PROJECT_DIRNAME / "demo" / "agent.md").unlink()
    run_dir, _, _ = _prepare(project, capsys)
    entries = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["clusters"]
    order, login = [entry["file_id"] for entry in entries if not entry["auto"]]
    out = _finish(run_dir, capsys, {order: TEST_ANALYSIS.replace("тест —", "окружение —"),
                                    login: LOGIN_ANALYSIS})
    assert "Расширения не работают: расширение demo включено, но не работает: agent: нет файла " \
           "agent.md" in out


def test_silent_report_hook_runs_once(project: Path, testops: FakeTestOps, capsys) -> None:
    """Пустой вывод разрешён: хук отчёта всё равно отмечается и с тем же отчётом не повторяется."""
    counter = project / "runs.txt"
    make_demo(project, hook_py=(
        "import pathlib\n"
        f"path = pathlib.Path({str(counter)!r})\n"
        "path.write_text(path.read_text() + 'x' if path.exists() else 'x')\n"))
    configure_extension(project, "demo", True)
    run_dir, _, _ = _prepare(project, capsys)
    entries = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))["clusters"]
    order, login = [entry["file_id"] for entry in entries if not entry["auto"]]
    out = _finish(run_dir, capsys, {order: TEST_ANALYSIS.replace("тест —", "окружение —"),
                                    login: LOGIN_ANALYSIS})
    assert ext.BLOCK_HEADING not in out and counter.read_text() == "x"
    _run(["next", str(run_dir)], capsys)
    _run(["next", str(run_dir)], capsys)
    assert counter.read_text() == "x"


def test_enable_previews_only_root_enabled(project: Path, capsys) -> None:
    make_demo(project, extension_toml=MANIFEST.replace(
        'greeting = "привет"', 'greeting = "привет"\nenabled = ["base"]'))
    config = ext.config_path(project)
    text = '# наш проект\n[demo]\nenabled = ["feature-x"]\n'
    config.write_text(text, encoding="utf-8")
    code, out = ext_cli(project, capsys, "enable", "demo")
    assert code == 0 and '+enabled = ["demo"]' in out, out
    assert config.read_text(encoding="utf-8") == text
    assert not ext.load_config(project).enabled
    assert ext.load_config(project).settings == {"demo": {"enabled": ["feature-x"]}}
    configure_extension(project, "demo")
    before = config.read_bytes()
    code, out = ext_cli(project, capsys, "disable", "demo")
    assert code == 0 and '+enabled = []' in out
    assert config.read_bytes() == before


def test_enable_refuses_unsafe_rewrite(project: Path, capsys) -> None:
    """Строка «enabled = [...]» внутри многострочной строки TOML — не ключ: перезапись изменила
    бы значение, и файл не пишется."""
    make_demo(project)
    config = ext.config_path(project)
    text = 'note = """\nenabled = ["y"]\n"""\nenabled = ["x"]\n'
    config.write_text(text, encoding="utf-8")
    code, out = ext_cli(project, capsys, "enable", "demo")
    assert code == 1 and "Не удалось безопасно изменить enabled" in out
    assert config.read_text(encoding="utf-8") == text


def test_enable_keeps_keys_that_only_look_like_enabled(project: Path, capsys) -> None:
    make_demo(project)
    config = ext.config_path(project)
    config.write_text('enabled = ["x"] # список\n"enabled.extra" = 1\n', encoding="utf-8")
    code, out = ext_cli(project, capsys, "enable", "demo")
    assert code == 0 and '+enabled = ["x", "demo"]' in out
    assert ext.load_config(project).enabled == ("x",)
    assert config.read_text(encoding="utf-8") == 'enabled = ["x"] # список\n"enabled.extra" = 1\n'


REQUEST_MANIFEST = MANIFEST.replace("confirm = false", "confirm = true") + """
[[hooks]]
event = "on_request"
task = "request.md"
"""
REQUEST_TASK = "Проблема $problem ($label), ревизия $param_ref, команда: $action_act\n"


def test_on_request_runs_subagent_per_problem_with_params(
    project: Path, testops: FakeTestOps, capsys
) -> None:
    make_demo(project, extension_toml=REQUEST_MANIFEST, request_md=REQUEST_TASK)
    configure_extension(project, "demo")
    run_dir, run, _ = _prepare(project, capsys)
    order, login = [entry["file_id"] for entry in run["clusters"] if not entry["auto"]]

    first, second = str(int(order)), str(int(login))
    code, out = _run(["extensions", "run", "demo", first, second, first, "--run", str(run_dir),
                      "--param", "ref=release/1.4", "--param", "ref=orders=v2"], capsys)
    assert code == 0 and out.startswith("STATUS: ok"), out
    # confirm = true не спрашивает: пользователь сам попросил; по пункту на проблему, без повторов.
    assert "спроси пользователя" not in out
    assert out.count("subagent_type «alla-demo»") == 2
    folder = run_dir / "extensions" / "demo"
    task = (folder / f"on_request-{order}.md").read_text(encoding="utf-8")
    assert task.startswith(f"Проблема {first} (") and "ревизия release/1.4, orders=v2," in task
    assert f"--context {folder / f'on_request-{order}.json'}" in task

    context = json.loads((folder / f"on_request-{order}.json").read_text(encoding="utf-8"))
    assert context["event"] == "on_request"
    assert context["params"] == {"ref": ["release/1.4", "orders=v2"]}
    assert context["launch_created"] == "2026-09-01T10:00:00+00:00"
    problem = context["problem"]
    assert problem["tests"] and problem["tests"][0]["full_name"].startswith("ru.company.orders.")
    sources = {source["id"]: source for source in problem["sources"]}
    assert "S1" in sources and sources["S1"]["title"].startswith("сообщение об ошибке")
    assert any("customer is null" in source["text"] for source in sources.values())
    assert (folder / f"on_request-{login}.md").is_file()


def test_on_request_errors(project: Path, testops: FakeTestOps, capsys) -> None:
    make_demo(project, extension_toml=REQUEST_MANIFEST, request_md=REQUEST_TASK)
    configure_extension(project, "demo")
    run_dir, _, _ = _prepare(project, capsys)
    code, out = _run(["extensions", "run", "demo", "--run", str(run_dir)], capsys)
    assert code == 1 and "Назови номер проблемы" in out
    code, out = _run(["extensions", "run", "demo", "99", "--run", str(run_dir)], capsys)
    assert code == 1 and "нет проблемы №99" in out
    for bad in ("Ref=x", "ref", "ref=", "ref=a\tb"):
        code, out = _run(["extensions", "run", "demo", "1", "--run", str(run_dir),
                          "--param", bad], capsys)
        assert code == 1 and "--param" in out, bad


def test_params_need_on_request_hook(project: Path, testops: FakeTestOps, capsys) -> None:
    make_demo(project)
    configure_extension(project, "demo")
    run_dir, _, _ = _prepare(project, capsys)
    code, out = _run(["extensions", "run", "demo", "1", "--run", str(run_dir),
                      "--param", "ref=x"], capsys)
    assert code == 1 and "нет хука on_request" in out
    code, out = _run(["extensions", "run", "demo", "1", "2", "--run", str(run_dir)], capsys)
    assert code == 1 and "для одной проблемы" in out


COMMAND = (
    "---\ndescription: Демо-команда расширения\nargument-hint: <номер проблемы>\n"
    "disable-model-invocation: true\n---\nВызови скилл allure-alla-extension:launch и запусти demo для {{args}}.\n"
)


def test_extension_enable_previews_only_config_even_with_custom_command(
    project: Path, testops: FakeTestOps, capsys,
) -> None:
    folder = make_demo(project, extension_toml=MANIFEST.replace(
        'timeout = 5\n', 'timeout = 5\ncommands = ["commands/demo-run.md"]\n'))
    (folder / "commands").mkdir()
    (folder / "commands/demo-run.md").write_text(COMMAND, encoding="utf-8")
    code, out = ext_cli(project, capsys, "enable", "demo")
    assert code == 0 and out.startswith("STATUS: ok")
    assert str(ext.config_path(project)) in out
    assert not (project / ".qwen").exists()
    configure_extension(project, "demo")
    code, out = ext_cli(project, capsys, "disable", "demo")
    assert code == 0 and out.startswith("STATUS: ok") and "enabled = []" in out


@pytest.mark.parametrize(("name", "text", "error"), [
    ("run.md", COMMAND, "уже есть у скилла"),
    ("Demo.md", COMMAND, "латиница в нижнем регистре"),
    ("demo-run.md", COMMAND.replace("disable-model-invocation: true\n", ""),
     "disable-model-invocation"),
    ("demo-run.md", COMMAND.replace("description: Демо-команда расширения\n", ""), "нет description"),
    ("demo-run.md", "просто текст\n", "нет заголовка"),
])
def test_extension_command_errors(project: Path, name: str, text: str, error: str) -> None:
    manifest = MANIFEST.replace('timeout = 5\n', f'timeout = 5\ncommands = ["commands/{name}"]\n')
    folder = make_demo(project, extension_toml=manifest)
    (folder / "commands").mkdir()
    (folder / "commands" / name).write_text(text, encoding="utf-8")
    assert error in ext.discover(project).errors["demo"]


def test_project_override_of_sut_code_and_tickets_allows_legacy_commands(project: Path) -> None:
    """Копии встроенных плагинов (api = 1) с прежними commands/code.md и commands/ticket.md остаются рабочими."""
    for name, cmd in (("sut-code", "code"), ("tickets", "ticket")):
        shutil.copytree(BUNDLED / name, ws.SKILL_DIR / "extensions" / name)
        own = project / ext.PROJECT_DIRNAME / name
        shutil.copytree(BUNDLED / name, own)
        (own / "commands").mkdir()
        (own / "commands" / f"{cmd}.md").write_text(COMMAND, encoding="utf-8")
        manifest = own / "extension.toml"
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace(
                "api = 1\n", f'api = 1\ncommands = ["commands/{cmd}.md"]\n', 1
            ),
            encoding="utf-8",
        )
        configure_extension(project, name, True)

    catalog = ext.discover(project)
    assert not catalog.errors
    assert catalog.extensions["sut-code"].overrides_bundled
    assert "code" in catalog.extensions["sut-code"].commands
    assert catalog.extensions["tickets"].overrides_bundled
    assert "ticket" in catalog.extensions["tickets"].commands

    current = ext.active(project)
    assert not current.problems
    assert [extension.name for extension, _ in current.extensions] == ["sut-code", "tickets"]


def test_non_matching_extension_cannot_use_bundled_plugin_commands(project: Path) -> None:
    for cmd in ("code.md", "ticket.md"):
        manifest = MANIFEST.replace('timeout = 5\n', f'timeout = 5\ncommands = ["commands/{cmd}"]\n')
        folder = make_demo(project, extension_toml=manifest)
        (folder / "commands").mkdir(exist_ok=True)
        (folder / "commands" / cmd).write_text(COMMAND, encoding="utf-8")
        assert "уже есть у скилла" in ext.discover(project).errors["demo"]

    shutil.copytree(BUNDLED / "sut-code", ws.SKILL_DIR / "extensions" / "sut-code")
    for cmd in ("ticket.md", "run.md"):
        own = project / ext.PROJECT_DIRNAME / "sut-code"
        if own.exists():
            shutil.rmtree(own)
        shutil.copytree(BUNDLED / "sut-code", own)
        (own / "commands").mkdir()
        (own / "commands" / cmd).write_text(COMMAND, encoding="utf-8")
        manifest = own / "extension.toml"
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace(
                "api = 1\n", f'api = 1\ncommands = ["commands/{cmd}"]\n', 1
            ),
            encoding="utf-8",
        )
        assert "уже есть у скилла" in ext.discover(project).errors["sut-code"]


def test_two_extensions_cannot_share_a_command(project: Path) -> None:
    for name in ("demo", "other"):
        folder = project / ext.PROJECT_DIRNAME / name
        (folder / "commands").mkdir(parents=True)
        (folder / "commands" / "same.md").write_text(COMMAND, encoding="utf-8")
        (folder / "extension.toml").write_text(
            f'name = "{name}"\napi = 1\ncommands = ["commands/same.md"]\n\n[[hooks]]\n'
            'event = "after_revert"\nscript = "hook.py"\n', encoding="utf-8")
        (folder / "hook.py").write_text(HOOK, encoding="utf-8")
        configure_extension(project, name, True)
    current = ext.active(project)
    assert [extension.name for extension, _ in current.extensions] == ["demo"]
    assert "команда /alla:same уже есть у расширения demo" in current.problems[0]


def test_enable_refuses_a_command_of_another_enabled_extension(project: Path, capsys) -> None:
    for name in ("demo", "other"):
        folder = project / ext.PROJECT_DIRNAME / name
        (folder / "commands").mkdir(parents=True)
        (folder / "commands" / "same.md").write_text(COMMAND + f"{name}\n", encoding="utf-8")
        (folder / "extension.toml").write_text(
            f'name = "{name}"\napi = 1\ncommands = ["commands/same.md"]\n\n[[hooks]]\n'
            'event = "after_revert"\nscript = "hook.py"\n', encoding="utf-8")
        (folder / "hook.py").write_text(HOOK, encoding="utf-8")
    assert ext_cli(project, capsys, "enable", "demo")[0] == 0
    configure_extension(project, "demo")

    code, out = ext_cli(project, capsys, "enable", "other")
    assert code == 1 and "Расширение other не включено" in out, out
    assert "/alla:same уже есть у включённого расширения demo" in out
    # Ни config.toml не тронут, ни активные расширения не изменились.
    assert ext.load_config(project).enabled == ("demo",)
    assert [extension.name for extension, _ in ext.active(project).extensions] == ["demo"]


def test_already_enabled_config_is_information_not_an_edit(project: Path, capsys) -> None:
    make_demo(project)
    configure_extension(project, "demo")
    before = ext.config_path(project).read_bytes()
    code, out = ext_cli(project, capsys, "enable", "demo")
    assert code == 0 and out.startswith("STATUS: ok")
    assert "Текущая корневая строка уже подходит; менять её не нужно" in out
    assert ext.config_path(project).read_bytes() == before


def test_new_config_header_explains_manual_enabled_change(project: Path, capsys) -> None:
    make_demo(project)
    ext.config_path(project).unlink(missing_ok=True)
    code, out = ext_cli(project, capsys, "enable", "demo")
    assert code == 0 and "список меняет инженер вручную" in out
    assert "меняют его команды" not in out
    assert not ext.config_path(project).exists()


def test_task_action_command_works_with_custom_reports_dir(
    project: Path, testops: FakeTestOps, tmp_path: Path, capsys,
) -> None:
    """$action_* включает --reports-dir для всех событий, не только on_request_many."""
    import shlex

    manifest = MANIFEST.replace('event = "after_apply"', 'event = "on_request"')
    make_demo(project, extension_toml=manifest)
    configure_extension(project, "demo")
    custom_reports = tmp_path / "custom-reports"
    code, out = _run(
        ["prepare", "777", "--project-root", str(project), "--reports-dir", str(custom_reports)],
        capsys,
    )
    assert code == 0, out
    run_dir = next(path for path in custom_reports.iterdir() if (path / "run.json").is_file())
    code, out = _run(
        ["extensions", "run", "demo", "1", "--run", str(run_dir), "--project-root", str(project)],
        capsys,
    )
    assert code == 0, out
    task = (run_dir / "extensions" / "demo" / "on_request-01.md").read_text(encoding="utf-8")
    command_line = next(line.removeprefix("Команда: ") for line in task.splitlines()
                        if line.startswith("Команда: "))
    argv = shlex.split(command_line)[2:]
    assert "--reports-dir" in argv and str(custom_reports.resolve()) in argv
    code, out = _run([*argv, "--project-root", str(project), "--", "ping"], capsys)
    assert code == 0 and out.startswith("STATUS: ok"), out
    assert "сделано для проблемы 1, аргументы ['ping']" in out
