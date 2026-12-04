"""Журнал сеанса Qwen Code: что агент на самом деле делал во время разбора.

Qwen Code (≥ 0.25) сам пишет журнал каждого сеанса:
``<QWEN_HOME или ~/.qwen>/projects/<путь проекта, не-буквы и не-цифры → «-»>/chats/<сеанс>.jsonl``,
субагенты — ``…/subagents/<сеанс>/agent-*.jsonl`` рядом с ``*.meta.json``. Shell-командам
он передаёт ``QWEN_CODE_SESSION_ID`` и ``QWEN_CODE_PROJECT_DIR``: ``prepare`` и ``next``
запоминают их в ``state.json`` (``note_session``), и проверка разбора (``review``) находит
журнал даже из другого сеанса или из терминала.

Здесь журнал превращается в общую модель вызовов (``session_rules.ToolCall``) и
ограничивается ходами одного разбора. Ход — всё от реплики пользователя до следующей; ход
относится к разбору, если в нём есть команда скилла, назвавшая папку разбора, и берётся
целиком (упавший ``next`` без папки в выводе — тоже). Ходы другой работы между сеансами
разбора в окно не входят.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from alla_skill_lib.code_mode import (
    CODE_MODE_RESULT_SUBTYPE,
    EXEC_TOOL,
    NestedResult,
    attach_exec_results,
    canonical_tool_name,
    code_mode_sequence,
    unpack_exec_source,
    unwrap_shell_output,
)
from alla_skill_lib.session_rules import (
    DONE_RE,
    PROBLEMS_HEADING,
    SHELL_TOOL,
    ToolCall,
    command_of,
    path_of,
)
from alla_skill_lib.workspace import SKILL_PROBLEMS_FILE

SESSION_ENV = "QWEN_CODE_SESSION_ID"
PROJECT_DIR_ENV = "QWEN_CODE_PROJECT_DIR"
QWEN_HOME_ENV = "QWEN_HOME"
# Сколько сеансов помнить на один разбор: продолжение после сбоя — новый сеанс.
MAX_SESSIONS = 20
SUBAGENT_PROBLEM = "Проблема скилла:"
# Команды проверки разбора в окно разбора не входят.
REVIEW_COMMAND_RE = re.compile(r"alla_skill\.py\S*\s+review\b")
_STATUS_RE = re.compile(r"^STATUS: (\w+)\s*$", re.MULTILINE)

logger = logging.getLogger(__name__)


# --- где журнал ---------------------------------------------------------------------------

def note_session(state: dict[str, Any], environ: Mapping[str, str] | None = None) -> bool:
    """Запомнить сеанс Qwen, из которого вызвана команда. True — ``state`` изменился."""
    env = os.environ if environ is None else environ
    session = env.get(SESSION_ENV, "").strip()
    if not session:
        return False
    changed = False
    sessions = [str(item) for item in state.get("sessions", [])]
    if session not in sessions:
        state["sessions"] = (sessions + [session])[-MAX_SESSIONS:]
        changed = True
    project_dir = env.get(PROJECT_DIR_ENV, "").strip()
    if project_dir and state.get("qwen_project_dir") != project_dir:
        state["qwen_project_dir"] = project_dir
        changed = True
    return changed


def sanitize_cwd(path: str) -> str:
    """Имя папки проекта в ``~/.qwen/projects`` — как ``sanitizeCwd`` Qwen Code."""
    normalized = path.lower() if sys.platform == "win32" else path
    return re.sub(r"[^a-zA-Z0-9]", "-", normalized)


def qwen_home(environ: Mapping[str, str] | None = None) -> Path:
    """Каталог Qwen Code: ``QWEN_HOME`` или ``~/.qwen``."""
    home = (os.environ if environ is None else environ).get(QWEN_HOME_ENV)
    return Path(home).expanduser() if home else Path.home() / ".qwen"


def qwen_project_dirs(
    project_root: Path, state: Mapping[str, Any], environ: Mapping[str, str] | None = None
) -> list[Path]:
    """Где искать журналы проекта: запомненная папка, текущая из окружения, вычисленная."""
    env = os.environ if environ is None else environ
    candidates: list[Path] = []
    for raw in (state.get("qwen_project_dir"), env.get(PROJECT_DIR_ENV)):
        if raw:
            candidates.append(Path(str(raw)))
    candidates.append(qwen_home(env) / "projects" / sanitize_cwd(str(project_root)))
    unique: list[Path] = []
    for path in candidates:
        if path not in unique:
            unique.append(path)
    return unique


# --- журнал -------------------------------------------------------------------------------

@dataclass
class Usage:
    requests: int = 0
    prompt: int = 0
    cached: int = 0
    output: int = 0
    thoughts: int = 0
    total: int = 0

    def add(self, meta: Mapping[str, Any]) -> None:
        self.requests += 1
        self.prompt += _int(meta.get("promptTokenCount"))
        self.cached += _int(meta.get("cachedContentTokenCount"))
        self.output += _int(meta.get("candidatesTokenCount"))
        self.thoughts += _int(meta.get("thoughtsTokenCount"))
        self.total += _int(meta.get("totalTokenCount"))


@dataclass
class ContextUse:
    """Заполнение окна модели: наибольший запрос (``promptTokenCount`` — вся история с
    кэшем) и сжатия истории (записи ``chat_compression`` журнала Qwen Code ≥ 0.26) — у
    основного агента и у субагентов; у субагентов пик — наибольший из всех."""

    peak: int = 0
    compressions: int = 0
    subagent_peak: int = 0
    subagent_compressions: int = 0

    def add(self, entry: _Entry) -> None:
        if entry.kind == "usage":
            prompt = _int(entry.usage.get("promptTokenCount"))
            if entry.subagent:
                self.subagent_peak = max(self.subagent_peak, prompt)
            else:
                self.peak = max(self.peak, prompt)
        elif entry.kind == "compression":
            if entry.subagent:
                self.subagent_compressions += 1
            else:
                self.compressions += 1


@dataclass
class _Entry:
    """Событие журнала в порядке времени."""

    timestamp: str
    kind: str  # call | result | text | user | usage | compression | api_error
    subagent: bool = False
    session: str = ""
    call: ToolCall | None = None
    text: str = ""
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass
class SessionLog:
    """Сеанс разбора по журналу Qwen, только окно этого разбора."""

    journals: list[Path] = field(default_factory=list)
    calls: list[ToolCall] = field(default_factory=list)
    final: str = ""
    started: str = ""
    finished: str = ""
    # Сумма длительностей ходов разбора, без перерывов и посторонней работы между ними.
    duration_seconds: int | None = None
    turns: int = 0
    reached_done: bool = False
    model: str = ""
    version: str = ""
    usage: Usage = field(default_factory=Usage)
    context: ContextUse = field(default_factory=ContextUse)
    api_errors: int = 0
    subagents: int = 0
    skill_problems: list[str] = field(default_factory=list)
    note: str = ""


def load_session(
    run_root: Path, project_root: Path, state: Mapping[str, Any],
    environ: Mapping[str, str] | None = None,
) -> SessionLog:
    """Журнал разбора ``run_root``. Нет журнала — ``SessionLog`` с пояснением в ``note``."""
    sessions = [str(item) for item in state.get("sessions", [])]
    if not sessions:
        return SessionLog(note="разбор шёл не из Qwen Code или до записи сеанса — журнал неизвестен")
    found: list[tuple[str, Path, Path]] = []  # (сеанс, журнал, папка проекта Qwen)
    for session in sessions:
        for project_dir in qwen_project_dirs(project_root, state, environ):
            chat = project_dir / "chats" / f"{session}.jsonl"
            if chat.is_file():
                found.append((session, chat, project_dir))
                break
    if not found:
        return SessionLog(note=f"журнал сеанса Qwen не найден (сеансов: {len(sessions)})")
    log = SessionLog(journals=[chat for _, chat, _ in found])
    entries: list[_Entry] = []
    for session, chat, project_dir in found:
        entries += _read_journal(chat, subagent=False, log=log, session=session)
        subagent_dir = project_dir / "subagents" / session
        for journal in sorted(subagent_dir.glob("agent-*.jsonl")) if subagent_dir.is_dir() else []:
            entries += _read_journal(journal, subagent=True, log=log, session=session)
            log.journals.append(journal)
    entries.sort(key=lambda entry: entry.timestamp)
    _cut_window(log, entries, str(run_root))
    return log


def project_context(project_dir: Path) -> ContextUse:
    """Заполнение окна по всем журналам папки проекта Qwen (``…/projects/<проект>``), без
    окна разбора: стенду, у которого в отдельном HOME только сеансы сценария."""
    context = ContextUse()
    scratch = SessionLog()
    for chat in sorted((project_dir / "chats").glob("*.jsonl")):
        session = chat.stem
        journals = [(chat, False)] + [
            (journal, True) for journal in sorted((project_dir / "subagents" / session).glob("agent-*.jsonl"))]
        for journal, subagent in journals:
            for entry in _read_journal(journal, subagent=subagent, log=scratch, session=session):
                context.add(entry)
    return context


@dataclass
class _PendingExec:
    """Вызов ``exec`` в Code Mode, пока не пришёл его итоговый ``tool_result``."""

    exec_call: ToolCall
    nested_calls: list[ToolCall]
    entry_pos: int
    nested_results: list[NestedResult] = field(default_factory=list)


def _read_journal(path: Path, *, subagent: bool, log: SessionLog, session: str) -> list[_Entry]:
    entries: list[_Entry] = []
    pending: dict[str, ToolCall] = {}
    pending_exec: dict[str, _PendingExec] = {}
    for record in _records(path):
        timestamp = str(record.get("timestamp", ""))
        kind = record.get("type")
        if not subagent:
            log.version = str(record.get("version") or log.version)
        if kind == "assistant":
            if not subagent and record.get("model"):
                log.model = str(record["model"])
            meta = record.get("usageMetadata")
            if isinstance(meta, dict):
                entries.append(_Entry(timestamp, "usage", subagent, usage=meta))
            for part in _parts(record):
                call_part = part.get("functionCall")
                if isinstance(call_part, dict):
                    args = call_part.get("args")
                    args_dict = dict(args) if isinstance(args, dict) else {}
                    name = canonical_tool_name(str(call_part.get("name", "")))
                    call_id = str(call_part.get("id", ""))
                    if name == EXEC_TOOL and isinstance(args_dict.get("source"), str):
                        exec_call = ToolCall(0, name, args_dict, subagent=subagent, timestamp=timestamp)
                        nested = unpack_exec_source(args_dict["source"], subagent=subagent, timestamp=timestamp)
                        entry_pos = len(entries)
                        if nested:
                            for inner in nested:
                                entries.append(_Entry(timestamp, "call", subagent, call=inner))
                        else:
                            entries.append(_Entry(timestamp, "call", subagent, call=exec_call))
                        pending_exec[call_id] = _PendingExec(exec_call, nested, entry_pos=entry_pos)
                    else:
                        call = ToolCall(0, name, args_dict, subagent=subagent, timestamp=timestamp)
                        pending[call_id] = call
                        entries.append(_Entry(timestamp, "call", subagent, call=call))
                elif isinstance(part.get("text"), str) and not part.get("thought"):
                    entries.append(_Entry(timestamp, "text", subagent, text=part["text"]))
        elif kind == "tool_result":
            # Время конца команды: ход, который кончается долгим prepare, иначе потерял бы его.
            entries.append(_Entry(timestamp, "result", subagent))
            status = (record.get("toolCallResult") or {}).get("status")
            display = (record.get("toolCallResult") or {}).get("resultDisplay")
            is_code_mode_nested = record.get("subtype") == CODE_MODE_RESULT_SUBTYPE
            for part in _parts(record):
                response = part.get("functionResponse")
                if not isinstance(response, dict):
                    continue
                resp_id = str(response.get("id", ""))
                resp_name = canonical_tool_name(str(response.get("name", "")))
                found = pending.pop(resp_id, None)
                if found is not None:
                    found.result = _result_text(found.name, response.get("response"), display)
                    found.is_error = status == "error"
                    continue
                if is_code_mode_nested or ":code:" in resp_id:
                    parent_id = resp_id.split(":code:", 1)[0] if ":code:" in resp_id else ""
                    exec_state = pending_exec.get(parent_id)
                    if exec_state is None and is_code_mode_nested and len(pending_exec) == 1:
                        exec_state = next(iter(pending_exec.values()))
                    if exec_state is not None:
                        r_text = _result_text(resp_name, response.get("response"), display)
                        exec_state.nested_results.append(
                            (code_mode_sequence(resp_id), resp_name, r_text, status == "error")
                        )
                        continue
                exec_state = pending_exec.pop(resp_id, None)
                if exec_state is not None:
                    exec_out = _result_text(EXEC_TOOL, response.get("response"), display)
                    exec_err = status == "error"
                    if exec_state.nested_calls:
                        extra = attach_exec_results(
                            exec_state.nested_calls,
                            exec_out,
                            exec_error=exec_err,
                            nested_results=exec_state.nested_results,
                            subagent=subagent,
                            timestamp=exec_state.exec_call.timestamp,
                        )
                        for inner in extra:
                            entries.append(_Entry(exec_state.exec_call.timestamp, "call", subagent, call=inner))
                    elif exec_state.nested_results:
                        extra = attach_exec_results(
                            [],
                            exec_out,
                            exec_error=exec_err,
                            nested_results=exec_state.nested_results,
                            subagent=subagent,
                            timestamp=exec_state.exec_call.timestamp,
                        )
                        if extra:
                            entries[exec_state.entry_pos] = _Entry(
                                exec_state.exec_call.timestamp, "call", subagent, call=extra[0]
                            )
                            for inner in extra[1:]:
                                entries.append(_Entry(exec_state.exec_call.timestamp, "call", subagent, call=inner))
                    else:
                        exec_state.exec_call.result = exec_out
                        exec_state.exec_call.is_error = exec_err
        elif kind == "user" and record.get("provenance") == "real_user" and not subagent:
            entries.append(_Entry(timestamp, "user"))
        elif kind == "system" and record.get("subtype") == "chat_compression":
            entries.append(_Entry(timestamp, "compression", subagent))
        elif kind == "system" and record.get("subtype") == "ui_telemetry":
            event = (record.get("systemPayload") or {}).get("uiEvent") or {}
            if event.get("event.name") == "qwen-code.api_error":
                entries.append(_Entry(timestamp, "api_error", subagent))
    # Если exec оборвался до своего tool_result, но часть вложенных результатов успела записаться:
    for exec_state in pending_exec.values():
        if exec_state.nested_results:
            extra = attach_exec_results(
                exec_state.nested_calls,
                "",
                exec_error=False,
                nested_results=exec_state.nested_results,
                subagent=subagent,
                timestamp=exec_state.exec_call.timestamp,
                completed=False,
            )
            if not exec_state.nested_calls and extra:
                entries[exec_state.entry_pos] = _Entry(
                    exec_state.exec_call.timestamp, "call", subagent, call=extra[0]
                )
                for inner in extra[1:]:
                    entries.append(_Entry(exec_state.exec_call.timestamp, "call", subagent, call=inner))
            else:
                for inner in extra:
                    entries.append(_Entry(exec_state.exec_call.timestamp, "call", subagent, call=inner))
    for entry in entries:
        entry.session = session
    return entries


@dataclass
class _Turn:
    """Ход разговора одного сеанса: от реплики пользователя до следующей."""

    session: str
    start: str
    until: str | None  # время следующей реплики пользователя; None — до конца журнала
    entries: list[_Entry] = field(default_factory=list)

    def holds(self, entry: _Entry) -> bool:
        return (entry.session == self.session and entry.timestamp >= self.start
                and (self.until is None or entry.timestamp < self.until))


def _turns(entries: list[_Entry]) -> list[_Turn]:
    """Ходы по репликам пользователя основного журнала каждого сеанса; записи субагентов
    попадают в ход своего сеанса по времени."""
    turns: list[_Turn] = []
    for session in dict.fromkeys(entry.session for entry in entries):
        main = [entry for entry in entries if entry.session == session and not entry.subagent]
        if not main:
            continue
        starts = [main[0].timestamp] + [entry.timestamp for entry in main[1:] if entry.kind == "user"]
        for index, start in enumerate(starts):
            until = starts[index + 1] if index + 1 < len(starts) else None
            turns.append(_Turn(session, start, until))
    for entry in entries:
        for turn in turns:
            if turn.holds(entry):
                turn.entries.append(entry)
                break
    return turns


def _skill_call(entry: _Entry) -> ToolCall | None:
    call = entry.call
    if (entry.kind == "call" and not entry.subagent and call is not None
            and call.name == SHELL_TOOL and "alla_skill.py" in command_of(call)):
        return call
    return None


def _is_review(entry: _Entry) -> bool:
    call = _skill_call(entry)
    return call is not None and bool(REVIEW_COMMAND_RE.search(command_of(call)))


def _without_review(turn: _Turn) -> _Turn:
    """Ход без проверки разбора: ``review`` и всё после него в ходе — уже не разбор (а пока
    проверка идёт, её вызов ещё без результата и выглядел бы падением без STATUS)."""
    for index, entry in enumerate(turn.entries):
        if _is_review(entry):
            # Режем с начала записи ассистента, где этот вызов: её usage и текст идут в
            # событиях раньше вызова и с тем же временем — это тоже затраты проверки.
            while (index > 0 and not turn.entries[index - 1].subagent
                   and turn.entries[index - 1].timestamp == entry.timestamp):
                index -= 1
            return _Turn(turn.session, turn.start, turn.until, turn.entries[:index])
    return turn


def _cut_window(log: SessionLog, entries: list[_Entry], root: str) -> None:
    name_re = re.compile(r"(?:^|[\s/'\"=])" + re.escape(Path(root).name) + r"(?:[\s/'\"]|$)")

    def of_run(entry: _Entry) -> bool:
        """Команда скилла этого разбора: папка — в выводе (prepare, next) или в аргументах
        (``next --run DIR``, упавший без вывода папки)."""
        call = _skill_call(entry)
        return (call is not None and not _is_review(entry)
                and (root in call.result or bool(name_re.search(command_of(call)))))

    turns = [turn for turn in map(_without_review, _turns(entries))
             if any(of_run(entry) for entry in turn.entries)]
    if not turns:
        log.note = "в журнале нет команд этого разбора"
        return
    turns.sort(key=lambda turn: turn.start)
    window = [entry for turn in turns for entry in turn.entries]
    done = [entry for entry in window
            if of_run(entry) and entry.call is not None and DONE_RE.search(entry.call.result)]
    log.reached_done = bool(done)
    if done:
        # Финальный ответ — текст основного агента после последнего done до следующего
        # вызова или конца хода. Чтение и запись файла проблем скилла и чтение справочника
        # ответ не обрывают: done велит дописать файл по problem-report.md до вывода отчёта.
        last = done[-1]
        after = [entry for entry in window if entry.session == last.session
                 and not entry.subagent and entry.timestamp > last.timestamp]
        parts: list[str] = []
        for entry in after:
            if entry.kind == "call" and _touches_skill_problems(entry.call):
                continue
            if entry.kind in ("call", "user"):
                break
            if entry.kind == "text":
                parts.append(entry.text)
        log.final = "".join(parts)
    log.turns = len(turns)
    log.started = turns[0].start
    log.finished = max(turn.entries[-1].timestamp for turn in turns)
    spans = [_seconds(turn.start, turn.entries[-1].timestamp) for turn in turns]
    log.duration_seconds = None if None in spans else sum(span or 0 for span in spans)
    for entry in window:
        if entry.kind == "call" and entry.call is not None:
            entry.call.index = len(log.calls)
            log.calls.append(entry.call)
        elif entry.kind == "usage":
            log.usage.add(entry.usage)
            log.context.add(entry)
        elif entry.kind == "compression":
            log.context.add(entry)
        elif entry.kind == "api_error":
            log.api_errors += 1
    log.subagents = sum(1 for call in log.calls if call.name == "agent" and not call.subagent)
    log.skill_problems = _skill_problems(log)


def _seconds(start: str, end: str) -> int | None:
    begin, finish = _parse_time(start), _parse_time(end)
    if begin is None or finish is None:
        return None
    return max(0, int((finish - begin).total_seconds()))


def _touches_skill_problems(call: ToolCall | None) -> bool:
    if call is None or call.name not in ("read_file", "write_file"):
        return False
    path = path_of(call).replace("\\", "/")
    if path.rsplit("/", 1)[-1] == SKILL_PROBLEMS_FILE:
        return True
    # Справочник скилла (problem-report.md и др.): чтение ничего не выводит пользователю.
    return call.name == "read_file" and "/references/" in path and path.endswith(".md")


def read_skill_problems(path: Path) -> list[str]:
    """Пункты блока «Проблемы скилла» из файла, который записал основной агент, целиком:
    заголовок пункта и его строки («Где:», «Ожидалось:», «Произошло:»…) через перевод строки."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    block = text.partition(PROBLEMS_HEADING)[2] if PROBLEMS_HEADING in text else text
    problems: list[list[str]] = []
    outer: int | None = None  # отступ внешней нумерации — по первому пункту
    for line in block.splitlines():
        match = re.match(r"(\s*)(\d+)\.\s+(.+)", line)
        # Новый пункт — только следующий номер на отступе внешней нумерации: «1. …» внутри
        # «Произошло:» (цитата вывода скрипта) — продолжение текущего пункта.
        if match and (outer is None or (len(match.group(1)) <= outer
                                        and int(match.group(2)) == len(problems) + 1)):
            outer = len(match.group(1)) if outer is None else outer
            problems.append([match.group(3).strip()])
        elif problems and line.strip() and not line.lstrip().startswith("```"):
            problems[-1].append(line.strip())
    return ["\n".join(lines) for lines in problems]


