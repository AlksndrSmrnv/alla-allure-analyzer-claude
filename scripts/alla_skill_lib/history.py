"""Локальная история разборов: ``alla-reports/history.jsonl``.

После завершения разбора сюда дописываются новые или изменённые строки кластеров;
при чтении берётся последняя версия каждой пары (разбор, кластер).
Следующий ``prepare`` находит прошлые разборы той же ошибки (по точной
сигнатуре или подтверждённой записи базы знаний) и показывает число
повторов в задании и отчёте. Прошлые выводы модели в задание не подаются:
непроверенная догадка иначе стала бы якорем для следующего разбора.
История локальная и в git не попадает (``alla-reports/.gitignore``).
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from alla_skill_lib.kb import secret_lines

if TYPE_CHECKING:
    from alla_skill_lib.analysis_format import ClusterAnalysis

HISTORY_FILE = "history.jsonl"
MAX_CAUSE_CHARS = 200
GREEN_FILE_ID = "__green__"
REDACTED_LABEL = "описание скрыто (содержит секрет)"
_VALID_CATEGORIES = frozenset({"тест", "приложение", "окружение", "данные", "неизвестно"})

def load_history(reports_dir: Path) -> list[dict[str, Any]]:
    """Последняя версия каждого кластера; битые строки и строки прежних версий пропускаются."""
    path = reports_dir / HISTORY_FILE
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_bytes().split(b"\n"):
        try:
            record = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if _is_record(record):
            records.append(record)
    latest: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for record in reversed(records):
        key = (record["run"], record["file_id"])
        if key not in seen:
            seen.add(key)
            latest.append(record)
    return latest[::-1]


def _is_record(record: object) -> bool:
    """Строка истории текущего формата (:func:`run_records`): разбор, кластер, модуль."""
    return (
        isinstance(record, dict) and "launch_id" in record
        and all(isinstance(record.get(key), str) and record[key]
                for key in ("run", "file_id"))
        and isinstance(record.get("module"), str)
    )


def _same_project(record_project: Any, project_id: int | None) -> bool:
    """Сравнение ``project_id`` с обратной совместимостью для старых строк без него."""
    if project_id is None or record_project is None:
        return True
    return bool(record_project == project_id)


def recurrence(
    history: list[dict[str, Any]],
    *,
    launch_id: int,
    signature: str | None,
    kb_ids: set[str],
    module: str = "",
    project_id: int | None = None,
) -> dict[str, Any] | None:
    """Сводка прошлых разборов той же ошибки в других прогонах (None — не встречалась).

    Учитываются только разборы того же модуля и (когда известен) того же проекта TestOps:
    одинаковый текст ошибки в разных модулях или проектах — разные проблемы.
    """
    matches = [
        record for record in history
        if not record.get("green")
        and record.get("launch_id") != launch_id
        and record["module"] == module
        and _same_project(record.get("project_id"), project_id)
        and (
            (signature and record.get("signature") == signature)
            or (record.get("kb_entry") and record.get("kb_entry") in kb_ids)
        )
    ]
    if not matches:
        return None
    matches.sort(key=lambda record: str(record.get("date", "")))
    return {
        "launches": len({record["launch_id"] for record in matches}),
        "first_date": matches[0].get("date"),
        "last_date": matches[-1].get("date"),
    }


def is_fetch_complete(run: Mapping[str, Any]) -> bool:
    """Полная ли выгрузка прогона (незакрытый или неполный прогон нельзя считать зелёным)."""
    triage = run.get("triage")
    fetch = triage.get("fetch") if isinstance(triage, Mapping) else None
    if not isinstance(fetch, Mapping):
        return True
    if fetch.get("launch_closed") is False:
        return False
    reported = fetch.get("results_reported")
    received = fetch.get("results_received")
    if isinstance(reported, int) and not isinstance(reported, bool):
        actual = received if isinstance(received, int) and not isinstance(received, bool) else 0
        if actual < reported:
            return False
    return True


def run_records(
    run: dict[str, Any],
    analyses: dict[str, ClusterAnalysis],
    flagged: set[str],
    run_name: str,
    known_refs: dict[str, str] | None = None,
    confirmed: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Записи истории по завершённому разбору (кластеры без данных пропускаются).

    ``known_refs`` — подтверждённые ссылки на записи базы знаний (file_id → id, см.
    ``known_issues``): отвергнутая после разбора запись не должна считать повторы. Без
    него — ссылка из разбора как есть. ``confirmed`` — подтверждённые инженером выводы:
    их категория имеет приоритет над категорией разбора модели.
    """
    records: list[dict[str, Any]] = []
    confirmed_map = confirmed or {}
    for entry in run["clusters"]:
        if entry.get("auto") or not entry.get("signature"):
            continue
        file_id = entry["file_id"]
        analysis = analyses.get(file_id)
        trusted = analysis is not None and file_id not in flagged
        sure = confirmed_map.get(file_id)
        sure_cat = sure.get("category") if sure is not None else None
        category = (
            sure_cat if isinstance(sure_cat, str) and sure_cat in _VALID_CATEGORIES
            else analysis.category if trusted and analysis else None
        )
        records.append({
            "date": str(run.get("created_at", ""))[:10],
            "created_at": run.get("created_at"),
            "launch_id": run["launch_id"],
            "launch_name": run.get("launch_name"),
            "project_id": run.get("project_id"),
            "project_module": str(run.get("project_module") or ""),
            "run": run_name,
            "file_id": file_id,
            "signature": entry["signature"],
            "module": entry["module"],
            "label": str(entry["label"])[:MAX_CAUSE_CHARS],
            "category": category,
            "cause": " ".join(analysis.cause_reason.split())[:MAX_CAUSE_CHARS]
            if trusted and analysis else None,
            "members": entry["member_count"],
            "kb_entry": (
                known_refs.get(file_id) if known_refs is not None
                else analysis.kb_ref if trusted and analysis else None
            ),
        })
    return records


