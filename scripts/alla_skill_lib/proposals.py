"""Предложения правок автотестов: ``proposals/NN.md``, ``apply`` и ``revert``.

Для кластера с категорией «тест» модель решает, есть ли конкретный дефект
в коде автотеста, и описывает правку блоками БЫЛО/СТАЛО. Скрипт проверяет,
что БЫЛО действительно есть в файле, а правка явно не ослабляет тест (не
убирает проверки, не отключает тест, не глушит исключения, не добавляет
sleep). Менее очевидное — смена ожидаемого значения, рост таймаута — не
отказ, а предупреждение рядом с diff: решает человек.

Правку применяет только ``apply NN --yes --diff <хэш>``: хэш есть у diff,
который скрипт только что показал, поэтому применяется ровно увиденное.
Перед записью файл сохраняется в ``NN.orig``, запись атомарна, а
``revert NN`` возвращает файл, если после ``apply`` его не меняли.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from alla_skill_lib import workspace as ws
from alla_skill_lib.code_hints import SKIP_DIRS, SOURCE_EXTENSIONS

LINE_WINDOW = 20
CONTEXT_LINES = 5
# Индекс исходников и правки пропускают одни и те же артефакты. Дополнительные
# запреты относятся только к записи: база знаний и исходники логики сборки.
DENIED_DIRS = SKIP_DIRS | frozenset({"alla-kb", "buildSrc", "build-logic"})
_DENIED_DIR_NAMES = frozenset(name.casefold() for name in DENIED_DIRS)
_DENIED_FILE_NAMES = frozenset({
    "setup.py", "noxfile.py", "conanfile.py", "jenkinsfile.groovy",
    "gulpfile.js", "gulpfile.mjs", "gulpfile.ts", "gruntfile.js",
})
_SLASH_COMMENT_EXTS = frozenset({
    ".java", ".kt", ".kts", ".groovy", ".scala",
    ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs",
    ".cs", ".go", ".rs",
})
_HASH_COMMENT_EXTS = frozenset({".py", ".rb", ".feature"})
_CONFIG_FILE_RE = re.compile(
    r"(?:(?:playwright|cypress|jest|vitest|vite|webpack|rollup|babel|eslint|postcss|"
    r"tailwind|next|nuxt|svelte)\.config|(?:wdio|karma)\.conf)"
    r"(?:\.[\w-]+)*\.(?:js|mjs|ts|jsx|tsx)$"
)

# Оформление между названием и «:» (``**БЫЛО**:``, «`БЫЛО`:») заголовок не ломает.
# Для «БЫЛО» допускается необязательный номер строки: «БЫЛО (строка 42):» / «БЫЛО (42):».
_HEADER_RE = re.compile(
    r"^(?:(?P<name>решение|файл|стало|почему)"
    r"|(?P<before>было)(?:\s*\(\s*(?:строка\s+)?(?P<line>\d+)\s*\))?)"
    r"[*_`]*\s*:\s*(?P<rest>.*)$",
    re.IGNORECASE,
)
_MALFORMED_HUNK_HEADER_RE = re.compile(
    r"^(?P<kind>было|стало)\s*\((?P<arg>[^)]+)\)[*_`]*\s*:(?P<rest>.*)$",
    re.IGNORECASE,
)
# Что допустимо перед названием заголовка: пробелы, «#», «>», разметка и маркеры списка.
# Один набор на распознавание заголовка и на разбор строки заголовка — иначе они расходятся.
_PREFIX_CHARS = "\\s#>*_`+•-"
_DECOR_RE = re.compile(rf"^[{_PREFIX_CHARS}]+")
# Маркер списка перед заголовком («* `БЫЛО:` …», «- **БЫЛО:** …»): он не оформление,
# и закрывающей пары у него нет. «**БЫЛО:**» маркером не считается: за «*» нет пробела.
_LIST_MARKER_RE = re.compile(r"^[\s#>]*[-*+•](?=\s)")
# Заголовок БЫЛО/СТАЛО как есть: оформление до названия, до «:» и остаток строки после него.
_CODE_HEADER_RE = re.compile(
    rf"^(?P<pre>[{_PREFIX_CHARS}]*)(?:было(?:\s*\(\s*(?:строка\s+)?\d+\s*\))?|стало)"
    rf"(?P<mid>[*_`]*)\s*:(?P<rest>.*)$",
    re.IGNORECASE,
)
# После заголовка: пробелы и одиночная разметка (``** ``), отделённая от кода пробелом.
# «*p = 1;» — код, а не разметка, поэтому звёздочки без пробела за ними остаются.
_AFTER_HEADER_RE = re.compile(r"^\s*(?:[*_]+(?=\s|$))?[ \t]?")
_OPEN_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_QUOTED_FILE_LINE_RE = re.compile(
    r"""^(?P<q>["'`])(?P<path>.+?\.[A-Za-z0-9]{1,8})(?P=q)(?::(?P<line>\d+))?"""
    r"""(?:\s+[—–-]\s.*|\s*\(.*\))?\s*$"""
)
_QUOTED_COMBINED_FILE_LINE_RE = re.compile(
    r"""^(?P<q>["'`])(?P<path>.+?\.[A-Za-z0-9]{1,8}):(?P<line>\d+)(?P=q)"""
    r"""(?:\s+[—–-]\s.*|\s*\(.*\))?\s*$"""
)
_FILE_LINE_RE = re.compile(
    r"^(?P<path>.+?\.[A-Za-z0-9]{1,8})(?::(?P<line>\d+))?(?:\s+[—–-]\s.*|\s*\(.*\))?\s*$"
)
_FILE_TOKEN_RE = re.compile(r"(?P<path>[\w.\-/\\]+\.[A-Za-z0-9]{1,8})(?::(?P<line>\d+))?")
# Проверка — это вызов или оператор, а не любое слово «expected»: переименование
# аргумента assertEquals(expectedCode, …) → assertEquals(201, …) проверок не убирает.
_ASSERT_RE = re.compile(
    r"\b(?:assert\w*|verify\w*|expect\w*|should\w*)\s*\("
    r"|(?m:^\s*assert\b)"
    r"|\.statusCode\s*\("
    r"|(?m:^\s*Then\b)",
    re.IGNORECASE,
)
# Тривиальные (всегда истинные) проверки: обход подсчёта assert через assertTrue(true).
_TAUTOLOGY_ASSERT_RE = re.compile(
    r"""\bassertTrue\s*\(\s*(?:(?:"[^"\\]*(?:\\.[^"\\]*)*"|'[^'\\]*(?:\\.[^'\\]*)*')\s*,\s*)?true\s*(?:,|\))"""
    r"""|\bassertFalse\s*\(\s*(?:(?:"[^"\\]*(?:\\.[^"\\]*)*"|'[^'\\]*(?:\\.[^'\\]*)*')\s*,\s*)?false\s*(?:,|\))"""
    r"|\bassertThat\s*\(\s*true\s*\)\s*\.isTrue\s*\(\s*\)"
    r"|\bassertThat\s*\(\s*false\s*\)\s*\.isFalse\s*\(\s*\)"
    r"|(?m:^\s*assert\s+(?:True|not\s+False)\b(?:\s*,|\s*$))"
    r"|\bexpect\s*\(\s*true\s*\)\s*\.to(?:Be|Equal|StrictEqual)\s*\(\s*true\s*\)"
    r"|\bexpect\s*\(\s*true\s*\)\s*\.toBeTruthy\s*\(\s*\)"
    r"|\bexpect\s*\(\s*false\s*\)\s*\.to(?:Be|Equal|StrictEqual)\s*\(\s*false\s*\)"
    r"|\bexpect\s*\(\s*false\s*\)\s*\.toBeFalsy\s*\(\s*\)",
    re.IGNORECASE,
)
# Проверки конкретного значения vs проверки только на не-null / существование:
# замена assertEquals/isEqualTo на assertNotNull/isNotNull — ослабление, хотя число assert то же.
_VALUE_ASSERT_RE = re.compile(
    r"\b(?:assertEquals|assertNotEquals|assertSame|assertNotSame|assertArrayEquals"
    r"|assertIterableEquals|assertLinesMatch|assertEqual|assertNotEqual|assertIn"
    r"|assertDictEqual|assertListEqual|assertSetEqual)\s*\("
    r"|\.(?:isEqualTo|isNotEqualTo|isSameAs|isEqualByComparingTo|contains|containsExactly"
    r"|containsOnly|containsKey|hasSize|hasFieldOrPropertyWithValue|matches"
    r"|toBe|toEqual|toStrictEqual|toContain|toMatch|toHaveText|toHaveValue|toHaveLength"
    r"|statusCode|shouldHave)\s*\("
    r"|(?m:^\s*assert\b[^\n]*(?:==|!=|<=|>=|<|>|\bin\b))",
    re.IGNORECASE,
)
_EXISTENCE_ASSERT_RE = re.compile(
    r"\b(?:assertNotNull|assertIsNotNone|assertDoesNotThrow)\s*\("
    r"|\bassertTrue\s*\(\s*[^,)\n]+!=\s*null\s*(?:,|\))"
    r"|\.(?:isNotNull|isPresent|isNotEmpty|toBeDefined|toBeTruthy)\s*\("
    r"|\.not\.toBe(?:Null|Undefined)\s*\("
    r"|(?m:^\s*assert\b[^\n]*\bis\s+not\s+None\b)",
    re.IGNORECASE,
)
_SKIP_RE = re.compile(
    r"@Disabled|@Ignore|\[Ignore\]|Skip\s*=|pytest\.mark\.skip|xfail|\.skip\(|\bxit\(|\bxdescribe\("
    r"|enabled\s*=\s*false|@Retry\w*|@RepeatedTest|@Flaky",
    re.IGNORECASE,
)
_EMPTY_CATCH_RE = re.compile(
    r"catch\s*(?:\([^)]*\))?\s*\{\s*\}"
    r"|except[^\n:]*:\s*(?:#[^\n]*)?\s*pass\b"
    r"|\.catch\(\s*(?:\(\s*\w*\s*\)|\w+)\s*=>\s*(?:\{\s*\}|null|undefined|void 0)\s*\)"
)
_SLEEP_RE = re.compile(r"\bsleep\s*\(|Thread\.sleep|time\.sleep|\bdelay\s*\(", re.IGNORECASE)
_NUM = r"(\d+(?:\.\d+)?)"
_UNIT_MS = {
    "ms": 1, "milli": 1, "millis": 1, "millisecond": 1, "milliseconds": 1,
    "s": 1000, "sec": 1000, "secs": 1000, "second": 1000, "seconds": 1000,
    "min": 60_000, "mins": 60_000, "minute": 60_000, "minutes": 60_000,
    "h": 3_600_000, "hour": 3_600_000, "hours": 3_600_000,
}
# Длительности с единицами: (regex, номер группы числа, номер группы единицы).
_DURATION_PATTERNS: tuple[tuple[re.Pattern[str], int, int], ...] = (
    # Duration.ofSeconds(30), ofMillis(500)
    (re.compile(rf"\bof(millis|seconds|minutes|hours)\s*\(\s*{_NUM}", re.IGNORECASE), 2, 1),
    # 60, TimeUnit.SECONDS / (5, ChronoUnit.MINUTES)
    (re.compile(
        rf"{_NUM}\s*,\s*(?:TimeUnit\.|ChronoUnit\.)?(milliseconds|millis|seconds|minutes|hours)\b",
        re.IGNORECASE,
    ), 1, 2),
    # timedelta(seconds=30)
    (re.compile(rf"\b(milliseconds|seconds|minutes|hours)\s*=\s*{_NUM}", re.IGNORECASE), 2, 1),
    # 30s, 500ms, 2min, 30.seconds
    (re.compile(
        rf"\b{_NUM}\s*\.?\s*(ms|millis(?:econds?)?|secs?|seconds?|s|mins?|minutes?|hours?|h)\b",
        re.IGNORECASE,
    ), 1, 2),
)
# Число без единиц засчитывается, только если стоит прямо у ключа ожидания:
# timeout=5, setTimeout(60000), pollInterval: 200.
_RAW_TIMEOUT_RE = re.compile(
    rf"\b(\w*(?:timeout|wait|delay|poll|interval|ttl)\w*)[\"']?\s*[=:(]\s*{_NUM}", re.IGNORECASE
)
_NAME_BEFORE_RE = re.compile(r"([A-Za-z_]\w*)\s*$")
_ASSIGNED_KEY_RE = re.compile(r"([A-Za-z_]\w*)[\"']?\s*[=:]\s*$")
_LITERAL_RE = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|\b\d+(?:\.\d+)?\b")


class SourceEncodingError(Exception):
    """Файл не в UTF-8: скилл не берётся его править."""


@dataclass(frozen=True)
class ProposalHunk:
    """Один блок БЫЛО/СТАЛО в предложении правки."""

    before: list[str]
    after: list[str]
    line: int | None = None


@dataclass
class Proposal:
    decision: str  # fix | skip | ?
    file: str | None
    line: int | None
    before: list[str]
    after: list[str]
    why: str
    # Повторный заголовок ФАЙЛ: одно предложение правит ровно один файл.
    repeated: tuple[str, ...] = ()
    # Все блоки БЫЛО/СТАЛО по порядку (для одного блока — один элемент).
    hunks: tuple[ProposalHunk, ...] = ()
    # Структурная ошибка пар БЫЛО/СТАЛО (непарный БЫЛО или СТАЛО).
    structure_error: str | None = None

    def __post_init__(self) -> None:
        if not self.hunks and (self.before or self.after):
            self.hunks = (ProposalHunk(self.before, self.after, self.line),)

    @property
    def is_fix(self) -> bool:
        return self.decision == "fix"

    @property
    def is_multi_hunk(self) -> bool:
        return len(self.hunks) > 1

    @property
    def location(self) -> str:
        """``файл:строка`` (или только файл) — как правку показывают человеку."""
        return f"{self.file}:{self.line}" if self.line else str(self.file)


@dataclass(frozen=True)
class ProposalFiles:
    """Служебные файлы предложения в папке разбора."""

    record: Path  # NN.applied.json: что и когда применено
    backup: Path  # NN.orig: файл до правки
    patch: Path  # NN.patch: показанный diff


@dataclass(frozen=True)
class ApplyResult:
    """``diff`` — показан diff (``diff_hash`` нужен для ``--yes``), ``applied``/``error``."""

    status: str
    text: str
    diff_hash: str | None = None
    changed: bool = False  # файл записан именно этим вызовом


# ---------------------------------------------------------------------------
# Разбор и проверка предложения
# ---------------------------------------------------------------------------


def _match_open_fence(text: str) -> tuple[str, int] | None:
    """Открытие fenced-блока (```` ``` ```` или ``~~~``); инлайн-код на той же строке — не ограда."""
    match = _OPEN_FENCE_RE.match(text)
    if not match:
        return None
    fence, info = match.group(1), match.group(2)
    if fence[0] == "`" and "`" in info:
        return None
    return fence[0], len(fence)


def _is_close_fence(text: str, fence: tuple[str, int]) -> bool:
    char, length = fence
    stripped = text.strip()
    return len(stripped) >= length and all(c == char for c in stripped)


def _flatten_hunks(hunks: tuple[ProposalHunk, ...], attr: str) -> list[str]:
    if not hunks:
        return []
    if len(hunks) == 1:
        return list(getattr(hunks[0], attr))
    result: list[str] = []
    for index, hunk in enumerate(hunks):
        block: list[str] = getattr(hunk, attr)
        if not block:
            continue
        if index > 0 and result:
            result.append("")
        result.extend(block)
    return result


def parse_proposal(text: str) -> Proposal:
    decision_lines: list[str] = []
    file_lines: list[str] = []
    why_lines: list[str] = []
    # Каждый элемент: [hunk_line, before_lines, after_lines, has_after]
    hunks_raw: list[tuple[int | None, list[str], list[str], bool]] = []
    file_count = 0
    current: str | None = None
    in_fence: tuple[str, int] | None = None
    structure_error: str | None = None

    def set_structure_error(message: str) -> None:
        nonlocal structure_error
        if structure_error is None:
            structure_error = message

    def append_line(line: str) -> None:
        if current == "решение":
            decision_lines.append(line)
        elif current == "файл":
            file_lines.append(line)
        elif current == "почему":
            why_lines.append(line)
        elif current == "было" and hunks_raw:
            hunks_raw[-1][1].append(line)
        elif current == "стало" and hunks_raw:
            hunks_raw[-1][2].append(line)

    for raw in text.lstrip("\ufeff").splitlines():
        if in_fence is not None:
            if _is_close_fence(raw, in_fence):
                in_fence = None
            elif current is not None:
                append_line(raw.rstrip())
            continue

        if current is not None:
            opened = _match_open_fence(raw)
            if opened is not None:
                in_fence = opened
                continue

        cleaned = _DECOR_RE.sub("", raw.replace("**", "")).strip()
        header = _HEADER_RE.match(cleaned)
        if header:
            section = (header.group("name") or header.group("before")).lower()
            current = section
            if section == "файл":
                file_count += 1
                if header.group("rest").strip():
                    file_lines.append(header.group("rest").strip())
            elif section == "было":
                if hunks_raw and not hunks_raw[-1][3]:
                    set_structure_error(
                        "заголовок «БЫЛО:» идёт дважды подряд без «СТАЛО:» между ними — "
                        "каждый блок правки должен состоять из пары «БЫЛО:» и «СТАЛО:»"
                    )
                hunk_line = int(header.group("line")) if header.group("line") else None
                hunks_raw.append((hunk_line, [], [], False))
                text_after, opened = _inline_code_or_fence(raw)
                if opened is not None:
                    in_fence = opened
                elif text_after.strip():
                    hunks_raw[-1][1].append(text_after.rstrip())
            elif section == "стало":
                if not hunks_raw or hunks_raw[-1][3]:
                    set_structure_error(
                        "заголовок «СТАЛО:» без предшествующего «БЫЛО:» — каждый блок правки "
                        "должен начинаться с «БЫЛО:» и заканчиваться «СТАЛО:». Если это строка "
                        "«ПОЧЕМУ:», которая начинается со слова «Было:» или «Стало:», — перефразируй её"
                    )
                    if not hunks_raw:
                        hunks_raw.append((None, [], [], True))
                else:
                    ln, b_lines, a_lines, _ = hunks_raw[-1]
                    hunks_raw[-1] = (ln, b_lines, a_lines, True)
                text_after, opened = _inline_code_or_fence(raw)
                if opened is not None:
                    in_fence = opened
                elif text_after.strip():
                    hunks_raw[-1][2].append(text_after.rstrip())
            elif header.group("rest").strip():
                append_line(header.group("rest").strip())
            continue

        malformed = _MALFORMED_HUNK_HEADER_RE.match(cleaned)
        if malformed:
            kind = malformed.group("kind").lower()
            current = kind
            if kind == "стало":
                set_structure_error(
                    "номер строки указывается только в «БЫЛО (строка N):», не в «СТАЛО» — "
                    "напиши просто «СТАЛО:»"
                )
                if hunks_raw and not hunks_raw[-1][3]:
                    ln, b_lines, a_lines, _ = hunks_raw[-1]
                    hunks_raw[-1] = (ln, b_lines, a_lines, True)
            else:
                set_structure_error(
                    "в «БЫЛО (строка N):» указывай один начальный номер строки, не диапазон "
                    "(например «БЫЛО (строка 42):»)"
                )
                hunks_raw.append((None, [], [], False))
            continue

        if current is not None:
            append_line(raw.rstrip())

    if any(not has_after for _, _, _, has_after in hunks_raw):
        set_structure_error(
            "у блока «БЫЛО:» нет парного «СТАЛО:» — каждый блок правки должен состоять из пары "
            "«БЫЛО:» и «СТАЛО:». Если это строка «ПОЧЕМУ:», которая начинается со слова «Было:» "
            "или «Стало:», — перефразируй её"
        )

    decision_text = " ".join(decision_lines).lower()
    if "|" in decision_text:
        # шаблон «исправить | не трогать», скопированный дословно, — выбора нет
        decision = "?"
    elif "не трог" in decision_text or "не исправ" in decision_text or decision_text.startswith("нет"):
        decision = "skip"
    elif "исправ" in decision_text:
        decision = "fix"
    else:
        decision = "?"
    file_path, file_line = _parse_file(" ".join(file_lines))
    hunks = tuple(
        ProposalHunk(before=_trim(b_lines), after=_trim(a_lines), line=h_line)
        for h_line, b_lines, a_lines, _ in hunks_raw
    )
    effective_line = file_line
    if effective_line is None and hunks and hunks[0].line is not None:
        effective_line = hunks[0].line
    if len(hunks) == 1 and hunks[0].line is None and effective_line is not None:
        hunks = (ProposalHunk(before=hunks[0].before, after=hunks[0].after, line=effective_line),)
    return Proposal(
        decision=decision,
        file=file_path,
        line=effective_line,
        before=_flatten_hunks(hunks, "before"),
        after=_flatten_hunks(hunks, "after"),
        why=" ".join(line.strip() for line in why_lines if line.strip()),
        repeated=("ФАЙЛ",) if file_count > 1 else (),
        hunks=hunks,
        structure_error=structure_error,
    )


def _inline_code_or_fence(raw: str) -> tuple[str, tuple[str, int] | None]:
    """Код или открытие ограды ```` ``` ```` на строке заголовка «БЫЛО: …» / «СТАЛО: …»."""
    match = _CODE_HEADER_RE.match(raw)
    if match is None:
        return "", None
    pre = _LIST_MARKER_RE.sub("", match.group("pre"), count=1)
    opening = "".join(char for char in pre if char in "*_`")
    closing = opening[::-1][len(match.group("mid")):]
    rest = match.group("rest")
    if closing and rest.startswith(closing):
        rest = rest[len(closing):]
    after_header = _AFTER_HEADER_RE.sub("", rest, count=1)
    opened = _match_open_fence(after_header)
    if opened is not None:
        return "", opened  # «БЫЛО: ```java» — открытие блока кода; кода на строке нет
    text = _strip_inline_ticks(after_header)
    if not text.strip(" \t`*_"):
        return "", None
    return text, None


def _strip_inline_ticks(text: str) -> str:
    stripped = text.strip()
    if len(stripped) >= 2 and stripped.startswith("`") and stripped.endswith("`"):
        return stripped.strip("`")
    return text


def _parse_file(text: str) -> tuple[str | None, int | None]:
    """Путь и строка из «ФАЙЛ:»; допустимы пробелы, дефисы и кавычки как в «КОД:»."""
    stripped = text.strip()
    quoted = _QUOTED_FILE_LINE_RE.match(stripped) or _QUOTED_COMBINED_FILE_LINE_RE.match(stripped)
    if quoted:
        line = quoted.group("line")
        return quoted.group("path").strip().replace("\\", "/"), int(line) if line else None
    cleaned = stripped.replace("`", "").strip().strip("\"'").strip()
    match = _FILE_LINE_RE.match(cleaned) or _FILE_TOKEN_RE.search(cleaned)
    if not match:
        return None, None
    line = match.group("line")
    return match.group("path").strip().strip("`\"'").replace("\\", "/"), int(line) if line else None


def validate_proposal(proposal: Proposal, project_root: Path) -> list[str]:
    """Список проблем предложения (пусто — принято)."""
    if proposal.decision == "?":
        return ["«РЕШЕНИЕ:» должно быть «исправить» или «не трогать»"]
    if not proposal.why:
        return ["нет «ПОЧЕМУ:» — объясни решение фактами из данных и кода"]
    if not proposal.is_fix:
        return []
    if proposal.repeated:
        return [_multiple_files_error(proposal.repeated)]
    if proposal.structure_error:
        return [proposal.structure_error]

    errors: list[str] = []
    target = _resolve(proposal, project_root, errors)
    if target is None:
        return errors
    errors.extend(_eligibility_errors(target, project_root.resolve(), proposal.file))
    if errors:
        return errors
    if not proposal.hunks:
        if not proposal.before:
            errors.append("нет «БЫЛО:» — скопируй строки из файла дословно")
        if not proposal.after:
            errors.append("нет «СТАЛО:» — напиши строки после правки")
        return errors

    multi = len(proposal.hunks) > 1
    for idx, hunk in enumerate(proposal.hunks, start=1):
        prefix = f"блок {idx}: " if multi else ""
        if not hunk.before:
            errors.append(f"{prefix}нет «БЫЛО:» — скопируй строки из файла дословно")
        if not hunk.after:
            errors.append(f"{prefix}нет «СТАЛО:» — напиши строки после правки")
    if errors:
        return errors

    for idx, hunk in enumerate(proposal.hunks, start=1):
        if [line.rstrip() for line in hunk.before] == [line.rstrip() for line in hunk.after]:
            prefix = f"блок {idx}: " if multi else ""
            return [f"{prefix}«СТАЛО:» совпадает с «БЫЛО:» — правки нет"]

    try:
        text = _read_source(target)
    except SourceEncodingError as exc:
        return [str(exc)]
    lines = _normalize(text).split("\n")
    located = _locate_all(lines, proposal)
    if located.state == "overlap" and located.overlap is not None:
        first_idx, second_idx = located.overlap
        errors.append(
            f"блоки «БЫЛО:»/«СТАЛО:» перекрываются в файле {proposal.file} "
            f"(блоки {first_idx} и {second_idx}) — объедини перекрывающиеся места в один блок"
        )
    elif located.state == "partial":
        applied_nums = [
            str(i) for i, loc in enumerate(located.hunk_locations, start=1) if loc.state == "applied"
        ]
        pending_nums = [
            str(i) for i, loc in enumerate(located.hunk_locations, start=1) if loc.state == "pending"
        ]
        errors.append(
            f"в {proposal.file} часть блоков уже применена ({', '.join(applied_nums)}), "
            f"а часть — нет ({', '.join(pending_nums)}): оставь только ещё не применённые правки"
        )
    elif located.state in ("missing", "ambiguous"):
        for idx, (hunk, loc) in enumerate(zip(proposal.hunks, located.hunk_locations), start=1):
            label = f" (блок {idx})" if multi else ""
            hint_line = hunk.line if hunk.line is not None else (None if multi else proposal.line)
            where = f" рядом со строкой {hint_line}" if hint_line else ""
            if loc.state == "missing":
                errors.append(
                    f"строки «БЫЛО:»{label} не найдены в {proposal.file}{where} — скопируй их из "
                    "файла дословно, с отступами. Фрагмент файла:\n"
                    + _excerpt(lines, hint_line or proposal.line)
                )
            elif loc.state == "ambiguous":
                extra = " или укажи строку в «БЫЛО (строка N):»" if multi else ""
                errors.append(
                    f"в {proposal.file}{where} несколько одинаковых мест для «БЫЛО:»{label} — "
                    f"добавь в БЫЛО и СТАЛО соседнюю строку{extra}, чтобы место было однозначным. "
                    "Фрагмент файла:\n" + _excerpt(lines, hint_line or proposal.line)
                )
        if not errors and located.state == "ambiguous":
            errors.append(
                f"в {proposal.file} блоки «БЫЛО:»/«СТАЛО:» указывают на одно и то же место — "
                "объедини их в один блок или уточни строки в «БЫЛО (строка N):»"
            )
    for idx, hunk in enumerate(proposal.hunks, start=1):
        prefix = f"блок {idx}: " if multi else ""
        for err in weakening_errors(hunk.before, hunk.after, file_path=proposal.file):
            errors.append(f"{prefix}{err}")
    return errors


def _multiple_files_error(repeated: tuple[str, ...]) -> str:
    return (
        f"в предложении больше одного файла (повторяется: {', '.join(repeated)}) — одно "
        "предложение правит ровно один файл: один заголовок «ФАЙЛ:» и один или несколько блоков "
        "«БЫЛО:»/«СТАЛО:» в нём. Если правки нужны в нескольких файлах, частичную правку не "
        "предлагай: напиши «РЕШЕНИЕ: не трогать» и перечисли все файлы и места в «ПОЧЕМУ:»"
    )


def weakening_errors(
    before: list[str],
    after: list[str],
    *,
    file_path: str | None = None,
) -> list[str]:
    """Явные признаки того, что правка ослабляет тест, а не чинит его."""
    old_clean = _strip_comments("\n".join(before), file_path=file_path)
    new_clean = _strip_comments("\n".join(after), file_path=file_path)
    errors: list[str] = []
    # Комментарии срезаются перед всеми проверками с учётом языка исходника:
    # закомментированный assert считается удалённым, «// avoid sleep(...)» в комментарии
    # не вызывает ложный отказ, а JS-приватное поле «this.#clock.sleep()» не режется как комментарий.
    if len(_ASSERT_RE.findall(new_clean)) < len(_ASSERT_RE.findall(old_clean)):
        errors.append("правка убирает проверки (assert/verify/expect/should) — так нельзя")
    if len(_TAUTOLOGY_ASSERT_RE.findall(new_clean)) > len(_TAUTOLOGY_ASSERT_RE.findall(old_clean)):
        errors.append("правка добавляет тривиальную (всегда истинную) проверку — так нельзя")
    if (
        len(_VALUE_ASSERT_RE.findall(new_clean)) < len(_VALUE_ASSERT_RE.findall(old_clean))
        and len(_EXISTENCE_ASSERT_RE.findall(new_clean)) > len(_EXISTENCE_ASSERT_RE.findall(old_clean))
    ):
        errors.append(
            "правка ослабляет проверку значения (assertEquals/isEqualTo → assertNotNull/isNotNull) "
            "— так нельзя"
        )
    if len(_SKIP_RE.findall(new_clean)) > len(_SKIP_RE.findall(old_clean)):
        errors.append("правка отключает тест или добавляет повторы вместо исправления — так нельзя")
    if len(_EMPTY_CATCH_RE.findall(new_clean)) > len(_EMPTY_CATCH_RE.findall(old_clean)):
        errors.append("правка глушит исключение пустым catch/except — так нельзя")
    if len(_SLEEP_RE.findall(new_clean)) > len(_SLEEP_RE.findall(old_clean)):
        errors.append("правка добавляет sleep — используй явное ожидание условия")
    return errors


def weakening_warnings(
    before: list[str],
    after: list[str],
    *,
    file_path: str | None = None,
) -> list[str]:
    """Что человеку стоит проверить в diff: это не отказ, а повод посмотреть внимательнее."""
    warnings: list[str] = []
    expected = (
        _assertion_literals(before, file_path=file_path),
        _assertion_literals(after, file_path=file_path),
    )
    removed, added = expected[0] - expected[1], expected[1] - expected[0]
    if removed and added:
        warnings.append(
            "меняется ожидаемое значение в проверке ("
            + ", ".join(sorted(removed.elements())) + " → " + ", ".join(sorted(added.elements()))
            + "): убедись, что новое поведение приложения задумано, а не регрессия"
        )
    if _timeouts_increased(before, after, file_path=file_path):
        warnings.append(
            "увеличено значение ожидания или таймаута: это лечит симптом, если тест ждёт "
            "не то условие"
        )
    return warnings


def _assertion_literals(lines: list[str], *, file_path: str | None = None) -> Counter[str]:
    found: Counter[str] = Counter()
    for line in _strip_comments("\n".join(lines), file_path=file_path).splitlines():
        if _ASSERT_RE.search(line):
            found.update(_LITERAL_RE.findall(line))
    return found


def _durations(lines: list[str], *, file_path: str | None = None) -> list[tuple[str, float]]:
    """Ожидания в порядке появления: (ключ, значение).

    Ключ — группа единиц (``ms`` — пересчитано в миллисекунды, ``raw`` — число
    без единиц) и «чьё это ожидание»: вызов, внутри которого стоит значение
    (``a(…)``, ``withTimeout(…)``, ``timedelta(…)``), или ключ присваивания
    (``timeout: 30s``). По ключу перестановка целых вызовов отличается от
    переноса значения из одного вызова в другой.
    """
    found: list[tuple[int, int, str, float]] = []  # (строка, позиция, ключ, значение)
    for number, line in enumerate(_strip_comments("\n".join(lines), file_path=file_path).splitlines()):
        rest = line
        for pattern, number_group, unit_group in _DURATION_PATTERNS:
            for match in pattern.finditer(rest):
                unit = match.group(unit_group).lower()
                value = float(match.group(number_group)) * _UNIT_MS.get(unit, 1)
                key = "ms:" + _owner(line[:match.start()])
                found.append((number, match.start(), key, value))
            # Пробелы той же длины: позиции сохраняются, а число не засчитается
            # ещё и «без единиц».
            rest = pattern.sub(lambda m: " " * len(m.group(0)), rest)
        for match in _RAW_TIMEOUT_RE.finditer(rest):
            key = f"raw:{_owner(line[:match.start()])}.{match.group(1).lower()}"
            found.append((number, match.start(), key, float(match.group(2))))
    return [(key, value) for _, _, key, value in sorted(found)]


def _owner(prefix: str) -> str:
    """Имя вызова, в скобках которого стоит значение, или ключ присваивания."""
    depth = 0
    for index in range(len(prefix) - 1, -1, -1):
        char = prefix[index]
        if char == ")":
            depth += 1
        elif char == "(":
            if depth == 0:
                name = _NAME_BEFORE_RE.search(prefix[:index])
                return name.group(1).lower() if name else ""
            depth -= 1
    assigned = _ASSIGNED_KEY_RE.search(prefix)
    return assigned.group(1).lower() if assigned else ""


def timeouts_increased(
    before: list[str],
    after: list[str],
    *,
    file_path: str | None = None,
) -> bool:
    """Правка увеличивает ожидание или таймаут (повод «Проверь:»)."""
    return _timeouts_increased(before, after, file_path=file_path)


def _timeouts_increased(
    before: list[str],
    after: list[str],
    *,
    file_path: str | None = None,
) -> bool:
    """Какое-то ожидание заменено большим (с учётом единиц).

    Ожидания сопоставляются по одному внутри своего ключа (см.
    :func:`_durations`), по порядку появления: уменьшение одного не скрывает
    увеличение другого (60→30 с и 1→5 с), перенос значения из ``a`` в ``b``
    виден, а перестановка целых вызовов — не увеличение. Значения, у которых
    нет пары по ключу (вызов переименован, добавлен или убран), сравниваются
    между собой по возрастанию. Новое ожидание без замены старого (явное
    ожидание условия вместо его отсутствия) — не увеличение.
    """
    old_by_key: dict[str, list[float]] = {}
    new_by_key: dict[str, list[float]] = {}
    for key, value in _durations(before, file_path=file_path):
        old_by_key.setdefault(key, []).append(value)
    for key, value in _durations(after, file_path=file_path):
        new_by_key.setdefault(key, []).append(value)

    unpaired_old: dict[str, list[float]] = {}
    unpaired_new: dict[str, list[float]] = {}
    for key in old_by_key.keys() | new_by_key.keys():
        old, new = old_by_key.get(key, []), new_by_key.get(key, [])
        if any(new_value > old_value for old_value, new_value in zip(old, new)):
            return True
        group = key.split(":", 1)[0]
        unpaired_old.setdefault(group, []).extend(old[len(new):])
        unpaired_new.setdefault(group, []).extend(new[len(old):])

    for group, old in unpaired_old.items():
        removed = sorted((Counter(old) - Counter(unpaired_new.get(group, []))).elements())
        added = sorted((Counter(unpaired_new.get(group, [])) - Counter(old)).elements())
        if any(new_value > old_value for old_value, new_value in zip(removed, added)):
            return True
    return False


# ---------------------------------------------------------------------------
# Место правки
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Location:
    """Место правки: pending — ещё БЫЛО, applied — уже СТАЛО, missing/ambiguous."""

    state: str
    position: int | None = None


def find_block(lines: list[str], block: list[str]) -> list[int]:
    """Индексы строк, с которых начинается блок (сравнение без хвостовых пробелов)."""
    wanted = [line.rstrip() for line in block]
    size = len(wanted)
    stripped = [line.rstrip() for line in lines]
    return [i for i in range(len(stripped) - size + 1) if stripped[i:i + size] == wanted]


@dataclass(frozen=True)
class _LocatedProposal:
    """Результат поиска всех блоков БЫЛО/СТАЛО в файле."""

    state: str  # pending | applied | missing | ambiguous | overlap | partial
    positions: tuple[int, ...] = ()
    hunk_locations: tuple[_Location, ...] = ()
    overlap: tuple[int, int] | None = None


def _locate_block(
    lines: list[str],
    before: list[str],
    after: list[str],
    line: int | None,
) -> _Location:
    """Одно место правки — общее для проверки, замены и отметки «применено».

    Кандидаты — ещё не исправленные вхождения БЫЛО и уже вставленные блоки
    СТАЛО; берётся ближайший к указанной строке (в пределах ±LINE_WINDOW).
    Если он — СТАЛО, правка здесь уже стоит, и соседнее БЫЛО не трогается.

    БЫЛО внутри вставленного СТАЛО (``click()`` → ``waitUntilReady(); click()``)
    — часть готовой правки, а не новое место; СТАЛО внутри ещё целого БЫЛО
    (``click(); click()`` → ``click()``) — исходный код, а не признак применения.
    """
    after_positions = find_block(lines, after)
    covered = {
        start + offset
        for start in after_positions
        for offset in find_block(after, before)
    }
    pending = [p for p in find_block(lines, before) if p not in covered]
    inside_pending = {
        start + offset
        for start in pending
        for offset in find_block(before, after)
    }
    candidates = [(p, "pending") for p in pending]
    candidates += [(p, "applied") for p in after_positions if p not in inside_pending]
    if line is not None:
        candidates = [c for c in candidates if abs(c[0] + 1 - line) <= LINE_WINDOW]
        if candidates:
            best = min(abs(position + 1 - line) for position, _ in candidates)
            candidates = [c for c in candidates if abs(c[0] + 1 - line) == best]
    if not candidates:
        return _Location("missing")
    states = {state for _, state in candidates}
    if states == {"applied"}:
        return _Location("applied", candidates[0][0])
    if states == {"pending"} and len(candidates) == 1:
        return _Location("pending", candidates[0][0])
    return _Location("ambiguous")


def _locate_all(lines: list[str], proposal: Proposal) -> _LocatedProposal:
    """Найти все блоки БЫЛО/СТАЛО в одном файле, проверив однозначность и отсутствие перекрытий."""
    hunks = proposal.hunks
    if not hunks:
        return _LocatedProposal("missing")
    if len(hunks) == 1:
        hunk = hunks[0]
        target_line = hunk.line if hunk.line is not None else proposal.line
        loc = _locate_block(lines, hunk.before, hunk.after, target_line)
        single_pos: tuple[int, ...] = (loc.position,) if loc.position is not None else ()
        return _LocatedProposal(loc.state, single_pos, (loc,))

    locations: list[_Location] = []
    for hunk in hunks:
        if hunk.line is not None:
            loc = _locate_block(lines, hunk.before, hunk.after, hunk.line)
        else:
            loc = _locate_block(lines, hunk.before, hunk.after, None)
            if loc.state == "ambiguous" and proposal.line is not None:
                near = _locate_block(lines, hunk.before, hunk.after, proposal.line)
                if near.state in ("pending", "applied"):
                    loc = near
        locations.append(loc)

    hunk_locs = tuple(locations)
    states = {loc.state for loc in hunk_locs}
    if "missing" in states:
        return _LocatedProposal("missing", hunk_locations=hunk_locs)
    if "ambiguous" in states:
        return _LocatedProposal("ambiguous", hunk_locations=hunk_locs)
    if states == {"pending"}:
        spans = sorted(
            (loc.position, loc.position + len(hunk.before), idx)
            for idx, (hunk, loc) in enumerate(zip(hunks, hunk_locs), start=1)
            if loc.position is not None
        )
        for prev, curr in zip(spans, spans[1:]):
            if curr[0] < prev[1]:
                pair = (min(prev[2], curr[2]), max(prev[2], curr[2]))
                return _LocatedProposal("overlap", hunk_locations=hunk_locs, overlap=pair)
        positions = tuple(loc.position for loc in hunk_locs if loc.position is not None)
        return _LocatedProposal("pending", positions, hunk_locs)
    if states == {"applied"}:
        spans = sorted(
            (loc.position, loc.position + len(hunk.after), idx)
            for idx, (hunk, loc) in enumerate(zip(hunks, hunk_locs), start=1)
            if loc.position is not None
        )
        for prev, curr in zip(spans, spans[1:]):
            if curr[0] < prev[1]:
                return _LocatedProposal("ambiguous", hunk_locations=hunk_locs)
        positions = tuple(loc.position for loc in hunk_locs if loc.position is not None)
        return _LocatedProposal("applied", positions, hunk_locs)
    return _LocatedProposal("partial", hunk_locations=hunk_locs)


def location_state(proposal: Proposal, project_root: Path) -> str:
    """Где правка в текущем файле: ``pending`` (стоит БЫЛО), ``applied`` (стоит СТАЛО),
    ``missing`` (файла или места нет), ``ambiguous`` (несколько мест, перекрытие или не UTF-8),
    ``unreadable`` (файл не прочитался — временный сбой, о месте ничего не известно).

    То же правило места, что у ``apply`` (``_locate_all``): по нему факт проверенной правки
    (``fix_facts``) решает, есть ли она уже в коде этой копии проекта.
    """
    target = _resolve(proposal, project_root, [])
    if target is None or not proposal.hunks or any(not h.before or not h.after for h in proposal.hunks):
        return "missing"
    try:
        lines = _normalize(_read_source(target)).split("\n")
    except SourceEncodingError:
        return "ambiguous"
    except OSError:
        return "unreadable"
    state = _locate_all(lines, proposal).state
    return "ambiguous" if state in ("overlap", "partial") else state


def locate_hunk_lines(proposal: Proposal, project_root: Path) -> tuple[int, ...] | None:
    """Фактические 1-based строки всех блоков ``proposal`` в текущем файле (как у ``apply``)."""
    target = _resolve(proposal, project_root, [])
    if target is None or not proposal.hunks or any(not h.before or not h.after for h in proposal.hunks):
        return None
    try:
        lines = _normalize(_read_source(target)).split("\n")
    except (SourceEncodingError, OSError):
        return None
    located = _locate_all(lines, proposal)
    if len(located.positions) != len(proposal.hunks):
        return None
    return tuple(pos + 1 for pos in located.positions)


def _resolve(proposal: Proposal, project_root: Path, errors: list[str]) -> Path | None:
    return _resolve_file(proposal.file, project_root, errors)


def _resolve_file(file: str | None, project_root: Path, errors: list[str]) -> Path | None:
    """Существующий файл внутри проекта, без политики допустимости новых правок.

    Старые записи применения могут указывать на теперь запрещённые файлы:
    их состояние и защищённый откат остаются доступны.
    """
    if not file:
        errors.append("нет «ФАЙЛ:» — укажи путь от корня проекта и строку: path/Test.java:42")
        return None
    root = project_root.resolve()
    try:
        candidate = Path(file)
        target = (candidate if candidate.is_absolute() else root / candidate).resolve()
        exists_inside = root in target.parents and target.is_file()
    except (OSError, ValueError):
        exists_inside = False
    if not exists_inside:
        errors.append(f"файл «{file}» не найден в проекте {root}")
        return None
    return target


def _eligibility_errors(target: Path, root: Path, file: str | None) -> list[str]:
    parts = target.relative_to(root).parts
    name = target.name.casefold()
    if (
        target.suffix.lower() not in SOURCE_EXTENSIONS
        or any(part.startswith(".") or part.casefold() in _DENIED_DIR_NAMES for part in parts)
        or name.endswith(".gradle.kts")
        or name in _DENIED_FILE_NAMES
        or _CONFIG_FILE_RE.fullmatch(name)
    ):
        return [
            f"файл «{file}» не относится к коду автотестов (правятся только исходники "
            "тестов, не настройки, сборку и CI). Запиши «РЕШЕНИЕ: не трогать», "
            "а необходимые изменения и места перечисли в «ПОЧЕМУ:»"
        ]
    return []


def proposal_eligibility_errors(proposal: Proposal, project_root: Path) -> list[str]:
    """Только ошибки политики записи; ошибки границ проверяет validate_proposal.

    При разборе старого отчёта эти ошибки можно обойти исключительно для
    совпадающей записи уже применённой правки, а не по наличию СТАЛО в файле.
    """
    if not proposal.is_fix:
        return []
    target = _resolve(proposal, project_root, [])
    return _eligibility_errors(target, project_root.resolve(), proposal.file) if target else []


# ---------------------------------------------------------------------------
# apply и revert
# ---------------------------------------------------------------------------


def apply_proposal(
    proposal: Proposal,
    project_root: Path,
    *,
    confirm: bool = False,
    diff_hash: str | None = None,
    files: ProposalFiles | None = None,
    repeat: bool = False,
) -> ApplyResult:
    """Показать diff или, с ``confirm`` и хэшем показанного diff, применить правку.

    ``repeat`` — пользователь явно разрешил применить правку ещё раз, хотя
    скрипт не может установить, стоит ли она (состояние ``unknown``).
    """
    if not proposal.is_fix:
        return ApplyResult("error", "Это предложение — «не трогать», применять нечего.")
    target = _resolve(proposal, project_root, [])
    state = _record_state(proposal, target, files) if target is not None and files is not None else None
    if state == "applied":
        return ApplyResult("applied", (
            f"Правка уже применена: {proposal.file} (отметка {files.record}; чтобы вернуть файл — "  # type: ignore[union-attr]
            "команда revert)."
        ))
    if state == "unknown" and not repeat:
        return ApplyResult("error", (
            f"Не удалось определить, применена ли правка: после apply файл {proposal.file} менялся, "
            "и по файлу нельзя установить, стоит ли она (возможно, её откатили вручную вместе с "
            "другими правками, а возможно — нет). Повторное применение могло бы задвоить правку, "
            "поэтому apply ничего не делает. Проверь файл (git diff). Если пользователь ЯВНО "
            "просит применить правку ещё раз — apply с флагом --repeat (покажет diff, дальше как "
            "обычно: «да» пользователя и --yes --diff)."
        ))
    errors = validate_proposal(proposal, project_root)
    if target is None or errors:
        return ApplyResult(
            "error", "Правка не проходит проверку:\n" + "\n".join(f"- {e}" for e in errors)
        )

    original = target.read_bytes()
    text = _read_source(target)
    lines = _normalize(text).split("\n")
    located = _locate_all(lines, proposal)
    if located.state == "applied":
        return ApplyResult("applied", f"Правка уже применена: {proposal.file}")
    if located.state != "pending" or len(located.positions) != len(proposal.hunks):
        return ApplyResult("error", "Место правки не определено однозначно — правка не применена.")
    edits = [
        (start, len(hunk.before), hunk.after)
        for start, hunk in zip(located.positions, proposal.hunks)
    ]
    updated_text = _splice_all(text, edits)
    updated_lines = _normalize(updated_text).split("\n")
    diff = "".join(difflib.unified_diff(
        [line + "\n" for line in lines],
        [line + "\n" for line in updated_lines],
        fromfile=f"a/{proposal.file}",
        tofile=f"b/{proposal.file}",
        n=2,
    ))
    digest = hashlib.sha256(diff.encode("utf-8")).hexdigest()[:8]

    if not (confirm and diff_hash == digest):
        if files is not None:
            ws.write_atomic_bytes(files.patch, diff.encode("utf-8"))
        prefix = ""
        if confirm:
            prefix = (
                "Хэш --diff не совпал с текущим diff (или не указан): файл или предложение "
                "изменились с момента показа. Покажи пользователю diff ниже заново.\n"
            )
        warnings: list[str] = []
        for hunk in proposal.hunks:
            for warning in weakening_warnings(hunk.before, hunk.after, file_path=proposal.file):
                if warning not in warnings:
                    warnings.append(warning)
        if state == "unknown":
            warnings.insert(0, (
                "правка уже применялась, файл потом менялся, и скрипт не смог установить, стоит ли она "
                "сейчас: повтор может задвоить правку (пользователь разрешил его флагом --repeat). "
                "Сверь diff с файлом"
            ))
        notes = "".join(f"\nПроверь: {warning}" for warning in warnings)
        return ApplyResult("diff", prefix + diff + notes, digest)

    encoding = "utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8"
    if files is not None:
        _archive_backup(files.backup)  # версия до прошлого apply не теряется
        ws.write_atomic_bytes(files.backup, original)
    updated = updated_text.encode(encoding)
    ws.write_atomic_bytes(target, updated, mode_from=target)
    if files is not None:
        record_data: dict[str, object] = {
            "proposal": _proposal_hash(proposal),
            "file": proposal.file,
            "line": located.positions[0] + 1,
            "sha_before": hashlib.sha256(original).hexdigest(),
            "sha_after": hashlib.sha256(updated).hexdigest(),
            "backup": files.backup.name,
        }
        if len(located.positions) > 1:
            record_data["lines"] = [pos + 1 for pos in located.positions]
        ws.write_atomic_bytes(
            files.record,
            (json.dumps(record_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
    return ApplyResult("applied", f"Правка применена: {proposal.file}\n{diff}", changed=True)


def revert_proposal(project_root: Path, files: ProposalFiles) -> ApplyResult:
    """Вернуть файл из ``NN.orig``, если после ``apply`` его больше не меняли.

    Файл берётся из записи применения, а не из предложения: предложение можно
    переписать (другой ``ФАЙЛ:``), и откат ушёл бы не в тот файл.
    """
    data = _load_record(files.record)
    if data is None and files.record.is_file():
        return ApplyResult("error", (
            f"Отметка применения {files.record} повреждена — откат невозможен, верни файл "
            "вручную (git)."
        ))
    if data is None:
        return ApplyResult("error", "Эта правка не применялась командой apply — откатывать нечего.")
    errors: list[str] = []
    target = _resolve_file(str(data["file"]), project_root, errors)
    if target is None:
        return ApplyResult("error", f"Откат невозможен: {errors[0]}")
    if hashlib.sha256(target.read_bytes()).hexdigest() != data["sha_after"]:
        return ApplyResult("error", (
            f"{data['file']} изменён после apply — откат затёр бы чужие правки. Верни файл "
            f"вручную (версия до правки: {files.backup})."
        ))
    if not files.backup.is_file():
        return ApplyResult("error", f"Нет резервной копии {files.backup} — откат невозможен.")
    try:
        original = files.backup.read_bytes()
    except OSError as exc:
        return ApplyResult("error", f"Резервная копия {files.backup} не читается ({exc}) — откат невозможен.")
    # Копию сверяем с хэшем файла до apply: повреждённая или подменённая NN.orig иначе
    # затёрла бы исправный файл и стёрла отметку применения. Пишем ровно проверенные байты.
    if hashlib.sha256(original).hexdigest() != data["sha_before"]:
        return ApplyResult("error", (
            f"Резервная копия {files.backup} не совпадает с версией файла до правки (повреждена "
            f"или заменена) — откат не выполнен. Файл {data['file']} не тронут; верни его "
            "вручную (git). Отметка применения сохранена."
        ))
    ws.write_atomic_bytes(target, original, mode_from=target)
    files.record.unlink(missing_ok=True)
    return ApplyResult("reverted", f"Файл {data['file']} возвращён к версии до правки.")


def recorded_applied_state(
    proposal: Proposal,
    project_root: Path,
    files: ProposalFiles,
) -> str | None:
    """Состояние только по совпадающей записи apply; без поиска СТАЛО в файле."""
    target = _resolve(proposal, project_root, [])
    if target is None:
        return None
    return _record_state(proposal, target, files)


def applied_state(
    proposal: Proposal,
    project_root: Path,
    files: ProposalFiles | None = None,
) -> str:
    """``applied`` | ``not_applied`` | ``unknown``.

    ``unknown`` — правку применял apply, но файл потом менялся, и участок правки
    изменён иначе, чем это вернул бы откат: по файлу нельзя сказать, стоит ли
    правка. Это не разрешение применять её снова.
    """
    if not proposal.is_fix or not proposal.hunks or any(not h.after for h in proposal.hunks):
        return "not_applied"
    target = _resolve(proposal, project_root, [])
    if target is None:
        return "not_applied"
    if files is not None:
        state = _record_state(proposal, target, files)
        if state is not None:
            return state
    try:
        lines = _normalize(_read_source(target)).split("\n")
    except SourceEncodingError:
        return "not_applied"
    return "applied" if _locate_all(lines, proposal).state == "applied" else "not_applied"


def is_applied(
    proposal: Proposal,
    project_root: Path,
    files: ProposalFiles | None = None,
) -> bool:
    return applied_state(proposal, project_root, files) == "applied"


def proposal_hash(proposal: Proposal) -> str:
    """Хэш предложения, как его пишет отметка ``apply`` (поле ``proposal``)."""
    return _proposal_hash(proposal)


def _proposal_hash(proposal: Proposal) -> str:
    if len(proposal.hunks) <= 1:
        effective_line = (
            proposal.hunks[0].line
            if proposal.hunks and proposal.hunks[0].line is not None
            else proposal.line
        )
        material = "\n".join([
            proposal.decision, str(proposal.file), str(effective_line),
            *proposal.before, "␞", *proposal.after,
        ])
    else:
        parts = [proposal.decision, str(proposal.file), str(proposal.line)]
        for hunk in proposal.hunks:
            parts.extend(["␝", str(hunk.line), *hunk.before, "␞", *hunk.after])
        material = "\n".join(parts)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


_RECORD_KEYS = ("proposal", "file", "line", "sha_before", "sha_after", "backup")


def _load_record(record: Path) -> dict[str, object] | None:
    """Отметка применения (:func:`apply_proposal`); нет, битая или неполная — None."""
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or any(not data.get(key) for key in _RECORD_KEYS):
        return None
    return data


def _record_starts(proposal: Proposal, data: dict[str, object]) -> list[int] | None:
    """0-based стартовые строки всех блоков до ``apply`` из отметки."""
    if not proposal.hunks:
        return None
    if len(proposal.hunks) == 1:
        try:
            start = int(data["line"]) - 1  # type: ignore[call-overload]
        except (KeyError, TypeError, ValueError):
            return None
        return [start] if start >= 0 else None
    raw = data.get("lines")
    if not isinstance(raw, list) or len(raw) != len(proposal.hunks):
        return None
    try:
        starts = [int(value) - 1 for value in raw]
    except (TypeError, ValueError):
        return None
    return starts if all(start >= 0 for start in starts) else None


def _post_apply_spans(
    hunks: tuple[ProposalHunk, ...],
    starts: list[int],
) -> list[tuple[int, int, ProposalHunk]] | None:
    """Диапазоны ``[start, end)`` каждого блока в файле сразу после ``apply`` (по возрастанию)."""
    ordered = sorted(zip(starts, hunks), key=lambda item: item[0])
    spans: list[tuple[int, int, ProposalHunk]] = []
    prev_end = 0
    delta = 0
    for start, hunk in ordered:
        if start < prev_end:
            return None
        prev_end = start + len(hunk.before)
        after_start = start + delta
        after_end = after_start + len(hunk.after)
        delta += len(hunk.after) - len(hunk.before)
        spans.append((after_start, after_end, hunk))
    return spans


def _record_state(proposal: Proposal, target: Path, files: ProposalFiles) -> str | None:
    """Состояние правки по записи применения: None — записи (этого предложения) нет.

    По содержимому БЫЛО/СТАЛО нельзя отличить «уже применено» от «такой же
    фрагмент есть рядом» (три ``click()`` подряд, правка убирает один), поэтому
    применение записывается. Пока запись есть, действует правило: **близость
    файла к какой-либо версии доказательством отката не служит.** Чужая
    правка может вернуть часть удалённого (после двух ``click()`` добавили
    ``focus(); click()`` — файл ближе к исходному, но правку никто не откатывал).

    * хэш файла == ``sha_after`` — ``applied``; == ``sha_before`` — ``not_applied``
      (файл побайтно исходный);
    * файл менялся: ``applied`` только при строгом доказательстве (см.
      :func:`_untouched`): для каждого блока правки все отличия лежат по одну
      сторону от его строк, и исходный файл этому условию не удовлетворяет
      (иначе оно ничего не доказывает — так у правки-удаления);
    * иначе ``unknown``: повтор возможен лишь по явной просьбе пользователя
      (``apply --repeat``). Откат вручную вместе с другими правками сюда тоже
      относится: отличить его от чужой правки по файлу нельзя.
    """
    data = _load_record(files.record)
    if data is None or data.get("proposal") != _proposal_hash(proposal):
        return None
    try:
        current = hashlib.sha256(target.read_bytes()).hexdigest()
    except OSError:
        return "unknown"
    if current == data["sha_after"]:
        return "applied"
    if current == data["sha_before"]:
        return "not_applied"
    try:
        current_lines = _normalize(_read_source(target)).split("\n")
    except (OSError, SourceEncodingError):
        return "unknown"
    starts = _record_starts(proposal, data)
    if starts is None:
        return "unknown"
    spans = _post_apply_spans(proposal.hunks, starts)
    if spans is None:
        return "unknown"
    versions = _known_versions(proposal, data, files, starts)
    if versions is None:
        # Надёжной копии нет (удалена, повреждена): верим только СТАЛО ровно на записанных строках.
        return (
            "applied"
            if all(after_start in find_block(current_lines, hunk.after) for after_start, _, hunk in spans)
            else "unknown"
        )
    applied_lines, without_each = versions
    # Каждый блок проверяется независимо против версии, где откатили ТОЛЬКО этот блок:
    # иначе другой оставшийся блок сломал бы суффикс/префикс исходного файла и скрыл бы
    # частичный ручной откат блока-удаления (ревью Codex).
    if all(
        _untouched(applied_lines, current_lines, start, end)
        and not _untouched(applied_lines, without_k, start, end)
        for (start, end, _), without_k in zip(spans, without_each)
    ):
        return "applied"
    return "unknown"


def _known_versions(
    proposal: Proposal,
    data: dict[str, object],
    files: ProposalFiles,
    starts: list[int],
) -> tuple[list[str], list[list[str]]] | None:
    """(файл сразу после apply, [версия без блока k для каждого блока по возрастанию строк])."""
    if not files.backup.is_file():
        return None
    try:
        original = files.backup.read_bytes()
    except OSError:
        return None
    try:
        text = original.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    original_lines = _normalize(text).split("\n")
    ordered = sorted(zip(starts, proposal.hunks), key=lambda item: item[0])
    prev_end = 0
    for start, hunk in ordered:
        if start < prev_end or start + len(hunk.before) > len(original_lines):
            return None
        prev_end = start + len(hunk.before)
    edits = [(start, len(hunk.before), hunk.after) for start, hunk in ordered]
    rebuilt = _splice_all(text, edits)
    encoding = "utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8"
    if hashlib.sha256(rebuilt.encode(encoding)).hexdigest() != data["sha_after"]:
        return None  # копия не та, что была при apply
    applied_lines = _normalize(rebuilt).split("\n")
    if len(edits) == 1:
        without_each = [original_lines]
    else:
        without_each = [
            _normalize(_splice_all(text, [*edits[:idx], *edits[idx + 1:]])).split("\n")
            for idx in range(len(edits))
        ]
    return applied_lines, without_each


def _untouched(base: list[str], current: list[str], start: int, end: int) -> bool:
    """Строки ``base[start:end]`` целы в ``current``: все отличия лежат по одну сторону от них.

    Общий начальный кусок версий покрывает участок (правили только ниже) либо
    общий конечный кусок покрывает его вместе со всем, что после (правили только
    выше, номера строк сдвинулись). Сопоставления «строка к строке» нет намеренно:
    в повторяющемся коде оно принимает соседнюю копию за наш участок.
    """
    limit = min(len(base), len(current))
    prefix = 0
    while prefix < limit and base[prefix].rstrip() == current[prefix].rstrip():
        prefix += 1
    if prefix >= end:
        return True
    suffix = 0
    while suffix < limit and base[-1 - suffix].rstrip() == current[-1 - suffix].rstrip():
        suffix += 1
    return suffix >= len(base) - start


# ---------------------------------------------------------------------------
# Файлы: чтение, построчные окончания, атомарная запись
# ---------------------------------------------------------------------------


def _read_source(path: Path) -> str:
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SourceEncodingError(
            f"файл «{path.name}» не в кодировке UTF-8 — скилл такие файлы не правит. "
            "Ответь «РЕШЕНИЕ: не трогать» и опиши правку словами в «ПОЧЕМУ:»"
        ) from exc


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _splice(text: str, start: int, count: int, after: list[str]) -> str:
    """Заменить ``count`` строк с номера ``start`` на ``after``, сохранив окончания строк.

    Оставшиеся строки не трогаются вообще (в файле может быть смесь ``\\n`` и
    ``\\r\\n``); новым строкам достаются окончания заменяемых, лишним — ближайшее
    непустое окончание блока.
    """
    parts = re.split(r"(\r\n|\r|\n)", text)
    lines, endings = parts[0::2], [*parts[1::2], ""]  # у последней строки может не быть перевода
    dominant = next((ending for ending in endings if ending), "\n")
    last_ending = endings[start + count - 1]
    fill = last_ending or dominant
    new_endings = [
        endings[start + i] if i < count - 1 and endings[start + i] else fill
        for i in range(len(after) - 1)
    ]
    new_endings.append(last_ending)
    lines[start:start + count] = after
    endings[start:start + count] = new_endings
    return "".join(line + ending for line, ending in zip(lines, endings))


def _splice_all(text: str, edits: list[tuple[int, int, list[str]]]) -> str:
    """Применить набор неперекрывающихся замен снизу вверх, не сдвигая верхние индексы."""
    updated = text
    for start, count, after in sorted(edits, key=lambda item: item[0], reverse=True):
        updated = _splice(updated, start, count, after)
    return updated


def _archive_backup(backup: Path) -> None:
    """Прежняя резервная копия уходит в ``NN.orig.1``, ``.2``, … — существующие версии не затираются.

    ``NN.orig`` всегда последняя (её возвращает ``revert``), а самая первая
    исходная версия остаётся в ``NN.orig.1``, сколько бы повторов ни было.
    """
    if not backup.exists():
        return
    number = 1
    while backup.with_name(f"{backup.name}.{number}").exists():
        number += 1
    os.replace(backup, backup.with_name(f"{backup.name}.{number}"))


def _excerpt(lines: list[str], line: int | None) -> str:
    center = (line or 1) - 1
    start = max(0, center - CONTEXT_LINES)
    end = min(len(lines), center + CONTEXT_LINES + 1)
    return "\n".join(f"{number + 1:>5}: {lines[number]}" for number in range(start, end))


def _strip_comments(code: str, *, file_path: str | None = None) -> str:
    """Код без комментариев с учётом языка файла; в строках (``"#total"``, URL) ничего не режется."""
    suffix = Path(file_path).suffix.lower() if file_path else ""
    allow_slash = suffix not in _HASH_COMMENT_EXTS
    allow_hash = suffix not in _SLASH_COMMENT_EXTS
    out: list[str] = []
    quote = ""
    index, size = 0, len(code)
    while index < size:
        char = code[index]
        pair = code[index:index + 2]
        if quote:
            out.append(char)
            if char == "\\" and index + 1 < size:
                out.append(code[index + 1])
                index += 1
            elif char == quote or (char == "\n" and quote != "`"):
                quote = ""
        elif char in "\"'`":
            quote = char
            out.append(char)
        elif allow_slash and pair == "/*":
            end = code.find("*/", index + 2)
            index = size if end == -1 else end + 1
            out.append(" ")
        elif (allow_slash and pair == "//") or (
            allow_hash and char == "#" and not (index > 0 and code[index - 1] == ".")
        ):
            end = code.find("\n", index)
            index = size if end == -1 else end - 1
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _trim(lines: list[str]) -> list[str]:
    while lines and not lines[0].strip():
        lines = lines[1:]
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    return lines
