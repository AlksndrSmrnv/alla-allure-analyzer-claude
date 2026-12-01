"""Общие фикстуры тестов скилла alla-launch.

Не ``conftest.py`` намеренно: тестовые модули скилла импортируют
фикстуры явно, а папка скилла остаётся самодостаточной.
"""

from __future__ import annotations

import os
import re
import socket
import sys
from functools import cache
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from skill_fake_testops import TOKEN, FakeTestOps, default_launch  # noqa: E402


@cache
def _local_bind_denied() -> bool:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return False  # CI must run the real server; a bind failure must stay red.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
    except PermissionError:
        return True
    return False


def loopback_test(test):
    return pytest.mark.loopback(pytest.mark.skipif(
        _local_bind_denied(), reason="loopback не проверен: запрещён bind на 127.0.0.1",
    )(test))


ORDER_TEST_JAVA = (
    "package ru.company.orders;\n"
    "\n"
    "public class OrderTest {\n"
    "    @Test\n"
    "    public void createOrder() {\n"
    "        assertEquals(200, api.create().status());\n"
    "    }\n"
    "\n"
    "    @Test\n"
    "    public void updateOrder() {\n"
    "        assertEquals(200, api.update().status());\n"
    "    }\n"
    "}\n"
)
LOGIN_TEST_JAVA = (
    "package ru.company.auth;\n\npublic class LoginTest {\n    public void login() {}\n}\n"
)


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def allow_testops(
    root: Path,
    *origins: str,
    endpoint: str = "",
    mcp_url: str = "",
) -> Path:
    """Explicit policy for a synthetic project; never grants production origins."""
    import json

    lines = [
        "[testops]",
        "allowed_origins = " + json.dumps(list(origins)),
    ]
    if endpoint:
        lines.append("endpoint = " + json.dumps(endpoint))
    if mcp_url:
        lines.append("mcp_url = " + json.dumps(mcp_url))
    _write(root / "alla-extensions" / "config.toml", "\n".join(lines) + "\n")
    return root


def use_memory_keyring(
    monkeypatch: pytest.MonkeyPatch,
    token: str | None = TOKEN,
) -> dict[tuple[str, str], str]:
    """In-memory instance of a vetted OS keyring backend (never touches host OS store)."""
    import keyring
    import keyring.backends.SecretService as secret_service_mod
    import keyring.errors as kr_errors
    from alla_core import credentials

    items: dict[tuple[str, str], str] = {}
    if token is not None:
        items[(credentials.KEYRING_SERVICE, "user")] = token
    backend = object.__new__(secret_service_mod.Keyring)

    def get_password(service: str, username: str) -> str | None:
        return items.get((service, username))

    def set_password(service: str, username: str, password: str) -> None:
        items[(service, username)] = password

    def delete_password(service: str, username: str) -> None:
        if (service, username) not in items:
            raise kr_errors.PasswordDeleteError("missing")
        del items[(service, username)]

    backend.get_password = get_password  # type: ignore[method-assign]
    backend.set_password = set_password  # type: ignore[method-assign]
    backend.delete_password = delete_password  # type: ignore[method-assign]
    monkeypatch.setattr(keyring, "get_keyring", lambda: backend)
    return items


