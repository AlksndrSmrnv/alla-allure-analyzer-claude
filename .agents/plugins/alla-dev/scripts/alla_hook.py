#!/usr/bin/env python3
"""Antigravity lifecycle hooks for the Alla repository."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any

EXTENSION_MANIFEST = "qwen-extension.json"
RULES_DIR = ".claude/rules"
PRE_COMMIT_SCRIPT = ".claude/hooks/pre_commit_check.sh"
MYPY_BASELINE_FILE = ".claude/hooks/mypy_baseline"
DOCS_TESTS = (
    "tests/test_skill_docs.py",
    "tests/test_skill_prompts.py",
)

READ_TOOLS = frozenset({
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
})
EDIT_TOOLS = frozenset({
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
})
FILE_ARG_KEYS = ("Path", "TargetFile", "AbsolutePath", "file_path", "path")
CMD_ARG_KEYS = ("CommandLine", "command")

STATE_PREFIX = "alla-agy-hook-"
STATE_TTL_SECONDS = 24 * 60 * 60
REGEX_SPECIAL_CHARS = set("\\^$+?.()|{}[]")
SKIP_INJECTION_MARKERS = (
    "qwen-executor-review",
    "Не читай `CLAUDE.md`, `AGENTS.md`, `.claude/`",
)


def _is_repo_root(path: Path) -> bool:
    return (path / EXTENSION_MANIFEST).is_file() or (path / RULES_DIR).is_dir()


def _find_repo_root(payload: dict[str, Any]) -> Path:
    workspace_paths = payload.get("workspacePaths")
    if isinstance(workspace_paths, list):
        for entry in workspace_paths:
            if isinstance(entry, str) and entry:
                candidate = Path(entry).expanduser().resolve()
                if _is_repo_root(candidate):
                    return candidate

    cwd_raw = payload.get("cwd")
    if isinstance(cwd_raw, str) and cwd_raw:
        cwd_path = Path(cwd_raw).expanduser().resolve()
        for candidate in (cwd_path, *cwd_path.parents):
            if _is_repo_root(candidate):
                return candidate

    script_path = Path(__file__).resolve()
    for candidate in script_path.parents:
        if _is_repo_root(candidate) or (candidate / ".git").exists():
            return candidate
    return Path.cwd().resolve()


def _is_within(root: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _relative_posix(root: Path, raw_path: str, cwd: Path) -> str | None:
    path_obj = Path(raw_path).expanduser()
    if not path_obj.is_absolute():
        path_obj = cwd / path_obj
    try:
        rel = path_obj.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return PurePosixPath(rel.as_posix()).as_posix()


def _extract_file_path(args: dict[str, Any]) -> str | None:
    for key in FILE_ARG_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_command(args: dict[str, Any]) -> str | None:
    for key in CMD_ARG_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _is_holdout_path(raw_path: str) -> bool:
    normalized = raw_path.replace("\\", "/").rstrip("/")
    return normalized == "corpus_holdout.py" or normalized.endswith("/corpus_holdout.py")


def _is_eval_baseline_path(raw_path: str) -> bool:
    normalized = raw_path.replace("\\", "/").rstrip("/")
    return normalized == "tests/eval/baseline.json" or normalized.endswith("/tests/eval/baseline.json")


def _is_env_path(raw_path: str) -> bool:
    name = PurePosixPath(raw_path.replace("\\", "/")).name
    return name == ".env" or name.startswith(".env.")


def _strip_quoted(command: str) -> str:
    result: list[str] = []
    quote: str | None = None
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if quote is not None:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = None
                result.append("X")
            index += 1
            continue
        if char in ('"', "'", "`"):
            quote = char
            index += 1
            continue
        result.append(char)
        index += 1
    return "".join(result)


def _is_git_commit(command: str) -> bool:
    plain = _strip_quoted(command)
    if re.search(r"(^|\s)(--no-verify|-n|--dry-run)(\s|$)", plain):
        return False
    return bool(re.search(r"(^|[;&|(]|\s)git(\s+-C\s+\S+)?\s+commit(\s|$)", plain))


def _is_git_push(command: str) -> bool:
    plain = _strip_quoted(command)
    return bool(re.search(r"(^|[;&|(]|\s)git(\s+-C\s+\S+)?\s+push(\s|$)", plain))


def _strip_git_commit_messages(command: str) -> str:
    return re.sub(
        r"""(\s(?:-m|--message)(?:=|\s+))(?:"(?:\\.|[^"])*"|'[^']*')""",
        r"\1X",
        command,
    )


