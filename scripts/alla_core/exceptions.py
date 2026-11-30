"""Иерархия пользовательских исключений ядра alla."""


class AllaError(Exception):
    """Базовое исключение для всех ошибок alla."""


class ConfigurationError(AllaError):
    """Отсутствующая или некорректная конфигурация."""


class AuthenticationError(AllaError):
    """Не удалось аутентифицироваться в Allure TestOps."""


class AllureApiError(AllaError):
    """HTTP-ошибка от Allure TestOps API."""

    def __init__(self, status_code: int, message: str, endpoint: str) -> None:
        self.status_code = status_code
        self.endpoint = endpoint
        super().__init__(f"HTTP {status_code} от {endpoint}: {message}")


class McpError(AllaError):
    """MCP-сервер TestOps ответил не так, как ждёт скилл.

    ``reason``: ``not_found`` — по адресу нет MCP (404); ``transport`` — сервер не принимает
    Streamable HTTP (405, старый SSE); ``no_tool`` — нет нужного инструмента; ``no_project`` —
    инструмент требует проект, а ``ALLURE_PROJECT_ID`` не задан; ``tool`` — инструмент вернул
    ошибку; ``protocol`` — ответ не разобрать.
    """

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(f"MCP TestOps: {message}")


FATAL_MCP_REASONS = frozenset({"not_found", "transport", "no_tool", "no_project", "protocol"})


def is_fatal_testops_error(exc: BaseException) -> bool:
    """Системная ошибка доступа или протокола/сеанса TestOps: продолжать цикл запросов бессмысленно."""
    if isinstance(exc, AuthenticationError):
        return True
    if isinstance(exc, AllureApiError) and exc.status_code in (401, 403):
        return True
    if isinstance(exc, McpError) and exc.reason in FATAL_MCP_REASONS:
        return True
    return False


class PaginationLimitError(AllaError):
    """Превышен максимальный лимит страниц (защитный механизм).

    ``pages_needed`` — сколько страниц в прогоне по ответу TestOps (для подсказки).
    """

    def __init__(self, message: str, *, pages_needed: int | None = None) -> None:
        self.pages_needed = pages_needed
        super().__init__(message)
