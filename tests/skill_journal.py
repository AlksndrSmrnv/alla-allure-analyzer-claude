"""Построитель журналов сеанса Qwen Code (формат 0.25) для тестов проверки разбора.

Записи повторяют настоящие журналы стенда: ``user`` (``provenance: real_user``),
``assistant`` с ``functionCall``/текстом/``usageMetadata``, ``tool_result`` с
``functionResponse`` и ``toolCallResult``, ``system``/``ui_telemetry`` и
``system``/``chat_compression`` (сжатие истории, Qwen Code 0.26). У shell результат
в ``response.output`` обёрнут строками ``Command:``/``Directory:``/``Output:``, чистый вывод
— в ``resultDisplay.output``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SKILL = f"python3 {Path(__file__).resolve().parents[1] / 'scripts' / 'alla_skill.py'}"
START = datetime(2026, 10, 10, 9, 0, tzinfo=timezone.utc)


@dataclass
class Clock:
    """Общие часы журналов одного теста: записи субагента ложатся между записями сеанса."""

    now: datetime = START

    def tick(self) -> str:
        self.now += timedelta(seconds=1)
        return self.now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class Journal:
    session: str
    project: Path
    clock: Clock = field(default_factory=Clock)
    records: list[dict[str, Any]] = field(default_factory=list)
    calls: int = 0

    def _stamp(self) -> str:
        return self.clock.tick()

    def _record(self, kind: str, **extra: Any) -> dict[str, Any]:
        record = {"sessionId": self.session, "timestamp": self._stamp(), "type": kind,
                  "cwd": str(self.project), "version": "0.25.0", **extra}
        self.records.append(record)
        return record

    def user(self, text: str) -> None:
        self._record("user", provenance="real_user",
                     message={"role": "user", "parts": [{"text": text}]})

    def text(self, text: str, *, thought: bool = False, tokens: int = 100) -> None:
        part: dict[str, Any] = {"text": text}
        if thought:
            part["thought"] = True
        self._record("assistant", model="qwen/qwen3.8-flash", provenance="assistant_output",
                     message={"role": "model", "parts": [part]},
                     usageMetadata={"promptTokenCount": tokens, "candidatesTokenCount": 10,
                                    "thoughtsTokenCount": 5, "totalTokenCount": tokens + 15,
                                    "cachedContentTokenCount": tokens // 2})

    def call(self, name: str, args: dict[str, Any], output: str, *, error: bool = False,
             tokens: int = 100, pending: bool = False) -> None:
        """Вызов и его результат; ``pending`` — вызов ещё идёт, результата в журнале нет."""
        self.calls += 1
        call_id = f"call_{self.session[:4]}_{self.calls}"
        self._record("assistant", model="qwen/qwen3.8-flash", provenance="assistant_output",
                     message={"role": "model",
                              "parts": [{"functionCall": {"id": call_id, "name": name, "args": args}}]},
                     usageMetadata={"promptTokenCount": tokens, "candidatesTokenCount": 10,
                                    "thoughtsTokenCount": 0, "totalTokenCount": tokens + 10,
                                    "cachedContentTokenCount": 0})
        if pending:
            return
        if name == "run_shell_command":
            wrapped = (f"Command: {args.get('command', '')}\nDirectory: (root)\nOutput: {output}\n"
                       f"Error: (none)\nExit Code: {1 if error else 0}\nSignal: (none)")
            response = {"error" if error else "output": wrapped}
            display: Any = {"type": "shell_result", "version": 1, "exitCode": 1 if error else 0,
                            "output": output}
        else:
            response = {"error" if error else "output": output}
            display = ""
        self._record("tool_result", provenance="tool_result",
                     message={"role": "user", "parts": [
                         {"functionResponse": {"id": call_id, "name": name, "response": response}}]},
                     toolCallResult={"callId": call_id, "status": "error" if error else "success",
                                     "resultDisplay": display})

    def skill(self, command: str, output: str, **kwargs: Any) -> None:
        self.call("run_shell_command", {"command": f"{SKILL} {command}"}, output, **kwargs)

    def exec_call(
        self,
        source: str,
        output: str,
        *,
        nested_results: list[tuple[str, str, bool] | tuple[int, str, str, bool]] | None = None,
        error: bool = False,
        tokens: int = 100,
        pending: bool = False,
    ) -> None:
        """Вызов инструмента Code Mode ``exec`` (Qwen Code ≥ 0.29) и его результат(ы)."""
        self.calls += 1
        call_id = f"call_{self.session[:4]}_{self.calls}"
        self._record(
            "assistant",
            model="qwen/qwen3.8-flash",
            provenance="assistant_output",
            message={
                "role": "model",
                "parts": [{"functionCall": {"id": call_id, "name": "exec", "args": {"source": source}}}],
            },
            usageMetadata={
                "promptTokenCount": tokens,
                "candidatesTokenCount": 10,
                "thoughtsTokenCount": 0,
                "totalTokenCount": tokens + 10,
                "cachedContentTokenCount": 0,
            },
        )
        if pending:
            return
        for idx, item in enumerate(nested_results or [], start=1):
            if len(item) == 4:
                seq, tool_name, tool_out, tool_err = item
            else:
                seq = idx
                tool_name, tool_out, tool_err = item
            nested_id = f"{call_id}:code:{seq}"
            if tool_name == "run_shell_command":
                wrapped = shell_output_029(tool_out, error=tool_err, code_mode=True)
                resp: dict[str, Any] = {"error" if tool_err else "output": wrapped}
                disp: Any = {
                    "type": "shell_result",
                    "version": 1,
                    "exitCode": 1 if tool_err else 0,
                    "output": tool_out,
                }
            else:
                resp = {"error" if tool_err else "output": tool_out}
                disp = ""
            self._record(
                "tool_result",
                subtype="code_mode_tool_result",
                provenance="tool_result",
                message={
                    "role": "user",
                    "parts": [{"functionResponse": {"id": nested_id, "name": tool_name, "response": resp}}],
                },
                toolCallResult={
                    "callId": nested_id,
                    "status": "error" if tool_err else "success",
                    "resultDisplay": disp,
                },
            )
        response = {"error" if error else "output": output}
        self._record(
            "tool_result",
            provenance="tool_result",
            message={
                "role": "user",
                "parts": [{"functionResponse": {"id": call_id, "name": "exec", "response": response}}],
            },
            toolCallResult={
                "callId": call_id,
                "status": "error" if error else "success",
                "resultDisplay": output,
            },
        )

    def exec_skill(self, command: str, output: str, *, wrap_shell: bool = True, **kwargs: Any) -> None:
        full_cmd = f"{SKILL} {command}"
        source = f"const res = await tools.run_shell_command({{ command: {json.dumps(full_cmd)} }});\ntext(res.output);"
        rendered = shell_output_029(output, error=bool(kwargs.get("error")), code_mode=True) if wrap_shell else output
        self.exec_call(source, rendered, **kwargs)

    def api_error(self) -> None:
        self._record("system", subtype="ui_telemetry", provenance="system",
                     systemPayload={"uiEvent": {"event.name": "qwen-code.api_error",
                                                "error_message": "Request timeout after 45s."}})

    def compression(self, before: int, after: int) -> None:
        self._record("system", subtype="chat_compression", provenance="system",
                     systemPayload={"info": {"originalTokenCount": before, "newTokenCount": after},
                                    "compressedHistory": [{"role": "user",
                                                           "parts": [{"text": "пересказ"}]}]})

    def write(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in self.records),
                        encoding="utf-8")
        return path


def shell_output_029(output: str, *, error: bool = False, code_mode: bool = True, command: str = "") -> str:
    """Формат ``llmContent`` ShellTool в Qwen Code 0.29+."""
    lines: list[str] = []
    if not code_mode:
        lines.append(f"Command: {command}")
    lines += [
        "Directory: (root)",
        f"Output (stdout and stderr combined): {output or '(empty)'}",
        f"Execution Error: {'Command failed' if error else '(none)'}",
        f"Exit Code: {1 if error else 0}",
        "Signal: (none)",
        "Process Group PGID: 12345",
    ]
    return "\n".join(lines)


def qwen_dirs(tmp: Path, project: Path) -> Path:
    """Папка проекта в ``QWEN_HOME/projects`` (как вычисляет Qwen)."""
    from alla_skill_lib.session_log import sanitize_cwd

    return tmp / "qwen-home" / "projects" / sanitize_cwd(str(project))


def save_main(journal: Journal, project_dir: Path) -> Path:
    return journal.write(project_dir / "chats" / f"{journal.session}.jsonl")


def save_subagent(journal: Journal, project_dir: Path, parent: str, agent_id: str) -> Path:
    folder = project_dir / "subagents" / parent
    (folder / f"agent-{agent_id}.meta.json").parent.mkdir(parents=True, exist_ok=True)
    (folder / f"agent-{agent_id}.meta.json").write_text(
        json.dumps({"agentId": agent_id, "parentSessionId": parent, "agentType": "alla-batch"}),
        encoding="utf-8")
    return journal.write(folder / f"agent-{agent_id}.jsonl")
