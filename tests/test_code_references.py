"""References with spaces extend, rather than replace, older CODE heuristics."""

from __future__ import annotations

from pathlib import Path

import pytest
import skill_fixtures  # noqa: F401  # добавляет scripts/ в sys.path

from alla_skill_lib.analysis_format import code_ref_errors, parse_analysis


def _errors(root: Path, reference: str) -> list[str]:
    return code_ref_errors(parse_analysis(f"КОД: {reference}\n"), root)


@pytest.mark.parametrize(
    "reference",
    [
        "`src/My Tests/OrderTest.java:2` — метод create",
        '"src/My Tests/OrderTest.java":2 — метод create',
        "'src/My Tests/OrderTest.java:2' — метод create",
        "src/My Tests/OrderTest.java:2 — метод create",
        "см. `src/My Tests/OrderTest.java:2` — метод create",
    ],
)
def test_references_with_spaces_find_the_complete_path(tmp_path: Path, reference: str) -> None:
    target = tmp_path / "src" / "My Tests" / "OrderTest.java"
    target.parent.mkdir(parents=True)
    target.write_text("one\ntwo\n", encoding="utf-8")
    assert _errors(tmp_path, reference) == []


def test_existing_prefix_does_not_absorb_the_description(tmp_path: Path) -> None:
    target = tmp_path / "My Tests" / "OrderTest.java"
    target.parent.mkdir()
    target.write_text("one\ntwo\n", encoding="utf-8")
    assert _errors(tmp_path, "My Tests/OrderTest.java:2 метод create") == []


def test_legacy_prose_method_and_basename_references_still_work(tmp_path: Path) -> None:
    target = tmp_path / "src" / "test" / "OrderTest.java"
    target.parent.mkdir(parents=True)
    target.write_text("line\n" * 42, encoding="utf-8")
    assert _errors(tmp_path, "см. src/test/OrderTest.java:42") == []
    assert _errors(tmp_path, "OrderTest.java метод create") == []
    errors = _errors(tmp_path, "метод orderApi.create() падает")
    assert errors and "не содержит пути к файлу проекта" in errors[0]


def test_quoted_fixture_in_method_call_is_not_treated_as_code_reference(tmp_path: Path) -> None:
    errors = _errors(tmp_path, 'orderApi.create("orders.json") — загрузка фикстуры')
    assert errors and "не содержит пути к файлу проекта" in errors[0]
    assert "orders.json" not in errors[0] or "не найден в проекте" not in errors[0]


def test_quoted_missing_path_is_reported_without_losing_its_prefix(tmp_path: Path) -> None:
    errors = _errors(tmp_path, "`My Tests/Missing.java:1` — нет файла")
    assert errors and "My Tests/Missing.java" in errors[0]


def test_quoted_number_is_checked_against_the_complete_file(tmp_path: Path) -> None:
    target = tmp_path / "My Tests" / "OrderTest.java"
    target.parent.mkdir()
    target.write_text("one\n", encoding="utf-8")
    errors = _errors(tmp_path, '`My Tests/OrderTest.java`:42 — нет строки')
    assert errors and "строка 42 вне файла" in errors[0]


def test_quoted_basename_still_rejects_ambiguity(tmp_path: Path) -> None:
    for folder in ("a", "b"):
        target = tmp_path / folder / "My Test.java"
        target.parent.mkdir()
        target.write_text("one\n", encoding="utf-8")
    errors = _errors(tmp_path, '`My Test.java:1`')
    assert errors and "нескольких файлах" in errors[0]


@pytest.mark.parametrize("quoted", [False, True])
def test_existing_external_spaced_path_is_rejected(tmp_path: Path, quoted: bool) -> None:
    project = tmp_path / "project"
    project.mkdir()
    target = tmp_path / "Private Tests" / "Secret.py"
    target.parent.mkdir()
    target.write_text("private\n", encoding="utf-8")
    reference = "../Private Tests/Secret.py:1"
    if quoted:
        reference = f"`{reference}`"
    errors = _errors(project, reference)
    assert errors and "../Private Tests/Secret.py" in errors[0]


