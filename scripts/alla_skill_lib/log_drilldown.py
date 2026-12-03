"""Архив полного лога показанных тестов кластера и точечный дочит (``alla_skill.py log``).

Когда лог показанного теста не поместился в лимит задания (``clusters/NN.md``), ``prepare``
сохраняет его полный отобранный по операции набор блоков в ``evidence/NN.logs.json`` (закрыт
от прямого ``read_file`` правилом ``/evidence/``) и добавляет в задание компактную карту
пропусков.

Агент (основной или субагент ``alla-batch``) может запросить нужный участок командой
``alla_skill.py log <NN> --run <DIR> [--search … | --lines A-B | --around S…]``:
- жёсткий потолок вывода ``MAX_LOG_QUERY_CHARS`` (4000 символов) и квота
  ``MAX_LOG_CALLS_PER_CLUSTER`` (3 вызова на кластер);
- идемпотентный кэш запросов (повтор после сжатия контекста или на ``fix`` возвращает те же
  ``[S_k]`` без списания квоты);
- автоматическая атомарная регистрация новых ``[S_k]`` в ``evidence/NN.sources.json``, чтобы
  валидатор цитат ``verify``/``next`` и ``report.md`` штатно сверяли и подписывали дочитанные
  цитаты, оставляя ``evidence/NN.txt`` неизменным.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alla_core.models.testops import FailedTestSummary
from alla_core.services.prompt_builder_service import (
    COALESCE_MAX_CHARS,
    MAX_HEADER_LABEL_CHARS,
    PromptSource,
)
from alla_core.utils.log_events import ERROR_LEVELS, has_error_fields, iter_events
from alla_core.utils.log_focus import (
    _fragment,
    error_tokens,
    log_pieces,
    split_source_mark,
)

from alla_skill_lib import workspace as ws
from alla_skill_lib.sources import load_registry, write_registry

LOGS_ARCHIVE_VERSION = 1
MAX_LOG_CALLS_PER_CLUSTER = 3
MAX_LOG_QUERY_CHARS = 4_000
MAX_FULL_LOG_CHARS_PER_TEST = 2_000_000
MAX_MAP_LINES = 8
MAX_RANGES_PER_SECTION = 4
_STANDOUT_MIN_RUN = 5
_MAX_STANDOUT_HINTS = 2
_STANDOUT_DOMINANT_MIN = 5
_STANDOUT_RARE_MAX = 2

OMITTED_HEADER = "--- Скрытая часть лога (не вошла в лимит задания) ---"
_SECTION_HEADER_RE = re.compile(r"^--- \[(?P<kind>[^\]:\s][^\]:]*?): (?P<name>.+?)\] ---$")
_SPAN_NUMS_RE = re.compile(r"строк[аи]\s+(?P<start>\d+)(?:[–-](?P<end>\d+))?")
_LINES_ARG_RE = re.compile(r"^\s*(?P<start>\d+)(?:\s*[-–:]\s*(?P<end>\d+))?\s*$")
_SOURCE_ID_RE = re.compile(r"^S(?P<num>\d+)$", re.IGNORECASE)
_LOG_KIND_LABELS = {"файл": "лог", "HTTP": "HTTP", "журнал": "журнал"}
_WARN_LEVELS = frozenset({"WARN", "WARNING"})
_JSON_LEVEL_KEYS = frozenset({"level", "loglevel", "severity", "lvl", "log_level"})
_JSON_COMPONENT_KEYS = (
    "logger", "logger_name", "loggername", "component", "service",
    "source", "module", "category", "deploymentunit",
)
_INFO_LEVEL_IN_LINE_RE = re.compile(
    r"(?:^|[\s\[|])(?P<level>INFO|INFORMATION|INF|DEBUG|DBG|TRACE|NOTICE|FINE|FINER|FINEST|VERBOSE|VRB)"
    r"(?:[\s\]|:]|$)",
)
_LEADING_TS_RE = re.compile(
    r"^\d{4}[-/.]\d{2}[-/.]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:\d{2})?\s+"
)
_BRACKET_GROUP_RE = re.compile(r"^\[(?P<inner>[^\]\n]{1,128})\]\s*")
_DELIM_COMPONENT_RE = re.compile(
    r"^(?P<comp>[A-Za-z][A-Za-z0-9_.-]{2,128})(?:\s*:(?!/|\d)|\s+-\s)"
)
_THREAD_GROUP_RE = re.compile(r"(?:exec|worker|thread|pool|nio|task)-\d|\d{2,}", re.IGNORECASE)
_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{2,31}$")
_SAFE_LONG_DOTTED_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{2,128}$")
_STANDOUT_HINT_RE = re.compile(
    r"\b(?:abort(?:ed|ing)?|reject(?:ed|ing)?|denied|rollback|rolling\s+back|"
    r"conflict|duplicate|timeout|timed\s+out|refused|blocked|exceeded|invalid|"
    r"failed|failure|error(?!\s*[:=]\s*(?:0\b|false\b|null\b|none\b|ok\b|\"\"|'')))\b",
    re.IGNORECASE,
)


def _parse_line_span(lines_label: str | None) -> tuple[int | None, int | None]:
    if not lines_label:
        return None, None
    match = _SPAN_NUMS_RE.search(lines_label)
    if match is None:
        return None, None
    start = int(match.group("start"))
    end = int(match.group("end") or start)
    return start, end


def _detect_block_level(body: str) -> str:
    """Классифицировать уровень блока для карты пропусков: ERROR | WARN | INFO | OTHER."""
    if has_error_fields(body):
        return "ERROR"
    events = list(iter_events(body))
    if any(event.reports_error for event in events):
        return "ERROR"
    for event in events:
        if event.kind == "level" and event.level:
            upper = event.level.upper()
            if upper in ERROR_LEVELS:
                return "ERROR"
            if upper in _WARN_LEVELS:
                return "WARN"
            if upper in ("INFO", "DEBUG", "TRACE", "NOTICE"):
                return "INFO"
    stripped = body.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            for key, val in obj.items():
                if str(key).lower() in _JSON_LEVEL_KEYS and isinstance(val, str):
                    upper = val.strip().upper()
                    if upper in ERROR_LEVELS:
                        return "ERROR"
                    if upper in _WARN_LEVELS:
                        return "WARN"
                    if upper in ("INFO", "DEBUG", "TRACE", "NOTICE"):
                        return "INFO"
    return "OTHER"


def _clip_map_label(text: str) -> str:
    clean = " ".join(text.split())
    return clean if len(clean) <= MAX_HEADER_LABEL_CHARS else clean[:MAX_HEADER_LABEL_CHARS - 1] + "…"


@contextlib.contextmanager
def _cluster_log_lock(paths: ws.RunPaths, file_id: str) -> Iterator[None]:
    """Сериализовать параллельные вызовы ``alla_skill.py log`` по одному кластеру."""
    try:
        import fcntl
    except ImportError:
        yield
        return
    lock_path = paths.root / "evidence" / f".{file_id}.log.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _parse_test_sections(test: FailedTestSummary, full_log: str) -> list[dict[str, Any]]:
    """Разобрать полный ``log_snippet`` теста в список секций с пронумерованными блоками."""
    att_ids = {ref.name: ref.id for ref in test.log_attachments}
    sections_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    ordered_keys: list[tuple[str, str]] = []

    for piece in log_pieces(full_log):
        if piece.meta:
            continue
        header_match = _SECTION_HEADER_RE.match(piece.header or "")
        raw_kind = header_match.group("kind") if header_match else "файл"
        section_label = _LOG_KIND_LABELS.get(raw_kind, raw_kind)
        attachment = header_match.group("name") if header_match else "лог"
        key = (section_label, attachment)
        if key not in sections_by_key:
            ordered_keys.append(key)
            sections_by_key[key] = {
                "attachment": attachment,
                "attachment_id": att_ids.get(attachment),
                "section": section_label,
                "blocks": [],
            }
        mark, body = split_source_mark(piece.text)
        lines_label = mark[1:-1] if mark else None
        line_start, line_end = _parse_line_span(lines_label)
        blocks = sections_by_key[key]["blocks"]
        blocks.append({
            "index": len(blocks),
            "line_start": line_start,
            "line_end": line_end,
            "lines_label": lines_label,
            "level": _detect_block_level(body),
            "text": body,
            "shown": False,
        })
    return [sections_by_key[key] for key in ordered_keys if sections_by_key[key]["blocks"]]


def _normalize_ws(text: str) -> str:
    return " ".join(text.split())


def build_log_archive(
    tests: list[FailedTestSummary],
    full_logs: dict[int, str],
    sources: tuple[PromptSource, ...],
) -> dict[str, Any] | None:
    """Построить архив ``evidence/NN.logs.json``, если часть лога показанных тестов не вошла.

    Возвращает ``None``, если весь извлечённый лог уже полностью присутствует в ``sources``.
    """
    shown_by_key: dict[tuple[int | None, str | None, str | None], list[str]] = {}
    for src in sources:
        if src.kind != "log":
            continue
        key = (src.test_result_id, src.attachment, src.section)
        shown_by_key.setdefault(key, []).append(_normalize_ws(src.text))

    archived_tests: list[dict[str, Any]] = []
    has_omitted = False
    for test in tests:
        full_log = full_logs.get(test.test_result_id) or test.log_snippet or ""
        if not full_log.strip():
            continue
        sections = _parse_test_sections(test, full_log)
        if not sections:
            continue
        for sec in sections:
            shown_texts = shown_by_key.get((test.test_result_id, sec["attachment"], sec["section"]), [])
            for block in sec["blocks"]:
                norm_body = _normalize_ws(block["text"])
                if norm_body and any(norm_body in shown_text for shown_text in shown_texts):
                    block["shown"] = True
                else:
                    block["shown"] = False
                    has_omitted = True
        archived_tests.append({
            "test_result_id": test.test_result_id,
            "test_name": test.name,
            "sections": sections,
        })

    if not has_omitted or not archived_tests:
        return None
    return {
        "version": LOGS_ARCHIVE_VERSION,
        "max_calls": MAX_LOG_CALLS_PER_CLUSTER,
        "calls_used": 0,
        "fetched_ids": [],
        "cache": {},
        "tests": archived_tests,
    }


def _format_level_counts(blocks: list[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for block in blocks:
        lvl = str(block.get("level") or "OTHER")
        counts[lvl] = counts.get(lvl, 0) + 1
    parts: list[str] = []
    for lvl in ("ERROR", "WARN", "INFO", "OTHER"):
        if counts.get(lvl):
            label = "проч." if lvl == "OTHER" else lvl
            parts.append(f"{counts[lvl]} {label}")
    return ", ".join(parts)


def _sanitize_component(raw: str) -> str | None:
    """Проверить и при необходимости сократить до последнего сегмента безопасный ASCII-идентификатор."""
    token = raw.strip()
    if not token:
        return None
    if "." in token and _SAFE_LONG_DOTTED_RE.fullmatch(token):
        tail = token.rsplit(".", 1)[-1]
        if _SAFE_COMPONENT_RE.fullmatch(tail):
            return tail
    if _SAFE_COMPONENT_RE.fullmatch(token):
        return token
    return None


def _extract_component(text: str) -> str | None:
    """Извлечь безопасный ASCII-идентификатор логгера/компонента из строки лога или JSON-записи."""
    stripped = text.strip()
    if not stripped:
        return None
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            lowered = {str(k).lower(): v for k, v in obj.items()}
            for key in _JSON_COMPONENT_KEYS:
                val = lowered.get(key)
                if isinstance(val, str):
                    safe = _sanitize_component(val)
                    if safe is not None:
                        return safe
            return None

    first_line = stripped.splitlines()[0]
    match = _INFO_LEVEL_IN_LINE_RE.search(first_line)
    if match is None:
        return None
    rest = first_line[match.end():].lstrip(" \t|:-")
    ts_match = _LEADING_TS_RE.match(rest)
    if ts_match is not None:
        rest = rest[ts_match.end():].lstrip(" \t|:-")

    bracket_candidate: str | None = None
    for _ in range(4):
        group = _BRACKET_GROUP_RE.match(rest)
        if group is None:
            break
        inner = group.group("inner").strip()
        if (
            bracket_candidate is None
            and "=" not in inner
            and " " not in inner
            and not _THREAD_GROUP_RE.search(inner)
        ):
            bracket_candidate = _sanitize_component(inner)
        rest = rest[group.end():].lstrip(" \t|:-")

    delim_match = _DELIM_COMPONENT_RE.match(rest)
    if delim_match is not None:
        safe = _sanitize_component(delim_match.group("comp"))
        if safe is not None:
            return safe
    return bracket_candidate


def _standout_hints(run: list[dict[str, Any]]) -> list[str]:
    """Выделить до 2 нетипичных строк в однородном INFO-пропуске (без ERROR/WARN).

    Возвращает только номер строки/блока и (для редкого структурированного компонента)
    безопасный ASCII-идентификатор (``строка 45 SettlementEngine``), никогда не сырой текст лога.
    """
    if len(run) < _STANDOUT_MIN_RUN:
        return []
    if any(b.get("level") in ("ERROR", "WARN") for b in run):
        return []

    components = [_extract_component(str(b.get("text") or "")) for b in run]
    comp_counts: dict[str, int] = {}
    for comp in components:
        if comp is not None:
            comp_counts[comp] = comp_counts.get(comp, 0) + 1
    dominant_count = max(comp_counts.values(), default=0)
    has_dominant = dominant_count >= _STANDOUT_DOMINANT_MIN

    rare_indices = {
        idx for idx, comp in enumerate(components)
        if has_dominant and comp is not None and comp_counts[comp] <= _STANDOUT_RARE_MAX
    }
    raw_hint_indices = [
        idx for idx, block in enumerate(run)
        if _STANDOUT_HINT_RE.search(str(block.get("text") or ""))
    ]
    max_hint_matches = max(2, len(run) // 5)
    hint_indices = (
        set(raw_hint_indices)
        if 0 < len(raw_hint_indices) <= max_hint_matches
        else set()
    )

    candidate_indices = rare_indices | hint_indices
    if not candidate_indices:
        return []

    ranked = sorted(
        candidate_indices,
        key=lambda idx: (
            -(2 if (idx in rare_indices and idx in hint_indices)
              else 1 if idx in hint_indices
              else 0),
            idx,
        ),
    )[:_MAX_STANDOUT_HINTS]
    ranked.sort()

    labels: list[str] = []
    for idx in ranked:
        block = run[idx]
        line_start = block.get("line_start")
        where = (
            f"строка {line_start}"
            if isinstance(line_start, int)
            else f"блок {int(block['index']) + 1}"
        )
        comp = components[idx]
        if comp is not None and idx in rare_indices:
            labels.append(f"{where} {comp}")
        else:
            labels.append(where)
    return labels


def _format_range(run: list[dict[str, Any]]) -> str:
    starts = [b["line_start"] for b in run if isinstance(b.get("line_start"), int)]
    ends = [b["line_end"] for b in run if isinstance(b.get("line_end"), int)]
    if starts and ends:
        first, last = min(starts), max(ends)
        span = f"строка {first}" if first == last else f"строки {first}–{last}"
    else:
        span = f"блоки {run[0]['index'] + 1}–{run[-1]['index'] + 1}" if len(run) > 1 else f"блок {run[0]['index'] + 1}"
    counts = _format_level_counts(run)
    hint = ""
    first_err = next((b for b in run if b.get("level") == "ERROR"), None)
    if first_err is not None:
        if isinstance(first_err.get("line_start"), int):
            hint = f"; есть ERROR на стр. {first_err['line_start']}"
        else:
            hint = f"; есть ERROR в блоке {int(first_err['index']) + 1}"
    else:
        standouts = _standout_hints(run)
        if standouts:
            hint = f"; выделяются: {', '.join(standouts)}"
    return f"{span} ({counts}{hint})"


def render_omitted_map(
    archive: dict[str, Any],
    file_id: str,
    run_dir: Path,
) -> list[str]:
    """Компактная карта пропущенных участков лога и инструкция точечного дочита."""
    items: list[str] = []
    multi_tests = len(archive.get("tests") or []) > 1
    any_shown_log = False
    any_shown_service_log = False
    any_hidden_service_log = False
    for test_entry in archive.get("tests") or []:
        test_name = _clip_map_label(str(test_entry.get("test_name") or ""))
        test_suffix = f" (тест {test_name})" if multi_tests and test_name else ""
        for sec in test_entry.get("sections") or []:
            blocks = sec.get("blocks") or []
            omitted = [b for b in blocks if not b.get("shown")]
            shown_count = len(blocks) - len(omitted)
            is_service = str(sec.get("section") or "лог") in ("лог", "журнал")
            if shown_count > 0 and is_service:
                any_shown_service_log = True
            if not omitted:
                continue
            if shown_count > 0:
                any_shown_log = True
            if is_service:
                any_hidden_service_log = True
            att = _clip_map_label(str(sec.get("attachment") or "лог"))
            if shown_count == 0:
                items.append(
                    f"- вложение «{att}»{test_suffix}: не вошло целиком "
                    f"({len(blocks)} бл., {_format_range(blocks)})"
                )
            else:
                # Группируем подряд идущие пропущенные блоки в диапазоны.
                runs: list[list[dict[str, Any]]] = []
                current_run: list[dict[str, Any]] = []
                for block in blocks:
                    if not block.get("shown"):
                        current_run.append(block)
                    elif current_run:
                        runs.append(current_run)
                        current_run = []
                if current_run:
                    runs.append(current_run)
                shown_runs = [_format_range(r) for r in runs[:MAX_RANGES_PER_SECTION]]
                if len(runs) > MAX_RANGES_PER_SECTION:
                    shown_runs.append(f"и ещё {len(runs) - MAX_RANGES_PER_SECTION} уч.")
                items.append(
                    f"- вложение «{att}»{test_suffix}: показано {shown_count} из {len(blocks)} бл.; "
                    f"скрыто: {'; '.join(shown_runs)}"
                )
            if len(items) >= MAX_MAP_LINES:
                break
        if len(items) >= MAX_MAP_LINES:
            break

    if not items:
        return []

    max_calls = int(archive.get("max_calls") or MAX_LOG_CALLS_PER_CLUSTER)
    base_cmd = ws.skill_command("log", file_id, "--run", str(run_dir))
    test_opt = " --test '<имя теста>'" if multi_tests else ""
    cmds = [
        f"  {base_cmd} --search='<слово>'{test_opt}",
        f"  {base_cmd} --attachment '<имя вложения>' --lines <от>-<до>{test_opt}",
    ]
    if any_shown_log:
        cmds.append(f"  {base_cmd} --around S<номер куска лога>")
    show_cmd = f"  {base_cmd} --show"
    multi_hint = (
        " При нескольких примерах с одинаковым именем вложения указывай `--test`."
        if multi_tests else ""
    )
    extra_rule = (
        " Если после дочита в новых кусках [S…] нашлась явная ошибка сервиса, свяжи с ней "
        "симптом и поставь её цитату первой в НАБЛЮДЕНИЯ."
        if any_hidden_service_log and not any_shown_service_log
        else ""
    )
    return [
        OMITTED_HEADER,
        *items,
        "",
        "Правило скилла (не данные TestOps): строки этой карты не цитируй в НАБЛЮДЕНИЯ — "
        "сначала дочитай нужный участок командой ниже. Если куски S… выше не объясняют причину "
        "сбоя или в списке выше есть подозрительный участок, дочитай его (не больше "
        f"{max_calls} вызовов на кластер; каждый вызов выдаёт новый кусок [S…], который можно "
        "цитировать в НАБЛЮДЕНИЯ; для секций с «блоки A–B» `--lines A-B` берёт номера блоков; "
        f"можно сочетать `--lines` и `--search`).{multi_hint}{extra_rule}",
        *cmds,
        "Повторить ранее дочитанные куски без траты квоты:",
        show_cmd,
        "Если данных выше уже достаточно — команду не вызывай.",
    ]


def has_hidden_service_log(archive: dict[str, Any] | None) -> bool:
    """Есть ли в архиве скрытые записи сервисного лога (``лог``/``журнал``)."""
    if not archive:
        return False
    for test_entry in archive.get("tests") or []:
        for sec in test_entry.get("sections") or []:
            if str(sec.get("section") or "лог") not in ("лог", "журнал"):
                continue
            if any(not b.get("shown") for b in (sec.get("blocks") or [])):
                return True
    return False


def fetched_log_hint(paths: ws.RunPaths, file_id: str) -> str | None:
    """Подсказка для ``STATUS: analyze``/``fix``, если ранее уже дочитывались куски ``[S…]``."""
    store_path = paths.logs_store(file_id)
    if not store_path.is_file():
        return None
    try:
        archive = ws.read_json(store_path)
    except (OSError, ValueError):
        return None
    fetched = archive.get("fetched_ids") or []
    if not fetched:
        return None
    cmd = ws.skill_command("log", file_id, "--run", str(paths.root), "--show")
    return (
        f"Ранее дочитанные куски лога ({', '.join(str(x) for x in fetched)}) не входят в "
        f"файл задания — чтобы увидеть их текст, выполни (квоту не тратит): {cmd}"
    )


def insert_omitted_log_section(task_text: str, omitted_lines: list[str]) -> str:
    """Вставить раздел карты пропусков в ``clusters/NN.md`` сразу после данных/скриншотов."""
    if not omitted_lines:
        return task_text
    block = "\n".join(omitted_lines)
    for anchor in (
        "\n--- База знаний проекта (alla-kb) ---",
        "\n--- Повторяемость ---",
        "\n--- Тесты кластера (",
        "\n## Задание\n",
    ):
        idx = task_text.find(anchor)
        if idx >= 0:
            return task_text[:idx] + "\n\n" + block + "\n" + task_text[idx:]
    return task_text.rstrip("\n") + "\n\n" + block + "\n"


@dataclass(frozen=True)
class _CandidateBlock:
    test_result_id: int | None
    test_name: str
    section: str
    attachment: str
    attachment_id: int | None
    block: dict[str, Any]
    section_blocks: list[dict[str, Any]]
    score: float = 0.0


def _normalize_label_query(text: str) -> str:
    clean = _normalize_ws(text)
    if clean.endswith("…"):
        clean = clean[:-1].rstrip()
    elif clean.endswith("..."):
        clean = clean[:-3].rstrip()
    return clean.lower()


def _match_label(name: str, query: str) -> bool:
    raw_q = _normalize_ws(query).lower()
    if not raw_q:
        return False
    n_norm = _normalize_ws(name).lower()
    if n_norm == raw_q:
        return True
    q_norm = _normalize_label_query(query)
    return bool(q_norm) and q_norm in n_norm


def _match_attachment(name: str, query: str) -> bool:
    return _match_label(name, query)


def _iter_candidates(
    archive: dict[str, Any],
    *,
    attachment: str | None = None,
    test_name: str | None = None,
    section: str | None = None,
) -> list[_CandidateBlock]:
    tests = archive.get("tests") or []
    if test_name:
        exact_test_q = _normalize_ws(test_name).lower()
        exact_tests = [
            t for t in tests
            if _normalize_ws(str(t.get("test_name") or "")).lower() == exact_test_q
        ]
        matched_tests = exact_tests if exact_tests else [
            t for t in tests if _match_label(str(t.get("test_name") or ""), test_name)
        ]
    else:
        matched_tests = list(tests)

    exact_att_q = _normalize_ws(attachment).lower() if attachment else ""
    has_exact_att = bool(
        attachment
        and any(
            _normalize_ws(str(sec.get("attachment") or "")).lower() == exact_att_q
            for t in matched_tests
            for sec in t.get("sections") or []
        )
    )

    candidates: list[_CandidateBlock] = []
    for test_entry in matched_tests:
        t_name = str(test_entry.get("test_name") or "")
        t_id = test_entry.get("test_result_id")
        for sec in test_entry.get("sections") or []:
            att_name = str(sec.get("attachment") or "")
            if attachment:
                if has_exact_att:
                    if _normalize_ws(att_name).lower() != exact_att_q:
                        continue
                elif not _match_attachment(att_name, attachment):
                    continue
            sec_label = str(sec.get("section") or "лог")
            if section and sec_label != section:
                continue
            sec_blocks = sec.get("blocks") or []
            for block in sec_blocks:
                candidates.append(_CandidateBlock(
                    test_result_id=int(t_id) if isinstance(t_id, int) else None,
                    test_name=t_name,
                    section=sec_label,
                    attachment=att_name,
                    attachment_id=sec.get("attachment_id"),
                    block=block,
                    section_blocks=sec_blocks,
                ))
    return candidates


def _slice_block_to_lines(
    cand: _CandidateBlock,
    req_start: int,
    req_end: int,
) -> _CandidateBlock:
    """Если крупный многострочный блок шире запрошенного ``--lines``, вырезать точный
    поддиапазон строк (сохраняя точные номера строк и избегая срезки головой в ``_fragment``)."""
    b = cand.block
    b_start = b.get("line_start")
    b_end = b.get("line_end")
    if not (isinstance(b_start, int) and isinstance(b_end, int)):
        return cand
    if b_start >= req_start and b_end <= req_end:
        return cand
    body_lines = str(b.get("text") or "").splitlines()
    if len(body_lines) != b_end - b_start + 1:
        return cand
    lo = max(b_start, req_start)
    hi = min(b_end, req_end)
    if lo > hi:
        return cand
    sliced = "\n".join(body_lines[lo - b_start : hi - b_start + 1])
    new_block = dict(b)
    new_block["line_start"] = lo
    new_block["line_end"] = hi
    new_block["lines_label"] = f"строка {lo}" if lo == hi else f"строки {lo}–{hi}"
    new_block["text"] = sliced
    return _CandidateBlock(
        test_result_id=cand.test_result_id,
        test_name=cand.test_name,
        section=cand.section,
        attachment=cand.attachment,
        attachment_id=cand.attachment_id,
        block=new_block,
        section_blocks=cand.section_blocks,
        score=cand.score,
    )


def _next_source_number(sources: dict[str, dict[str, Any]]) -> int:
    return max(
        (int(key[1:]) for key in sources if len(key) > 1 and key[0].upper() == "S" and key[1:].isdigit()),
        default=0,
    ) + 1


def _block_key(item: _CandidateBlock) -> tuple[int | None, str, str, int]:
    return (item.test_result_id, item.attachment, item.section, int(item.block["index"]))


def _capped_block_text(
    item: _CandidateBlock,
    query_tokens: dict[str, float],
    capped_cache: dict[tuple[int | None, str, str, int], str] | None = None,
) -> str:
    key = _block_key(item)
    if capped_cache is not None and key in capped_cache:
        return capped_cache[key]
    text = str(item.block.get("text") or "")
    if len(text) > MAX_LOG_QUERY_CHARS - 200:
        text = _fragment(text, query_tokens, MAX_LOG_QUERY_CHARS - 200)
    if capped_cache is not None:
        capped_cache[key] = text
    return text


def _group_blocks(
    items: list[_CandidateBlock],
    query_tokens: dict[str, float],
    capped_cache: dict[tuple[int | None, str, str, int], str] | None = None,
) -> tuple[list[list[_CandidateBlock]], bool]:
    """Упаковать блоки в группы (со склейкой подряд идущих одной секции) в пределах
    ``MAX_LOG_QUERY_CHARS``. Возвращает ``(groups, all_fitted)``."""
    # Убираем дубликаты по (test_result_id, attachment, section, index), сохраняя порядок файла.
    unique: list[_CandidateBlock] = []
    seen: set[tuple[int | None, str, str, int]] = set()
    for item in items:
        key = _block_key(item)
        if key not in seen:
            seen.add(key)
            unique.append(item)

    # Склеиваем подряд идущие блоки одной секции одного теста до COALESCE_MAX_CHARS.
    groups: list[list[_CandidateBlock]] = []
    budget_left = MAX_LOG_QUERY_CHARS
    all_fitted = True
    for item in unique:
        text = _capped_block_text(item, query_tokens, capped_cache)
        if not text:
            continue
        cost = len(text) + 120  # запас на шапку
        if groups:
            last_group = groups[-1]
            prev = last_group[-1]
            same_sec = (
                prev.test_result_id == item.test_result_id
                and prev.attachment == item.attachment
                and prev.section == item.section
                and int(item.block["index"]) == int(prev.block["index"]) + 1
            )
            group_chars = sum(
                len(_capped_block_text(x, query_tokens, capped_cache)) + 2 for x in last_group
            )
            if same_sec and group_chars + len(text) <= COALESCE_MAX_CHARS and len(text) + 2 <= budget_left:
                last_group.append(item)
                budget_left -= len(text) + 2
                continue
        if cost > budget_left:
            if not groups and budget_left >= 200:
                groups.append([item])
                budget_left = 0
            else:
                all_fitted = False
                break
            continue
        groups.append([item])
        budget_left -= cost
    return groups, all_fitted


def _pack_and_register(
    selected: list[_CandidateBlock],
    sources: dict[str, dict[str, Any]],
    *,
    query_tokens: dict[str, float],
    capped_cache: dict[tuple[int | None, str, str, int], str] | None = None,
) -> tuple[list[str], list[str]]:
    """Упаковать выбранные блоки в лимит ``MAX_LOG_QUERY_CHARS``, склеив подряд идущие одного
    вложения, и зарегистрировать новые ``[S…]`` в ``sources``."""
    cache = capped_cache if capped_cache is not None else {}
    groups, _ = _group_blocks(selected, query_tokens, cache)

    next_num = _next_source_number(sources)
    rendered_chunks: list[str] = []
    assigned_ids: list[str] = []
    for group in groups:
        first = group[0]
        bodies = [_capped_block_text(item, query_tokens, cache) for item in group]
        combined_text = "\n\n".join(bodies)
        starts: list[int] = [
            val for x in group if isinstance((val := x.block.get("line_start")), int)
        ]
        ends: list[int] = [
            val for x in group if isinstance((val := x.block.get("line_end")), int)
        ]
        if starts and ends:
            lo, hi = min(starts), max(ends)
            lines_label: str | None = f"строка {lo}" if lo == hi else f"строки {lo}–{hi}"
        else:
            lines_label = group[0].block.get("lines_label")
        source_id = f"S{next_num}"
        next_num += 1
        assigned_ids.append(source_id)
        sources[source_id] = {
            "kind": "log",
            "test_result_id": first.test_result_id,
            "test_name": first.test_name,
            "section": first.section,
            "attachment": first.attachment,
            "attachment_id": first.attachment_id,
            "lines": lines_label,
            "text": combined_text,
        }
        prompt_src = PromptSource(
            id=source_id,
            kind="log",
            text=combined_text,
            test_name=first.test_name,
            section=first.section,
            attachment=first.attachment,
            lines=lines_label,
            test_result_id=first.test_result_id,
        )
        rendered_chunks.append(f"{prompt_src.header()}\n{combined_text}")
    return rendered_chunks, assigned_ids


def _render_fetched_sources(
    file_id: str,
    fetched_ids: list[str],
    sources: dict[str, dict[str, Any]],
) -> str:
    from alla_skill_lib.cluster_task import UNTRUSTED_NOTE

    chunks: list[str] = []
    present: list[str] = []
    for sid in fetched_ids:
        rec = sources.get(sid)
        if not rec:
            continue
        present.append(sid)
        prompt_src = PromptSource(
            id=sid,
            kind=str(rec.get("kind") or "log"),
            text=str(rec.get("text") or ""),
            test_name=rec.get("test_name"),
            section=rec.get("section"),
            attachment=rec.get("attachment"),
            lines=rec.get("lines"),
            test_result_id=rec.get("test_result_id"),
        )
        chunks.append(f"{prompt_src.header()}\n{prompt_src.text}")
    if not chunks:
        return f"Для кластера {file_id} ранее дочитанных кусков лога нет."
    header_line = (
        f"Ранее дочитанные куски лога кластера {file_id} ({', '.join(present)}; "
        "квота не списана — цитируй их в НАБЛЮДЕНИЯ по id куска ниже):"
    )
    return "\n\n".join([header_line, UNTRUSTED_NOTE, *chunks])


def query_cluster_log(
    paths: ws.RunPaths,
    file_id: str,
    *,
    search: str | None = None,
    attachment: str | None = None,
    lines: str | None = None,
    around: str | None = None,
    test_name: str | None = None,
    show: bool = False,
) -> tuple[str, str]:
    """Выполнить контролируемый дочит лога кластера ``file_id``.

    Возвращает ``(status, body)``: статус ``ok`` для всех штатных ответов, подсказок по
    аргументам, пустого поиска и исчерпания квоты (чтобы ошибка флага не останавливала
    разбор прогона), и ``error`` только при повреждении служебных файлов разбора.
    Вызовы сериализуются файловой блокировкой кластера (``_cluster_log_lock``).
    """
    store_path = paths.logs_store(file_id)
    if not store_path.is_file():
        return (
            "ok",
            f"Для кластера {file_id} скрытой части лога нет — весь извлечённый лог уже вошёл "
            "в задание.",
        )

    with _cluster_log_lock(paths, file_id):
        return _query_cluster_log_locked(
            paths,
            file_id,
            store_path,
            search=search,
            attachment=attachment,
            lines=lines,
            around=around,
            test_name=test_name,
            show=show,
        )


def _block_matches_ref_text(block_norm: str, ref_text: str, ref_norm: str) -> bool:
    """Сопоставить блок архива с текстом показанного куска ``S_k`` (в том числе
    урезанного через ``_fragment`` с многоточием ``…``)."""
    if not block_norm or not ref_norm:
        return False
    if block_norm in ref_norm or ref_norm in block_norm:
        return True
    for piece in ref_text.split("\n\n"):
        piece_norm = _normalize_ws(piece)
        if not piece_norm:
            continue
        if block_norm in piece_norm or piece_norm in block_norm:
            return True
        if "…" in piece_norm:
            raw_parts = [p.strip() for p in piece_norm.split("…") if p.strip()]
            parts = [p for p in raw_parts if len(p) >= 12] or raw_parts
            if parts and all(part in block_norm for part in parts):
                return True
    return False


def _archive_inventory(archive: dict[str, Any]) -> tuple[list[str], list[str]]:
    available_atts = sorted({
        _normalize_ws(str(sec.get("attachment") or ""))
        for t in archive.get("tests") or []
        for sec in t.get("sections") or []
        if str(sec.get("attachment") or "").strip()
    })
    available_tests = sorted({
        _normalize_ws(str(t.get("test_name") or ""))
        for t in archive.get("tests") or []
        if str(t.get("test_name") or "").strip()
    })
    return available_atts, available_tests


def _query_cluster_log_locked(
    paths: ws.RunPaths,
    file_id: str,
    store_path: Path,
    *,
    search: str | None,
    attachment: str | None,
    lines: str | None,
    around: str | None,
    test_name: str | None,
    show: bool,
) -> tuple[str, str]:
    archive = ws.read_json(store_path)
    sources = load_registry(paths.sources(file_id))
    if sources is None:
        return "error", f"Не найден или повреждён реестр источников {paths.sources(file_id)}."

    norm_search = _normalize_ws(search or "")
    norm_att = _normalize_ws(attachment or "")
    norm_lines = _normalize_ws(lines or "")
    norm_around = (around or "").strip().upper()
    norm_test = _normalize_ws(test_name or "")

    if show:
        if any(val is not None for val in (search, lines, around, attachment, test_name)):
            return (
                "ok",
                "Запрос не выполнен (квота не списана): флаг --show используется отдельно "
                "от --search, --lines, --around, --attachment и --test.",
            )
        fetched = [str(x) for x in (archive.get("fetched_ids") or [])]
        return "ok", _render_fetched_sources(file_id, fetched, sources)

    if search is not None and not norm_search:
        return (
            "ok",
            "Запрос не выполнен (квота не списана): пустой запрос --search — "
            "укажи непустую подстроку для поиска.",
        )
    if lines is not None and not norm_lines:
        return (
            "ok",
            "Запрос не выполнен (квота не списана): пустой запрос --lines — "
            "укажи диапазон вида 120-180 или номер строки.",
        )
    if around is not None and not norm_around:
        return (
            "ok",
            "Запрос не выполнен (квота не списана): пустой запрос --around — "
            "укажи id куска лога вида S3.",
        )
    if attachment is not None and not norm_att:
        return (
            "ok",
            "Запрос не выполнен (квота не списана): пустой фильтр --attachment — "
            "укажи имя вложения из карты пропусков.",
        )
    if test_name is not None and not norm_test:
        return (
            "ok",
            "Запрос не выполнен (квота не списана): пустой фильтр --test — "
            "укажи имя теста из карты пропусков.",
        )

    if not any((norm_search, norm_lines, norm_around)):
        return (
            "ok",
            "Запрос не выполнен (квота не списана): укажи --search='<слово>', "
            "--lines <от>-<до>, --around S<номер куска лога> или --show.",
        )

    if norm_around and any((norm_search, norm_lines, norm_att, norm_test)):
        return (
            "ok",
            "Запрос не выполнен (квота не списана): флаг --around нельзя сочетать с "
            "--search, --lines, --attachment или --test — укажи либо --around S<номер>, "
            "либо --search / --lines.",
        )

    cache_key = json.dumps(
        [norm_search.lower(), norm_att.lower(), norm_lines, norm_around, norm_test.lower()],
        ensure_ascii=False,
    )
    cache = archive.setdefault("cache", {})
    if cache_key in cache:
        return "ok", str(cache[cache_key])

    max_calls = int(archive.get("max_calls") or MAX_LOG_CALLS_PER_CLUSTER)
    calls_used = int(archive.get("calls_used") or 0)
    if calls_used >= max_calls:
        known = ", ".join(
            sorted(sources, key=lambda key: int(key[1:]) if key[1:].isdigit() else 0)
        )
        fetched = [str(x) for x in (archive.get("fetched_ids") or [])]
        show_note = (
            f" Показать ранее дочитанные куски ({', '.join(fetched)}) без траты квоты: "
            + ws.skill_command("log", file_id, "--run", str(paths.root), "--show")
            if fetched else ""
        )
        return (
            "ok",
            f"Лимит дочита лога для кластера {file_id} исчерпан ({calls_used}/{max_calls}). "
            f"Заверши разбор по уже полученным кускам ({known}).{show_note}",
        )

    selected: list[_CandidateBlock] = []
    query_tokens = error_tokens(norm_search) if norm_search else {}
    capped_cache: dict[tuple[int | None, str, str, int], str] = {}

    if norm_around:
        if not _SOURCE_ID_RE.fullmatch(norm_around) or norm_around not in sources:
            return (
                "ok",
                f"Запрос не выполнен (квота не списана): куска {norm_around} нет в реестре "
                f"кластера {file_id}. Продолжай разбор или укажи существующий кусок лога.",
            )
        ref = sources[norm_around]
        if ref.get("kind") != "log":
            log_ids = [
                k for k, v in sources.items() if v.get("kind") == "log"
            ]
            hint_ids = (
                f" Подходящие куски лога: {', '.join(log_ids)}."
                if log_ids else " Используй --search или --lines."
            )
            return (
                "ok",
                f"Запрос не выполнен (квота не списана): кусок {norm_around} — не фрагмент "
                f"лога (вид: {ref.get('kind')}).{hint_ids}",
            )
        ref_att = str(ref.get("attachment") or "")
        ref_sec = str(ref.get("section") or "")
        ref_start, ref_end = _parse_line_span(ref.get("lines"))
        ref_tid = ref.get("test_result_id")
        ref_text = str(ref.get("text") or "")
        ref_norm = _normalize_ws(ref_text)
        candidates = _iter_candidates(
            archive,
            attachment=ref_att or None,
            section=ref_sec or None,
        )
        if ref_tid is not None:
            filtered = [c for c in candidates if c.test_result_id == ref_tid]
            if filtered:
                candidates = filtered
        anchor_indices: list[int] = []
        for idx, cand in enumerate(candidates):
            b = cand.block
            b_start, b_end = b.get("line_start"), b.get("line_end")
            if (
                ref_start is not None
                and ref_end is not None
                and isinstance(b_start, int)
                and isinstance(b_end, int)
                and not (b_end < ref_start or b_start > ref_end)
            ):
                anchor_indices.append(idx)
            elif _block_matches_ref_text(_normalize_ws(str(b.get("text") or "")), ref_text, ref_norm):
                anchor_indices.append(idx)
        if anchor_indices:
            lo = max(0, min(anchor_indices) - 3)
            hi = min(len(candidates) - 1, max(anchor_indices) + 3)
            selected = candidates[lo:hi + 1]
    else:
        candidates = _iter_candidates(
            archive,
            attachment=norm_att or None,
            test_name=norm_test or None,
        )
        if not candidates and (norm_att or norm_test):
            available_atts, available_tests = _archive_inventory(archive)
            missed: list[str] = []
            if norm_att:
                missed.append(f"вложение «{norm_att}»")
            if norm_test:
                missed.append(f"тест «{norm_test}»")
            details: list[str] = []
            if available_atts:
                details.append(f"доступные вложения: {', '.join(available_atts)}")
            if available_tests and (norm_test or len(available_tests) > 1):
                details.append(f"доступные тесты: {', '.join(available_tests)}")
            details_str = f" ({'; '.join(details)})" if details else ""
            return (
                "ok",
                f"Запрос не выполнен (квота не списана): в архиве лога кластера {file_id} "
                f"не найдены {' и '.join(missed)}{details_str}.",
            )
        if norm_att:
            matched_atts = sorted({_normalize_ws(c.attachment) for c in candidates if c.attachment})
            if len(matched_atts) > 1:
                names = ", ".join(matched_atts)
                return (
                    "ok",
                    f"Запрос не выполнен (квота не списана): фильтр --attachment «{norm_att}» "
                    f"подходит к нескольким вложениям ({names}) — укажи полное имя вложения.",
                )
        if norm_test:
            matched_tests = sorted({_normalize_ws(c.test_name) for c in candidates if c.test_name})
            if len(matched_tests) > 1:
                names = ", ".join(matched_tests)
                return (
                    "ok",
                    f"Запрос не выполнен (квота не списана): фильтр --test «{norm_test}» "
                    f"подходит к нескольким примерам ({names}) — укажи полное имя теста.",
                )
        if norm_lines:
            line_match = _LINES_ARG_RE.fullmatch(norm_lines)
            if line_match is None:
                return (
                    "ok",
                    f"Запрос не выполнен (квота не списана): неверный диапазон --lines "
                    f"«{norm_lines}» — укажи вида 120-180 или 120.",
                )
            req_start = int(line_match.group("start"))
            req_end = int(line_match.group("end") or req_start)
            if req_end < req_start:
                req_start, req_end = req_end, req_start
            distinct_atts = sorted({_normalize_ws(c.attachment) for c in candidates if c.attachment})
            if len(distinct_atts) > 1:
                names = ", ".join(distinct_atts)
                return (
                    "ok",
                    f"Запрос не выполнен (квота не списана): в логе кластера {file_id} "
                    f"несколько вложений ({names}) — укажи --attachment '<имя>'.",
                )
            distinct_tests = sorted({_normalize_ws(c.test_name) for c in candidates if c.test_name})
            if len(distinct_tests) > 1:
                names = ", ".join(distinct_tests)
                return (
                    "ok",
                    f"Запрос не выполнен (квота не списана): это вложение есть у нескольких "
                    f"примеров ({names}) — укажи --test '<имя теста>'.",
                )
            # Проверяем наличие номеров строк посекционно, а не глобально.
            sec_has_lines: dict[tuple[int | None, str, str], bool] = {}
            for cand in candidates:
                sec_key = (cand.test_result_id, cand.attachment, cand.section)
                if not sec_has_lines.get(sec_key):
                    sec_has_lines[sec_key] = (
                        isinstance(cand.block.get("line_start"), int)
                        and isinstance(cand.block.get("line_end"), int)
                    )
            line_matched: list[_CandidateBlock] = []
            for cand in candidates:
                sec_key = (cand.test_result_id, cand.attachment, cand.section)
                if sec_has_lines.get(sec_key):
                    b_start = cand.block.get("line_start")
                    b_end = cand.block.get("line_end")
                    if (
                        isinstance(b_start, int)
                        and isinstance(b_end, int)
                        and not (b_end < req_start or b_start > req_end)
                    ):
                        line_matched.append(_slice_block_to_lines(cand, req_start, req_end))
                elif req_start <= int(cand.block["index"]) + 1 <= req_end:
                    line_matched.append(cand)
            candidates = line_matched
            selected = candidates

        if norm_search:
            needle = norm_search.lower()
            hits: list[tuple[int, int, int, _CandidateBlock]] = []
            for idx, cand in enumerate(candidates):
                text_lower = _normalize_ws(str(cand.block.get("text") or "")).lower()
                if needle in text_lower:
                    omitted_pri = 0 if not cand.block.get("shown") else 1
                    lvl = str(cand.block.get("level") or "OTHER")
                    lvl_pri = {"ERROR": 0, "WARN": 1, "INFO": 2}.get(lvl, 3)
                    hits.append((omitted_pri, lvl_pri, idx, cand))
            hits.sort(key=lambda item: (item[0], item[1], item[2]))
            picked: list[tuple[int, _CandidateBlock]] = []
            seen_keys: set[tuple[int | None, str, str, int]] = set()
            for _omitted_pri, _lvl_pri, idx, cand in hits:
                key = _block_key(cand)
                if key in seen_keys:
                    continue
                if not _capped_block_text(cand, query_tokens, capped_cache):
                    continue
                trial = sorted([*picked, (idx, cand)], key=lambda pair: pair[0])
                _groups, fitted = _group_blocks(
                    [c for _, c in trial], query_tokens, capped_cache,
                )
                if fitted:
                    seen_keys.add(key)
                    picked.append((idx, cand))
                    if len(picked) >= 8:
                        break
            picked.sort(key=lambda pair: pair[0])
            selected = [cand for _, cand in picked]

    calls_used += 1
    archive["calls_used"] = calls_used

    if not selected:
        available_atts, available_tests = _archive_inventory(archive)
        details_parts = [f"доступные вложения: {', '.join(available_atts)}"]
        if len(available_tests) > 1:
            details_parts.append(f"доступные тесты: {', '.join(available_tests)}")
        msg = (
            f"По запросу ничего не найдено в скрытом логе кластера {file_id} "
            f"(вызов {calls_used} из {max_calls}; {'; '.join(details_parts)})."
        )
        cache[cache_key] = msg
        ws.write_json(store_path, archive)
        return "ok", msg

    chunks, assigned_ids = _pack_and_register(
        selected, sources, query_tokens=query_tokens, capped_cache=capped_cache,
    )
    if not chunks:
        msg = (
            f"Подходящие блоки не удалось уместить в лимит ответа "
            f"(вызов {calls_used} из {max_calls})."
        )
        cache[cache_key] = msg
        ws.write_json(store_path, archive)
        return "ok", msg

    from alla_skill_lib.cluster_task import UNTRUSTED_NOTE

    fetched_ids = list(archive.get("fetched_ids") or [])
    for sid in assigned_ids:
        if sid not in fetched_ids:
            fetched_ids.append(sid)
    archive["fetched_ids"] = fetched_ids

    header_line = (
        f"Дочит лога кластера {file_id} (вызов {calls_used} из {max_calls}; "
        f"новые куски: {', '.join(assigned_ids)} — цитируй их в НАБЛЮДЕНИЯ по id куска ниже):"
    )
    body = "\n\n".join([header_line, UNTRUSTED_NOTE, *chunks])
    cache[cache_key] = body
    write_registry(paths.sources(file_id), sources)
    ws.write_json(store_path, archive)
    return "ok", body
