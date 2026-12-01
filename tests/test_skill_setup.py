"""Setup and bootstrap inspect the environment without installing or writing files."""
from __future__ import annotations

import hashlib
import importlib.metadata
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import skill_fixtures  # noqa: F401

import alla_skill


def configure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("httpx==" + importlib.metadata.version("httpx") + " --hash=sha256:" + "0" * 64 + "\n")
    monkeypatch.setattr(alla_skill, "REQUIREMENTS", requirements)
    monkeypatch.setattr(alla_skill, "PROJECT_DIR", tmp_path)
    monkeypatch.setattr(alla_skill, "VENV_DIR", tmp_path / ".venv")
    monkeypatch.setattr(alla_skill, "SKILL_DIR", tmp_path / "skill")
    monkeypatch.setattr(alla_skill, "venv_python", lambda: Path(sys.executable))
    (tmp_path / ".venv").mkdir()
    return requirements


def test_existing_environment_validation_never_calls_pip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure(tmp_path, monkeypatch)
    calls = []
    original_call = alla_skill.subprocess.call
    original_run = alla_skill.subprocess.run

    def call(command, **kwargs):
        calls.append(command)
        assert "pip" not in command and "ensurepip" not in command
        return original_call(command, **kwargs)

    def run(command, **kwargs):
        calls.append(command)
        assert "pip" not in command and "ensurepip" not in command
        return original_run(command, **kwargs)

    monkeypatch.setattr(alla_skill.subprocess, "call", call)
    monkeypatch.setattr(alla_skill.subprocess, "run", run)
    assert alla_skill.setup([]) == 0
    assert calls
    assert not (tmp_path / ".venv/.alla-setup-complete").exists()


def test_probe_uses_single_subprocess_outside_venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure(tmp_path, monkeypatch)
    calls = []
    original_run = alla_skill.subprocess.run

    def run(command, **kwargs):
        calls.append(command)
        return original_run(command, **kwargs)

    def fail_call(*args, **kwargs):
        raise AssertionError(f"unexpected subprocess.call: {args}")

    monkeypatch.setattr(alla_skill.subprocess, "run", run)
    monkeypatch.setattr(alla_skill.subprocess, "call", fail_call)
    status, _ = alla_skill.environment_status()
    assert status == "ready"
    assert len(calls) == 1


def test_in_venv_validation_uses_zero_subprocesses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    requirements = configure(tmp_path, monkeypatch)
    monkeypatch.setattr(alla_skill, "running_in_venv", lambda: True)

    def fail_subprocess(*args, **kwargs):
        raise AssertionError(f"unexpected subprocess launch inside venv: {args}")

    monkeypatch.setattr(alla_skill.subprocess, "run", fail_subprocess)
    monkeypatch.setattr(alla_skill.subprocess, "call", fail_subprocess)

    status, _ = alla_skill.environment_status()
    assert status == "ready"

    requirements.write_text("httpx==0.0.0 --hash=sha256:" + "0" * 64 + "\n")
    status, _ = alla_skill.environment_status()
    assert status == "setup_required"

    requirements.write_text("missing-alla-distribution==1.0 --hash=sha256:" + "0" * 64 + "\n")
    status, _ = alla_skill.environment_status()
    assert status == "setup_required"


def test_in_venv_validation_ignores_pythonpath(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    requirements = configure(tmp_path, monkeypatch)
    extra_site = tmp_path / "extra_site"
    dist_info = extra_site / "alla_spoofed_pkg-1.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: alla-spoofed-pkg\nVersion: 1.0\n")
    monkeypatch.syspath_prepend(str(extra_site))
    monkeypatch.setattr(alla_skill, "running_in_venv", lambda: True)
    requirements.write_text("alla-spoofed-pkg==1.0 --hash=sha256:" + "0" * 64 + "\n")

    status, _ = alla_skill.environment_status()
    assert status == "setup_required"