def test_indexed_basename_cannot_follow_a_symlink_outside_the_project(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    external = tmp_path / "Secret.py"
    external.write_text("private\n", encoding="utf-8")
    (project / "src" / "Secret.py").symlink_to(external)
    assert _errors(project, "Secret.py:1")


def test_quoted_description_does_not_override_the_first_reference(tmp_path: Path) -> None:
    (tmp_path / "Real.java").write_text("line\n", encoding="utf-8")
    assert _errors(tmp_path, 'Real.java:1 — compare with "Other.java"') == []
    errors = _errors(tmp_path, 'Missing.java:1 — compare with "Real.java"')
    assert errors and "Missing.java" in errors[0]


def test_config_references_remain_readable(tmp_path: Path) -> None:
    (tmp_path / "playwright.config.ts").write_text("config\n", encoding="utf-8")
    assert _errors(tmp_path, "playwright.config.ts:1 — настройка") == []


# --- code_hints: мультиязычные full_name, кадры стека и кэш find_line ----------


def test_full_name_with_spaces_matches_js_ts_cypress_cucumber_and_params(tmp_path: Path) -> None:
    from alla_skill_lib.code_hints import ProjectIndex, hints_for_cluster

    files = {
        "tests/file.test.js": "describe('suite', () => {\n  it('test name', () => {});\n});\n",
        "tests/spec.ts": "test('test name', () => {});\n",
        "cypress/e2e/offers.cy.ts": "describe('Suite title', () => {});\n",
        "features/dwh.feature": "Feature: DWH\n  Scenario: loads batch\n",
        "src/test/java/ru/company/OrderTest.java": "class OrderTest {\n  void createOrder() {}\n}\n",
    }
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    index = ProjectIndex(tmp_path)
    cases = [
        ("file.test.js#suite test name", "tests/file.test.js"),
        ("spec.ts > test name", "tests/spec.ts"),
        ("offers.cy.ts Suite title", "cypress/e2e/offers.cy.ts"),
        ("dwh.feature: Scenario", "features/dwh.feature"),
        ("features/dwh.feature:2", "features/dwh.feature:2"),
        ("ru.company.OrderTest#createOrder[amount = 100]", "src/test/java/ru/company/OrderTest.java:2"),
    ]
    for full_name, expected in cases:
        hints = hints_for_cluster(index, [full_name], [])
        assert [h.render().split(" — ")[0] for h in hints] == [expected], full_name

    assert hints_for_cluster(index, ["Checkout flow > pays by card"], []) == []


def test_multilingual_stack_frames_resolve_in_project_frames_and_code_hints(
    tmp_path: Path,
) -> None:
    from alla_skill_lib.cluster_task import has_frame_files, project_frames
    from alla_skill_lib.code_hints import ProjectIndex, hints_for_cluster

    files = {
        "src/MyApp.Tests/OrderTests.cs": "class OrderTests {}\n",
        "spec/test.rb": "def run; end\n",
        "tests/test_x.py": "def test_y():\n    pass\n",
        "pkg/foo_test.go": "package pkg\n",
        "tests/sync.rs": "fn test_sync() {}\n",
    }
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    index = ProjectIndex(tmp_path)
    samples = [
        (
            "   at System.Net.Http.HttpClient.SendAsync()\n"
            "   at MyApp.Tests.OrderTests.CreateOrder() in /src/MyApp.Tests/OrderTests.cs:line 52\n",
            "src/MyApp.Tests/OrderTests.cs:52",
        ),
        (
            "  from /usr/lib/ruby/gems/3.2/gems/rspec/core.rb:10:in 'run'\n"
            "  from /app/spec/test.rb:19:in 'test_create'\n",
            "spec/test.rb:19",
        ),
        (
            "/venv/lib/python3.11/site-packages/pkg/mod.py:10: in call\n"
            "tests/test_x.py:58: in test_y\n",
            "tests/test_x.py:58",
        ),
        (
            "\t/usr/local/go/src/testing/testing.go:1595 +0xfe\n"
            "\t/app/pkg/foo_test.go:42 +0x1a4\n",
            "pkg/foo_test.go:42",
        ),
        (
            "             at /rustc/abc/library/core/src/panicking.rs:10:5\n"
            "             at tests/sync.rs:74:9\n",
            "tests/sync.rs:74",
        ),
        (
            "tests/sync.rs:74:9\n",
            "tests/sync.rs:74",
        ),
    ]
    for trace, expected in samples:
        frames = project_frames(trace)
        assert len(frames) == 1, (trace, frames)
        assert has_frame_files(frames), frames
        hints = hints_for_cluster(index, [], frames)
        assert [h.render().split(" — ")[0] for h in hints] == [expected], (trace, hints)


def test_project_index_find_line_caches_file_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import PurePath
    from alla_skill_lib.code_hints import ProjectIndex

    target = tmp_path / "OrderTest.java"
    target.write_text("class OrderTest {\n  void first() {}\n  void second() {}\n}\n",
                      encoding="utf-8")
    index = ProjectIndex(tmp_path)
    reads = 0
    real_read_text = Path.read_text

    def counting_read_text(self: Path, *args: object, **kwargs: object) -> str:
        nonlocal reads
        if self == target:
            reads += 1
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    rel = PurePath("OrderTest.java")
    assert index.find_line(rel, "first") == 2
    assert index.find_line(rel, "second") == 3
    assert index.find_line(rel, "missing") is None
    assert reads == 1
