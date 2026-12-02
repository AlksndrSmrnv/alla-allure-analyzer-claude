"""Настройки расширения alla.

Ядро (``alla_core``) ожидает объект ``Settings``: доступ к TestOps, логи,
кластеризация, лимиты промптов. Адрес TestOps (``ALLURE_ENDPOINT``, ``ALLURE_MCP_URL``)
берётся только из ``<project>/.qwen/alla.env``, проектного ``alla-extensions/config.toml``
(``[testops]``) или общего ``<QWEN_HOME или ~/.qwen>/alla.env`` — не из переменных окружения.
Остальные несекретные параметры ``ALLURE_*`` читаются из ``alla.env`` и переменных окружения
(окружение важнее файла). ``<extension>/.env`` не читается: его перезаписывает Qwen.
Токен — только системное хранилище ключей ОС (keyring), не ``.env`` и не переменные окружения.
Чужие ключи игнорируются: расширение работает с чужим проектом, где рядом могут быть любые
переменные.
"""

from __future__ import annotations

import dataclasses
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from alla_core.credentials import load_token, reject_plaintext_token
from alla_core.exceptions import ConfigurationError
from alla_core.origins import TestOpsConfig, load_testops_config, origin, require_allowed_origin

ENV_PREFIX = "ALLURE_"
_SECRET_FIELDS = {"token"}
_NO_ENV_FIELDS = frozenset({"allowed_origins", "token", "endpoint", "mcp_url"})
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