def green_run_records(run: dict[str, Any], run_name: str) -> list[dict[str, Any]]:
    """Лёгкая запись истории для зелёного прогона (0 активных падений при полной выгрузке).

    Нужна, чтобы сравнение следующего прогона не перескакивало через зелёный прогон
    к старым падениям и не смешивало разные проекты TestOps. Неполная выгрузка
    (незакрытый прогон или недополученные результаты) зелёной не записывается.
    """
    if run.get("clusters") or not is_fetch_complete(run):
        return []
    return [{
        "date": str(run.get("created_at", ""))[:10],
        "created_at": run.get("created_at"),
        "launch_id": run["launch_id"],
        "launch_name": run.get("launch_name"),
        "project_id": run.get("project_id"),
        "run": run_name,
        "file_id": GREEN_FILE_ID,
        "module": str(run.get("project_module") or ""),
        "green": True,
        "signature": None,
        "kb_entry": None,
        "members": 0,
    }]


def _record_sort_key(records: list[dict[str, Any]], max_index: int) -> tuple[str, str, int]:
    """Ключ хронологии одного разбора: дата, точное время создания (если есть), порядок в файле."""
    dates = [str(r.get("date") or "") for r in records]
    created = [str(r.get("created_at") or "") for r in records]
    return (max(dates, default=""), max(created, default=""), max_index)


def _latest_runs_by_launch(
    history: list[dict[str, Any]],
) -> dict[int, tuple[tuple[str, str, int], list[dict[str, Any]]]]:
    """Для каждого ``launch_id`` оставить последние версии строк его последнего разбора (``run``)."""
    by_launch_run: dict[tuple[int, str], tuple[int, dict[str, dict[str, Any]]]] = {}
    for index, record in enumerate(history):
        raw_lid = record.get("launch_id")
        if not isinstance(raw_lid, int) or isinstance(raw_lid, bool):
            continue
        run_key = str(record.get("run") or f"launch-{raw_lid}")
        fid_key = str(record.get("file_id") or f"idx-{index}")
        pair = (raw_lid, run_key)
        if pair not in by_launch_run:
            by_launch_run[pair] = (index, {fid_key: record})
        else:
            _, items_by_fid = by_launch_run[pair]
            items_by_fid[fid_key] = record
            by_launch_run[pair] = (index, items_by_fid)

    latest: dict[int, tuple[tuple[str, str, int], list[dict[str, Any]]]] = {}
    for (lid, _run_key), (max_index, items_by_fid) in by_launch_run.items():
        items = list(items_by_fid.values())
        key = _record_sort_key(items, max_index)
        existing = latest.get(lid)
        if existing is None or key > existing[0]:
            latest[lid] = (key, items)
    return latest