def _isolate_skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Изолированная папка скилла, in-memory keyring и несекретные настройки."""
    from alla_skill_lib import cli, workspace

    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    monkeypatch.setattr(workspace, "SKILL_DIR", skill_dir)
    # Подмены (папка скилла, фейковый TestOps) живут в памяти процесса: фоновое задание
    # prepare/review их не увидело бы. Задания проверяет test_skill_jobs.py.
    monkeypatch.setattr(cli, "RUN_IN_BACKGROUND", False)
    for name in ("ALLURE_ENDPOINT", "ALLURE_MCP_URL", "ALLURE_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    use_memory_keyring(monkeypatch, TOKEN)
    monkeypatch.setenv("ALLURE_PROJECT_ID", "5")
    monkeypatch.setenv("ALLURE_PAGE_SIZE", "3")
    # Сеанс Qwen того, кто запускает тесты, в папки разборов тестов не пишется.
    for name in ("QWEN_CODE_SESSION_ID", "QWEN_CODE_PROJECT_DIR", "QWEN_HOME"):
        monkeypatch.delenv(name, raising=False)
    # Личный <~/.qwen>/alla.env того, кто запускает тесты, в настройки тестов не попадает.
    user_env = tmp_path / "qwen-home" / "alla.env"
    monkeypatch.setattr(workspace, "user_env_file", lambda: user_env)


@pytest.fixture(name="project")
def project_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Проект автотестов с исходниками и изолированной папкой скилла."""
    root = tmp_path / "autotests"
    (root / ".git").mkdir(parents=True)  # alla-kb ищется в корне git-репозитория
    java = root / "src" / "test" / "java" / "ru" / "company"
    _write(java / "orders" / "OrderTest.java", ORDER_TEST_JAVA)
    _write(java / "auth" / "LoginTest.java", LOGIN_TEST_JAVA)
    _isolate_skill(tmp_path, monkeypatch)
    allow_testops(root, "https://testops.example", endpoint="https://testops.example")
    return root


@pytest.fixture(name="nested_project")
def nested_project_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Репозиторий с единственным Maven-проектом ``autotests/pom.xml``; скилл стоит в корне."""
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    _write(root / "autotests" / "pom.xml", "<project/>\n")
    java = root / "autotests" / "src" / "test" / "java" / "ru" / "company"
    _write(java / "orders" / "OrderTest.java", ORDER_TEST_JAVA)
    _write(java / "auth" / "LoginTest.java", LOGIN_TEST_JAVA)
    _isolate_skill(tmp_path, monkeypatch)
    allow_testops(root, "https://testops.example", endpoint="https://testops.example")
    return root


@pytest.fixture(name="multimodule_project")
def multimodule_project_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Многомодульный Gradle/Maven-проект: ``orders`` (Gradle Kotlin DSL) и ``auth`` (Maven)."""
    root = tmp_path / "autotests"
    (root / ".git").mkdir(parents=True)
    _write(root / "settings.gradle.kts", 'include("orders")\n')
    _write(root / "orders" / "build.gradle.kts")
    _write(root / "auth" / "pom.xml", "<project/>\n")
    java = Path("src") / "test" / "java" / "ru" / "company"
    _write(root / "orders" / java / "orders" / "OrderTest.java", ORDER_TEST_JAVA)
    _write(root / "auth" / java / "auth" / "LoginTest.java", LOGIN_TEST_JAVA)
    _isolate_skill(tmp_path, monkeypatch)
    allow_testops(root, "https://testops.example", endpoint="https://testops.example")
    return root


@pytest.fixture(name="testops")
def testops_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeTestOps:
    """Фейковый TestOps: подменяет httpx.AsyncClient во вендоренном клиенте."""
    fake = FakeTestOps(default_launch())
    fake.install(monkeypatch)
    return fake


def related_numbers(run_dir: Path) -> list[int]:
    """Номера проблем из групп задания ``relate_task.md``."""
    task = (run_dir / "relate_task.md").read_text(encoding="utf-8")
    headers = re.findall(r"^--- Группа \d+: проблемы ([\d, ]+) ---$", task, re.MULTILINE)
    return sorted({int(number) for header in headers for number in header.split(",")})


def answer_related(run_dir: Path) -> None:
    """Ответ на ``STATUS: relate``: у всех проблем групп разные причины (пометок нет)."""
    numbers = ", ".join(map(str, related_numbers(run_dir)))
    (run_dir / "related.md").write_text(f"РАЗНЫЕ: {numbers} — причины разные\n", encoding="utf-8")


def configure_extension(project: Path, name: str, on: bool = True) -> None:
    """Fixture setup: enable or disable an internal Alla plugin in config.toml."""
    from alla_skill_lib import extensions as ext

    updated = ext.enabled_text(project, name, on)
    if updated is not None:
        target = ext.config_path(project)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(updated, encoding="utf-8")