def _skill_problems(log: SessionLog) -> list[str]:
    """Строки «Проблема скилла: …» из ответов субагентов (свои основной агент пишет в файл)."""
    problems: list[str] = []
    for call in log.calls:
        if call.name == "agent" and not call.subagent:
            for line in call.result.splitlines():
                if line.strip().startswith(SUBAGENT_PROBLEM):
                    problems.append(line.strip()[len(SUBAGENT_PROBLEM):].strip())
    return problems


def skill_status(call: ToolCall) -> str | None:
    """Статус ответа команды скилла; None — ответа без ``STATUS:`` (исключение скрипта, тайм-аут, обрыв)."""
    match = _STATUS_RE.search(call.result)
    return match.group(1) if match else None


def skill_subcommand(call: ToolCall) -> str:
    """Имя команды скилла: ``prepare``, ``next``…; ``?`` — не распознана."""
    match = re.search(r"alla_skill\.py\S*\s+([a-z]+)", command_of(call))
    return match.group(1) if match else "?"


# --- разбор записей -----------------------------------------------------------------------

def _records(path: Path) -> Iterator[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        logger.warning("Журнал %s не прочитан: %s", path, exc)
        return
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            yield record


def _parts(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    message = record.get("message")
    parts = message.get("parts") if isinstance(message, dict) else None
    return [part for part in parts if isinstance(part, dict)] if isinstance(parts, list) else []


def _result_text(tool_name: str, response: Any, display: Any) -> str:
    """Текст результата. У shell — чистый вывод команды, без строк ``Command:``/``Exit Code:``
    журнала: так же его видит стенд в stream-json, и ``^STATUS:`` узнаётся."""
    if tool_name == SHELL_TOOL and isinstance(display, dict) and isinstance(display.get("output"), str):
        return str(display["output"])
    if isinstance(response, dict):
        output_val = response.get("output")
        text = output_val if (isinstance(output_val, str) and output_val) else response.get("error", output_val or "")
    else:
        text = response
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    if tool_name == SHELL_TOOL:
        unwrapped = unwrap_shell_output(text)
        if unwrapped is not None:
            return unwrapped
    return text


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except ValueError:
        return None
