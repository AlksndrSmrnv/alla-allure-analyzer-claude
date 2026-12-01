"""Правила исполнителя и ссылки на справочники — общий текст для всех заданий.

Агент, который ведёт разбор, — исполнитель сценария скилла: он не меняет сам
скилл, не пишет свои скрипты и сообщает о неполадках скилла вместо обхода.
Эти правила есть в ``SKILL.md``, но после сжатия контекста или у субагента,
который видит только свой файл задания, ``SKILL.md`` недоступен. Поэтому один и
тот же текст (``EXECUTOR_RULES``) подставляется в ``clusters/NN.md``,
``batches/N.md``, ``relate_task.md`` и ``summary_task.md``; ``tests/test_skill_docs.py`` сверяет его
с ``SKILL.md``.
"""

from __future__ import annotations

from pathlib import Path

from alla_skill_lib import workspace as ws

PROBLEM_PREFIX = "Проблема скилла:"
# Куда деть неполадку скилла: в файл папки разбора, а не в ответ пользователю. Общий
# текст — где путь неизвестен; в ответах основному агенту — ``record_problem`` с путём.
RECORD_PROBLEM = (
    f"запиши её в {ws.SKILL_PROBLEMS_FILE} папки разбора, там же, где analyses/ (субагент — "
    f"«{PROBLEM_PREFIX} …» в конце ответа); пользователю не выводи"
)

EXECUTOR_RULES = f"""\
- Ты исполнитель сценария скилла: делай только то, что сказано в задании и в ответе
  скрипта, по порядку; ничего не добавляй, не пропускай и не обходи.
- Файлы расширения (qwen-extension.json, QWENCODE.md, skills/, commands/, agents/, scripts/,
  extensions/) только читай; код скилла читать незачем — что проверяет скрипт, сказано в
  справочнике и в его ответе.
- Своих скриптов не пиши: ни файлов Python/bash/node, ни `python -c`, ни heredoc, ни
  циклов вокруг команд скилла; из shell — только команды скилла из задания и ответов
  скрипта. Папки не просматривай и файлы не ищи (ls, find, cat, git, glob, grep): все нужные
  пути есть в задании.
- Разбор пиши только через write_file и только в названные файлы; `.env`, `.qwen/.env`,
  `.qwen/alla.env`, `run.json`, `state.json`, `evidence/` и чужие файлы не читай и не меняй.
  Скриншоты (`images/`) открывай
  read_file, только если задание называет их пути.
- Формат неясен, проверка отклоняет файл, верный по справочнику, или задание
  противоречит себе — не обходи: продолжай по сценарию и запиши это в
  {ws.SKILL_PROBLEMS_FILE} папки разбора, там же, где analyses/ (субагент — в конце ответа
  «{PROBLEM_PREFIX} <где и что не так>»); пользователю не выводи."""



def record_problem(paths: ws.RunPaths) -> str:
    return f"запиши её в {paths.skill_problems}; пользователю о ней не пиши"


ANALYSIS_FORMAT_REF = "analysis-format.md"
PROPOSAL_FORMAT_REF = "proposal-format.md"
SUMMARY_FORMAT_REF = "summary-format.md"
RELATED_FORMAT_REF = "related-format.md"
FEEDBACK_FORMAT_REF = "feedback.md"
PROBLEM_REPORT_REF = "problem-report.md"

MAX_PROJECT_FILES = 3


def reference_path(name: str) -> Path:
    """Абсолютный путь справочника (``ws.SKILL_DIR`` читается при вызове — его подменяют тесты)."""
    return ws.references_dir() / name


def reference_line(name: str, what: str = "Формат с примерами и типичными ошибками") -> str:
    return f"{what}: {reference_path(name)}"