@dataclass(frozen=True)
class Settings:
    """Минимальная конфигурация: доступ к TestOps, логи, кластеризация, промпты."""

    endpoint: str = ""
    token: str = field(default="", repr=False)
    allowed_origins: tuple[str, ...] = ()
    # Адрес MCP-сервера TestOps; пусто — встроенный ``<endpoint>/api/mcp``.
    mcp_url: str = ""
    # Проект TestOps (``projectId`` поиска результатов MCP): ``5`` или по модулям
    # многомодульного проекта автотестов — ``orders=5,payments/api=7`` (см. ``projects``).
    project_id: str = ""
    request_timeout: int = 30
    # Повторы запросов при 429/502/503/504 и сетевых сбоях (пауза 1, 2, 4… с или Retry-After).
    http_retries: int = 3
    page_size: int = 100
    # 200 страниц по 100 — 20 000 результатов вместе со скрытыми повторами.
    max_pages: int = 200
    detail_concurrency: int = 10
    logs_concurrency: int = 5
    logs_max_attachment_bytes: int = 10 * 1024 * 1024
    logs_max_snippet_chars: int = 128 * 1024
    clustering_threshold: float = 0.60
    logs_clustering_weight: float = 0.15
    clustering_step_strict_threshold: float = 0.95
    clustering_log_split_threshold: float = 0.30
    clustering_resource_gate: bool = True
    llm_prompt_message_max_chars: int = 0
    llm_prompt_trace_max_chars: int = 2000
    llm_prompt_log_max_chars: int = 20_000
    retry_max_detail_requests: int = 200
    images_per_problem: int = 3
    images_max_bytes: int = 5 * 1024 * 1024
    # Ключи id операции проекта через запятую (``businessId,bizRqId``) — к реестру
    # ``log_utils._CANONICAL_CORRELATION_KEYS``: по ним из общего лога берутся записи операции.
    operation_id_keys: str = ""
    # Перезапуск тестов локально (``rerun`` скилла): запусков каждого теста до первого
    # успеха, тестов за раз (0 — выключено), общий потолок времени и свои аргументы Maven.
    rerun_attempts: int = 3
    rerun_max_tests: int = 20
    rerun_timeout: int = 1800
    rerun_maven_args: str = ""

    @classmethod
    def load(
        cls,
        env_file: Path | None = None,
        environ: Mapping[str, str] | None = None,
        *,
        fallback_env_file: Path | None = None,
        require_testops: bool = True,
        project_root: Path | None = None,
    ) -> Settings:
        """Собрать настройки из ``env_file``, ``fallback_env_file``, ``config.toml`` и окружения.

        Адрес TestOps (``ALLURE_ENDPOINT``, ``ALLURE_MCP_URL``) берётся только из файлов:
        ``env_file`` (``.qwen/alla.env``) > ``alla-extensions/config.toml`` (``[testops]``) >
        ``fallback_env_file`` (``<QWEN_HOME или ~/.qwen>/alla.env``); переменные окружения
        для адреса и токена игнорируются. Токен — только из системного хранилища ключей ОС.
        Для остальных несекретных параметров приоритет: ``environ`` > ``env_file`` >
        ``fallback_env_file``. ``require_testops=False`` — для команд без TestOps (перезапуск
        тестов): адрес, ``config.toml`` и токен не требуются, остальные значения проверяются.
        """
        fallback_values = (
            read_env_file(fallback_env_file)
            if fallback_env_file is not None and fallback_env_file.is_file()
            else {}
        )
        project_values = (
            read_env_file(env_file)
            if env_file is not None and env_file.is_file()
            else {}
        )
        process_env = os.environ if environ is None else environ
        plaintext_candidates: list[Path] = []
        if project_root is not None:
            plaintext_candidates.extend((
                project_root / ".env",
                project_root / ".qwen" / ".env",
                project_root / ".qwen" / "alla.env",
            ))
        if fallback_env_file is not None:
            plaintext_candidates.append(fallback_env_file.parent / ".env")
        qwen_home_env = process_env.get("QWEN_HOME", "").strip()
        if qwen_home_env:
            plaintext_candidates.append(Path(qwen_home_env).expanduser() / ".env")
        elif environ is None:
            plaintext_candidates.append(Path.home() / ".qwen" / ".env")
        seen_candidates: set[Path] = set()
        for candidate in plaintext_candidates:
            if candidate in seen_candidates:
                continue
            seen_candidates.add(candidate)
            if candidate.is_file():
                reject_plaintext_token(candidate.read_text(encoding="utf-8-sig"))
        values: dict[str, str] = {}
        values.update(fallback_values)
        values.update(project_values)
        values.update(process_env)

        testops_cfg = load_testops_config(project_root) if require_testops else TestOpsConfig()
        endpoint = (
            project_values.get("ALLURE_ENDPOINT", "").strip()
            or testops_cfg.endpoint
            or fallback_values.get("ALLURE_ENDPOINT", "").strip()
        )
        mcp_url = (
            project_values.get("ALLURE_MCP_URL", "").strip()
            or testops_cfg.mcp_url
            or fallback_values.get("ALLURE_MCP_URL", "").strip()
        )

        kwargs: dict[str, object] = {}
        if endpoint:
            kwargs["endpoint"] = endpoint
        if mcp_url:
            kwargs["mcp_url"] = mcp_url
        for item in dataclasses.fields(cls):
            if item.name in _NO_ENV_FIELDS:
                continue
            raw = values.get(ENV_PREFIX + item.name.upper())
            if raw is None:
                continue
            kwargs[item.name] = _coerce(item.name, type(item.default), raw.strip())
        if require_testops:
            kwargs["allowed_origins"] = testops_cfg.allowed_origins
        settings = cls(**kwargs)  # type: ignore[arg-type]
        if not require_testops:
            settings.validate(require_testops=False)
            return settings
        settings._validate_testops_addresses()
        settings.validate(require_testops=False)
        settings.validate_testops_origins()
        settings = dataclasses.replace(settings, token=load_token(project_root))
        settings.validate(require_testops=True)
        return settings

    @property
    def mcp_endpoint(self) -> str:
        """Адрес MCP-сервера TestOps: ``ALLURE_MCP_URL`` или ``<ALLURE_ENDPOINT>/api/mcp``."""
        return self.mcp_url.strip() or self.endpoint.strip().rstrip("/") + "/api/mcp"

    @property
    def projects(self) -> tuple[ProjectRef, ...]:
        """Проекты TestOps из ``project_id``: одно число — ``("", id)``, иначе ``модуль=id``.

        Неверная строка — ``ConfigurationError`` (её же даёт ``validate`` при загрузке).
        """
        return parse_projects(self.project_id)

    @property
    def operation_keys(self) -> tuple[str, ...]:
        """Ключи ``operation_id_keys`` без пустых и повторов (регистр не важен), как написаны."""
        keys: dict[str, str] = {}
        for raw in self.operation_id_keys.split(","):
            key = raw.strip()
            if key:
                keys.setdefault(key.lower(), key)
        return tuple(keys.values())

    def validate(self, *, require_testops: bool = True) -> None:
        if require_testops:
            self._validate_testops()
        parse_projects(self.project_id)
        for key in self.operation_keys:
            if not _OPERATION_KEY_RE.fullmatch(key):
                raise ConfigurationError(
                    f"{ENV_PREFIX}OPERATION_ID_KEYS: «{key}» — не имя поля; "
                    "ключи через запятую, например businessId,bizRqId"
                )
        for name, (low, high) in BOUNDS.items():
            value = getattr(self, name)
            if (
                (isinstance(value, float) and not math.isfinite(value))
                or (low is not None and value < low)
                or (high is not None and value > high)
            ):
                allowed = f"от {low}" if high is None else f"от {low} до {high}"
                raise ConfigurationError(
                    f"{ENV_PREFIX}{name.upper()}: допустимо {allowed}, получено {value}"
                )
        if require_testops:
            self.validate_testops_origins()

    def validate_testops_origins(self) -> None:
        """Also called by clients accepting directly constructed Settings."""
        require_allowed_origin(self.endpoint.strip(), self.allowed_origins)
        require_allowed_origin(self.mcp_endpoint, self.allowed_origins)

    def _validate_testops_addresses(self) -> None:
        endpoint = self.endpoint.strip()
        if not endpoint:
            raise ConfigurationError(
                "Не задан ALLURE_ENDPOINT — URL сервера Allure TestOps "
                "(задайте ALLURE_ENDPOINT в .qwen/alla.env или [testops].endpoint "
                "в alla-extensions/config.toml, например https://allure.company.com)"
            )
        try:
            origin(endpoint)
        except ConfigurationError as exc:
            raise ConfigurationError(f"ALLURE_ENDPOINT: {exc}") from None
        mcp_url = self.mcp_url.strip()
        if mcp_url:
            try:
                origin(mcp_url)
            except ConfigurationError as exc:
                raise ConfigurationError(f"ALLURE_MCP_URL: {exc}") from None

    def _validate_testops(self) -> None:
        self._validate_testops_addresses()
        if not self.token.strip():
            raise ConfigurationError("Не задан ALLURE_TOKEN — API-токен Allure TestOps")