def test_reexec_inside_real_venv_runs_no_inner_subprocesses(tmp_path: Path) -> None:
    """Inside a real .venv, bootstrap validates in-process without probing subprocesses."""
    import json

    project, entry = _project(tmp_path)
    venv = project / ".venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    paths = json.loads(subprocess.check_output(
        [str(python), "-I", "-B", "-c", "import json, sysconfig; print(json.dumps(sysconfig.get_paths()))"],
        text=True,
    ))
    metadata = Path(paths["purelib"]) / "alla_synthetic_probe-1.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: alla-synthetic-probe\nVersion: 1.0\n")
    requirements = entry.parent.parent / "requirements.txt"
    requirements.write_text("alla-synthetic-probe==1.0 --hash=sha256:" + "0" * 64 + "\n")

    probe_count = subprocess.check_output(
        [
            str(python),
            "-B",
            "-c",
            (
                "import importlib.util, subprocess, sys; "
                "spec = importlib.util.spec_from_file_location('alla_skill', sys.argv[1]); "
                "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
                "calls = []; orig_run = subprocess.run; orig_call = subprocess.call; "
                "subprocess.run = lambda *a, **kw: (calls.append(a), orig_run(*a, **kw))[1]; "
                "subprocess.call = lambda *a, **kw: (calls.append(a), orig_call(*a, **kw))[1]; "
                "status, _ = mod.environment_status(); "
                "assert status == 'ready', status; "
                "print(len(calls))"
            ),
            str(entry),
        ],
        cwd=project,
        text=True,
    )
    assert probe_count.strip() == "0"


def test_validation_requires_every_applicable_locked_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    requirements = configure(tmp_path, monkeypatch)
    requirements.write_text(requirements.read_text() + "missing-alla-distribution==1.0 --hash=sha256:" + "0" * 64 + "\n")
    marker = tmp_path / ".venv/.alla-setup-complete"
    marker.write_text(hashlib.sha256(requirements.read_bytes()).hexdigest())
    before = marker.read_bytes()
    assert alla_skill.setup([]) == 0
    assert marker.read_bytes() == before


@pytest.mark.parametrize("line", [
    "httpx>=1", "httpx @ https://forbidden.invalid/x.whl", "-r other.txt", "--find-links https://forbidden.invalid", "-e .", "httpx==1 --hash=sha256:abc",
])
def test_lock_rejects_external_sources_and_unhashed_requirements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    requirements = configure(tmp_path, monkeypatch)
    requirements.write_text(line + "\n")
    with pytest.raises(ValueError):
        alla_skill.locked_requirements()


def test_python_markers_use_target_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure(tmp_path, monkeypatch)
    entries = [("missing-alla-distribution", "1", "python_full_version < '3.0'")]
    assert alla_skill.validate_dependencies(Path(sys.executable), entries)
    entries.append(("missing-alla-distribution", "1", "python_full_version >= '3.0'"))
    assert not alla_skill.validate_dependencies(Path(sys.executable), entries)


def test_universal_environment_markers_are_locked_and_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    requirements = configure(tmp_path, monkeypatch)
    h = "0" * 64
    requirements.write_text(
        f"missing-other-os==1.0 ; sys_platform == 'nonexistent-os' --hash=sha256:{h}\n"
        f"missing-or-branch==1.0 ; sys_platform == 'nonexistent-os' or os_name == 'nonexistent' --hash=sha256:{h}\n"
        f"missing-cffi-other==1.0 ; platform_python_implementation == 'PyPy' and sys_platform == 'linux' --hash=sha256:{h}\n"
        f"missing-impl-other==1.0 ; implementation_name == 'nonexistent' and python_version >= '3.0' --hash=sha256:{h}\n",
        encoding="utf-8",
    )
    entries = alla_skill.locked_requirements()
    assert len(entries) == 4
    assert alla_skill.validate_dependencies(Path(sys.executable), entries)
    assert alla_skill._marker_applies(
        "platform_python_implementation != 'PyPy' and sys_platform == 'linux'",
        (3, 11, 9),
        {"sys_platform": "linux", "os_name": "posix",
         "platform_python_implementation": "CPython", "implementation_name": "cpython"},
    )
    assert not alla_skill._marker_applies(
        "platform_python_implementation != 'PyPy' and sys_platform == 'linux'",
        (3, 11, 9),
        {"sys_platform": "darwin", "os_name": "posix",
         "platform_python_implementation": "CPython", "implementation_name": "cpython"},
    )
    assert alla_skill.validate_dependencies(
        Path(sys.executable),
        [("missing-active-os", "1.0", f"sys_platform == {sys.platform!r}")],
    ) is False


