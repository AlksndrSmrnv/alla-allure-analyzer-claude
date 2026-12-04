"""Разбор вызовов Code Mode Qwen Code (инструмент ``exec``) и обёртки вывода shell.

В Qwen Code ≥ 0.29 с настройкой ``tools.codeModeOnly`` модель вызывает обычные инструменты
(``run_shell_command``, ``read_file``, ``write_file``, ``glob``, ``grep_search`` и т. д.) не
напрямую, а из изолированного JavaScript через инструмент ``exec`` (``args.source``):
``await tools.run_shell_command({ command: "..." })``. В журнал сеанса при этом попадает
вызов ``exec`` (а в ACP / режиме целей дополнительно — вложенные записи ``tool_result`` с
``subtype: "code_mode_tool_result"`` и ``callId: "<parent>:code:<N>"``, без отдельного
``functionCall``).

Модуль распаковывает вызовы ``tools.<имя>(args)`` из ``source`` в обычные ``ToolCall``,
сопоставляет им вложенные или общие результаты ``exec`` и снимает обёртку вывода shell
(форматы Qwen Code 0.25–0.28 и 0.29+). Благодаря этому окно разбора, правила исполнителя
(``session_rules``), проверка ``review`` и стенд ``qwen_stand`` одинаково работают в обоих
режимах.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from alla_skill_lib.session_rules import (
    DYNAMIC_ARG,
    READ_TOOLS,
    SHELL_TOOL,
    WRITE_TOOLS,
    ToolCall,
)

EXEC_TOOL = "exec"
CODE_MODE_RESULT_SUBTYPE = "code_mode_tool_result"

_PATH_KEYS = frozenset({"file_path", "absolute_path", "path", "dir_path", "notebook_path"})
_READ_LIST_KEYS = frozenset({"paths", "include"})

_UNKNOWN = object()
_MAX_LOOP_ITEMS = 200
# Соответствует ToolNamesMigration в Qwen Code.
_CANONICAL_TOOLS = {
    "search_file_content": "grep_search",
    "replace": "edit",
    "task": "agent",
}
_REGEX_PREV_KEYWORDS = frozenset({
    "return", "typeof", "void", "delete", "in", "of", "instanceof",
    "new", "await", "throw", "case", "yield", "else", "do",
})
_TWO_CHAR_OPS = frozenset({
    "=>", "?.", "==", "!=", "<=", ">=", "&&", "||", "??", "++", "--", "+=", "-=",
})
_THREE_CHAR_OPS = frozenset({"...", "===", "!=="})

# Обёртка ShellTool в журнале Qwen Code:
# - 0.25–0.28: Command: ... / Directory: ... / Output: <вывод> / Error: ... / Exit Code: ...
# - 0.29+ (direct и code_mode): [Command: ...] / Directory: ... /
#   Output (stdout and stderr combined): <вывод> / Execution Error: ... / Exit Code: ...
# Подвал привязан к концу блока (\Z или пара Error+Exit Code / Exit Code+Signal), чтобы
# строка «Exit Code: 137» внутри вывода теста не обрезала результат раньше времени.
_SHELL_OUTPUT_DIRECT_RE = re.compile(
    r"^Output(?: \(stdout and stderr combined\))?: ?(.*?)"
    r"(?:\n(?:Execution )?Error: [^\n]*(?:\nExit Code: [^\n]*)?(?:\nSignal: [^\n]*)?"
    r"(?:\nProcess Group PGID: [^\n]*)?"
    r"|\nExit Code: [^\n]*(?:\nSignal: [^\n]*)?(?:\nProcess Group PGID: [^\n]*)?)?\Z",
    re.DOTALL | re.MULTILINE,
)


def canonical_tool_name(name: str) -> str:
    return _CANONICAL_TOOLS.get(name, name)


# --- снятие обёртки вывода shell ----------------------------------------------------------


def _collect_json_records(parsed: Any, records: list[NestedResult]) -> None:
    if isinstance(parsed, dict) and isinstance(parsed.get("output"), str) and (
        {"callId", "name", "status"} & parsed.keys()
    ):
        name = canonical_tool_name(str(parsed.get("name") or ""))
        records.append((
            code_mode_sequence(str(parsed.get("callId") or "")),
            name,
            parsed["output"],
            parsed.get("status") == "error",
        ))
        return
    if isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("output"), str) and ({"callId", "name", "status"} & item.keys()):
                _collect_json_records(item, records)
            elif item.get("status") == "fulfilled" and isinstance(item.get("value"), dict):
                val = item["value"]
                if isinstance(val.get("output"), str):
                    _collect_json_records(val, records)


def _extract_json_records(text: str) -> list[NestedResult] | None:
    """Извлечь структурированные ``CodeModeToolResult`` из ``text(r)`` / ``text(r1); text(r2)``."""
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return None
    decoder = json.JSONDecoder()
    records: list[NestedResult] = []
    pos = 0
    length = len(stripped)
    while pos < length:
        while pos < length and stripped[pos].isspace():
            pos += 1
        if pos >= length:
            break
        try:
            parsed, end = decoder.raw_decode(stripped, pos)
        except ValueError:
            return None
        _collect_json_records(parsed, records)
        pos = end
    return records or None


def _extract_json_outputs(text: str) -> list[str] | None:
    """Если JS передал объект(ы) ``CodeModeToolResult`` в ``text(r)`` (включая несколько
    отдельных ``text(r1); text(r2)`` через перевод строки) вместо ``text(r.output)``."""
    records = _extract_json_records(text)
    return [item[2] for item in records] if records else None


def _clean_shell_body(header_prefix: str, body: str) -> str:
    if body == "(empty)" and "stdout and stderr combined" in header_prefix:
        return ""
    return body


def unwrap_shell_output(text: str) -> str | None:
    """Снять обёртку ``Command:/Directory:/Output:...`` с прямого ответа ``run_shell_command``."""
    match = _SHELL_OUTPUT_DIRECT_RE.search(text)
    if match is None:
        return None
    return _clean_shell_body(match.group(0), match.group(1))


def unwrap_shell_outputs(text: str) -> list[str]:
    """Извлечь все обёрнутые выводы ``run_shell_command`` из текста результата ``exec``."""
    chunks = _extract_json_outputs(text) or [text]
    blocks: list[str] = []
    for chunk in chunks:
        # Требуем явный маркер обёртки Qwen (``Directory:`` или ``(stdout and stderr combined)``
        # или пару ``Error:/Exit Code:``), чтобы не ломать произвольный текст со строкой ``Output:``.
        pos = 0
        while True:
            match = _match_shell_block(chunk, pos)
            if match is None:
                break
            prefix, body, end = match
            blocks.append(_clean_shell_body(prefix, body))
            pos = end
    return blocks


def _match_shell_block(text: str, pos: int) -> tuple[str, str, int] | None:
    header_re = re.compile(
        r"(?:^Directory: [^\n]*\n)?^Output(?: \(stdout and stderr combined\))?: ?",
        re.MULTILINE,
    )
    footer_re = re.compile(
        r"\n(?:Execution )?Error: [^\n]*\nExit Code: [^\n]*"
        r"(?:\nSignal: [^\n]*)?(?:\nProcess Group PGID: [^\n]*)?"
        r"|\nExit Code: [^\n]*\nSignal: [^\n]*(?:\nProcess Group PGID: [^\n]*)?"
        r"|\nExit Code: [^\n]*\Z",
    )
    search_at = pos
    while True:
        hdr = header_re.search(text, search_at)
        if hdr is None:
            return None
        prefix = hdr.group(0)
        has_strong_header = (
            prefix.startswith("Directory: ") or "stdout and stderr combined" in prefix
        )
        ftr = footer_re.search(text, hdr.end())
        if ftr is not None:
            return prefix, text[hdr.end():ftr.start()], ftr.end()
        if has_strong_header:
            return prefix, text[hdr.end():], len(text)
        search_at = hdr.end()


def _unwrap_json_fallback(text: str) -> str:
    extracted = _extract_json_outputs(text)
    return "\n".join(extracted) if extracted else text


# --- лексер JavaScript --------------------------------------------------------------------


@dataclass(frozen=True)
class _Tok:
    kind: str  # ident | str | num | regex | op | tpl_head | tpl_mid | tpl_tail
    value: str
    line: int = field(default=1, compare=False)


def _decode_js_escapes(raw: str) -> str:
    out: list[str] = []
    i = 0
    length = len(raw)
    simple = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
    while i < length:
        ch = raw[i]
        if ch != "\\" or i + 1 >= length:
            out.append(ch)
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt == "\n":
            i += 2
        elif nxt == "\r":
            i += 3 if i + 2 < length and raw[i + 2] == "\n" else 2
        elif nxt in simple:
            out.append(simple[nxt])
            i += 2
        elif nxt == "x" and i + 3 < length:
            try:
                out.append(chr(int(raw[i + 2:i + 4], 16)))
                i += 4
            except ValueError:
                out.append(nxt)
                i += 2
        elif nxt == "u" and i + 2 < length and raw[i + 2] == "{":
            end = raw.find("}", i + 3)
            if end != -1:
                try:
                    out.append(chr(int(raw[i + 3:end], 16)))
                    i = end + 1
                    continue
                except ValueError:
                    pass
            out.append(nxt)
            i += 2
        elif nxt == "u" and i + 5 < length:
            try:
                out.append(chr(int(raw[i + 2:i + 6], 16)))
                i += 6
            except ValueError:
                out.append(nxt)
                i += 2
        else:
            out.append(nxt)
            i += 2
    return "".join(out)


def _allows_regex(prev: _Tok | None) -> bool:
    if prev is None:
        return True
    if prev.kind in {"tpl_head", "tpl_mid"}:
        return True
    if prev.kind == "ident":
        return prev.value in _REGEX_PREV_KEYWORDS
    if prev.kind == "op":
        return prev.value not in {")", "]", "}", "++", "--"}
    return False


def _scan_template(source: str, start: int, continuing: bool, line: int) -> tuple[_Tok, int, bool, int]:
    """Прочитать сегмент шаблонного литерала с позиции ``start``.

    Возвращает ``(токен, следующая_позиция, открыта_ли_подстановка_${, новая_строка)``.
    """
    i = start
    length = len(source)
    buf: list[str] = []
    cur_line = line
    while i < length:
        ch = source[i]
        if ch == "\\" and i + 1 < length:
            buf.append(ch)
            buf.append(source[i + 1])
            if source[i + 1] == "\n":
                cur_line += 1
            i += 2
            continue
        if ch == "`":
            text = _decode_js_escapes("".join(buf))
            return _Tok("tpl_tail" if continuing else "str", text, line), i + 1, False, cur_line
        if ch == "$" and i + 1 < length and source[i + 1] == "{":
            text = _decode_js_escapes("".join(buf))
            return _Tok("tpl_mid" if continuing else "tpl_head", text, line), i + 2, True, cur_line
        if ch == "\n":
            cur_line += 1
        buf.append(ch)
        i += 1
    text = _decode_js_escapes("".join(buf))
    return _Tok("tpl_tail" if continuing else "str", text, line), i, False, cur_line


def _tokenize_js(source: str) -> list[_Tok]:
    tokens: list[_Tok] = []
    i = 0
    line = 1
    length = len(source)
    tpl_braces: list[int] = []

    while i < length:
        ch = source[i]
        if ch.isspace():
            if ch == "\n":
                line += 1
            i += 1
            continue
        if ch == "/" and i + 1 < length and source[i + 1] == "/":
            nl = source.find("\n", i + 2)
            if nl == -1:
                i = length
            else:
                line += 1
                i = nl + 1
            continue
        if ch == "/" and i + 1 < length and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            chunk = source[i + 2:] if end == -1 else source[i + 2:end]
            line += chunk.count("\n")
            i = length if end == -1 else end + 2
            continue
        if ch == "/" and _allows_regex(tokens[-1] if tokens else None):
            j = i + 1
            in_class = False
            while j < length:
                c = source[j]
                if c == "\\" and j + 1 < length:
                    j += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    j += 1
                    while j < length and source[j].isalpha():
                        j += 1
                    break
                elif c in "\r\n":
                    break
                j += 1
            tokens.append(_Tok("regex", source[i:j], line))
            i = j
            continue
        if ch in "'\"":
            quote = ch
            tok_line = line
            j = i + 1
            while j < length:
                c = source[j]
                if c == "\\" and j + 1 < length:
                    if source[j + 1] == "\n":
                        line += 1
                    j += 2
                    continue
                if c == quote:
                    break
                if c == "\n":
                    line += 1
                j += 1
            tokens.append(_Tok("str", _decode_js_escapes(source[i + 1:j]), tok_line))
            i = min(j + 1, length)
            continue
        if ch == "`":
            tok, i, opened, line = _scan_template(source, i + 1, continuing=False, line=line)
            tokens.append(tok)
            if opened:
                tpl_braces.append(0)
            continue
        if ch == "{" and tpl_braces:
            tpl_braces[-1] += 1
            tokens.append(_Tok("op", "{", line))
            i += 1
            continue
        if ch == "}" and tpl_braces:
            if tpl_braces[-1] == 0:
                tpl_braces.pop()
                tok, i, opened, line = _scan_template(source, i + 1, continuing=True, line=line)
                tokens.append(tok)
                if opened:
                    tpl_braces.append(0)
                continue
            tpl_braces[-1] -= 1
            tokens.append(_Tok("op", "}", line))
            i += 1
            continue
        if ch.isalpha() or ch in "_$":
            j = i + 1
            while j < length and (source[j].isalnum() or source[j] in "_$"):
                j += 1
            tokens.append(_Tok("ident", source[i:j], line))
            i = j
            continue
        if ch.isdigit():
            j = i + 1
            while j < length and (source[j].isalnum() or source[j] in "._"):
                j += 1
            tokens.append(_Tok("num", source[i:j], line))
            i = j
            continue
        if i + 3 <= length and source[i:i + 3] in _THREE_CHAR_OPS:
            tokens.append(_Tok("op", source[i:i + 3], line))
            i += 3
            continue
        if i + 2 <= length and source[i:i + 2] in _TWO_CHAR_OPS:
            tokens.append(_Tok("op", source[i:i + 2], line))
            i += 2
            continue
        tokens.append(_Tok("op", ch, line))
        i += 1
    return tokens


# --- разбор вызовов tools.<name>(args) ----------------------------------------------------


class _JsScanner:
    """Минимальный разборщик JS ``exec``: извлекает вызовы ``tools.<имя>(args)`` с учётом
    констант, шаблонных строк, конкатенации, ``join``, циклов ``for..of`` и ``map/forEach``."""

    def __init__(
        self,
        tokens: list[_Tok],
        env: dict[str, Any] | None = None,
        tools_aliases: set[str] | None = None,
        tool_fns: dict[str, str] | None = None,
        calls: list[tuple[str, dict[str, Any]]] | None = None,
    ) -> None:
        self.tokens = tokens
        self.pos = 0
        self.env: dict[str, Any] = dict(env) if env else {}
        self.tools_aliases: set[str] = set(tools_aliases) if tools_aliases else {"tools"}
        self.tool_fns: dict[str, str] = dict(tool_fns) if tool_fns else {}
        self.calls: list[tuple[str, dict[str, Any]]] = calls if calls is not None else []

    def _peek(self, offset: int = 0) -> _Tok | None:
        idx = self.pos + offset
        return self.tokens[idx] if 0 <= idx < len(self.tokens) else None

    def _next(self) -> _Tok:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def _at(self, kind: str, value: str | None = None, offset: int = 0) -> bool:
        tok = self._peek(offset)
        return tok is not None and tok.kind == kind and (value is None or tok.value == value)

    def _match(self, kind: str, value: str | None = None) -> _Tok | None:
        if self._at(kind, value):
            return self._next()
        return None

    def _skip_balanced(self, open_op: str, close_op: str) -> list[_Tok]:
        """Считать токены внутри сбалансированной пары (``open_op`` уже или ещё на ``pos``)."""
        if self._at("op", open_op):
            self._next()
        start = self.pos
        depth = 1
        while self.pos < len(self.tokens) and depth > 0:
            tok = self._next()
            if tok.kind == "op" and tok.value == open_op:
                depth += 1
            elif tok.kind == "op" and tok.value == close_op:
                depth -= 1
        end = self.pos - 1 if depth == 0 else self.pos
        return self.tokens[start:end]

    def scan_block(self) -> None:
        while self.pos < len(self.tokens):
            tok = self._peek()
            assert tok is not None
            if tok.kind == "op" and tok.value == ";":
                self._next()
                continue
            if tok.kind == "ident" and tok.value in {"const", "let", "var"}:
                self._parse_var_decl()
                continue
            if tok.kind == "ident" and tok.value == "for":
                if self._try_parse_for_of():
                    continue
            if tok.kind == "ident" and tok.value == "if":
                if self._try_parse_if():
                    continue
            if tok.kind == "op" and tok.value in {"{", "}"}:
                self._next()
                continue
            start = self.pos
            self._parse_expr()
            if self.pos == start:
                self._next()

    def _parse_var_decl(self) -> None:
        self._next()  # const / let / var
        while self.pos < len(self.tokens):
            if self._at("op", "{"):
                self._parse_destructure_decl()
            elif self._at("op", "["):
                self._skip_balanced("[", "]")
                if self._match("op", "="):
                    self._parse_expr()
            elif self._at("ident"):
                name = self._next().value
                if self._match("op", "="):
                    self._bind_ident(name)
            else:
                break
            if not self._match("op", ","):
                break

    def _parse_destructure_decl(self) -> None:
        # const { run_shell_command, read_file: rf } = tools
        inside = self._skip_balanced("{", "}")
        if not self._match("op", "="):
            return
        rhs_tok = self._peek()
        if (
            rhs_tok is not None
            and rhs_tok.kind == "ident"
            and rhs_tok.value in self.tools_aliases
            and not self._at("op", ".", 1)
            and not self._at("op", "[", 1)
        ):
            self._next()
            i = 0
            while i < len(inside):
                if inside[i].kind == "ident":
                    orig = inside[i].value
                    alias = orig
                    if i + 2 < len(inside) and inside[i + 1] == _Tok("op", ":") and inside[i + 2].kind == "ident":
                        alias = inside[i + 2].value
                        i += 3
                    else:
                        i += 1
                    self.tool_fns[alias] = canonical_tool_name(orig)
                else:
                    i += 1
            return
        self._parse_expr()

    def _bind_ident(self, name: str) -> None:
        # Прямой псевдоним tools или функции tools.<имя> / tools["<имя>"] без вызова.
        tok = self._peek()
        if tok is not None and tok.kind == "ident" and tok.value in self.tools_aliases:
            nxt = self._peek(1)
            if nxt is None or not (nxt.kind == "op" and nxt.value in {".", "?.", "[", "+"}):
                self._next()
                self.tools_aliases.add(name)
                return
            if nxt.kind == "op" and nxt.value in {".", "?."} and self._at("ident", offset=2) and not self._at("op", "(", 3):
                self._next()
                self._next()
                prop = self._next().value
                self.tool_fns[name] = canonical_tool_name(prop)
                return
            if nxt.kind == "op" and nxt.value == "[":
                saved = self.pos
                self._next()
                self._next()
                key = self._parse_expr()
                if self._match("op", "]") and isinstance(key, str) and not self._at("op", "("):
                    self.tool_fns[name] = canonical_tool_name(key)
                    return
                self.pos = saved
        value = self._parse_expr()
        if value is not _UNKNOWN:
            self.env[name] = value
        else:
            self.env.pop(name, None)

    def _try_parse_for_of(self) -> bool:
        saved = self.pos
        self._next()  # for
        if not self._match("op", "("):
            self.pos = saved
            return False
        if self._at("ident") and self._peek().value in {"const", "let", "var"}:  # type: ignore[union-attr]
            self._next()
        if not self._at("ident"):
            self.pos = saved
            return False
        var_name = self._next().value
        if not self._match("ident", "of"):
            self.pos = saved
            return False
        iterable = self._parse_expr()
        if not self._match("op", ")"):
            self.pos = saved
            return False
        if self._at("op", "{"):
            body = self._skip_balanced("{", "}")
        else:
            body_start = self.pos
            prev_line = self.tokens[self.pos].line if self.pos < len(self.tokens) else 0
            while self.pos < len(self.tokens) and not self._at("op", ";"):
                cur = self.tokens[self.pos]
                if (
                    self.pos > body_start
                    and cur.line > prev_line
                    and not (cur.kind == "op" and cur.value in {".", "?.", "+", "?", ":", "&&", "||", "??"})
                ):
                    break
                if self._at("op", "("):
                    self._skip_balanced("(", ")")
                elif self._at("op", "["):
                    self._skip_balanced("[", "]")
                elif self._at("op", "{"):
                    self._skip_balanced("{", "}")
                else:
                    self._next()
                if self.pos > body_start:
                    prev_line = self.tokens[self.pos - 1].line
            body = self.tokens[body_start:self.pos]
        if isinstance(iterable, list) and len(iterable) == 0:
            return True
        if isinstance(iterable, list) and 1 <= len(iterable) <= _MAX_LOOP_ITEMS:
            loop_env = dict(self.env)
            for item in iterable:
                sub = _JsScanner(
                    body,
                    env={**loop_env, var_name: item},
                    tools_aliases=self.tools_aliases,
                    tool_fns=self.tool_fns,
                    calls=self.calls,
                )
                sub.scan_block()
                # Переносим изменения внешних переменных (кроме переменной цикла) в следующую
                # итерацию и после цикла, чтобы мутации вроде ``cmd += part`` не терялись.
                for key in list(loop_env):
                    if key == var_name:
                        continue
                    if key in sub.env:
                        loop_env[key] = sub.env[key]
                    else:
                        loop_env.pop(key, None)
            self.env = loop_env
        else:
            snapshot = {k: _clone_container(v) for k, v in self.env.items() if k != var_name}
            sub = _JsScanner(
                body,
                env=snapshot,
                tools_aliases=self.tools_aliases,
                tool_fns=self.tool_fns,
                calls=self.calls,
            )
            sub.scan_block()
            # Число итераций неизвестно: любую внешнюю переменную, изменённую телом цикла,
            # сбрасываем, чтобы после цикла не осталось устаревшее «чистое» значение.
            for key in list(self.env):
                if key == var_name:
                    continue
                if key not in sub.env or sub.env[key] != self.env[key]:
                    self.env.pop(key, None)
        return True

    def _read_stmt_tokens(self) -> list[_Tok]:
        if self._at("op", "{"):
            return self._skip_balanced("{", "}")
        body_start = self.pos
        prev_line = self.tokens[self.pos].line if self.pos < len(self.tokens) else 0
        while self.pos < len(self.tokens) and not self._at("op", ";"):
            cur = self.tokens[self.pos]
            if (
                self.pos > body_start
                and cur.line > prev_line
                and not (cur.kind == "op" and cur.value in {".", "?.", "+", "?", ":", "&&", "||", "??"})
            ):
                break
            if self._at("op", "("):
                self._skip_balanced("(", ")")
            elif self._at("op", "["):
                self._skip_balanced("[", "]")
            elif self._at("op", "{"):
                self._skip_balanced("{", "}")
            else:
                self._next()
            if self.pos > body_start:
                prev_line = self.tokens[self.pos - 1].line
        tokens = self.tokens[body_start:self.pos]
        self._match("op", ";")
        return tokens

    def _try_parse_if(self) -> bool:
        saved = self.pos
        self._next()  # if
        if not self._match("op", "("):
            self.pos = saved
            return False
        cond = self._parse_expr()
        if not self._match("op", ")"):
            self.pos = saved
            return False
        then_body = self._read_stmt_tokens()
        else_body = self._read_stmt_tokens() if self._match("ident", "else") else []
        known_truth = _static_truthiness(cond)
        if known_truth is True:
            sub = _JsScanner(then_body, env=self.env, tools_aliases=self.tools_aliases,
                             tool_fns=self.tool_fns, calls=self.calls)
            sub.scan_block()
            for key in list(self.env):
                if key in sub.env:
                    self.env[key] = sub.env[key]
                else:
                    self.env.pop(key, None)
        elif known_truth is False:
            if else_body:
                sub = _JsScanner(else_body, env=self.env, tools_aliases=self.tools_aliases,
                                 tool_fns=self.tool_fns, calls=self.calls)
                sub.scan_block()
                for key in list(self.env):
                    if key in sub.env:
                        self.env[key] = sub.env[key]
                    else:
                        self.env.pop(key, None)
        else:
            orig = {k: _clone_container(v) for k, v in self.env.items()}
            then_sub = _JsScanner(then_body, env={k: _clone_container(v) for k, v in orig.items()},
                                  tools_aliases=self.tools_aliases, tool_fns=self.tool_fns, calls=self.calls)
            then_sub.scan_block()
            else_sub = _JsScanner(else_body, env={k: _clone_container(v) for k, v in orig.items()},
                                  tools_aliases=self.tools_aliases, tool_fns=self.tool_fns, calls=self.calls)
            if else_body:
                else_sub.scan_block()
            for key in list(self.env):
                if then_sub.env.get(key, _UNKNOWN) != orig.get(key, _UNKNOWN) or (
                    else_body and else_sub.env.get(key, _UNKNOWN) != orig.get(key, _UNKNOWN)
                ):
                    self.env.pop(key, None)
        return True

    def _parse_expr(self) -> Any:
        # Простое присваивание x = expr и составное x += expr / x -= expr
        if self._at("ident") and self._at("op", "=", 1):
            name = self._next().value
            self._next()
            self._bind_ident(name)
            return self.env.get(name, _UNKNOWN)
        if self._at("ident") and (self._at("op", "+=", 1) or self._at("op", "-=", 1)):
            name = self._next().value
            op = self._next().value
            rhs = self._parse_expr()
            if op == "+=" and name in self.env:
                added = _js_add(self.env[name], rhs)
                if added is not _UNKNOWN:
                    self.env[name] = added
                    return added
            self.env.pop(name, None)
            return _UNKNOWN
        val = self._parse_additive()
        while True:
            tok = self._peek()
            if tok is None:
                break
            if (tok.kind == "op" and tok.value in {
                "?", ":", "&&", "||", "??", "===", "!==", "==", "!=",
                "<", ">", "<=", ">=", "-", "*", "/", "%", "&", "|", "^", "+=", "-=",
            }) or (tok.kind == "ident" and tok.value in {"in", "instanceof"}):
                self._next()
                self._parse_additive()
                val = _UNKNOWN
            else:
                break
        return val

    def _parse_additive(self) -> Any:
        left = self._parse_unary()
        while self._at("op", "+"):
            self._next()
            right = self._parse_unary()
            left = _js_add(left, right)
        return left

    def _parse_unary(self) -> Any:
        ops: list[str] = []
        while (
            self._at("ident") and self._peek().value in {"await", "new", "return", "typeof", "void", "delete"}  # type: ignore[union-attr]
        ) or (
            self._at("op") and self._peek().value in {"!", "~", "-", "+", "++", "--"}  # type: ignore[union-attr]
        ):
            tok = self._next()
            if tok.kind == "op" and tok.value in {"++", "--"} and self._at("ident"):
                self.env.pop(self._peek().value, None)  # type: ignore[union-attr]
            if tok.value not in {"await", "return"}:
                ops.append(tok.value)
        val = self._parse_postfix()
        for op in reversed(ops):
            if op == "!":
                truth = _static_truthiness(val)
                val = (not truth) if truth is not None else _UNKNOWN
            else:
                val = _UNKNOWN
        return val

    def _parse_postfix(self) -> Any:
        val, ident = self._parse_primary()
        while self.pos < len(self.tokens):
            if self._at("op", ".") or self._at("op", "?."):
                self._next()
                if not self._at("ident"):
                    val, ident = _UNKNOWN, None
                    continue
                prop = self._next().value
                # tools.<prop>(...)
                if ident is not None and ident in self.tools_aliases and self._at("op", "("):
                    args = self._parse_call_args()
                    self._record_tool_call(prop, args)
                    val, ident = _UNKNOWN, None
                    continue
                # arr.join(sep)
                if prop == "join" and self._at("op", "("):
                    args = self._parse_call_args()
                    sep = args[0] if args and isinstance(args[0], str) else ","
                    if isinstance(val, list) and all(_is_scalar(item) for item in val):
                        val = sep.join(_js_str(item) for item in val)
                    else:
                        val = _UNKNOWN
                    ident = None
                    continue
                # Простые строковые методы без побочных эффектов: .trim()
                if prop == "trim" and self._at("op", "("):
                    self._parse_call_args()
                    val = val.strip() if isinstance(val, str) else _UNKNOWN
                    ident = None
                    continue
                # arr.map(x => ...) / arr.forEach(x => ...)
                if prop in {"map", "forEach"} and self._at("op", "("):
                    self._parse_array_callback(val)
                    val, ident = _UNKNOWN, None
                    continue
                # arr.push(...) и другие мутирующие методы массива обновляют/сбрасывают env
                if prop == "push" and self._at("op", "("):
                    args = self._parse_call_args()
                    if ident is not None and isinstance(self.env.get(ident), list):
                        self.env[ident].extend(args)
                    val, ident = _UNKNOWN, None
                    continue
                if prop in {"pop", "shift", "unshift", "splice", "reverse", "sort"} and self._at("op", "("):
                    self._parse_call_args()
                    if ident is not None:
                        self.env.pop(ident, None)
                    val, ident = _UNKNOWN, None
                    continue
                # Другие вызовы методов
                if self._at("op", "("):
                    self._parse_call_args()
                    val, ident = _UNKNOWN, None
                    continue
                if ident is not None and (self._at("op", "=") or self._at("op", "+=") or self._at("op", "-=")):
                    self._assign_member(ident, prop, self._next().value)
                    val, ident = _UNKNOWN, None
                    continue
                if isinstance(val, dict) and prop in val:
                    val = val[prop]
                else:
                    val = _UNKNOWN
                ident = None
                continue
            if self._at("op", "++") or self._at("op", "--"):
                self._next()
                if ident is not None:
                    self.env.pop(ident, None)
                val, ident = _UNKNOWN, None
                continue
            if self._at("op", "["):
                self._next()
                key = self._parse_expr()
                self._match("op", "]")
                if ident is not None and ident in self.tools_aliases and isinstance(key, str) and self._at("op", "("):
                    args = self._parse_call_args()
                    self._record_tool_call(key, args)
                    val, ident = _UNKNOWN, None
                    continue
                if ident is not None and (self._at("op", "=") or self._at("op", "+=") or self._at("op", "-=")):
                    self._assign_member(ident, key, self._next().value)
                    val, ident = _UNKNOWN, None
                    continue
                if isinstance(val, dict) and isinstance(key, str) and key in val:
                    val = val[key]
                elif isinstance(val, list) and isinstance(key, int) and 0 <= key < len(val):
                    val = val[key]
                else:
                    val = _UNKNOWN
                ident = None
                continue
            if self._at("op", "("):
                args = self._parse_call_args()
                if ident is not None and ident in self.tool_fns:
                    self._record_tool_call(self.tool_fns[ident], args)
                val, ident = _UNKNOWN, None
                continue
            break
        return val

    def _assign_member(self, target_ident: str, key: Any, op: str) -> None:
        """Обновить или сбросить свойство объекта/массива по ссылке (``a.prop = ...``)."""
        rhs = self._parse_expr()
        container = self.env.get(target_ident)
        if isinstance(container, dict) and isinstance(key, str):
            if op == "=":
                container[key] = rhs
            elif op == "+=":
                container[key] = _js_add(container.get(key, _UNKNOWN), rhs)
            else:
                container[key] = _UNKNOWN
        elif isinstance(container, list) and isinstance(key, int) and 0 <= key < len(container):
            if op == "=":
                container[key] = rhs
            elif op == "+=":
                container[key] = _js_add(container[key], rhs)
            else:
                container[key] = _UNKNOWN
        else:
            if container is not None:
                for alias in [k for k, v in self.env.items() if v is container]:
                    self.env.pop(alias, None)
            else:
                self.env.pop(target_ident, None)

    def _parse_array_callback(self, array_val: Any) -> None:
        inner = self._skip_balanced("(", ")")
        # Ищем стрелочную функцию: [async] (param) => ... или [async] param => ...
        idx = 0
        if idx < len(inner) and inner[idx] == _Tok("ident", "async"):
            idx += 1
        param: str | None = None
        if idx + 1 < len(inner) and inner[idx].kind == "ident" and inner[idx + 1] == _Tok("op", "=>"):
            param = inner[idx].value
            body = inner[idx + 2:]
        elif idx + 3 < len(inner) and inner[idx] == _Tok("op", "(") and inner[idx + 1].kind == "ident":
            # (param) => ... или (param, index) => ...
            close = next((k for k in range(idx + 2, len(inner)) if inner[k] == _Tok("op", ")")), -1)
            if close != -1 and close + 1 < len(inner) and inner[close + 1] == _Tok("op", "=>"):
                param = inner[idx + 1].value
                body = inner[close + 2:]
            else:
                body = inner
        else:
            body = inner
        if isinstance(array_val, list) and len(array_val) == 0:
            return
        if param and isinstance(array_val, list) and 1 <= len(array_val) <= _MAX_LOOP_ITEMS:
            loop_env = dict(self.env)
            for item in array_val:
                sub = _JsScanner(
                    body,
                    env={**loop_env, param: item},
                    tools_aliases=self.tools_aliases,
                    tool_fns=self.tool_fns,
                    calls=self.calls,
                )
                sub.scan_block()
                for key in list(loop_env):
                    if key == param:
                        continue
                    if key in sub.env:
                        loop_env[key] = sub.env[key]
                    else:
                        loop_env.pop(key, None)
            self.env = loop_env
        else:
            snapshot = {k: _clone_container(v) for k, v in self.env.items() if k != param}
            sub = _JsScanner(
                body,
                env=snapshot,
                tools_aliases=self.tools_aliases,
                tool_fns=self.tool_fns,
                calls=self.calls,
            )
            sub.scan_block()
            for key in list(self.env):
                if key == param:
                    continue
                if key not in sub.env or sub.env[key] != self.env[key]:
                    self.env.pop(key, None)

    def _parse_call_args(self) -> list[Any]:
        self._match("op", "(")
        args: list[Any] = []
        while self.pos < len(self.tokens) and not self._at("op", ")"):
            if self._at("op", "..."):
                self._next()
            args.append(self._parse_expr())
            if not self._match("op", ","):
                break
        self._match("op", ")")
        return args

    def _parse_primary(self) -> tuple[Any, str | None]:
        tok = self._peek()
        if tok is None:
            return _UNKNOWN, None
        if tok.kind == "str":
            self._next()
            return tok.value, None
        if tok.kind == "tpl_head":
            return self._parse_template(), None
        if tok.kind == "num":
            self._next()
            try:
                num: Any = float(tok.value) if "." in tok.value else int(tok.value, 0)
            except ValueError:
                num = _UNKNOWN
            return num, None
        if tok.kind == "regex":
            self._next()
            return _UNKNOWN, None
        if tok.kind == "ident":
            # Стрелочная функция ``x => expr`` вне ``map/forEach``
            if tok.value == "async" and (self._at("op", "(", 1) or self._at("ident", offset=1)):
                self._next()
                return self._parse_primary()
            if self._at("op", "=>", 1):
                self._next()
                self._next()
                return self._parse_arrow_body(), None
            self._next()
            if tok.value == "true":
                return True, None
            if tok.value == "false":
                return False, None
            if tok.value == "null":
                return None, None
            if tok.value == "undefined":
                return _UNKNOWN, None
            return self.env.get(tok.value, _UNKNOWN), tok.value
        if tok.kind == "op" and tok.value == "(":
            # Может быть ``(a, b) => ...`` или ``(expr)``
            saved = self.pos
            inner = self._skip_balanced("(", ")")
            if self._match("op", "=>"):
                return self._parse_arrow_body(), None
            self.pos = saved + 1
            val = self._parse_expr() if inner else _UNKNOWN
            while self.pos < len(self.tokens) and not self._at("op", ")"):
                if self._match("op", ","):
                    val = self._parse_expr()
                else:
                    self._next()
            self._match("op", ")")
            return val, None
        if tok.kind == "op" and tok.value == "[":
            return self._parse_array(), None
        if tok.kind == "op" and tok.value == "{":
            return self._parse_object(), None
        self._next()
        return _UNKNOWN, None

    def _parse_arrow_body(self) -> Any:
        if self._at("op", "{"):
            body = self._skip_balanced("{", "}")
            sub = _JsScanner(
                body,
                env=self.env,
                tools_aliases=self.tools_aliases,
                tool_fns=self.tool_fns,
                calls=self.calls,
            )
            sub.scan_block()
            return _UNKNOWN
        return self._parse_expr()

    def _parse_template(self) -> Any:
        head = self._next()
        parts: list[Any] = [head.value]
        while self.pos < len(self.tokens):
            parts.append(self._parse_expr())
            tok = self._peek()
            if tok is not None and tok.kind == "tpl_mid":
                parts.append(self._next().value)
                continue
            if tok is not None and tok.kind == "tpl_tail":
                parts.append(self._next().value)
                break
            break
        if all(_is_scalar(part) for part in parts):
            return "".join(_js_str(part) for part in parts)
        return _UNKNOWN

    def _parse_array(self) -> list[Any]:
        self._match("op", "[")
        items: list[Any] = []
        while self.pos < len(self.tokens) and not self._at("op", "]"):
            if self._match("op", "..."):
                spread = self._parse_expr()
                if isinstance(spread, list):
                    items.extend(spread)
                else:
                    items.append(_UNKNOWN)
            else:
                items.append(self._parse_expr())
            if not self._match("op", ","):
                break
        self._match("op", "]")
        return items

    def _parse_object(self) -> dict[str, Any]:
        self._match("op", "{")
        obj: dict[str, Any] = {}
        while self.pos < len(self.tokens) and not self._at("op", "}"):
            if self._match("op", "..."):
                spread = self._parse_expr()
                if isinstance(spread, dict):
                    obj.update(spread)
            else:
                tok = self._peek()
                if tok is None or (tok.kind == "op" and tok.value == "}"):
                    break
                if tok.kind in {"ident", "str", "num"}:
                    key = self._next().value
                    if self._match("op", ":"):
                        obj[key] = self._parse_expr()
                    else:
                        # JS shorthand: { command } -> { command: command }
                        obj[key] = self.env.get(key, _UNKNOWN)
                elif tok.kind == "op" and tok.value == "[":
                    self._next()
                    computed = self._parse_expr()
                    self._match("op", "]")
                    val = self._parse_expr() if self._match("op", ":") else _UNKNOWN
                    if isinstance(computed, str):
                        obj[computed] = val
                else:
                    self._next()
                    continue
            if not self._match("op", ","):
                break
        self._match("op", "}")
        return obj

    def _record_tool_call(self, raw_name: str, args: list[Any]) -> None:
        name = canonical_tool_name(raw_name)
        first = args[0] if args else None
        cleaned: dict[str, Any] = {}
        if isinstance(first, dict):
            for key, val in first.items():
                if val is not _UNKNOWN:
                    if name == "read_many_files" and key in _READ_LIST_KEYS and isinstance(val, list):
                        cleaned[key] = [DYNAMIC_ARG if item is _UNKNOWN else _strip_unknown(item) for item in val]
                    else:
                        cleaned[key] = _strip_unknown(val)
                elif name == SHELL_TOOL and key == "command":
                    # Не прятать динамическую команду shell от shell_only_skill_commands.
                    cleaned["command"] = DYNAMIC_ARG
                elif name in WRITE_TOOLS and key in _PATH_KEYS:
                    cleaned[key] = DYNAMIC_ARG
                elif name in READ_TOOLS and key in _PATH_KEYS:
                    cleaned[key] = DYNAMIC_ARG
                elif name == "read_many_files" and key in _READ_LIST_KEYS:
                    cleaned[key] = [DYNAMIC_ARG]
        elif first is not None:
            if name == SHELL_TOOL:
                cleaned["command"] = first if isinstance(first, str) else DYNAMIC_ARG
            elif name in WRITE_TOOLS or name in READ_TOOLS:
                cleaned["file_path"] = first if isinstance(first, str) else DYNAMIC_ARG
        self.calls.append((name, cleaned))


def _clone_container(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _clone_container(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_container(item) for item in value]
    return value


def _static_truthiness(value: Any) -> bool | None:
    if value is _UNKNOWN:
        return None
    if value is None or isinstance(value, (bool, int, float, str)):
        return bool(value)
    return None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _js_add(left: Any, right: Any) -> Any:
    """Сложение ``+`` в JS: строковая конкатенация, если хотя бы один операнд — строка,
    и числовое сложение для двух чисел."""
    if not (_is_scalar(left) and _is_scalar(right)):
        return _UNKNOWN
    if isinstance(left, str) or isinstance(right, str):
        return _js_str(left) + _js_str(right)
    if _is_number(left) and _is_number(right):
        return left + right
    return _UNKNOWN


def _is_scalar(value: Any) -> bool:
    return value is not _UNKNOWN and isinstance(value, (str, int, float, bool))


def _js_str(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _strip_unknown(value: Any) -> Any:
    if isinstance(value, list):
        return [_strip_unknown(item) for item in value if item is not _UNKNOWN]
    if isinstance(value, dict):
        return {k: _strip_unknown(v) for k, v in value.items() if v is not _UNKNOWN}
    return value


def extract_exec_calls(source: str) -> list[tuple[str, dict[str, Any]]]:
    """Извлечь вызовы ``tools.<имя>(args)`` из JS-кода инструмента ``exec``."""
    scanner = _JsScanner(_tokenize_js(source))
    scanner.scan_block()
    return scanner.calls


def unpack_exec_source(
    source: str, *, subagent: bool, timestamp: str = ""
) -> list[ToolCall]:
    """Построить список ``ToolCall`` по JS-коду ``exec``."""
    return [
        ToolCall(0, name, args, subagent=subagent, timestamp=timestamp)
        for name, args in extract_exec_calls(source)
    ]


_STATUS_LINE_RE = re.compile(r"^STATUS: (\w+)\s*$", re.MULTILINE)
_TB_LINE_RE = re.compile(r"^Traceback \(most recent call last\):", re.MULTILINE)


def _tail_after_shell_blocks(text: str, count: int) -> str:
    """Хвост вывода ``exec`` после первых ``count`` обёрнутых shell-блоков."""
    pos = 0
    for _ in range(count):
        match = _match_shell_block(text, pos)
        if match is None:
            break
        pos = match[2]
    return text[pos:].strip()


def _looks_like_shell_failure(text: str) -> bool:
    match = _STATUS_LINE_RE.search(text)
    if match is None:
        return True
    return match.group(1) == "error" or bool(_TB_LINE_RE.search(text))


NestedResult = tuple[int | None, str, str, bool]


def code_mode_sequence(call_id: str) -> int | None:
    """Порядковый номер запуска вложенного вызова из ``<parent>:code:<N>``."""
    if ":code:" not in call_id:
        return None
    tail = call_id.rsplit(":code:", 1)[1]
    return int(tail) if tail.isdigit() else None


def _synthetic_dynamic_args(tool_name: str) -> dict[str, Any]:
    if tool_name == SHELL_TOOL:
        return {"command": DYNAMIC_ARG}
    if tool_name == "read_many_files":
        return {"paths": [DYNAMIC_ARG]}
    if tool_name in READ_TOOLS or tool_name in WRITE_TOOLS:
        return {"file_path": DYNAMIC_ARG}
    return {}


def attach_exec_results(
    nested_calls: list[ToolCall],
    exec_output: str,
    *,
    exec_error: bool,
    nested_results: list[NestedResult] | None = None,
    subagent: bool = False,
    timestamp: str = "",
    completed: bool = True,
) -> list[ToolCall]:
    """Привязать результаты вложенных вызовов (или общий вывод ``exec``) к ``nested_calls``.

    Вложенные ``code_mode_tool_result`` сопоставляются в порядке запуска (``<parent>:code:<N>``),
    а не завершения, чтобы параллельные ``Promise.all`` не переставляли результаты.
    Возвращает дополнительные синтетические ``ToolCall`` (несопоставленные ``code_mode_tool_result``
    или ошибку самого ``exec``, произошедшую после успешных вложенных команд).
    """
    extra: list[ToolCall] = []
    # Если отдельных ``code_mode_tool_result`` нет, но JS вывел структурированные объекты
    # ``CodeModeToolResult`` (``text(r1); text(r2)``) с именами инструментов — используем их
    # тем же путём: так и смешанный exec (``task`` + ``run_shell_command``), и частичный вывод
    # получают точные имена и порядок запуска ``:code:N``.
    if not nested_results:
        json_records = _extract_json_records(exec_output)
        if json_records and all(rec[1] for rec in json_records):
            nested_results = [
                (
                    seq,
                    name,
                    (unwrap_shell_output(out) or out) if name == SHELL_TOOL else out,
                    is_err,
                )
                for seq, name, out, is_err in json_records
            ]
    if nested_results:
        # Сортируем по номеру диспетчеризации ``:code:<N>`` (записи без номера — после, в порядке
        # появления), чтобы параллельные вызовы сопоставлялись в порядке запуска, а не завершения.
        ordered = [
            item for _, item in sorted(
                enumerate(nested_results),
                key=lambda pair: (pair[1][0] is None, pair[1][0] or 0, pair[0]),
            )
        ]
        used: set[int] = set()
        any_error = False
        for _seq, r_name, r_text, r_err in ordered:
            canon = canonical_tool_name(r_name)
            any_error = any_error or r_err
            matched = next(
                (i for i, call in enumerate(nested_calls)
                 if i not in used and call.name == canon),
                None,
            )
            if matched is not None:
                used.add(matched)
                nested_calls[matched].result = r_text
                nested_calls[matched].is_error = r_err
                nested_calls[matched].result_indirect = False
            else:
                extra.append(ToolCall(0, canon, _synthetic_dynamic_args(canon), subagent=subagent,
                                      result=r_text, is_error=r_err, timestamp=timestamp))
        if exec_error and not any_error:
            first_unmatched = next((i for i in range(len(nested_calls)) if i not in used), None)
            if first_unmatched is not None:
                used.add(first_unmatched)
                unwrapped = unwrap_shell_outputs(exec_output) if nested_calls[first_unmatched].name == SHELL_TOOL else []
                nested_calls[first_unmatched].result = "\n".join(unwrapped) if unwrapped else exec_output
                nested_calls[first_unmatched].is_error = True
                nested_calls[first_unmatched].result_indirect = False
            else:
                extra.append(ToolCall(0, EXEC_TOOL, {}, subagent=subagent,
                                      result=exec_output, is_error=True, timestamp=timestamp))
        if completed:
            for i, call in enumerate(nested_calls):
                if i not in used:
                    call.result_indirect = True
        return extra

    shell_calls = [call for call in nested_calls if call.name == SHELL_TOOL]
    blocks = unwrap_shell_outputs(exec_output)
    if len(shell_calls) == 1:
        if blocks:
            shell_calls[0].result = "\n".join(blocks)
            shell_calls[0].result_indirect = False
        else:
            shell_calls[0].result = _unwrap_json_fallback(exec_output)
            shell_calls[0].result_indirect = True
        shell_calls[0].is_error = exec_error
        if exec_error and not _looks_like_shell_failure(shell_calls[0].result):
            extra.append(ToolCall(0, EXEC_TOOL, {}, subagent=subagent,
                                  result=exec_output, is_error=True, timestamp=timestamp))
    elif len(shell_calls) > 1:
        if len(blocks) == len(shell_calls):
            for call, block in zip(shell_calls, blocks):
                call.result = block
                call.result_indirect = False
            if exec_error:
                shell_calls[-1].is_error = True
                if not any(_looks_like_shell_failure(block) for block in blocks):
                    extra.append(ToolCall(0, EXEC_TOOL, {}, subagent=subagent,
                                          result=exec_output, is_error=True, timestamp=timestamp))
        elif blocks:
            take = min(len(blocks), len(shell_calls))
            if exec_error:
                if _looks_like_shell_failure(blocks[take - 1]) or take == len(shell_calls):
                    for call, block in zip(shell_calls[:take], blocks[:take]):
                        call.result = block
                        call.result_indirect = False
                    shell_calls[take - 1].is_error = True
                    for call in shell_calls[take:]:
                        call.result_indirect = True
                    if not any(_looks_like_shell_failure(block) for block in blocks[:take]):
                        extra.append(ToolCall(0, EXEC_TOOL, {}, subagent=subagent,
                                              result=exec_output, is_error=True, timestamp=timestamp))
                else:
                    # Первые ``take`` команд завершились успешно, сбой произошёл на следующей
                    # команде (без shell-блока в выводе ``exec``).
                    for call, block in zip(shell_calls[:take], blocks[:take]):
                        call.result = block
                        call.result_indirect = False
                    shell_calls[take].result = _tail_after_shell_blocks(exec_output, take)
                    shell_calls[take].is_error = True
                    shell_calls[take].result_indirect = False
                    for call in shell_calls[take + 1:]:
                        call.result_indirect = True
            else:
                # При успешном exec с меньшим числом блоков, чем shell-вызовов, без
                # идентификаторов ``:code:N`` нельзя угадать, какая команда напечатана.
                # Привязываем только однозначный блок ``STATUS: done`` (если команда ``next``
                # одна) или ошибку/traceback; остальные помечаем ``result_indirect=True``.
                for call in shell_calls:
                    call.result_indirect = True
                next_calls = [c for c in shell_calls if re.search(r"alla_skill\.py\S*\s+next\b", str(c.input.get("command", "")))]
                for block in blocks:
                    if re.search(r"^STATUS: done\s*$", block, re.MULTILINE) and len(next_calls) == 1:
                        next_calls[0].result = block
                        next_calls[0].result_indirect = False
                    elif _looks_like_shell_failure(block):
                        unassigned = next((c for c in shell_calls if not c.result), None)
                        if unassigned is not None:
                            unassigned.result = block
                            unassigned.result_indirect = False
        else:
            for call in shell_calls:
                call.result_indirect = True
            shell_calls[-1].result = _unwrap_json_fallback(exec_output)
            shell_calls[-1].is_error = exec_error
            if exec_error and not _looks_like_shell_failure(shell_calls[-1].result):
                extra.append(ToolCall(0, EXEC_TOOL, {}, subagent=subagent,
                                      result=exec_output, is_error=True, timestamp=timestamp))
    elif nested_calls:
        nested_calls[-1].result = _unwrap_json_fallback(exec_output)
        nested_calls[-1].is_error = exec_error
    return extra