_OPERATION_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_PROJECT_EXAMPLE = "например 5, 5,7 или orders=5,payments/api=7"


@dataclass(frozen=True)
class ProjectRef:
    """Проект TestOps модуля автотестов; ``module`` ``""`` — проект без модуля (число)."""

    module: str
    id: int


def parse_projects(raw: str) -> tuple[ProjectRef, ...]:
    """``ALLURE_PROJECT_ID``: пусто, номер, список номеров ``5,7`` или пары ``модуль=id``.

    Модуль — папка от корня проекта автотестов (``/``, как у базы знаний модуля); один id
    может стоять у нескольких модулей, модуль — только у одного id. Смешивать числа и пары
    ``модуль=id`` нельзя.
    """
    env_name = f"{ENV_PREFIX}PROJECT_ID"
    value = raw.strip()
    if not value:
        return ()
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if not parts:
        raise ConfigurationError(f"{env_name}: нет ни одного проекта ({_PROJECT_EXAMPLE})")
    if all("=" not in item for item in parts):
        unique_ids: dict[int, ProjectRef] = {}
        for item in parts:
            pid = _project_number(item, item, env_name)
            unique_ids.setdefault(pid, ProjectRef("", pid))
        return tuple(unique_ids.values())
    projects: list[ProjectRef] = []
    seen: set[str] = set()
    for item in parts:
        module, sep, number = item.partition("=")
        module = module.strip().replace("\\", "/").strip("/")
        if not sep or not module:
            raise ConfigurationError(
                f"{env_name}: «{item}» — нужен номер проекта, список номеров или пары "
                f"модуль=номер через запятую ({_PROJECT_EXAMPLE})"
            )
        if any(piece in ("", ".", "..") for piece in module.split("/")):
            raise ConfigurationError(
                f"{env_name}: «{module}» — не папка модуля от корня проекта ({_PROJECT_EXAMPLE})"
            )
        if module in seen:
            raise ConfigurationError(f"{env_name}: модуль «{module}» указан дважды")
        seen.add(module)
        projects.append(ProjectRef(module, _project_number(number.strip(), item, env_name)))
    return tuple(projects)


