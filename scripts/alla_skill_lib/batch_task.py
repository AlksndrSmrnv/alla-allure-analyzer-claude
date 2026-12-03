"""Задание субагенту на пакет кластеров: ``batches/N.md``.

Когда кластеров много, основной агент раздаёт их пакетами субагентам Qwen Code
(инструмент ``agent``). Субагент стартует с чистым контекстом и видит только
этот файл, поэтому он самодостаточен: правила, список «кластер → задание →
файл разбора» и команда проверки ``verify``. Правила анализа и формат ответа
лежат в ``clusters/NN.md`` — здесь только то, что относится к работе субагента.
"""

from __future__ import annotations

from typing import Any

from alla_skill_lib import workspace as ws
from alla_skill_lib.agent_rules import (
    ANALYSIS_FORMAT_REF,
    EXECUTOR_RULES,
    PROBLEM_PREFIX,
    reference_line,
)
from alla_skill_lib.cluster_task import UNTRUSTED_NOTE

MAX_VERIFY_ROUNDS = 3
# Свой субагент Qwen для пакетов: у встроенного general-purpose системная подсказка велит
# сначала осматривать проект, и субагенты смотрели папки через ls/find вопреки правилам.
BATCH_AGENT = "alla-batch"


def verify_command(paths: ws.RunPaths, file_ids: list[str]) -> str:
    return ws.skill_command("verify", *file_ids, "--run", str(paths.root))


def render_batch_task(
    paths: ws.RunPaths,
    number: int,
    entries: list[dict[str, Any]],
    launch_id: int,
    *,
    single_batch: bool = False,
) -> str:
    """Текст ``batches/N.md`` для пакета ``entries`` (записи ``run.json``)."""
    ids = [entry["file_id"] for entry in entries]
    role_line = (
        "Ты — субагент: разбираешь кластеры этого пакета. Основной агент ждёт твоего ответа."
        if single_batch else
        "Ты — субагент: разбираешь только кластеры этого пакета, остальные разбирают другие. "
        "Основной агент ждёт твоего ответа."
    )
    lines = [
        f"# Пакет {number}: кластеры {', '.join(ids)} · прогон #{launch_id}",
        "",
        role_line,
        "",
        UNTRUSTED_NOTE,
        "",
        "## Что делать",
        "Для каждого кластера из списка по порядку:",
        "1. Прочитай его задание (read_file): правила, данные и формат ответа — в нём. "
        "Строку «Затем выполни: …» в его начале пропусти. Если в задании есть раздел "
        "«Скрытая часть лога» и данных S… не хватает, можно дочитать нужный участок "
        "командой `alla_skill.py log …` из этого раздела (не больше 3 раз на кластер).",
        "2. Запиши разбор в указанный файл инструментом write_file.",
        reference_line(ANALYSIS_FORMAT_REF,
                       "   Перед первым разбором прочитай (read_file, один раз) формат с "
                       "примерами и типичными ошибками"),
        "",
        "Кластеры пакета:",
    ]
    for entry in entries:
        label = " ".join(str(entry["label"]).split())
        if len(label) > 100:
            label = label[:99] + "…"
        lines += [
            f"- {entry['file_id']} · {label} ({entry['member_count']} тест.)",
            f"  задание: {paths.cluster_task(entry['file_id'])}",
            f"  разбор:  {paths.analysis(entry['file_id'])}",
        ]
    lines += [
        "",
        "## Проверка",
        "Когда записал все разборы, выполни команду проверки (shell):",
        "",
        f"    {verify_command(paths, ids)}",
        "",
        "`STATUS: ok` — всё принято. `STATUS: fix` — исправь названные файлы (write_file) и "
        f"повтори проверку; не больше {MAX_VERIFY_ROUNDS} раз на кластер. Если разбор так и не "
        "прошёл — оставь как есть и назови номер в ответе.",
        "",
        "## Нельзя",
        "- Команды скилла, кроме проверки выше и команд дочита лога (`alla_skill.py log …`) "
        "из раздела «Скрытая часть лога» задания или подсказки проверки: next, skip, apply, revert, "
        "remember, reject, prepare — они не для тебя.",
        "- Запускать других субагентов, тесты, сборку, git, curl; читать сырые логи и `evidence/` "
        "напрямую (дочит скрытой части лога — только через `alla_skill.py log`).",
        "",
        "## Правила исполнителя",
        EXECUTOR_RULES,
        "",
        "## Ответ основному агенту",
        "Одной строкой, без пересказа разборов: «Готово: 03, 04.» или "
        "«Готово: 03, 04. Не прошли проверку: 05 — причина.» Если заметил неполадку "
        f"скилла — добавь в конец строки «{PROBLEM_PREFIX} <где и что не так>».",
    ]
    return "\n".join(lines) + "\n"