@pytest.mark.parametrize("bad_line", [
    "httpx==1.0 ; unknown_var == 'x' --hash=sha256:" + "0" * 64,
    "httpx==1.0 ; sys_platform in 'linux' --hash=sha256:" + "0" * 64,
    "httpx==1.0 ; os_name == 'posix' and __import__('os') --hash=sha256:" + "0" * 64,
    "httpx==1.0 ; (sys_platform == 'linux') --hash=sha256:" + "0" * 64,
])
def test_lock_rejects_unsupported_or_unsafe_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_line: str,
) -> None:
    requirements = configure(tmp_path, monkeypatch)
    requirements.write_text(bad_line + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        alla_skill.locked_requirements()


def _snapshot(root: Path) -> dict[str, tuple[int, int, bytes | None]]:
    return {
        str(path.relative_to(root)): (path.lstat().st_mode, path.lstat().st_mtime_ns,
                                     path.read_bytes() if path.is_file() else None)
        for path in [root, *sorted(root.rglob("*"))]
    }


def _project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "QA's project"
    project.mkdir(parents=True, exist_ok=True)
    ext = tmp_path / "alla-extension"
    shutil.copytree(Path(alla_skill.__file__).parent, ext / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (ext / "requirements.txt").write_text(
        "httpx==" + importlib.metadata.version("httpx") + " --hash=sha256:" + "0" * 64 + "\n")
    (ext / ".env.example").write_text("ALLURE_TOKEN=\n")
    return project, ext / "scripts" / "alla_skill.py"


def _run(entry: Path, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key != alla_skill.CHILD_MARKER}
    # Prove suppression comes from bootstrap, not the developer's environment.
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    return subprocess.run([sys.executable, str(entry), *args], capture_output=True,
                          text=True, env=env, cwd=cwd, timeout=30, check=False)


@pytest.mark.skipif(os.name == "nt", reason="POSIX interpreter wrapper")
@pytest.mark.parametrize("state", ["missing", "ready", "missing_package", "wrong_version", "broken", "old_python"])
@pytest.mark.parametrize("old_marker", [False, True])
@pytest.mark.parametrize("env_exists", [False, True])
def test_setup_real_process_is_read_only(tmp_path: Path, state: str, old_marker: bool, env_exists: bool) -> None:
    project, entry = _project(tmp_path)
    if state != "missing" or old_marker:
        (project / ".venv/bin").mkdir(parents=True)
    if state != "missing":
        python = project / ".venv/bin/python"
        body = {"broken": "exit 1", "old_python": "echo 3.9"}.get(
            state, "exec " + shlex.quote(sys.executable) + ' "$@"')
        python.write_text("#!/bin/sh\n" + body + "\n")
        python.chmod(0o755)
    requirements = entry.parents[1] / "requirements.txt"
    if state == "missing_package":
        requirements.write_text("alla-missing-test-package==1 --hash=sha256:" + "0" * 64 + "\n")
    elif state == "wrong_version":
        requirements.write_text("httpx==0.0.0 --hash=sha256:" + "0" * 64 + "\n")
    if old_marker:
        (project / ".venv/.alla-setup-complete").write_text(hashlib.sha256(requirements.read_bytes()).hexdigest())
    # Existing settings and their restrictive permissions must also remain unchanged.
    if env_exists:
        env_path = project / ".qwen" / "alla.env"
        env_path.parent.mkdir(parents=True, exist_ok=True)
        env_path.write_text("synthetic settings\n")
        env_path.chmod(0o600)
    before = _snapshot(tmp_path)
    for _ in range(2):
        result = _run(entry, "setup", cwd=project)
        if state == "ready":
            expected = "ready"
        elif state in ("broken", "old_python") or (state == "missing" and old_marker):
            expected = "error"
        else:
            expected = "setup_required"
        assert result.stdout.startswith("STATUS: " + expected + "\n"), result
        assert result.returncode == (2 if expected == "error" else 0), result
        assert "самостоятельно" in result.stdout
        assert "token set" in result.stdout
        assert any(line.endswith(" check") for line in result.stdout.splitlines())
        assert ".env.example" in result.stdout
        if expected == "ready":
            assert "python3.11 -m venv" not in result.stdout
            assert "--require-hashes" not in result.stdout
        else:
            assert "python3.11 -m venv" in result.stdout
            assert "--require-hashes" in result.stdout
        assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("args", [("--wheelhouse", "/local/wheels"), ("--python", "python3.11"), ("--yes",), ("--diff", "0" * 64), ("--help",)])
def test_setup_rejects_old_flags_without_writing(tmp_path: Path, args: tuple[str, ...]) -> None:
    project, entry = _project(tmp_path)
    before = _snapshot(tmp_path)
    result = _run(entry, "setup", *args, cwd=project)
    assert result.returncode == 2
    assert result.stdout.startswith("STATUS: error\n")
    assert _snapshot(tmp_path) == before
    assert not (entry.parents[1] / ".env").exists()


def test_setup_missing_environment_prints_manual_steps_without_creating_env(tmp_path: Path) -> None:
    project, entry = _project(tmp_path)
    before = _snapshot(tmp_path)
    result = _run(entry, "setup", cwd=project)
    assert result.stdout.startswith("STATUS: setup_required\n")
    assert "--require-hashes" in result.stdout and ".env.example" in result.stdout
    assert _snapshot(tmp_path) == before
    assert not (entry.parents[1] / ".env").exists()
    assert not (project / ".venv").exists()


def test_bootstrap_setup_required_prints_full_manual_instructions(tmp_path: Path) -> None:
    project, entry = _project(tmp_path)
    before = _snapshot(tmp_path)

    result = _run(entry, "prepare", "12345", cwd=project)

    assert result.returncode == 0, result.stderr
    status, reason, intro, *_ = result.stdout.splitlines()
    assert status == "STATUS: setup_required"
    assert reason.startswith("Окружения .venv нет")
    assert "Выполните настройку самостоятельно" in intro
    for step in ("-m venv", "--require-hashes", ".env.example", "ALLURE_ENDPOINT",
                 "[testops].allowed_origins", "token set"):
        assert step in result.stdout
    assert any(line.endswith(" check") for line in result.stdout.splitlines())
    assert not any(line.endswith(" setup") for line in result.stdout.splitlines())
    assert result.stdout.splitlines()[-2] == "После самостоятельной настройки повторите команду:"
    assert result.stdout.splitlines()[-1].endswith(" prepare 12345")
    assert _snapshot(tmp_path) == before


@pytest.mark.skipif(shutil.which("git") is None, reason="нужен git")
def test_bootstrap_setup_required_warns_about_unignored_venv_in_git_repo(tmp_path: Path) -> None:
    project, entry = _project(tmp_path)
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    before = _snapshot(tmp_path)

    result = _run(entry, "prepare", "12345", cwd=project)

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("STATUS: setup_required\n")
    assert "Git не игнорирует .venv." in result.stdout
    assert result.stdout.splitlines()[-2] == "После самостоятельной настройки повторите команду:"
    assert result.stdout.splitlines()[-1].endswith(" prepare 12345")
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("args", [("check",), ("token", "set"), ()])
def test_bootstrap_setup_required_avoids_redundant_repeat_line(tmp_path: Path, args: tuple[str, ...]) -> None:
    project, entry = _project(tmp_path)
    before = _snapshot(tmp_path)

    result = _run(entry, *args, cwd=project)

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("STATUS: setup_required\n")
    assert "После самостоятельной настройки повторите команду:" not in result.stdout
    assert sum(line.endswith(" check") for line in result.stdout.splitlines()) == 1
    assert _snapshot(tmp_path) == before


def test_setup_uses_real_venv_metadata_without_pip_or_marker(tmp_path: Path) -> None:
    """A real pyvenv.cfg isolates target metadata from the invoking interpreter."""
    import json

    project, entry = _project(tmp_path)
    venv = project / ".venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    paths = json.loads(subprocess.check_output(
        [str(python), "-I", "-B", "-c", "import json, sysconfig; print(json.dumps(sysconfig.get_paths()))"], text=True))
    metadata = Path(paths["purelib"]) / "alla_synthetic_probe-1.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: alla-synthetic-probe\nVersion: 1.0\n")
    requirements = entry.parent.parent / "requirements.txt"
    requirements.write_text("alla-synthetic-probe==1.0 --hash=sha256:" + "0" * 64 + "\n")
    before = _snapshot(tmp_path)
    result = _run(entry, "setup", cwd=project)
    assert result.returncode == 0 and result.stdout.startswith("STATUS: ready"), result.stdout
    assert _snapshot(tmp_path) == before
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: alla-synthetic-probe\nVersion: 2.0\n")
    before = _snapshot(tmp_path)
    result = _run(entry, "setup", cwd=project)
    assert result.returncode == 0 and result.stdout.startswith("STATUS: setup_required"), result.stdout
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("use_equals", [False, True])
def test_project_root_switches_the_venv_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_equals: bool
) -> None:
    """--project-root меняет и проверяемую .venv, и Python, который её запускает."""
    first, second = tmp_path / "a", tmp_path / "b"
    monkeypatch.setattr(alla_skill, "PROJECT_DIR", first)
    monkeypatch.setattr(alla_skill, "VENV_DIR", first / ".venv")
    probed: list[Path] = []
    launched: list[list[str]] = []

    def probe(python: Path, entries: object) -> tuple[str, tuple[int, int]]:
        probed.append(python)
        return "ok", alla_skill.MIN_VERSION

    monkeypatch.setattr(alla_skill, "_probe_environment", probe)
    monkeypatch.setattr(alla_skill, "running_in_venv", lambda: False)
    monkeypatch.delenv(alla_skill.CHILD_MARKER, raising=False)
    monkeypatch.setattr(alla_skill.subprocess, "call", lambda command, **kwargs: launched.append(command) or 0)
    (second / ".venv").mkdir(parents=True)

    args = ["check", f"--project-root={second}"] if use_equals else ["check", "--project-root", str(second)]
    assert alla_skill.main(args) == 0
    expected = alla_skill.venv_python(second.resolve() / ".venv")
    assert probed == [expected]
    assert launched and launched[0][0] == str(expected)
    assert all(str(first) not in str(path) for path in probed)