def _record_matches_module(
    rec: dict[str, Any],
    *,
    current_modules: set[str] | None,
    project_module: str | None,
    allow_project_module_fallback: bool,
) -> bool:
    """Подходит ли не-зелёная строка базового прогона текущему модулю.

    Единый предикат для выбора базового прогона и отбора его строк ``scoped_baseline``.
    Запасной путь по ``project_module`` срабатывает только для зелёного текущего прогона
    и только для прошлых строк с неразрешённым ``module == ""`` (не перехватывает чужой модуль).
    """
    if current_modules is None:
        return True
    rec_mod = str(rec.get("module") or "")
    if rec_mod in current_modules:
        return True
    return bool(
        allow_project_module_fallback
        and not rec_mod
        and project_module
        and str(rec.get("project_module") or "") == project_module
    )


def _launch_matches_scope(
    records: list[dict[str, Any]],
    *,
    project_id: int | None,
    project_module: str | None,
    current_modules: set[str] | None,
    allow_project_module_fallback: bool = False,
) -> bool:
    """Подходит ли прошлый прогон в качестве базы сравнения по проекту и модулю."""
    rec_project = next((r.get("project_id") for r in records if r.get("project_id") is not None), None)
    if not _same_project(rec_project, project_id):
        return False
    is_green = all(bool(r.get("green")) for r in records)
    if is_green:
        green_mod = str(records[0].get("module") or "")
        if current_modules is None:
            return not green_mod or not project_module or green_mod == project_module
        if green_mod:
            if green_mod in current_modules:
                return True
            if project_module and green_mod == project_module:
                return True
            return False
        if project_id is not None and rec_project is not None:
            return True
        return "" in current_modules
    non_green = [r for r in records if not r.get("green")]
    return any(
        _record_matches_module(
            r,
            current_modules=current_modules,
            project_module=project_module,
            allow_project_module_fallback=allow_project_module_fallback,
        )
        for r in non_green
    )


def baseline_project_mismatch(
    history: list[dict[str, Any]],
    compare_launch_id: int,
    project_id: int | None,
) -> int | None:
    """Если ``compare_launch_id`` есть в истории, но относится к другому ``project_id`` — вернуть его."""
    latest_by_launch = _latest_runs_by_launch(history)
    entry = latest_by_launch.get(compare_launch_id)
    if entry is None:
        return None
    rec_project = next(
        (r.get("project_id") for r in entry[1] if r.get("project_id") is not None), None
    )
    if not _same_project(rec_project, project_id) and isinstance(rec_project, int):
        return rec_project
    return None


def _sanitize_resolved_label(raw: Any, file_id: str) -> str:
    """Короткая безопасная подпись ушедшей проблемы: без секретов и переводов строк."""
    text = str(raw or "")
    one_line = " ".join(text.split())[:MAX_CAUSE_CHARS]
    if not one_line:
        return f"проблема #{file_id}" if file_id else "без описания"
    if secret_lines(text) or secret_lines(one_line):
        return REDACTED_LABEL
    return one_line


