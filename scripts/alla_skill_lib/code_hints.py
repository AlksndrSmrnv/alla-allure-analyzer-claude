"""Подсказки, где в проекте автотестов искать код упавшего теста.

Скилл лежит в проекте автотестов, поэтому по ``full_name`` теста и кадрам
стека можно найти исходник и строку. Это экономит агенту поиск: он сразу
открывает 1–3 нужных файла, а не обходит весь репозиторий.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath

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
_JS_EXTENSIONS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
MAX_INDEXED_FILES = 50_000
MAX_SCANNED_BYTES = 1_000_000
DEFAULT_HINTS_LIMIT = 6

# Java 9+ StackTraceElement: «[classloader/][module[@version]/]pkg.Class$Inner.method(File.java:42)»,
# включая двойной слеш («app//...»), версии модулей («mod@1.0/...») и Kotlin-имена методов с пробелами.
_JAVA_FRAME_RE = re.compile(
    r"^\s*at\s+(?:[\w.$-]*(?:@[\w.+-]+)?/)*([\w.$<>]+(?:\.[^.()]+)?)\((\w[\w$-]*\.\w+):(\d+)\)"
)
_EXTERNAL_JVM_PREFIXES = (
    "java.", "javax.", "jakarta.", "jdk.", "sun.", "com.sun.",
    "kotlin.", "kotlinx.", "scala.", "groovy.", "org.codehaus.groovy.",
    "org.junit.", "junit.", "org.testng.", "org.opentest4j.",
    "org.assertj.", "org.hamcrest.", "io.qameta.", "org.aspectj.",
    "org.apache.", "org.springframework.", "io.restassured.", "com.codeborne.",
    "org.openqa.", "io.github.bonigarcia.", "net.bytebuddy.", "org.mockito.",
    "com.fasterxml.", "io.netty.", "reactor.", "okhttp3.", "retrofit2.", "feign.",
    "org.gradle.", "worker.org.gradle.", "org.slf4j.", "ch.qos.",
    "org.awaitility.", "io.cucumber.", "cucumber.", "com.google.", "org.jboss.",
    "io.micrometer.", "org.jetbrains.", "lombok.", "javafx.",
)
_JVM_IMPORT_RE = re.compile(
    r"^\s*import\s+(?:static\s+)?([\w.]+(?:\.\*)?)(?:\s+as\s+\w+)?\s*;?\s*$"
)
_PASCAL_IDENT_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]{2,})\b")
_PY_FROM_IMPORT_RE = re.compile(
    r"^\s*from\s+(\.*[\w.]*)\s+import\s+(.+?)\s*$"
)
_PY_IMPORT_RE = re.compile(r"^\s*import\s+(.+?)\s*$")
_JS_IMPORT_RE = re.compile(
    r"""(?:\b(?:import|export)\s+(?:(?:\{[^}'";]{0,500}\}|[^'"\n;]{0,200})\s+from\s+)?"""
    r"""|\brequire\s*\(\s*)["'](\.\.?/[^"'?#\n]+)["']"""
)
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
        self._root_resolved = root.resolve()
        self._by_stem: dict[str, list[PurePath]] | None = None
        self._lines_cache: dict[PurePath, list[str] | None] = {}
        self._safe_cache: dict[PurePath, bool] = {}

    def is_safe_path(self, rel: PurePath) -> bool:
        """Канонический путь файла лежит внутри корня проекта и вне ``SKIP_DIRS``."""
        cached = self._safe_cache.get(rel)
        if cached is not None:
            return cached
        try:
            resolved = (self.root / rel).resolve()
            safe = (
                self._root_resolved in resolved.parents
                and resolved.is_file()
                and not any(
                    part in SKIP_DIRS
                    for part in resolved.relative_to(self._root_resolved).parts
                )
            )
        except (OSError, ValueError, RuntimeError):
            safe = False
        self._safe_cache[rel] = safe
        return safe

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
            if not self.is_safe_path(candidate):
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
            if not self.is_safe_path(rel):
                self._lines_cache[rel] = None
                return None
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

    def find_line(self, rel: PurePath, symbol: str, *, within: str | None = None) -> int | None:
        """Первая строка, где ``symbol`` встречается как вызов/объявление или Kotlin/DisplayName."""
        lines = self._file_lines(rel)
        if lines is None:
            return None
        clean = symbol.strip().strip("`").strip()
        if not clean:
            return None
        patterns: list[re.Pattern[str]] = [
            re.compile(rf"`{re.escape(clean)}`\s*[(:=]"),
        ]
        if " " not in clean:
            patterns.append(re.compile(rf"\b{re.escape(clean)}\b\s*[(:=]"))
            patterns.append(re.compile(rf"""@DisplayName\s*\(\s*["']{re.escape(clean)}["']\s*\)"""))
        else:
            patterns.append(re.compile(rf"""["']{re.escape(clean)}["']"""))

        start_idx = 0
        if within:
            class_re = re.compile(rf"\b(?:class|object)\s+{re.escape(within)}\b")
            for idx, line in enumerate(lines):
                if class_re.search(line):
                    start_idx = idx
                    break

        def _scan(from_idx: int, to_idx: int) -> int | None:
            for pattern in patterns:
                for idx in range(from_idx, to_idx):
                    if pattern.search(lines[idx]):
                        return idx + 1
            return None

        if start_idx > 0:
            hit = _scan(start_idx, len(lines))
            if hit is not None:
                return hit
        return _scan(0, len(lines))


def hints_for_cluster(
    index: ProjectIndex,
    full_names: list[str],
    frames: list[str],
    *,
    limit: int = DEFAULT_HINTS_LIMIT,
) -> list[CodeHint]:
    """До ``limit`` подсказок: тест по ``full_name``, кадры стека, 1-hop хелперы/шаги/DTO."""
    hints: list[CodeHint] = []
    seen: set[str] = set()

    def add(hint: CodeHint | None) -> bool:
        if hint is not None and hint.path not in seen and len(hints) < limit:
            seen.add(hint.path)
            hints.append(hint)
            return True
        return False

    if full_names:
        add(_hint_from_full_name(index, full_names[0]))
    for frame in frames:
        add(_hint_from_frame(index, frame))
    for full_name in full_names[1:3]:
        add(_hint_from_full_name(index, full_name))
    # 1-hop локальные хелперы/шаги/DTO, импортированные или используемые найденным тестом
    # (строго внутри проиндексированных исходников проекта — сохраняет listed_code_only).
    base_hints = list(hints)
    for base in base_hints:
        if len(hints) >= limit:
            break
        for helper_hint in _one_hop_hints(index, base):
            add(helper_hint)
            if len(hints) >= limit:
                break
    for full_name in full_names[3:]:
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
    cleaned_dotted = _PARAMS_RE.sub("", dotted).strip()
    cleaned_method = _PARAMS_RE.sub("", method).strip()
    parts = [p for p in cleaned_dotted.split(".") if p]
    max_end = len(parts) if cleaned_method else len(parts) - 1
    for end in range(max_end, 1, -1):
        class_parts = parts[:end]
        if any(" " in part for part in class_parts):
            continue
        outer, _, inner = class_parts[-1].partition("$")
        if not outer:
            continue
        package = ".".join(class_parts[:-1])
        matches = [
            path for path in index.candidates(outer)
            if path.suffix in JVM_EXTENSIONS
            and index.is_safe_path(path)
            and _package_of(index.root / path) == package
        ]
        if not matches:
            continue
        if len(matches) != 1:
            return _FullNameMatch(matches)
        symbol, method_is_last = _extract_symbol(parts, end, cleaned_dotted, cleaned_method)
        if not symbol:
            return _FullNameMatch([])
        nested = inner.split("$")[-1] if inner else None
        return _FullNameMatch(
            matches, tuple(class_parts), symbol, method_is_last, nested_class=nested
        )
    return _FullNameMatch([])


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
    nested_class: str | None = None


def _extract_symbol(
    parts: list[str],
    end: int,
    cleaned_dotted: str,
    cleaned_method: str,
) -> tuple[str | None, bool]:
    """Имя метода (включая Kotlin backtick / display names с пробелами) после ``parts[:end]``."""
    if cleaned_method:
        return cleaned_method, end == len(parts)
    if end >= len(parts):
        return None, False
    tail = parts[end:]
    if len(tail) == 1:
        return tail[0], True
    if " " in tail[0]:
        prefix = ".".join(parts[:end]) + "."
        if cleaned_dotted.startswith(prefix):
            return cleaned_dotted[len(prefix):], True
        return ".".join(tail), True
    return tail[-1], False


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
    # ru.x.y.TestClass#method, ru.x.y.TestClass$Nested.method,
    # ru.x.y.TestClass.create order returns 201, tests.test_x.TestC.test_m
    dotted, _, method = full_name.partition("#")
    cleaned_dotted = _PARAMS_RE.sub("", dotted).strip()
    cleaned_method = _PARAMS_RE.sub("", method).strip()
    parts = [p for p in cleaned_dotted.split(".") if p]
    symbol = cleaned_method or None
    for end in range(len(parts), 0, -1):
        class_parts = parts[:end]
        if any(" " in part for part in class_parts):
            continue
        outer, _, inner = class_parts[-1].partition("$")
        if not outer:
            continue
        lookup = (*class_parts[:-1], outer)
        matches = index.best_matches(lookup, need_suffix=min(2, end))
        if matches:
            found_symbol, method_is_last = _extract_symbol(parts, end, cleaned_dotted, cleaned_method)
            nested = inner.split("$")[-1] if inner else None
            return _FullNameMatch(
                matches, tuple(class_parts), found_symbol, method_is_last, nested_class=nested
            )
    return _FullNameMatch([], symbol=symbol)


def _hint_from_full_name(index: ProjectIndex, full_name: str) -> CodeHint | None:
    found = _match_full_name(index, full_name)
    if not found.paths:
        found = _match_by_package(index, full_name)
    if not found.paths:
        return None
    match = found.paths[0]
    line = found.line
    if line is None and found.symbol:
        line = index.find_line(match, found.symbol, within=found.nested_class)
    if line is None and found.nested_class:
        line = index.find_line(match, found.nested_class)
    return CodeHint(match.as_posix(), line, "код теста (по full_name)")


def _hint_from_frame(index: ProjectIndex, frame: str) -> CodeHint | None:
    java = _JAVA_FRAME_RE.match(frame)
    if java:
        qualified, filename, line = java.groups()
        package = qualified.split(".")[:-2]
        match = index.best_match((*package, filename), need_suffix=1)
        if match is None and package and PurePath(filename).suffix in JVM_EXTENSIONS:
            pkg_str = ".".join(package)
            pkg_matches = [
                path for path in index.candidates(PurePath(filename).stem)
                if path.name == filename
                and index.is_safe_path(path)
                and _package_of(index.root / path) == pkg_str
            ]
            if len(pkg_matches) == 1:
                match = pkg_matches[0]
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


def _one_hop_hints(index: ProjectIndex, source: CodeHint) -> list[CodeHint]:
    """1-hop локальные хелперы/шаги/DTO, импортированные или используемые файлом ``source``."""
    rel = PurePath(source.path)
    lines = index._file_lines(rel)
    if not lines:
        return []
    if rel.suffix in JVM_EXTENSIONS:
        raw = _jvm_local_refs(index, rel, lines)
    elif rel.suffix == ".py":
        raw = _py_local_refs(index, rel, lines)
    elif rel.suffix in _JS_EXTENSIONS:
        raw = _js_local_refs(index, rel, lines)
    else:
        return []
    if not raw:
        return []
    near_text = ""
    if source.line is not None:
        lo = max(0, source.line - 15)
        hi = min(len(lines), source.line + 30)
        near_text = "\n".join(lines[lo:hi])
    ranked = sorted(
        enumerate(raw),
        key=lambda item: (
            0 if (near_text and re.search(rf"\b{re.escape(item[1][1])}\b", near_text)) else 1,
            item[0],
        ),
    )
    origin = rel.name
    seen: set[PurePath] = {rel}
    result: list[CodeHint] = []
    for _, (target, _token, verb) in ranked:
        if target in seen or not index.is_safe_path(target):
            continue
        seen.add(target)
        result.append(CodeHint(target.as_posix(), None, f"{verb} из {origin}"))
    return result


def _jvm_local_refs(
    index: ProjectIndex, rel: PurePath, lines: list[str]
) -> list[tuple[PurePath, str, str]]:
    """Локальные импорты и прямые ссылки того же пакета / wildcard-импортов в JVM-файле."""
    refs: list[tuple[PurePath, str, str]] = []
    seen: set[PurePath] = {rel}
    own_package = ""
    wildcard_packages: list[str] = []
    body_lines: list[str] = []

    for line in lines:
        pkg = _PACKAGE_RE.match(line)
        if pkg and not own_package:
            own_package = pkg.group(1)
            continue
        imp = _JVM_IMPORT_RE.match(line)
        if imp:
            target_name = imp.group(1)
            if target_name.startswith(_EXTERNAL_JVM_PREFIXES):
                continue
            if target_name.endswith(".*"):
                wildcard_packages.append(target_name[:-2])
                continue
            resolved = _resolve_jvm_import(index, target_name)
            if resolved is not None and resolved not in seen:
                seen.add(resolved)
                refs.append((resolved, resolved.stem, "импорт"))
            continue
        stripped = line.lstrip()
        if stripped.startswith(("//", "/*", "*")):
            continue
        body_lines.append(line)

    search_packages = list(dict.fromkeys(p for p in (own_package, *wildcard_packages) if p))
    seen_idents: set[str] = {rel.stem}
    for line in body_lines:
        code_part = line.split("//", 1)[0]
        for ident in _PASCAL_IDENT_RE.findall(code_part):
            if ident in seen_idents:
                continue
            seen_idents.add(ident)
            candidates = [
                path for path in index.candidates(ident)
                if path.suffix in JVM_EXTENSIONS and path not in seen
            ]
            if not candidates:
                continue
            matched = [
                path for path in candidates
                if path.parent == rel.parent
                or any(_jvm_path_in_package(index, path, pkg, ident) for pkg in search_packages)
            ]
            if len(matched) == 1:
                seen.add(matched[0])
                refs.append((matched[0], ident, "используется"))
    return refs


def _resolve_jvm_import(index: ProjectIndex, qualified: str) -> PurePath | None:
    """Найти локальный JVM-файл по полному имени импорта (полный пакет или ``package`` файла)."""
    parts = tuple(p for p in qualified.split(".") if p)
    if not parts:
        return None
    for candidate_parts in (parts, parts[:-1]) if len(parts) >= 2 else (parts,):
        full_matches = [
            path for path in index.best_matches(candidate_parts, need_suffix=len(candidate_parts))
            if path.suffix in JVM_EXTENSIONS and index.is_safe_path(path)
        ]
        if len(full_matches) == 1:
            return full_matches[0]
        if len(candidate_parts) >= 2:
            package = ".".join(candidate_parts[:-1])
            stem = candidate_parts[-1]
            pkg_matches = [
                path for path in index.candidates(stem)
                if path.suffix in JVM_EXTENSIONS
                and index.is_safe_path(path)
                and _package_of(index.root / path) == package
            ]
            if len(pkg_matches) == 1:
                return pkg_matches[0]
    return None


def _jvm_path_in_package(index: ProjectIndex, path: PurePath, package: str, stem: str) -> bool:
    if not index.is_safe_path(path):
        return False
    pkg_parts = tuple(package.split("."))
    if _common_tail(path.with_suffix("").parts, (*pkg_parts, stem)) >= len(pkg_parts) + 1:
        return True
    return _package_of(index.root / path) == package


def _py_local_refs(
    index: ProjectIndex, rel: PurePath, lines: list[str]
) -> list[tuple[PurePath, str, str]]:
    """Локальные ``import`` / ``from ... import ...`` внутри индекса проекта."""
    refs: list[tuple[PurePath, str, str]] = []
    seen: set[PurePath] = {rel}
    stdlib = sys.stdlib_module_names

    def add_path(path: PurePath | None, token: str) -> bool:
        if path is not None and path.suffix == ".py" and path not in seen and index.is_safe_path(path):
            seen.add(path)
            refs.append((path, token, "импорт"))
            return True
        return False

    for line in lines:
        code_part = line.split("#", 1)[0]
        from_match = _PY_FROM_IMPORT_RE.match(code_part)
        if from_match:
            module, raw_names = from_match.groups()
            names = [
                item.strip().split(" as ", 1)[0].strip()
                for item in raw_names.strip("()").split(",")
                if item.strip() and item.strip() != "*"
            ]
            if module.startswith("."):
                dots = len(module) - len(module.lstrip("."))
                sub = [p for p in module[dots:].split(".") if p]
                base = _ascend_relative(rel.parent, dots - 1)
                if base is None:
                    continue
                if sub:
                    target = _find_indexed_py(index, base.joinpath(*sub))
                    if target is not None and target.name != "__init__.py":
                        add_path(target, sub[-1])
                        continue
                    # Если ``sub`` — пакет (``__init__.py``) или namespace-папка, сначала ищем
                    # названные подмодули ``from .helpers import builder`` → ``helpers/builder.py``.
                    added_sub = False
                    for name in names:
                        if add_path(_find_indexed_py(index, base.joinpath(*sub, name)), name):
                            added_sub = True
                    if not added_sub and target is not None:
                        add_path(target, sub[-1])
                else:
                    for name in names:
                        add_path(_find_indexed_py(index, base / name), name)
            else:
                parts = tuple(p for p in module.split(".") if p)
                if not parts or parts[0] in stdlib:
                    continue
                target = _resolve_py_absolute(index, rel, parts)
                if target is not None and target.name != "__init__.py":
                    add_path(target, parts[-1])
                else:
                    added_sub = False
                    for name in names:
                        if add_path(_resolve_py_absolute(index, rel, (*parts, name)), name):
                            added_sub = True
                    if not added_sub and target is not None:
                        add_path(target, parts[-1])
            continue
        imp_match = _PY_IMPORT_RE.match(code_part)
        if imp_match:
            for item in imp_match.group(1).split(","):
                mod = item.strip().split(" as ", 1)[0].strip()
                parts = tuple(p for p in mod.split(".") if p)
                if not parts or parts[0] in stdlib:
                    continue
                add_path(_resolve_py_absolute(index, rel, parts), parts[-1])
    return refs


def _ascend_relative(base: PurePath, up: int) -> PurePath | None:
    current = base
    for _ in range(up):
        if current == PurePath("."):
            return None
        current = current.parent
    return current


def _find_indexed_py(index: ProjectIndex, target_no_ext: PurePath) -> PurePath | None:
    direct = target_no_ext.with_suffix(".py")
    for candidate in index.candidates(direct.stem):
        if candidate == direct:
            return candidate
    init = target_no_ext / "__init__.py"
    for candidate in index.candidates("__init__"):
        if candidate == init:
            return candidate
    return None


def _resolve_py_absolute(
    index: ProjectIndex, rel: PurePath, parts: tuple[str, ...]
) -> PurePath | None:
    if len(parts) == 1:
        sibling = _find_indexed_py(index, rel.parent / parts[0])
        if sibling is not None:
            return sibling
    matches = [
        path for path in index.best_matches(parts, need_suffix=min(2, len(parts)))
        if path.suffix == ".py"
    ]
    return matches[0] if len(matches) == 1 else None


def _js_local_refs(
    index: ProjectIndex, rel: PurePath, lines: list[str]
) -> list[tuple[PurePath, str, str]]:
    """Относительные ``import`` / ``require`` (``./...``, ``../...``) в JS/TS-файлах."""
    refs: list[tuple[PurePath, str, str]] = []
    seen: set[PurePath] = {rel}
    text = "\n".join(lines)
    for spec in _JS_IMPORT_RE.findall(text):
        normalized = _normalize_rel_posix(rel.parent, spec)
        if normalized is None:
            continue
        resolved = _find_indexed_js(index, normalized)
        if resolved is not None and resolved not in seen:
            seen.add(resolved)
            refs.append((resolved, resolved.stem, "импорт"))
    return refs


def _normalize_rel_posix(base: PurePath, spec: str) -> PurePath | None:
    parts = list(PurePosixPath(base.as_posix()).parts)
    if parts == ["."]:
        parts = []
    for piece in PurePosixPath(spec).parts:
        if piece in ("", "."):
            continue
        if piece == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(piece)
    return PurePath(*parts) if parts else None


def _find_indexed_js(index: ProjectIndex, target: PurePath) -> PurePath | None:
    if target.suffix in _JS_EXTENSIONS:
        for candidate in index.candidates(target.stem):
            if candidate == target:
                return candidate
        return None
    for ext in _JS_EXTENSIONS:
        direct = PurePath(f"{target.as_posix()}{ext}")
        for candidate in index.candidates(direct.stem):
            if candidate == direct:
                return candidate
    for ext in _JS_EXTENSIONS:
        idx_file = target / f"index{ext}"
        for candidate in index.candidates("index"):
            if candidate == idx_file:
                return candidate
    return None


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
