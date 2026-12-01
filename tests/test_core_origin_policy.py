"""Exact project policy is enforced before TestOps credentials reach any transport."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

import skill_fixtures
from alla_core.clients.mcp_client import TestOpsMcpClient
from alla_core.config import Settings
from alla_core.exceptions import AllureApiError, ConfigurationError
from alla_core.origins import load_allowed_origins, origin, require_allowed_origin


@pytest.mark.parametrize(("url", "expected"), [
    ("HTTPS://EXAMPLE.COM/path", "https://example.com:443"),
    ("https://example.com:443/", "https://example.com:443"),
    ("http://127.0.0.1:8080/a", "http://127.0.0.1:8080"),
    ("https://[2001:0db8:0:0:0:0:0:1]/a", "https://[2001:db8::1]:443"),
    ("https://пример.рф/a", "https://xn--e1afmkfd.xn--p1ai:443"),
])
def test_origin_normalization(url: str, expected: str) -> None:
    assert origin(url) == expected


@pytest.mark.parametrize("url", [
    "https://allowed.example.", "https://user@allowed.example", "https://user:p@allowed.example",
    "https://allowed.example:0", "https://allowed.example:", "https://allowed.example:99999",
    "https://allowed.example/#fragment", "https://allowed.example\\@evil.example",
    " https://allowed.example", "https://allowed.example\n", "file:///tmp/testops",
    "https://127.1", "https://0177.0.0.1", "https://[fe80::1%25en0]", "https://%61llowed.example",
])
def test_ambiguous_or_credential_bearing_urls_are_rejected(url: str) -> None:
    with pytest.raises(ConfigurationError):
        origin(url)


def test_policy_is_exact_not_suffix_or_scheme_or_port() -> None:
    allowed = ("https://allowed.example",)
    require_allowed_origin("https://ALLOWED.EXAMPLE:443/api/mcp", allowed)
    for denied in ("http://allowed.example", "https://allowed.example:444",
                   "https://allowed.example.evil", "https://sub.allowed.example"):
        with pytest.raises(ConfigurationError, match="запрещён"):
            require_allowed_origin(denied, allowed)


@pytest.mark.parametrize("contents", ["", "[testops]\n", "[testops]\nallowed_origins=[]\n"])
def test_missing_or_empty_policy_denies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contents: str,
) -> None:
    skill_fixtures.use_memory_keyring(monkeypatch, "secret")
    config = tmp_path / "alla-extensions" / "config.toml"
    config.parent.mkdir()
    config.write_text(contents)
    env_file = tmp_path / ".qwen" / "alla.env"
    env_file.parent.mkdir()
    env_file.write_text("ALLURE_ENDPOINT=https://allowed.example\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="allowed_origins"):
        Settings.load(env_file=env_file, project_root=tmp_path, environ={})


@pytest.mark.parametrize("contents", [
    "[testops]\nallowed_origins='https://allowed.example'", "[testops]\nallowed_origins=[1]",
    "testops=[]", "[testops]\nallowed_origins=['https://allowed.example/api']",
    "[testops]\nallowed_origins=['https://allowed.example/?x=1']", "not toml {",
    "[testops]\nallowed_origins=['https://allowed.example']\nendpoint=123",
    "[testops]\nallowed_origins=['https://allowed.example']\nmcp_url=['https://allowed.example/api/mcp']",
])
def test_malformed_policy_fails_closed(tmp_path: Path, contents: str) -> None:
    config = tmp_path / "alla-extensions" / "config.toml"
    config.parent.mkdir()
    config.write_text(contents)
    with pytest.raises(ConfigurationError):
        load_allowed_origins(tmp_path)


def test_environment_cannot_expand_policy_or_override_testops_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_fixtures.use_memory_keyring(monkeypatch, "secret")
    skill_fixtures.allow_testops(
        tmp_path,
        "https://allowed.example",
        "https://other.example",
        endpoint="https://allowed.example",
    )
    env = {
        "ALLURE_ENDPOINT": "https://other.example",
        "ALLURE_MCP_URL": "https://other.example/mcp",
        "ALLURE_ALLOWED_ORIGINS": "https://evil.example",
        "ALLURE_TOKEN": "env-ignored",
    }
    settings = Settings.load(project_root=tmp_path, environ=env)
    assert settings.endpoint == "https://allowed.example"
    assert settings.mcp_url == ""
    assert settings.mcp_endpoint == "https://allowed.example/api/mcp"
    assert settings.token == "secret"
    assert settings.allowed_origins == ("https://allowed.example:443", "https://other.example:443")

    # Without file/config endpoint, env ALLURE_ENDPOINT is still ignored.
    bare = tmp_path / "bare"
    bare.mkdir()
    skill_fixtures.allow_testops(bare, "https://allowed.example")
    with pytest.raises(ConfigurationError, match="ALLURE_ENDPOINT"):
        Settings.load(project_root=bare, environ={"ALLURE_ENDPOINT": "https://allowed.example"})

    # File endpoint / mcp_url outside allowed_origins still fail closed.
    bad_env = tmp_path / ".qwen" / "alla.env"
    bad_env.parent.mkdir()
    bad_env.write_text("ALLURE_ENDPOINT=https://evil.example\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="запрещён"):
        Settings.load(env_file=bad_env, project_root=tmp_path, environ={})
    bad_env.write_text(
        "ALLURE_ENDPOINT=https://allowed.example\nALLURE_MCP_URL=https://evil.example/mcp\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="запрещён"):
        Settings.load(env_file=bad_env, project_root=tmp_path, environ={})


def test_testops_address_precedence_project_env_over_config_over_user_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_fixtures.use_memory_keyring(monkeypatch, "secret")
    skill_fixtures.allow_testops(
        tmp_path,
        "https://user.example",
        "https://config.example",
        "https://project.example",
        endpoint="https://config.example",
        mcp_url="https://config.example/custom/mcp",
    )
    user_env = tmp_path / "user-alla.env"
    user_env.write_text(
        "ALLURE_ENDPOINT=https://user.example\nALLURE_MCP_URL=https://user.example/mcp\n",
        encoding="utf-8",
    )
    project_env = tmp_path / ".qwen" / "alla.env"
    project_env.parent.mkdir()
    project_env.write_text("ALLURE_ENDPOINT=\n", encoding="utf-8")

    # Empty ALLURE_ENDPOINT in project alla.env falls through to [testops] in config.toml,
    # which takes precedence over user-global alla.env.
    from_config = Settings.load(
        env_file=project_env, fallback_env_file=user_env, project_root=tmp_path, environ={},
    )
    assert from_config.endpoint == "https://config.example"
    assert from_config.mcp_endpoint == "https://config.example/custom/mcp"

    # Explicit project alla.env overrides config.toml [testops].
    project_env.write_text(
        "ALLURE_ENDPOINT=https://project.example\nALLURE_MCP_URL=https://project.example/mcp\n",
        encoding="utf-8",
    )
    from_project = Settings.load(
        env_file=project_env, fallback_env_file=user_env, project_root=tmp_path, environ={},
    )
    assert from_project.endpoint == "https://project.example"
    assert from_project.mcp_endpoint == "https://project.example/mcp"

    # Without project alla.env or [testops].endpoint, user-global alla.env is used.
    skill_fixtures.allow_testops(tmp_path, "https://user.example")
    project_env.unlink()
    from_user = Settings.load(
        env_file=project_env, fallback_env_file=user_env, project_root=tmp_path, environ={},
    )
    assert from_user.endpoint == "https://user.example"
    assert from_user.mcp_endpoint == "https://user.example/mcp"


def test_local_settings_do_not_require_or_read_testops_policy(tmp_path: Path) -> None:
    config = tmp_path / "alla-extensions" / "config.toml"
    config.parent.mkdir()
    config.write_text("invalid {")
    assert Settings.load(project_root=tmp_path, environ={}, require_testops=False).endpoint == ""


@pytest.mark.parametrize("factory", [
    lambda: TestOpsMcpClient(Settings(endpoint="https://evil.example", token="secret")),
    lambda: TestOpsMcpClient(Settings(endpoint="https://allowed.example", token="secret",
                                    mcp_url="https://evil.example/mcp",
                                    allowed_origins=("https://allowed.example",))),
])
def test_direct_construction_fails_before_http_client(monkeypatch: pytest.MonkeyPatch, factory) -> None:
    def unexpected_http(*args, **kwargs):
        pytest.fail("policy must reject before constructing a transport")

    monkeypatch.setattr(httpx, "AsyncClient", unexpected_http)
    with pytest.raises(ConfigurationError):
        factory()


def test_redirect_is_an_error_and_never_forwards_credentials() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(302, headers={"location": "https://evil.example/collect"})

    async def run() -> None:
        settings = Settings(endpoint="https://allowed.example", token="canary-secret",
                            allowed_origins=("https://allowed.example",))
        transport = httpx.MockTransport(handler)
        client = TestOpsMcpClient(settings)
        await client._http.aclose()
        client._http = httpx.AsyncClient(transport=transport, follow_redirects=False)
        try:
            with pytest.raises(AllureApiError, match="перенаправление"):
                await client.connect()
        finally:
            await client.close()

    asyncio.run(run())
    assert len(calls) == 1
    assert calls[0].url.host == "allowed.example"
