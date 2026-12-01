"""Проект TestOps прогона для ``prepare``: из ``ALLURE_PROJECT_ID`` и ``--module``/``--project``.

Поиск результатов MCP TestOps ищет в одном проекте (``projectId``), а номер прогона и ссылка
``…/launch/<id>`` проекта не называют. Один проект в настройках берётся сразу; если в
``ALLURE_PROJECT_ID`` несколько проектов (списком ``5,7`` или по модулям
``orders=5,payments/api=7``) и явный ``--module``/``--project`` не указан, скилл передаёт
их кандидатами для автоопределения через лёгкий запрос ``launch = <id>`` (``size=1``) по MCP.

Модуль здесь — только имя в настройках: на определение модуля кластера по исходникам и на
базу знаний (``modules.py``) выбор не влияет.
"""

from __future__ import annotations

from dataclasses import dataclass

from alla_core.config import ProjectRef, Settings
from alla_core.exceptions import ConfigurationError


@dataclass(frozen=True)
class ProjectChoice:
    """Проект запросов (``None`` — без проекта или автоопределение по ``candidates``)."""

    id: int | None
    module: str | None = None
    candidates: tuple[int, ...] = ()


class ProjectNotChosen(ConfigurationError):
    """Назван модуль, которого нет в ``ALLURE_PROJECT_ID``."""

    def __init__(self, projects: tuple[ProjectRef, ...], unknown: str | None = None) -> None:
        self.projects = projects
        self.unknown = unknown
        super().__init__(
            f"модуля «{unknown}» нет в ALLURE_PROJECT_ID" if unknown is not None
            else "в ALLURE_PROJECT_ID несколько проектов TestOps, модуль не назван"
        )


def module_for_project(settings: Settings, project_id: int | None) -> str | None:
    """Единственный модуль из ``ALLURE_PROJECT_ID`` с номером ``project_id``, иначе ``None``."""
    if project_id is None:
        return None
    owners = [item.module for item in settings.projects if item.id == project_id and item.module]
    return owners[0] if len(owners) == 1 else None


def choose_project(
    settings: Settings, *, module: str | None = None, project: int | None = None,
) -> ProjectChoice:
    """Проект прогона или список кандидатов для автоопределения по MCP.

    ``project`` — он (модуль — названный или единственный модуль с этим номером в настройках);
    ``module`` — проект этого модуля (точное имя, иначе единственный модуль с таким последним
    сегментом пути: «orders» для ``services/orders``; неизвестный при модульной настройке —
    ``ProjectNotChosen``). Без них: проектов нет — без проекта, один уникальный номер — он,
    несколько разных номеров — ``candidates`` для автоопределения по MCP.
    """
    projects = settings.projects
    named = _normalize(module) if module is not None else None
    if project is not None:
        if named is None:
            named = module_for_project(settings, project)
        return ProjectChoice(project, named or None)
    modular = [item for item in projects if item.module]
    if named is not None and modular:
        found = _find(modular, named)
        if found is None:
            raise ProjectNotChosen(projects, unknown=named)
        return ProjectChoice(found.id, found.module)
    if not projects:
        return ProjectChoice(None)
    unique = tuple(dict.fromkeys(item.id for item in projects))
    if len(unique) == 1:
        # Все модули в одном проекте (или одно число): перебор не нужен.
        return ProjectChoice(unique[0], (projects[0].module or None) if len(projects) == 1 else None)
    return ProjectChoice(None, candidates=unique)


def _normalize(module: str) -> str:
    return module.strip().replace("\\", "/").strip("/")


def _find(projects: list[ProjectRef], module: str) -> ProjectRef | None:
    exact = [item for item in projects if item.module == module]
    if exact:
        return exact[0]
    tail = [item for item in projects if item.module.rsplit("/", 1)[-1] == module]
    return tail[0] if len(tail) == 1 else None