def test_explicit_project_root_ignores_args_after_double_dash(tmp_path: Path) -> None:
    """Аргументы после «--» принадлежат действию расширения и не переключают --project-root."""
    other = tmp_path / "other"
    assert alla_skill._explicit_project_root(
        ["extensions", "action", "sut-code", "search", "--", "--project-root", str(other)]
    ) is None
    assert alla_skill._explicit_project_root(
        ["extensions", "action", "sut-code", "search", "--", f"--project-root={other}"]
    ) is None
    assert alla_skill._explicit_project_root(
        ["extensions", "action", "sut-code", "search", "--project-root", str(other), "--", "q"]
    ) == other.resolve()


def test_child_marker_reexecs_when_project_root_switches_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Унаследованный CHILD_MARKER другого .venv не отменяет переключение на новый --project-root."""
    first, second = tmp_path / "a", tmp_path / "b"
    (first / ".venv").mkdir(parents=True)
    (second / ".venv").mkdir(parents=True)
    monkeypatch.setattr(alla_skill, "PROJECT_DIR", first)
    monkeypatch.setattr(alla_skill, "VENV_DIR", first / ".venv")
    monkeypatch.setattr(alla_skill, "_probe_environment", lambda python, entries: ("ok", alla_skill.MIN_VERSION))
    monkeypatch.setattr(alla_skill, "running_in_venv", lambda: False)
    monkeypatch.setenv(alla_skill.CHILD_MARKER, str((first / ".venv").resolve()))
    launched: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        alla_skill.subprocess, "call",
        lambda command, **kwargs: launched.append((command, kwargs["env"])) or 0,
    )

    assert alla_skill.main(["check", "--project-root", str(second)]) == 0
    assert len(launched) == 1
    assert launched[0][0][0] == str(alla_skill.venv_python(second.resolve() / ".venv"))
    assert launched[0][1][alla_skill.CHILD_MARKER] == str((second / ".venv").resolve())
