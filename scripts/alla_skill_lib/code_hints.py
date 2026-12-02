"""Подсказки, где в проекте автотестов искать код упавшего теста.

Скилл лежит в проекте автотестов, поэтому по ``full_name`` теста и кадрам
стека можно найти исходник и строку. Это экономит агенту поиск: он сразу
открывает 1–3 нужных файла, а не обходит весь репозиторий.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePath

SOURCE_EXTENSIONS = frozenset({
    ".java", ".kt", ".kts", ".groovy", ".scala",
    ".py", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs",
    ".cs", ".go", ".rb", ".rs", ".php", ".feature",
})
SKIP_DIRS = frozenset({
    ".git", ".qwen", ".idea", ".vscode", ".gradle", ".mvn", ".venv", "venv",
    "node_modules", "build", "target", "out", "dist", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "allure-results",
    "allure-report", "alla-reports",
    # Копии кода приложения расширения sut-code: os.walk не читает их .gitignore, и pom.xml
    # копии делал проект многомодульным, а её исходники вытесняли автотесты из индекса.
    ".alla-sut",
})
# Не ``.kts``: это ещё и скрипты сборки (``build.gradle.kts``), а не тесты.
JVM_EXTENSIONS = frozenset({".java", ".kt", ".groovy", ".scala"})
MAX_INDEXED_FILES = 50_000
MAX_SCANNED_BYTES = 1_000_000

_JAVA_FRAME_RE = re.compile(r"^\s*at\s+(?:[\w.$-]+/)?([\w.$<>]+)\((\w[\w$-]*\.\w+):(\d+)\)")
_PATH_FRAME_RE = re.compile(
    r"""(?:File\s+"(?P<py>[^"]+)",\s+line\s+(?P<pyline>\d+))"""
    r"""|(?:\bin\s+(?P<cs>(?:[A-Za-z]:)?[^\r\n:]+?\.\w+):line\s+(?P<csline>\d+))"""
    r"""|(?:(?P<colon>(?:[A-Za-z]:)?[^\s:()]+\.\w+):(?P<colonline>\d+):\s*in\s+)"""
    r"""|(?:(?P<go>(?:[A-Za-z]:)?[^\s:()]+\.go):(?P<goline>\d+)(?:\s+\+0x[0-9a-fA-F]+)?\s*$)"""
    r"""|(?:\(?(?P<js>(?:[A-Za-z]:)?[^\s():]+\.\w+):(?P<jsline>\d+)(?::\d+)?\)?\s*$)"""
)
_PARAMS_RE = re.compile(r"\[.*\]$|\(.*\)$")
_EXT_ALT = "|".join(re.escape(ext) for ext in sorted(SOURCE_EXTENSIONS, key=len, reverse=True))
# Путь к исходнику в начале full_name (Jest, Vitest, Cypress, Cucumber/Karate):
# «file.test.js#suite test», «spec.ts > test name», «offers.cy.ts Suite», «dwh.feature: Scenario».
_FILE_FULL_NAME_RE = re.compile(
    rf"^(?P<path>(?:[A-Za-z]:)?[^\s#:>]+(?:{_EXT_ALT}))(?P<rest>$|(?:[\s#:]|\s*>).*)"
)
_SPACED_FILE_FULL_NAME_RE = re.compile(
    rf"^(?P<path>(?:[A-Za-z]:)?[^#:>]+?(?:{_EXT_ALT}))(?P<rest>#.*|:.*|\s+>\s+.*)"
)
_IDENT_RE = re.compile(r"[\w$]+")
_LINE_REST_RE = re.compile(r"^:(\d+)(?:$|\D)")


@dataclass(frozen=True)
class CodeHint:
    """Файл проекта (путь относительно корня) и, если известна, строка."""

    path: str
    line: int | None
    reason: str

    def render(self) -> str:
        location = f"{self.path}:{self.line}" if self.line else self.path
        return f"{location} — {self.reason}"