def _project_number(raw: str, shown: str, env_name: str) -> int:
    if not (raw.isascii() and raw.isdigit()) or int(raw) <= 0:
        raise ConfigurationError(
            f"{env_name}: «{shown}» — нужен номер проекта TestOps ({_PROJECT_EXAMPLE})"
        )
    return int(raw)

# Допустимые границы (ge, le) значений настроек.
# Например, параллелизм 0 навсегда подвесит asyncio.Semaphore в триаже и логах.
BOUNDS: dict[str, tuple[float | None, float | None]] = {
    "http_retries": (0, 10),
    "page_size": (1, None),
    "max_pages": (1, None),
    "request_timeout": (1, None),
    "detail_concurrency": (1, None),
    "logs_concurrency": (1, None),
    "logs_max_attachment_bytes": (1024, None),
    "logs_max_snippet_chars": (1000, None),
    "clustering_threshold": (0.0, 1.0),
    "logs_clustering_weight": (0.0, 1.0),
    "clustering_step_strict_threshold": (0.0, 1.0),
    "clustering_log_split_threshold": (0.0, 1.0),
    "llm_prompt_message_max_chars": (0, None),
    "llm_prompt_trace_max_chars": (50, None),
    "llm_prompt_log_max_chars": (100, None),
    "retry_max_detail_requests": (0, None),
    "images_per_problem": (0, 3),
    "images_max_bytes": (64 * 1024, 20 * 1024 * 1024),
    "rerun_attempts": (1, 5),
    "rerun_max_tests": (0, 100),
    "rerun_timeout": (60, 14400),
}


def read_env_file(path: Path) -> dict[str, str]:
    """Прочитать простой ``.env``: ``KEY=VALUE``, ``export KEY=VALUE``, комментарии ``#``."""
    text = path.read_text(encoding="utf-8-sig")
    reject_plaintext_token(text)
    result: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        # The validator permits empty/comment-only token declarations. They must
        # never become a credential: file tokens are not a configuration source.
        if key == "ALLURE_TOKEN":
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        result[key] = value
    return result


def _coerce(name: str, kind: type, raw: str) -> object:
    env_name = ENV_PREFIX + name.upper()
    shown = "<скрыто>" if name in _SECRET_FIELDS else repr(raw)
    if kind is str:
        return raw
    if kind is bool:
        lowered = raw.lower()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
        raise ConfigurationError(f"{env_name}: ожидается true/false, получено {shown}")
    try:
        parsed = kind(raw)
    except ValueError:
        raise ConfigurationError(
            f"{env_name}: ожидается число, получено {shown}"
        ) from None
    if isinstance(parsed, float) and not math.isfinite(parsed):
        raise ConfigurationError(
            f"{env_name}: ожидается конечное число, получено {shown}"
        )
    return parsed