def _holdout_shell_decision(command: str) -> tuple[str, str] | None:
    inspected = _strip_git_commit_messages(command)
    if re.search(r"(^|[^\w.-])corpus_holdout\.py([^\w.-]|$)", inspected):
        plain = _strip_quoted(inspected)
        shell_write = r"(>>?|(?<!\w)tee\b|sed\s+-i|perl\s+-i|(?<!\w)(?:rm|mv|cp)\b)"
        py_write = r"(open\([^)]*['\"][wax+]|write_text\(|write_bytes\()"
        if re.search(shell_write, plain) or re.search(py_write, inspected):
            return ("deny", "Holdout нельзя править: это проверочный корпус.")
        return (
            "ask",
            "Holdout: обращение к corpus_holdout.py требует записи в "
            "tests/eval/holdout_journal.md.",
        )

    if re.search(r"run_eval\.py\b", inspected) and re.search(
        r"--set(?:=|\s+)(?:holdout|all)\b", inspected
    ):
        return (
            "ask",
            "Holdout: запуск run_eval.py с --set holdout|all считается просмотром и "
            "требует записи в tests/eval/holdout_journal.md.",
        )

    if (
        re.search(r"tests/eval/baseline\.json\b", inspected)
        and re.search(r"\bholdout\b", inspected)
    ):
        return (
            "ask",
            "Holdout: просмотр раздела holdout в tests/eval/baseline.json требует записи в "
            "tests/eval/holdout_journal.md.",
        )

    return None