class ProjectIndex:
    """Ленивый индекс исходников проекта по имени файла без расширения."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._by_stem: dict[str, list[PurePath]] | None = None
        self._lines_cache: dict[PurePath, list[str] | None] = {}

    def _build(self) -> dict[str, list[PurePath]]:
        index: dict[str, list[PurePath]] = {}
        count = 0
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for filename in filenames:
                path = PurePath(filename)
                if path.suffix not in SOURCE_EXTENSIONS:
                    continue
                rel = PurePath(os.path.relpath(os.path.join(dirpath, filename), self.root))
                index.setdefault(path.stem, []).append(rel)
                count += 1
                if count >= MAX_INDEXED_FILES:
                    return index
        return index

    def _by_stem_index(self) -> dict[str, list[PurePath]]:
        if self._by_stem is None:
            self._by_stem = self._build()
        return self._by_stem

    def candidates(self, stem: str) -> list[PurePath]:
        return self._by_stem_index().get(stem, [])

    def source_paths(self) -> Iterator[PurePath]:
        """Все проиндексированные исходники (пути от корня проекта)."""
        for paths in self._by_stem_index().values():
            yield from paths

    def best_matches(self, parts: tuple[str, ...], *, need_suffix: int = 1) -> list[PurePath]:
        """Все файлы, путь которых одинаково лучше всех совпадает с ``parts`` по хвосту.

        ``parts`` — компоненты пути (последний — имя файла, расширение может
        отсутствовать). Совпадение только по имени файла принимается, если
        кандидат единственный. Больше одного файла — совпадение неоднозначно
        (одинаковый класс в разных модулях); пусто — ничего подходящего.
        """
        if not parts:
            return []
        name = parts[-1]
        stem = PurePath(name).stem if PurePath(name).suffix else name
        best: list[PurePath] = []
        best_score = 0
        for candidate in self.candidates(stem):
            if PurePath(name).suffix and candidate.name != name:
                continue
            score = _common_tail(candidate.with_suffix("").parts, _strip_suffix(parts))
            if score > best_score:
                best, best_score = [candidate], score
            elif score == best_score and score > 0:
                best.append(candidate)
        if not best or best_score < need_suffix:
            return []
        if len(best) > 1 and best_score == 1:
            return []
        return best

    def best_match(self, parts: tuple[str, ...], *, need_suffix: int = 1) -> PurePath | None:
        """Первый из лучших файлов (для подсказки, где искать код, этого достаточно)."""
        matches = self.best_matches(parts, need_suffix=need_suffix)
        return matches[0] if matches else None

    def _file_lines(self, rel: PurePath) -> list[str] | None:
        if rel not in self._lines_cache:
            path = self.root / rel
            try:
                if path.stat().st_size > MAX_SCANNED_BYTES:
                    self._lines_cache[rel] = None
                else:
                    text = path.read_text(encoding="utf-8", errors="replace")
                    self._lines_cache[rel] = text.splitlines()
            except OSError:
                self._lines_cache[rel] = None
        return self._lines_cache[rel]

    def find_line(self, rel: PurePath, symbol: str) -> int | None:
        """Первая строка, где ``symbol`` встречается как вызов/объявление."""
        lines = self._file_lines(rel)
        if lines is None:
            return None
        pattern = re.compile(rf"\b{re.escape(symbol)}\b\s*[(:=]")
        for number, line in enumerate(lines, start=1):
            if pattern.search(line):
                return number
        return None


def hints_for_cluster(
    index: ProjectIndex,
    full_names: list[str],
    frames: list[str],
    *,
    limit: int = 3,
) -> list[CodeHint]:
    """До ``limit`` подсказок: сам тест по ``full_name``, затем кадры стека."""
    hints: list[CodeHint] = []
    seen: set[str] = set()

    def add(hint: CodeHint | None) -> None:
        if hint is not None and hint.path not in seen and len(hints) < limit:
            seen.add(hint.path)
            hints.append(hint)

    if full_names:
        add(_hint_from_full_name(index, full_names[0]))
    for frame in frames:
        add(_hint_from_frame(index, frame))
    for full_name in full_names[1:]:
        add(_hint_from_full_name(index, full_name))
    return hints


def sources_of_test(index: ProjectIndex, full_name: str) -> list[PurePath]:
    """Исходники теста по ``full_name`` (пути от корня проекта).

    Пусто — не нашёлся; больше одного — неоднозначно (одинаковый класс в
    разных модулях).
    """
    return _match_full_name(index, full_name).paths


@dataclass(frozen=True)
class JvmTest:
    """JVM-тест для запуска по имени: исходник, класс с пакетом и метод."""

    source: PurePath
    class_name: str
    method: str


def jvm_test_of(index: ProjectIndex, full_name: str) -> JvmTest | str:
    """Класс и метод JVM-теста по ``full_name``; не вышло — причина словами.

    Нужен один исходник ``.java/.kt/.groovy/.scala`` и метод, видный в имени:
    ``ru.x.OrderTest.create`` или ``ru.x.OrderTest#create``. Класс берётся из
    ``full_name`` (с пакетом), а не из пути файла: папки не обязаны повторять пакет.
    """
    if "::" in full_name:
        return "не JVM-тест"
    if "$" in full_name:
        return "вложенный класс — пока не поддерживается"
    found = _match_full_name(index, full_name)
    if not found.paths:
        found = _match_by_package(index, full_name)
    if not found.paths:
        return "исходник теста не найден"
    if len(found.paths) > 1:
        return "исходник теста неоднозначен: " + ", ".join(p.as_posix() for p in found.paths)
    source = found.paths[0]
    if source.suffix not in JVM_EXTENSIONS:
        return "не JVM-тест"
    if not found.class_parts or not found.symbol or not found.method_is_last:
        return "метод теста не виден в имени"
    return JvmTest(source, ".".join(found.class_parts), found.symbol)


_PACKAGE_RE = re.compile(r"^\s*package\s+([\w.]+)", re.MULTILINE)


def _match_by_package(index: ProjectIndex, full_name: str) -> _FullNameMatch:
    """JVM-исходник, чьи папки не повторяют пакет (``src/test/kotlin/OrderTest.kt``).

    Берётся единственный файл с именем класса и тем же ``package``, что в ``full_name``:
    компилятору (и Maven) папки не важны, а по одному имени файла класс неоднозначен.
    """
    dotted, _, method = full_name.strip().partition("#")
    parts = [p for p in _PARAMS_RE.sub("", dotted).split(".") if p]
    symbol = _PARAMS_RE.sub("", method)
    class_parts = parts if symbol else parts[:-1]
    symbol = symbol or (parts[-1] if parts else "")
    if not class_parts or not symbol:
        return _FullNameMatch([])
    package = ".".join(class_parts[:-1])
    matches = [path for path in index.candidates(class_parts[-1])
               if path.suffix in JVM_EXTENSIONS and _package_of(index.root / path) == package]
    if len(matches) != 1:
        return _FullNameMatch(matches if len(matches) > 1 else [])
    return _FullNameMatch(matches, tuple(class_parts), symbol, True)


def _package_of(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            head = handle.read(MAX_SCANNED_BYTES)
    except OSError:
        return ""
    found = _PACKAGE_RE.search(head)
    return found.group(1) if found else ""


@dataclass(frozen=True)
class _FullNameMatch:
    """Совпадение ``full_name``: исходники, части имени класса и метод.

    ``method_is_last`` — метод стоит сразу после класса (``Class.method``,
    ``Class#method``), а не через вложенные части имени.
    """

    paths: list[PurePath]
    class_parts: tuple[str, ...] = ()
    symbol: str | None = None
    method_is_last: bool = False
    line: int | None = None


def _match_file_full_name(index: ProjectIndex, full_name: str) -> _FullNameMatch | None:
    """Путь к исходнику в начале ``full_name`` (Jest, Vitest, Cypress, Cucumber/Karate)."""
    matched = _FILE_FULL_NAME_RE.match(full_name) or _SPACED_FILE_FULL_NAME_RE.match(full_name)
    if not matched:
        return None
    raw_path = matched.group("path").strip()
    rest = matched.group("rest")
    matches = index.best_matches(PurePath(raw_path.replace("\\", "/")).parts)
    line: int | None = None
    symbol: str | None = None
    line_match = _LINE_REST_RE.match(rest)
    if line_match:
        line = int(line_match.group(1))
    elif rest.startswith("#"):
        candidate = _PARAMS_RE.sub("", rest[1:]).strip()
        if _IDENT_RE.fullmatch(candidate):
            symbol = candidate
    return _FullNameMatch(matches, symbol=symbol, line=line)


def _match_full_name(index: ProjectIndex, full_name: str) -> _FullNameMatch:
    """Исходники теста и имя метода (если оно видно в ``full_name``)."""
    full_name = full_name.strip()
    if not full_name:
        return _FullNameMatch([])
    if "::" in full_name:
        # pytest node id: tests/api/test_x.py::TestClass::test_method[param]
        file_part, *rest = full_name.split("::")
        file_part = file_part.strip()
        if not file_part or (" " in file_part and PurePath(file_part).suffix not in SOURCE_EXTENSIONS):
            return _FullNameMatch([])
        matches = index.best_matches(PurePath(file_part.replace("\\", "/")).parts)
        symbol = _PARAMS_RE.sub("", rest[-1]) if rest else None
        return _FullNameMatch(matches, symbol=symbol)
    file_match = _match_file_full_name(index, full_name)
    if file_match is not None:
        return file_match
    # ru.x.y.TestClass#method, ru.x.y.TestClass.method, tests.test_x.TestC.test_m
    dotted, _, method = full_name.partition("#")
    cleaned_dotted = _PARAMS_RE.sub("", dotted).strip()
    cleaned_method = _PARAMS_RE.sub("", method).strip()
    if " " in cleaned_dotted or " " in cleaned_method:
        return _FullNameMatch([])
    parts = [p for p in cleaned_dotted.split(".") if p]
    symbol = cleaned_method or None
    method_is_last = symbol is not None
    for end in range(len(parts), 0, -1):
        matches = index.best_matches(tuple(parts[:end]), need_suffix=min(2, end))
        if matches:
            if symbol:
                method_is_last = end == len(parts)
            elif end < len(parts):
                method_is_last = end == len(parts) - 1
                symbol = parts[end] if method_is_last else parts[-1]
            return _FullNameMatch(matches, tuple(parts[:end]), symbol, method_is_last)
    return _FullNameMatch([], symbol=symbol)


def _hint_from_full_name(index: ProjectIndex, full_name: str) -> CodeHint | None:
    found = _match_full_name(index, full_name)
    if not found.paths:
        return None
    match = found.paths[0]
    line = found.line
    if line is None and found.symbol:
        line = index.find_line(match, found.symbol)
    return CodeHint(match.as_posix(), line, "код теста (по full_name)")


def _hint_from_frame(index: ProjectIndex, frame: str) -> CodeHint | None:
    java = _JAVA_FRAME_RE.match(frame)
    if java:
        qualified, filename, line = java.groups()
        package = qualified.split(".")[:-2]
        match = index.best_match((*package, filename), need_suffix=1)
        if match is None:
            return None
        return CodeHint(match.as_posix(), int(line), "кадр стека")
    found = _PATH_FRAME_RE.search(frame)
    if not found:
        return None
    raw_path: str | None = None
    line_str: str | None = None
    for path_key, line_key in (
        ("py", "pyline"),
        ("cs", "csline"),
        ("colon", "colonline"),
        ("go", "goline"),
        ("js", "jsline"),
    ):
        raw_path = found.group(path_key)
        if raw_path:
            line_str = found.group(line_key)
            break
    if not raw_path:
        return None
    parts = PurePath(raw_path.replace("\\", "/")).parts
    match = index.best_match(parts, need_suffix=1)
    if match is None:
        return None
    return CodeHint(match.as_posix(), int(line_str) if line_str else None, "кадр стека")


def _strip_suffix(parts: tuple[str, ...]) -> tuple[str, ...]:
    if not parts:
        return parts
    return (*parts[:-1], PurePath(parts[-1]).stem if PurePath(parts[-1]).suffix else parts[-1])


def _common_tail(left: tuple[str, ...], right: tuple[str, ...]) -> int:
    count = 0
    for a, b in zip(reversed(left), reversed(right)):
        if a != b:
            break
        count += 1
    return count