def _sanitize_kb_entry(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    return None if secret_lines(text) else text


def _entry_confirmed_kb_ids(
    entry: Mapping[str, Any],
    known_refs: Mapping[str, str] | None,
) -> set[str]:
    """Подтверждённые записи базы знаний для кластера (``known_refs`` или ``origin == 'exact'``)."""
    file_id = str(entry.get("file_id") or "")
    if known_refs is not None:
        ref = known_refs.get(file_id)
        return {ref} if ref else set()
    return {
        str(match["id"])
        for match in (entry.get("kb") or [])
        if isinstance(match, Mapping) and match.get("id") and match.get("origin") == "exact"
    }


def launch_delta(
    history: list[dict[str, Any]],
    *,
    launch_id: int,
    clusters: list[dict[str, Any]],
    project_id: int | None = None,
    project_module: str | None = None,
    compare_launch_id: int | None = None,
    known_refs: Mapping[str, str] | None = None,
    complete_fetch: bool = True,
) -> dict[str, Any] | None:
    """Сравнить текущий прогон с базовым прогоном из ``history.jsonl``.

    Базовый прогон — явный ``compare_launch_id`` (``--compare``) либо последний более ранний
    разобранный прогон того же проекта TestOps (когда известен) и модуля. Если базовый
    прогон не найден (первый разбор или ``--compare`` отсутствует в истории), возвращает
    ``None``. При неполной выгрузке зелёного прогона (``complete_fetch=False`` и пустые
    ``clusters``) также возвращает ``None``, чтобы не объявлять прошлые падения ушедшими.

    Прошлые тексты ``cause`` модели сюда не попадают: только объективные факты и счётчики
    (новые, повторяющиеся, выросшие по числу тестов и ушедшие проблемы).
    """
    if not complete_fetch and not clusters:
        return None
    latest_by_launch = _latest_runs_by_launch(history)
    if not latest_by_launch:
        return None

    current_modules: set[str] | None
    if clusters:
        current_modules = {str(entry.get("module") or "") for entry in clusters}
    elif project_module:
        current_modules = {project_module}
    else:
        current_modules = None

    allow_project_module_fallback = not clusters and bool(project_module)

    baseline_id: int | None = None
    baseline_records: list[dict[str, Any]] | None = None

    if compare_launch_id is not None:
        if compare_launch_id == launch_id or compare_launch_id not in latest_by_launch:
            return None
        candidate_records = latest_by_launch[compare_launch_id][1]
        rec_project = next(
            (r.get("project_id") for r in candidate_records if r.get("project_id") is not None),
            None,
        )
        if not _same_project(rec_project, project_id):
            return None
        baseline_id = compare_launch_id
        baseline_records = candidate_records
    else:
        best_key: tuple[str, str, int] | None = None
        for lid, (key, recs) in latest_by_launch.items():
            if lid == launch_id:
                continue
            if not _launch_matches_scope(
                recs,
                project_id=project_id,
                project_module=project_module,
                current_modules=current_modules,
                allow_project_module_fallback=allow_project_module_fallback,
            ):
                continue
            if best_key is None or key > best_key:
                best_key = key
                baseline_id = lid
                baseline_records = recs

    if baseline_id is None or not baseline_records:
        return None

    baseline_green = all(bool(r.get("green")) for r in baseline_records)
    baseline_date = max((str(r.get("date") or "") for r in baseline_records), default="")
    baseline_name = next(
        (r.get("launch_name") for r in baseline_records if r.get("launch_name")), None
    )

    non_green = [r for r in baseline_records if not r.get("green")]
    if baseline_green:
        scoped_baseline: list[dict[str, Any]] = []
    else:
        scoped_baseline = [
            r for r in non_green
            if _record_matches_module(
                r,
                current_modules=current_modules,
                project_module=project_module,
                allow_project_module_fallback=allow_project_module_fallback,
            )
        ]

    cluster_deltas: dict[str, dict[str, Any]] = {}
    matched_baseline: set[int] = set()
    new_count = 0
    recurring_count = 0
    grown_count = 0

    for entry in clusters:
        file_id = str(entry["file_id"])
        cur_members = int(entry.get("member_count") or 0)
        entry_module = str(entry.get("module") or "")
        sig = entry.get("signature")
        kb_ids = _entry_confirmed_kb_ids(entry, known_refs)

        if baseline_green:
            cluster_deltas[file_id] = {"status": "new", "members": cur_members}
            new_count += 1
            continue

        sig_matches: list[tuple[int, dict[str, Any]]] = []
        kb_matches: list[tuple[int, dict[str, Any]]] = []
        for idx, rec in enumerate(scoped_baseline):
            if str(rec.get("module") or "") != entry_module:
                continue
            if sig and rec.get("signature") == sig:
                sig_matches.append((idx, rec))
            elif rec.get("kb_entry") and rec.get("kb_entry") in kb_ids:
                kb_matches.append((idx, rec))

        matched = [*sig_matches, *kb_matches]
        if matched:
            for idx, _ in matched:
                matched_baseline.add(idx)
            baseline_members: dict[str, int] = {}
            for idx, rec in matched:
                raw_m = rec.get("members")
                if isinstance(raw_m, int) and not isinstance(raw_m, bool) and raw_m > 0:
                    row_key = str(rec.get("file_id") or f"idx-{idx}")
                    baseline_members[row_key] = raw_m
            prev_members = sum(baseline_members.values()) if baseline_members else None
            grown = prev_members is not None and cur_members > prev_members
            rec_info = recurrence(
                history,
                launch_id=launch_id,
                signature=sig,
                kb_ids=kb_ids,
                module=entry_module,
                project_id=project_id,
            )
            launches = int(rec_info["launches"]) if rec_info else 1
            first_date = (
                rec_info.get("first_date") if rec_info and rec_info.get("first_date")
                else baseline_date
            )
            cluster_deltas[file_id] = {
                "status": "recurring",
                "launches": launches,
                "first_date": first_date,
                "prev_members": prev_members,
                "baseline_members": baseline_members,
                "members": cur_members,
                "grown": grown,
            }
            recurring_count += 1
            if grown:
                grown_count += 1
        elif entry.get("auto") or (not sig and not kb_ids):
            # Кластер без данных/сигнатуры в историю не пишется — не помечаем его ложно «новой».
            continue
        else:
            cluster_deltas[file_id] = {"status": "new", "members": cur_members}
            new_count += 1

    resolved: list[dict[str, Any]] = []
    if complete_fetch:
        for idx, rec in enumerate(scoped_baseline):
            if idx in matched_baseline:
                continue
            raw_members = rec.get("members")
            members = (
                int(raw_members)
                if isinstance(raw_members, int) and not isinstance(raw_members, bool) and raw_members > 0
                else 0
            )
            raw_cat = rec.get("category")
            category = raw_cat if isinstance(raw_cat, str) and raw_cat in _VALID_CATEGORIES else None
            fid = str(rec.get("file_id") or "")
            resolved.append({
                "file_id": fid,
                "label": _sanitize_resolved_label(rec.get("label"), fid),
                "members": members,
                "category": category,
                "kb_entry": _sanitize_kb_entry(rec.get("kb_entry")),
            })
        resolved.sort(key=lambda item: (-int(item["members"]), str(item["file_id"])))

    return {
        "baseline_launch_id": baseline_id,
        "baseline_date": baseline_date,
        "baseline_launch_name": baseline_name,
        "baseline_green": baseline_green,
        "explicit": compare_launch_id is not None,
        "clusters": cluster_deltas,
        "counts": {
            "new": new_count,
            "recurring": recurring_count,
            "grown": grown_count,
            "resolved": len(resolved),
        },
        "resolved": resolved,
    }


def append_changed_run(reports_dir: Path, records: list[dict[str, Any]]) -> None:
    """Дописать только отсутствующие или изменённые строки завершённого разбора."""
    latest = {(record["run"], record["file_id"]): record for record in load_history(reports_dir)}
    changed: list[dict[str, Any]] = []
    for record in records:
        key = (record["run"], record["file_id"])
        if latest.get(key) != record:
            changed.append(record)
            latest[key] = record
    append_run(reports_dir, changed)


def append_run(reports_dir: Path, records: list[dict[str, Any]]) -> None:
    """Дописать записи одного разбора одним вызовом записи."""
    if not records:
        return
    path = reports_dir / HISTORY_FILE
    lines = "".join(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in records)
    # Оборванная прошлая запись без перевода строки иначе склеилась бы со следующей.
    if path.is_file() and path.stat().st_size:
        with path.open("rb") as stream:
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                lines = "\n" + lines
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(lines)


def render_recurrence(info: dict[str, Any], *, has_exact_kb: bool) -> list[str]:
    """Раздел «Прошлые разборы» для задания кластера."""
    launches = int(info["launches"])
    where = "другом прогоне" if launches % 10 == 1 and launches % 100 != 11 else "других прогонах"
    lines = [
        "--- Прошлые разборы этой ошибки ---",
        f"Встречалась в {launches} {where}, впервые разобрана {format_date(info['first_date'])}.",
    ]
    if has_exact_kb:
        lines.append("Подтверждённая причина — в базе знаний проекта выше.")
    return lines


def format_date(value: Any) -> str:
    """``2026-09-28`` → ``28.09.2026``."""
    text = str(value or "")
    parts = text[:10].split("-")
    return ".".join(reversed(parts)) if len(parts) == 3 else text


def format_short_date(value: Any) -> str:
    """``2026-09-28`` → ``28.09`` (пусто, если даты нет)."""
    text = str(value or "").strip()
    if not text:
        return ""
    parts = text[:10].split("-")
    return f"{parts[2]}.{parts[1]}" if len(parts) == 3 and parts[1] and parts[2] else text