def _run_pre_commit(root: Path, command: str, cwd: Path) -> str | None:
    script = root / PRE_COMMIT_SCRIPT
    if script.is_file() and shutil.which("jq"):
        env = dict(os.environ)
        env["CLAUDE_PROJECT_DIR"] = str(root)
        payload = json.dumps({"tool_input": {"command": command}, "cwd": str(cwd)})
        try:
            proc = subprocess.run(
                ["sh", str(script)],
                input=payload,
                text=True,
                capture_output=True,
                cwd=str(root),
                env=env,
                timeout=290,
            )
        except subprocess.TimeoutExpired:
            return "Проверки перед коммитом превысили таймаут (290 с)."
        if proc.returncode != 0:
            return f"Проверки перед коммитом не прошли:\n{_tail(proc.stderr or proc.stdout, 40)}"
        return None

    venv_bin = root / ".venv" / "bin"
    python_bin = venv_bin / "python"
    if not python_bin.is_file():
        return None

    ruff_bin = venv_bin / "ruff"
    if ruff_bin.is_file():
        try:
            proc = subprocess.run(
                [
                    str(ruff_bin),
                    "check",
                    "--quiet",
                    "--output-format",
                    "concise",
                    "scripts",
                    "extensions",
                    "tests",
                ],
                text=True,
                capture_output=True,
                cwd=str(root),
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            return "ruff перед коммитом превысил таймаут."
        if proc.returncode != 0:
            return f"ruff нашёл ошибки, коммит остановлен:\n{_tail(proc.stderr or proc.stdout, 40)}"

    mypy_bin = venv_bin / "mypy"
    if mypy_bin.is_file():
        baseline = 0
        baseline_path = root / MYPY_BASELINE_FILE
        if baseline_path.is_file():
            try:
                baseline = int(baseline_path.read_text(encoding="utf-8").strip() or "0")
            except (OSError, ValueError):
                baseline = 0
        try:
            proc = subprocess.run(
                [str(mypy_bin), "scripts", "extensions"],
                text=True,
                capture_output=True,
                cwd=str(root),
                timeout=90,
            )
        except subprocess.TimeoutExpired:
            return "mypy перед коммитом превысил таймаут."
        combined = f"{proc.stdout}\n{proc.stderr}"
        error_lines = [line for line in combined.splitlines() if ": error:" in line]
        if len(error_lines) > baseline:
            tail_errors = "\n".join(error_lines[-30:])
            return (
                f"mypy: {len(error_lines)} ошибок при базовой линии {baseline}, "
                f"коммит остановлен:\n{tail_errors}"
            )
    return None


def _tail(text: str, lines: int = 40) -> str:
    stripped = text.strip()
    if not stripped:
        return ""
    return "\n".join(stripped.splitlines()[-lines:])


def _handle_pre_tool_use(payload: dict[str, Any], root: Path) -> None:
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args")
    if not isinstance(args, dict):
        args = {}

    if tool_name in READ_TOOLS:
        raw_path = _extract_file_path(args)
        if raw_path and _is_holdout_path(raw_path):
            print(
                json.dumps(
                    {
                        "decision": "ask",
                        "reason": (
                            "Holdout: просмотр требует записи в "
                            "tests/eval/holdout_journal.md."
                        ),
                    },
                    ensure_ascii=False,
                )
            )
            return
        if raw_path and _is_eval_baseline_path(raw_path):
            print(
                json.dumps(
                    {
                        "decision": "ask",
                        "reason": (
                            "Holdout: tests/eval/baseline.json содержит раздел holdout. "
                            "Для dev используй run_eval.py --details; просмотр holdout "
                            "требует записи в tests/eval/holdout_journal.md."
                        ),
                    },
                    ensure_ascii=False,
                )
            )
        return

    if tool_name in EDIT_TOOLS:
        raw_path = _extract_file_path(args)
        if not raw_path:
            return
        if _is_holdout_path(raw_path):
            print(
                json.dumps(
                    {
                        "decision": "deny",
                        "reason": "Holdout нельзя править: это проверочный корпус.",
                    },
                    ensure_ascii=False,
                )
            )
            return
        if _is_env_path(raw_path):
            print(
                json.dumps(
                    {
                        "decision": "deny",
                        "reason": "Файлы .env нельзя редактировать автоматически.",
                    },
                    ensure_ascii=False,
                )
            )
        return

    if tool_name == "run_command":
        command = _extract_command(args)
        if not command:
            return
        cwd_raw = payload.get("cwd")
        cwd_str = str(cwd_raw) if isinstance(cwd_raw, str) and cwd_raw else str(root)
        cwd_path = Path(cwd_str).expanduser().resolve()
        workspace_matches = False
        workspace_paths = payload.get("workspacePaths")
        if isinstance(workspace_paths, list):
            for entry in workspace_paths:
                if isinstance(entry, str) and _is_within(root, Path(entry).expanduser()):
                    workspace_matches = True
                    break
        if not (_is_within(root, cwd_path) or workspace_matches):
            return

        holdout_action = _holdout_shell_decision(command)
        if holdout_action is not None:
            decision, reason = holdout_action
            print(
                json.dumps(
                    {"decision": decision, "reason": reason},
                    ensure_ascii=False,
                )
            )
            return

        if _is_git_commit(command):
            error = _run_pre_commit(root, command, cwd_path)
            if error:
                print(
                    json.dumps(
                        {"decision": "deny", "reason": error},
                        ensure_ascii=False,
                    )
                )
                return

        if _is_git_push(command):
            print(
                json.dumps(
                    {
                        "decision": "ask",
                        "reason": "Подтверди git push в удалённый репозиторий.",
                    },
                    ensure_ascii=False,
                )
            )
            return


def _state_file(payload: dict[str, Any]) -> Path | None:
    conv_id = payload.get("conversationId")
    if not isinstance(conv_id, str) or not conv_id.strip():
        return None
    safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", conv_id.strip())
    return Path(tempfile.gettempdir()) / f"{STATE_PREFIX}{safe_id}.json"


def _cleanup_stale_states(current: Path) -> None:
    cutoff = time.time() - STATE_TTL_SECONDS
    tmp_dir = current.parent
    try:
        for entry in tmp_dir.glob(f"{STATE_PREFIX}*.json"):
            if entry == current:
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _load_state(path: Path) -> dict[str, list[str]]:
    default: dict[str, list[str]] = {
        "touched_files": [],
        "edited_files": [],
        "injected_rules": [],
    }
    if not path.is_file():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    if not isinstance(raw, dict):
        return default
    for key in default:
        val = raw.get(key)
        if isinstance(val, list):
            default[key] = [str(item) for item in val if isinstance(item, str)]
    return default


def _save_state(path: Path, state: dict[str, list[str]]) -> None:
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _append_unique(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def _handle_post_tool_use(payload: dict[str, Any], root: Path) -> None:
    if payload.get("error"):
        return
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return
    tool_name = str(tool_call.get("name") or "")
    if tool_name not in READ_TOOLS and tool_name not in EDIT_TOOLS:
        return
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return
    raw_path = _extract_file_path(args)
    if not raw_path:
        return
    cwd_raw = payload.get("cwd")
    cwd_path = Path(cwd_raw).expanduser().resolve() if isinstance(cwd_raw, str) and cwd_raw else root
    rel_path = _relative_posix(root, raw_path, cwd_path)
    if not rel_path:
        return
    state_path = _state_file(payload)
    if state_path is None:
        return

    _cleanup_stale_states(state_path)
    state = _load_state(state_path)
    _append_unique(state["touched_files"], rel_path)
    if tool_name in EDIT_TOOLS:
        _append_unique(state["edited_files"], rel_path)
    _save_state(state_path, state)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    normalized = pattern.replace("\\", "/")
    expr: list[str] = ["^"]
    index = 0
    length = len(normalized)
    while index < length:
        char = normalized[index]
        if char == "*":
            if index + 1 < length and normalized[index + 1] == "*":
                if index + 2 < length and normalized[index + 2] == "/":
                    expr.append("(?:.*/)?")
                    index += 3
                    continue
                expr.append(".*")
                index += 2
                continue
            expr.append("[^/]*")
            index += 1
            continue
        if char == "?":
            expr.append("[^/]")
            index += 1
            continue
        if char in REGEX_SPECIAL_CHARS:
            expr.append(f"\\{char}")
            index += 1
            continue
        expr.append(char)
        index += 1
    expr.append("$")
    return re.compile("".join(expr))


def _parse_rule(text: str) -> tuple[str, list[str]] | None:
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    header = text[3:end]
    body = re.sub(r"^\s*\n", "", text[end + 4 :]).strip()
    paths: list[str] = []
    in_paths = False

    for raw_line in header.splitlines():
        line = raw_line.rstrip()
        if re.match(r"^paths\s*:", line):
            in_paths = True
            inline = line.split(":", 1)[1].strip()
            if inline and inline != "[]":
                cleaned = re.sub(r"^\[|\]$", "", inline)
                for part in cleaned.split(","):
                    value = part.strip().strip("\"'")
                    if value:
                        paths.append(value)
            continue
        if not in_paths:
            continue
        item = re.match(r"^\s*-\s*(.+?)\s*$", line)
        if item:
            value = item.group(1).strip("\"'")
            if value:
                paths.append(value)
            continue
        if re.match(r"^\S", line):
            in_paths = False

    return body, paths


def _load_rules(root: Path) -> list[tuple[str, str, str, list[re.Pattern[str]]]]:
    rules_dir = root / RULES_DIR
    if not rules_dir.is_dir():
        return []
    loaded: list[tuple[str, str, str, list[re.Pattern[str]]]] = []
    for path in sorted(rules_dir.glob("*.md")):
        try:
            parsed = _parse_rule(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if parsed is None:
            continue
        body, patterns = parsed
        if not patterns:
            continue
        loaded.append((
            f"{RULES_DIR}/{path.name}",
            path.stem,
            body,
            [_glob_to_regex(pat) for pat in patterns],
        ))
    return loaded


def _is_clean_reviewer_session(payload: dict[str, Any]) -> bool:
    transcript_raw = payload.get("transcriptPath")
    if not isinstance(transcript_raw, str) or not transcript_raw.strip():
        return False
    transcript_path = Path(transcript_raw).expanduser()
    if not transcript_path.is_file():
        return False
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as handle:
            head = handle.read(12 * 1024)
    except OSError:
        return False
    return any(marker in head for marker in SKIP_INJECTION_MARKERS)


def _should_check_docs(rel_path: str) -> bool:
    if rel_path == "skills/launch/SKILL.md":
        return True
    if rel_path.startswith("skills/launch/references/"):
        return True
    if rel_path.startswith("commands/alla/") or rel_path.startswith("agents/"):
        return True
    if rel_path in DOCS_TESTS:
        return True
    return rel_path.startswith("scripts/alla_skill_lib/") and rel_path.endswith(".py")


def _check_ruff(root: Path, rel_path: str) -> str | None:
    if not rel_path.endswith(".py"):
        return None
    target = root / rel_path
    if not target.is_file():
        return None
    ruff_bin = root / ".venv" / "bin" / "ruff"
    if not ruff_bin.is_file():
        return None
    proc = subprocess.run(
        [str(ruff_bin), "check", "--quiet", "--output-format", "concise", str(target)],
        text=True,
        capture_output=True,
        cwd=str(root),
        timeout=30,
    )
    if proc.returncode == 0:
        return None
    return f"ruff: {rel_path}\n{_tail(proc.stderr or proc.stdout, 40)}"


def _check_docs(root: Path) -> str | None:
    python_bin = root / ".venv" / "bin" / "python"
    if not python_bin.is_file():
        return None
    proc = subprocess.run(
        [str(python_bin), "-m", "pytest", "-q", "-x", *DOCS_TESTS],
        text=True,
        capture_output=True,
        cwd=str(root),
        timeout=90,
    )
    if proc.returncode == 0:
        return None
    return f"Справочники и задания разошлись с кодом:\n{_tail(proc.stderr or proc.stdout, 30)}"


def _handle_pre_invocation(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    state_path = _state_file(payload)
    if state_path is None or not state_path.is_file():
        return {}
    state = _load_state(state_path)
    touched = list(state["touched_files"])
    edited = list(state["edited_files"])
    if not touched and not edited:
        return {}

    state["touched_files"] = []
    state["edited_files"] = []
    _save_state(state_path, state)

    inject_steps: list[dict[str, Any]] = []

    if touched and not _is_clean_reviewer_session(payload):
        rules = _load_rules(root)
        injected = set(state["injected_rules"])
        for rel_path in touched:
            for rule_file, rule_name, rule_body, matchers in rules:
                if rule_name in injected:
                    continue
                if any(matcher.match(rel_path) for matcher in matchers):
                    message = (
                        f"## Правило проекта: {rule_name}\n\n"
                        f"Источник: `{rule_file}`. Следуй ему при работе с этим файлом.\n\n"
                        f"{rule_body}"
                    )
                    inject_steps.append({"systemMessage": {"systemMessage": message}})
                    injected.add(rule_name)
                    state["injected_rules"].append(rule_name)
        _save_state(state_path, state)

    diagnostics: list[str] = []
    for rel_path in edited:
        ruff_err = _check_ruff(root, rel_path)
        if ruff_err:
            diagnostics.append(ruff_err)
    if any(_should_check_docs(rel_path) for rel_path in edited):
        docs_err = _check_docs(root)
        if docs_err:
            diagnostics.append(docs_err)

    if diagnostics:
        text = "[alla-dev]\n\n" + "\n\n".join(diagnostics)
        inject_steps.append({"systemMessage": {"systemMessage": text}})

    if inject_steps:
        return {"injectSteps": inject_steps}
    return {}


def main() -> int:
    event = ""
    try:
        raw = sys.stdin.read()
        payload: dict[str, Any] = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}

        event = str(payload.get("hookEventName") or "")
        root = _find_repo_root(payload)

        if event == "PreToolUse":
            _handle_pre_tool_use(payload, root)
            return 0
        if event == "PostToolUse":
            _handle_post_tool_use(payload, root)
            print("{}")
            return 0
        if event == "PreInvocation":
            response = _handle_pre_invocation(payload, root)
            print(json.dumps(response, ensure_ascii=False))
            return 0

        print("{}")
        return 0
    except Exception:
        # Never block the agent loop on an unexpected hook error.
        if event != "PreToolUse":
            print("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
