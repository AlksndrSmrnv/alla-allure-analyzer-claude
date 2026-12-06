"""Wave 2 tests: smarter code_hints (JVM/Kotlin/JUnit 5 + 1-hop) & multi-hunk proposals."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from skill_fixtures import (
    project_fixture,  # noqa: F401  # добавляет scripts/ в sys.path и фикстуру project
)

# isort: split
from alla_core.models.clustering import ClusterExample, ClusterSignature, FailureCluster
from alla_core.models.testops import FailedTestSummary
from alla_skill_lib import cli, session_rules
from alla_skill_lib.code_hints import DEFAULT_HINTS_LIMIT, ProjectIndex, hints_for_cluster
from alla_skill_lib.proposals import (
    ProposalFiles,
    applied_state,
    apply_proposal,
    is_applied,
    location_state,
    parse_proposal,
    revert_proposal,
    validate_proposal,
    weakening_errors,
    weakening_warnings,
)


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _files(tmp_path: Path, name: str = "01") -> ProposalFiles:
    folder = tmp_path / "proposals"
    return ProposalFiles(
        record=folder / f"{name}.applied.json",
        backup=folder / f"{name}.orig",
        patch=folder / f"{name}.patch",
    )


def _apply_ok(proposal, root: Path, files: ProposalFiles | None = None):
    shown = apply_proposal(proposal, root, files=files)
    assert shown.status == "diff", shown.text
    return shown, apply_proposal(
        proposal, root, confirm=True, diff_hash=shown.diff_hash, files=files
    )


# ---------------------------------------------------------------------------
# code_hints: Java 9+ frames, JUnit 5 @Nested, Kotlin backticks, flat package dirs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "frame",
    [
        "\tat app//ru.company.OrderTest.run(OrderTest.java:42)",
        "\tat mod@1.0/ru.company.OrderTest.run(OrderTest.java:42)",
        "\tat app/com.example.mod@1.2.3-SNAPSHOT/ru.company.OrderTest.run(OrderTest.java:42)",
        "\tat app//ru.company.OrderTest$CreateFlow.run(OrderTest.java:42)",
        "\tat app//ru.company.OrderTest.create order returns 201(OrderTest.java:42)",
    ],
)
def test_java9_module_and_classloader_frames_resolve(tmp_path: Path, frame: str) -> None:
    _write(
        tmp_path,
        "src/test/java/ru/company/OrderTest.java",
        "package ru.company;\nclass OrderTest {\n  void run() {}\n}\n",
    )
    hints = hints_for_cluster(ProjectIndex(tmp_path), [], [frame])
    assert [h.render() for h in hints] == [
        "src/test/java/ru/company/OrderTest.java:42 — кадр стека"
    ]


def test_junit5_nested_classes_find_outer_file_and_nested_method_line(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/test/java/ru/company/OrderTest.java",
        (
            "package ru.company;\n"
            "class OrderTest {\n"
            "    @Nested\n"
            "    class CancelFlow {\n"
            "        void test() {}\n"
            "    }\n"
            "    @Nested\n"
            "    class CreateFlow {\n"
            "        void test() {}\n"
            "    }\n"
            "}\n"
        ),
    )
    index = ProjectIndex(tmp_path)
    create_hints = hints_for_cluster(index, ["ru.company.OrderTest$CreateFlow.test"], [])
    assert [h.render().split(" — ")[0] for h in create_hints] == [
        "src/test/java/ru/company/OrderTest.java:9"
    ]
    cancel_hints = hints_for_cluster(index, ["ru.company.OrderTest$CancelFlow#test"], [])
    assert [h.render().split(" — ")[0] for h in cancel_hints] == [
        "src/test/java/ru/company/OrderTest.java:5"
    ]


def test_kotlin_backtick_and_display_name_methods_resolve(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/test/kotlin/ru/company/OrderTest.kt",
        (
            "package ru.company\n"
            "\n"
            "class OrderTest {\n"
            "    @Test\n"
            "    fun `create order returns 201`() {\n"
            "        assertEquals(201, 201)\n"
            "    }\n"
            "\n"
            '    @DisplayName("returns 201 for v1.5 order")\n'
            "    fun returnsV15() {}\n"
            "}\n"
        ),
    )
    index = ProjectIndex(tmp_path)
    for full_name, expected_line in [
        ("ru.company.OrderTest.create order returns 201", 5),
        ("ru.company.OrderTest#create order returns 201", 5),
        ("ru.company.OrderTest.returns 201 for v1.5 order", 9),
    ]:
        hints = hints_for_cluster(index, [full_name], [])
        assert [h.render().split(" — ")[0] for h in hints] == [
            f"src/test/kotlin/ru/company/OrderTest.kt:{expected_line}"
        ], full_name

    # Non-code display name still does not match anything.
    assert hints_for_cluster(index, ["Checkout flow > pays by card"], []) == []


def test_flat_kotlin_package_dir_fallback_in_hints(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/test/kotlin/OrderTest.kt",
        (
            "package ru.company.orders\n"
            "\n"
            "class OrderTest {\n"
            "    inner class CreateFlow {\n"
            "        fun `create order returns 201`() {}\n"
            "    }\n"
            "}\n"
        ),
    )
    _write(
        tmp_path,
        "src/test/java/other/OrderTest.java",
        "package ru.company.other;\nclass OrderTest {}\n",
    )
    index = ProjectIndex(tmp_path)
    hints = hints_for_cluster(
        index, ["ru.company.orders.OrderTest$CreateFlow.create order returns 201"], []
    )
    assert [h.render().split(" — ")[0] for h in hints] == [
        "src/test/kotlin/OrderTest.kt:5"
    ]
    # Frame fallback for flat package dir when two files share filename.
    frame_hints = hints_for_cluster(
        index, [], ["\tat app//ru.company.orders.OrderTest.run(OrderTest.kt:5)"]
    )
    assert [h.render().split(" — ")[0] for h in frame_hints] == [
        "src/test/kotlin/OrderTest.kt:5"
    ]


# ---------------------------------------------------------------------------
# code_hints: 1-hop local helpers & default limit=6 & listed_code_only
# ---------------------------------------------------------------------------


def test_one_hop_jvm_helpers_imports_same_package_and_skip_externals(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/test/java/ru/company/orders/OrderTest.java",
        (
            "package ru.company.orders;\n"
            "import java.util.List;\n"
            "import org.junit.jupiter.api.Test;\n"
            "import ru.company.orders.steps.OrderSteps;\n"
            "import static ru.company.orders.dto.OrderFactory.sampleOrder;\n"
            "import ru.company.orders.wild.*;\n"
            "\n"
            "class OrderTest {\n"
            "    @Test\n"
            "    void createOrder() {\n"
            "        OrderDto dto = sampleOrder();\n"
            "        WildHelper.check(dto);\n"
            "        OrderSteps.submit(dto);\n"
            "    }\n"
            "}\n"
        ),
    )
    # 1-hop imported step (which itself imports a 2-hop file that must NOT be pulled)
    _write(
        tmp_path,
        "src/test/java/ru/company/orders/steps/OrderSteps.java",
        "package ru.company.orders.steps;\nimport ru.company.orders.deep.TwoHopOnly;\n"
        "public class OrderSteps {}\n",
    )
    _write(
        tmp_path,
        "src/test/java/ru/company/orders/deep/TwoHopOnly.java",
        "package ru.company.orders.deep;\npublic class TwoHopOnly {}\n",
    )
    # 1-hop static-imported factory
    _write(
        tmp_path,
        "src/test/java/ru/company/orders/dto/OrderFactory.java",
        "package ru.company.orders.dto;\npublic class OrderFactory {}\n",
    )
    # 1-hop same-package DTO (no explicit import!)
    _write(
        tmp_path,
        "src/test/java/ru/company/orders/OrderDto.java",
        "package ru.company.orders;\npublic class OrderDto {}\n",
    )
    # 1-hop wildcard-imported helper (used in body) vs unused wildcard class
    _write(
        tmp_path,
        "src/test/java/ru/company/orders/wild/WildHelper.java",
        "package ru.company.orders.wild;\npublic class WildHelper {}\n",
    )
    _write(
        tmp_path,
        "src/test/java/ru/company/orders/wild/UnusedWild.java",
        "package ru.company.orders.wild;\npublic class UnusedWild {}\n",
    )
    # Unrelated file named List.java in another package must NOT collide with java.util.List
    _write(
        tmp_path,
        "src/test/java/ru/other/List.java",
        "package ru.other;\npublic class List {}\n",
    )

    assert DEFAULT_HINTS_LIMIT == 6
    hints = hints_for_cluster(ProjectIndex(tmp_path), ["ru.company.orders.OrderTest.createOrder"], [])
    paths = [h.path for h in hints]
    assert paths[0] == "src/test/java/ru/company/orders/OrderTest.java"
    assert "src/test/java/ru/company/orders/steps/OrderSteps.java" in paths
    assert "src/test/java/ru/company/orders/dto/OrderFactory.java" in paths
    assert "src/test/java/ru/company/orders/OrderDto.java" in paths
    assert "src/test/java/ru/company/orders/wild/WildHelper.java" in paths
    assert "src/test/java/ru/company/orders/deep/TwoHopOnly.java" not in paths
    assert "src/test/java/ru/company/orders/wild/UnusedWild.java" not in paths
    assert "src/test/java/ru/other/List.java" not in paths
    assert len(hints) <= 6

    # Rendered hints must be recognized by session_rules.hinted_files (preserving listed_code_only)
    task_section = (
        "--- Где искать код автотеста (пути от корня проекта) ---\n"
        + "\n".join(f"- {h.render()}" for h in hints)
        + "\n"
    )
    listed = session_rules.hinted_files(task_section, tmp_path)
    assert len(listed) == len(hints)


def test_one_hop_python_and_js_helpers(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "tests/api/test_orders.py",
        "import json\nimport pytest\nfrom .helpers import build_order\n"
        "from tests.dto import order_dto\n\ndef test_create():\n    build_order(order_dto)\n",
    )
    _write(tmp_path, "tests/api/helpers.py", "def build_order(x): pass\n")
    _write(tmp_path, "tests/dto/order_dto.py", "class OrderDto: pass\n")
    _write(tmp_path, "tests/api/json.py", "# local shadow must not match stdlib import json\n")

    index = ProjectIndex(tmp_path)
    py_hints = hints_for_cluster(index, ["tests/api/test_orders.py::test_create"], [])
    py_paths = [h.path for h in py_hints]
    assert py_paths == [
        "tests/api/test_orders.py",
        "tests/api/helpers.py",
        "tests/dto/order_dto.py",
    ]

    _write(
        tmp_path,
        "e2e/orders.spec.ts",
        'import { test } from "@playwright/test";\n'
        'import { OrderPage } from "./pages/orderPage";\n'
        'const dto = require("../shared/dto");\n',
    )
    _write(tmp_path, "e2e/pages/orderPage.ts", "export class OrderPage {}\n")
    _write(tmp_path, "shared/dto/index.ts", "export const dto = {};\n")
    index2 = ProjectIndex(tmp_path)
    ts_hints = hints_for_cluster(index2, ["e2e/orders.spec.ts > creates order"], [])
    assert [h.path for h in ts_hints] == [
        "e2e/orders.spec.ts",
        "e2e/pages/orderPage.ts",
        "shared/dto/index.ts",
    ]


def test_cli_prepare_collects_stack_frames_from_all_cluster_examples(
    project: Path,
) -> None:
    _write(
        project,
        "src/test/java/ru/company/orders/OrderHelperA.java",
        "package ru.company.orders;\npublic class OrderHelperA {\n  static void step() {}\n}\n",
    )
    _write(
        project,
        "src/test/java/ru/company/orders/OrderHelperB.java",
        "package ru.company.orders;\npublic class OrderHelperB {\n  static void step() {}\n}\n",
    )
    t1 = FailedTestSummary(
        test_result_id=1,
        name="createOrder",
        full_name="ru.company.orders.OrderTest.createOrder",
        status="failed",
        status_message="expected: <200> but was: <500>",
        status_trace=(
            "java.lang.AssertionError: expected 200\n"
            "\tat app//ru.company.orders.OrderHelperA.step(OrderHelperA.java:3)\n"
            "\tat app//ru.company.orders.OrderTest.createOrder(OrderTest.java:6)\n"
        ),
    )
    t2 = FailedTestSummary(
        test_result_id=2,
        name="updateOrder",
        full_name="ru.company.orders.OrderTest.updateOrder",
        status="failed",
        status_message="expected: <200> but was: <500>",
        status_trace=(
            "java.lang.AssertionError: expected 200\n"
            "\tat app//ru.company.orders.OrderHelperB.step(OrderHelperB.java:3)\n"
            "\tat app//ru.company.orders.OrderTest.updateOrder(OrderTest.java:11)\n"
        ),
    )
    cluster = FailureCluster(
        cluster_id="c1",
        label="orders 500",
        signature=ClusterSignature(),
        member_test_ids=[1, 2],
        member_count=2,
        representative_test_id=1,
        example_message=t1.status_message,
        examples=[
            ClusterExample(role="typical", test_result_id=1),
            ClusterExample(role="different", test_result_id=2),
        ],
    )
    from datetime import datetime

    from alla_core.config import Settings
    from alla_core.models.clustering import ClusteringReport
    from alla_core.models.testops import TriageReport
    from alla_skill_lib import workspace as ws
    from alla_skill_lib.pipeline import LaunchData

    data = LaunchData(
        triage=TriageReport(
            launch_id=99, total_results=2, failed_count=2, failed_tests=[t1, t2]
        ),
        clustering=ClusteringReport(launch_id=99, total_failures=2, cluster_count=1, clusters=[cluster]),
    )
    paths = ws.create_run_dir(project / "alla-reports", 99, datetime.now())
    cli._write_run(paths, data, Settings(), project)
    task = paths.cluster_task("01").read_text(encoding="utf-8")
    hints_section = task.split("--- Где искать код автотеста (пути от корня проекта) ---\n", 1)[1]
    hints_block = hints_section.split("\n\n", 1)[0]
    assert "OrderHelperA.java:3" in hints_block
    assert "OrderHelperB.java:3" in hints_block


# ---------------------------------------------------------------------------
# proposals: multi-hunk single-file, fence tracking, weakening fixes
# ---------------------------------------------------------------------------


JAVA_MULTI = (
    "package ru.company.orders;\n"
    "\n"
    "import ru.company.orders.OrderApi;\n"
    "\n"
    "public class OrderTest {\n"
    "    public void first() {\n"
    "        page.click();\n"
    "    }\n"
    "\n"
    + "    // filler\n" * 25
    + "    public void second() {\n"
    "        page.click();\n"
    "        assertEquals(200, api.create().status());\n"
    "    }\n"
    "}\n"
)


def test_multi_hunk_single_file_apply_state_and_revert(tmp_path: Path) -> None:
    target = _write(tmp_path, "src/OrderTest.java", JAVA_MULTI)
    # Preserve CRLF line endings + UTF-8 BOM across multi-hunk apply
    raw_bytes = b"\xef\xbb\xbf" + JAVA_MULTI.replace("\n", "\r\n").encode("utf-8")
    target.write_bytes(raw_bytes)
    files = _files(tmp_path)

    text = (
        "РЕШЕНИЕ: исправить\n"
        "ФАЙЛ: src/OrderTest.java:3\n"
        "БЫЛО:\n"
        "import ru.company.orders.OrderApi;\n"
        "СТАЛО:\n"
        "import ru.company.orders.OrderApi;\n"
        "import java.time.Duration;\n"
        "БЫЛО (строка 36):\n"
        "        page.click();\n"
        "        assertEquals(200, api.create().status());\n"
        "СТАЛО:\n"
        "        page.waitUntilReady(Duration.ofSeconds(5));\n"
        "        page.click();\n"
        "        assertEquals(201, api.create().status());\n"
        "ПОЧЕМУ: Не хватает ожидания готовности формы и обновился статус 201.\n"
    )
    proposal = parse_proposal(text)
    assert proposal.is_fix and proposal.is_multi_hunk and len(proposal.hunks) == 2
    assert proposal.repeated == () and proposal.structure_error is None
    assert validate_proposal(proposal, tmp_path) == []
    assert location_state(proposal, tmp_path) == "pending"
    assert applied_state(proposal, tmp_path, files) == "not_applied"

    shown, applied = _apply_ok(proposal, tmp_path, files)
    assert "+import java.time.Duration;" in shown.text
    assert "+        page.waitUntilReady(Duration.ofSeconds(5));" in shown.text
    assert "Проверь: меняется ожидаемое значение в проверке (200 → 201)" in shown.text
    assert applied.status == "applied" and applied.changed

    # Verify BOM + CRLF preserved and both hunks applied atomically
    new_bytes = target.read_bytes()
    assert new_bytes.startswith(b"\xef\xbb\xbf")
    new_text = new_bytes.decode("utf-8-sig")
    assert "import java.time.Duration;\r\n" in new_text
    assert "        page.waitUntilReady(Duration.ofSeconds(5));\r\n" in new_text
    assert "        assertEquals(201, api.create().status());\r\n" in new_text
    # First method's page.click() was untouched
    assert new_text.count("page.waitUntilReady") == 1

    # Record includes lines for both hunks
    record = json.loads(files.record.read_text(encoding="utf-8"))
    assert record["lines"] == [3, 36]
    assert applied_state(proposal, tmp_path, files) == "applied"
    assert is_applied(proposal, tmp_path)  # without record too!
    assert location_state(proposal, tmp_path) == "applied"

    # Re-applying is a no-op
    again = apply_proposal(proposal, tmp_path, confirm=True, diff_hash=shown.diff_hash, files=files)
    assert again.status == "applied" and not again.changed

    # Unrelated edit BETWEEN hunk 1 and hunk 2 still proves both hunks untouched -> applied
    edited_between = new_text.replace("    // filler\r\n", "    // edited filler\r\n", 1)
    target.write_bytes(b"\xef\xbb\xbf" + edited_between.encode("utf-8"))
    assert applied_state(proposal, tmp_path, files) == "applied"

    # Manually reverting hunk 2 while keeping unrelated edit -> unknown (strict!)
    partially_reverted = edited_between.replace(
        "        page.waitUntilReady(Duration.ofSeconds(5));\r\n"
        "        page.click();\r\n"
        "        assertEquals(201, api.create().status());",
        "        page.click();\r\n"
        "        assertEquals(200, api.create().status());",
    )
    target.write_bytes(b"\xef\xbb\xbf" + partially_reverted.encode("utf-8"))
    assert applied_state(proposal, tmp_path, files) == "unknown"
    assert apply_proposal(proposal, tmp_path, files=files).status == "error"

    # Restore applied state, then revert cleanly
    target.write_bytes(new_bytes)
    reverted = revert_proposal(tmp_path, files)
    assert reverted.status == "reverted"
    assert target.read_bytes() == raw_bytes
    assert not files.record.exists()
    assert applied_state(proposal, tmp_path, files) == "not_applied"


def test_multi_hunk_rejects_overlap_unpaired_partial_and_multiple_files(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/OrderTest.java",
        "line1();\nline2();\nline3();\nline4();\n",
    )
    # Overlapping hunks
    overlap = parse_proposal(
        "РЕШЕНИЕ: исправить\nФАЙЛ: src/OrderTest.java:1\n"
        "БЫЛО:\nline1();\nline2();\nСТАЛО:\nline1a();\nline2a();\n"
        "БЫЛО:\nline2();\nline3();\nСТАЛО:\nline2b();\nline3b();\n"
        "ПОЧЕМУ: перекрытие\n"
    )
    errors = validate_proposal(overlap, tmp_path)
    assert errors and "перекрываются" in errors[0]

    # Unpaired БЫЛО without СТАЛО
    unpaired_before = parse_proposal(
        "РЕШЕНИЕ: исправить\nФАЙЛ: src/OrderTest.java:1\n"
        "БЫЛО:\nline1();\nСТАЛО:\nline1a();\n"
        "БЫЛО:\nline3();\n"
        "ПОЧЕМУ: забыли СТАЛО\n"
    )
    assert unpaired_before.structure_error is not None
    assert validate_proposal(unpaired_before, tmp_path)

    # Extra СТАЛО without БЫЛО
    unpaired_after = parse_proposal(
        "РЕШЕНИЕ: исправить\nФАЙЛ: src/OrderTest.java:1\n"
        "БЫЛО:\nline1();\nСТАЛО:\nline1a();\nСТАЛО:\nline1b();\n"
        "ПОЧЕМУ: лишнее СТАЛО\n"
    )
    assert unpaired_after.structure_error is not None
    assert validate_proposal(unpaired_after, tmp_path)

    # Partially applied (hunk 1 already applied, hunk 2 still pending)
    _write(tmp_path, "src/Partial.java", "import B;\nbody();\n")
    partial = parse_proposal(
        "РЕШЕНИЕ: исправить\nФАЙЛ: src/Partial.java:1\n"
        "БЫЛО:\nimport A;\nСТАЛО:\nimport B;\n"
        "БЫЛО:\nbody();\nСТАЛО:\nbodyFixed();\n"
        "ПОЧЕМУ: часть уже применена\n"
    )
    p_errors = validate_proposal(partial, tmp_path)
    assert p_errors and "часть блоков уже применена" in p_errors[0]
    assert location_state(partial, tmp_path) == "ambiguous"
    assert applied_state(partial, tmp_path) == "not_applied"

    # Two ФАЙЛ headers -> strictly rejected
    two_files = parse_proposal(
        "РЕШЕНИЕ: исправить\n"
        "ФАЙЛ: src/OrderTest.java:1\nБЫЛО:\nline1();\nСТАЛО:\nline1a();\n"
        "ФАЙЛ: src/Partial.java:1\nБЫЛО:\nbody();\nСТАЛО:\nbodyFixed();\n"
        "ПОЧЕМУ: два файла\n"
    )
    assert two_files.repeated == ("ФАЙЛ",)
    f_errors = validate_proposal(two_files, tmp_path)
    assert f_errors and "больше одного файла" in f_errors[0]


def test_parse_proposal_ignores_section_headers_inside_code_fences(tmp_path: Path) -> None:
    target = _write(
        tmp_path,
        "tests/test_sample.py",
        'SAMPLE = """\n'
        "РЕШЕНИЕ: исправить\n"
        "ФАЙЛ: fake.java:1\n"
        "БЫЛО:\n"
        "old()\n"
        "СТАЛО:\n"
        "new()\n"
        "ПОЧЕМУ: внутри кода\n"
        '"""\n',
    )
    proposal_text = (
        "РЕШЕНИЕ: исправить\n"
        "ФАЙЛ: tests/test_sample.py:1\n"
        "БЫЛО:\n"
        "```python\n"
        'SAMPLE = """\n'
        "РЕШЕНИЕ: исправить\n"
        "ФАЙЛ: fake.java:1\n"
        "БЫЛО:\n"
        "old()\n"
        "СТАЛО:\n"
        "new()\n"
        "ПОЧЕМУ: внутри кода\n"
        '"""\n'
        "```\n"
        "СТАЛО: ```python\n"
        'SAMPLE = """\n'
        "РЕШЕНИЕ: не трогать\n"
        "ФАЙЛ: other.java:2\n"
        "БЫЛО:\n"
        "old2()\n"
        "СТАЛО:\n"
        "new2()\n"
        "ПОЧЕМУ: обновлённый пример\n"
        '"""\n'
        "```\n"
        "ПОЧЕМУ: Пример в тесте устарел.\n"
    )
    proposal = parse_proposal(proposal_text)
    assert proposal.file == "tests/test_sample.py"
    assert proposal.repeated == () and proposal.structure_error is None
    assert len(proposal.hunks) == 1
    assert "ФАЙЛ: fake.java:1" in proposal.before
    assert "ФАЙЛ: other.java:2" in proposal.after
    assert proposal.why == "Пример в тесте устарел."
    assert validate_proposal(proposal, tmp_path) == []

    _, applied = _apply_ok(proposal, tmp_path)
    assert applied.status == "applied"
    assert "ФАЙЛ: other.java:2" in target.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("page.click();", "page.waitUntilReady(); // avoid Thread.sleep(1000)\npage.click();"),
        ("wait_ready()", "wait_ready()  # do not use time.sleep(5)"),
        ("void t() {}", "/* previously @Disabled, now fixed */\nvoid t() { fix(); }"),
        ("go();", "go(); // never use catch (Exception e) {}"),
        ("wait(Duration.ofSeconds(10));", "wait(Duration.ofSeconds(10)); // was 30s, not 60s"),
    ],
)
def test_comments_do_not_trigger_false_weakening_errors_or_timeout_warnings(
    before: str, after: str
) -> None:
    assert weakening_errors(before.splitlines(), after.splitlines()) == []
    assert weakening_warnings(before.splitlines(), after.splitlines()) == []


def test_comment_inside_empty_catch_is_still_rejected() -> None:
    errors = weakening_errors(
        ["go();"],
        ["try { go(); } catch (Exception e) { /* ignore */ }"],
    )
    assert any("пустым catch" in err for err in errors)


@pytest.mark.parametrize(
    ("before", "after", "expected_substr"),
    [
        # Obvious tautologies
        ("assertEquals(200, res.status());", "assertTrue(true);", "тривиальную"),
        ("assertEquals(200, res.status());", 'assertTrue("ok", true);', "тривиальную"),
        ("assertEquals(200, res.status());", "assertFalse(false);", "тривиальную"),
        ("assert res.status == 200", "assert True", "тривиальную"),
        ("assert res.status == 200", "assert not False", "тривиальную"),
        ("expect(res.status).toBe(200);", "expect(true).toBe(true);", "тривиальную"),
        ("expect(res.status).toBe(200);", "expect(true).toBeTruthy();", "тривиальную"),
        ("assertThat(res.status()).isEqualTo(200);", "assertThat(true).isTrue();", "тривиальную"),
        # Value assertion downgraded to existence / non-null check
        ("assertEquals(200, res.status());", "assertNotNull(res);", "ослабляет проверку значения"),
        ("assertSame(expected, actual);", "assertNotNull(actual);", "ослабляет проверку значения"),
        (
            "assertThat(res.status()).isEqualTo(200);",
            "assertThat(res).isNotNull();",
            "ослабляет проверку значения",
        ),
        ("expect(res.status).toBe(200);", "expect(res).toBeDefined();", "ослабляет проверку значения"),
        ("assert res.status == 200", "assert res is not None", "ослабляет проверку значения"),
        (
            "assertEquals(200, res.status());",
            "assertTrue(res != null);",
            "ослабляет проверку значения",
        ),
        (
            "assertEquals(200, api.create().status());",
            "assertDoesNotThrow(() -> api.create());",
            "ослабляет проверку значения",
        ),
    ],
)
def test_assertion_weakening_bypasses_are_rejected(
    before: str, after: str, expected_substr: str
) -> None:
    errors = weakening_errors([before], [after])
    assert any(expected_substr in err for err in errors), (before, after, errors)


def test_legitimate_assertion_updates_are_not_rejected() -> None:
    # Adding a null check while keeping the value assertion is fine
    assert weakening_errors(
        ["assertEquals(200, res.status());"],
        ["assertNotNull(res);", "assertEquals(201, res.status());"],
    ) == []
    # Switching assertion style while still checking value is fine
    assert weakening_errors(
        ["assertEquals(200, res.status());"],
        ["assertThat(res.status()).isEqualTo(201);"],
    ) == []
    # Changing expected value is a warning, not a rejection
    assert weakening_errors(
        ["assertEquals(200, res.status());"],
        ["assertEquals(201, res.status());"],
    ) == []
    assert weakening_warnings(
        ["assertEquals(200, res.status());"],
        ["assertEquals(201, res.status());"],
    )


# ---------------------------------------------------------------------------
# Regression tests for independent codex-peer review findings
# ---------------------------------------------------------------------------


def test_multi_hunk_partial_rollback_of_deletion_hunk_is_unknown(tmp_path: Path) -> None:
    """Restoring only a deleted prefix line in hunk 1 while hunk 2 stays applied -> unknown."""
    source = (
        "class T {\n"
        "    void a() {\n"
        "        focus();\n"
        "        click();\n"
        "    }\n"
        "    void b() {\n"
        "        old();\n"
        "    }\n"
        "}\n"
    )
    target = _write(tmp_path, "src/T.java", source)
    files = _files(tmp_path)
    proposal = parse_proposal(
        "РЕШЕНИЕ: исправить\nФАЙЛ: src/T.java:3\n"
        "БЫЛО:\n        focus();\n        click();\n"
        "СТАЛО:\n        click();\n"
        "БЫЛО (строка 7):\n        old();\n"
        "СТАЛО:\n        new();\n"
        "ПОЧЕМУ: убрать лишний focus и обновить вызов\n"
    )
    assert _apply_ok(proposal, tmp_path, files)[1].changed
    assert applied_state(proposal, tmp_path, files) == "applied"

    # Manually restore focus() in hunk 1 while hunk 2 stays new()
    partially_rolled_back = target.read_text(encoding="utf-8").replace(
        "        click();\n", "        focus();\n        click();\n", 1
    )
    target.write_text(partially_rolled_back, encoding="utf-8")
    assert applied_state(proposal, tmp_path, files) == "unknown"


def test_weakening_is_checked_per_hunk_not_aggregated_across_methods(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/T.java",
        "class T {\n"
        "    void testA() {\n"
        "        assertEquals(200, a());\n"
        "    }\n"
        "    void testB() {\n"
        "        b();\n"
        "    }\n"
        "}\n",
    )
    proposal = parse_proposal(
        "РЕШЕНИЕ: исправить\nФАЙЛ: src/T.java:3\n"
        "БЫЛО:\n        assertEquals(200, a());\n"
        "СТАЛО:\n        a();\n"
        "БЫЛО (строка 6):\n        b();\n"
        "СТАЛО:\n        assertEquals(200, b());\n"
        "ПОЧЕМУ: перенесли проверку\n"
    )
    errors = validate_proposal(proposal, tmp_path)
    assert any("блок 1:" in err and "убирает проверки" in err for err in errors)


def test_single_hunk_proposal_hash_tracks_effective_hunk_line(tmp_path: Path) -> None:
    from alla_skill_lib.proposals import proposal_hash

    body = (
        ["class T {", "    void a() {", "        page.click();", "    }"]
        + ["    // filler"] * 50
        + ["    void b() {", "        page.click();", "    }", "}"]
    )
    _write(tmp_path, "src/T.java", "\n".join(body) + "\n")
    p1 = parse_proposal(
        "РЕШЕНИЕ: исправить\nФАЙЛ: src/T.java:3\n"
        "БЫЛО (строка 3):\n        page.click();\n"
        "СТАЛО:\n        page.waitUntilReady();\n        page.click();\n"
        "ПОЧЕМУ: нет ожидания\n"
    )
    p2 = parse_proposal(
        "РЕШЕНИЕ: исправить\nФАЙЛ: src/T.java:3\n"
        "БЫЛО (строка 56):\n        page.click();\n"
        "СТАЛО:\n        page.waitUntilReady();\n        page.click();\n"
        "ПОЧЕМУ: нет ожидания\n"
    )
    assert proposal_hash(p1) != proposal_hash(p2)
    files = _files(tmp_path)
    assert _apply_ok(p1, tmp_path, files)[1].changed
    assert applied_state(p1, tmp_path, files) == "applied"
    assert applied_state(p2, tmp_path, files) == "not_applied"


def test_js_private_field_sleep_is_not_stripped_as_hash_comment(tmp_path: Path) -> None:
    _write(tmp_path, "tests/order.spec.ts", "await this.#clock.tick();\n")
    proposal = parse_proposal(
        "РЕШЕНИЕ: исправить\nФАЙЛ: tests/order.spec.ts:1\n"
        "БЫЛО:\nawait this.#clock.tick();\n"
        "СТАЛО:\nawait this.#clock.sleep(1000);\n"
        "ПОЧЕМУ: подождать\n"
    )
    errors = validate_proposal(proposal, tmp_path)
    assert any("sleep" in err for err in errors)
    # Even without file_path, .#field is not stripped as a comment
    assert any("sleep" in err for err in weakening_errors(
        ["await this.#clock.tick();"], ["await this.#clock.sleep(1000);"]
    ))


def test_one_hop_skips_symlinks_outside_root_and_wrong_jvm_packages_and_resolves_py_submodules(
    tmp_path: Path,
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    outside = _write(tmp_path, "secret/SecretHelper.java", "package ru.company;\nclass SecretHelper {}\n")
    _write(
        project,
        "src/test/java/ru/company/OrderTest.java",
        "package ru.company;\n"
        "import org.vendor.common.Helper;\n"
        "import ru.company.SecretHelper;\n"
        "class OrderTest {\n  void run() { Helper.x(); SecretHelper.y(); }\n}\n",
    )
    # Unrelated local class sharing last 2 segments (common/Helper) must NOT match org.vendor.common.Helper
    _write(
        project,
        "src/test/java/com/acme/common/Helper.java",
        "package com.acme.common;\npublic class Helper {}\n",
    )
    (project / "src/test/java/ru/company/SecretHelper.java").symlink_to(outside)

    hints = hints_for_cluster(ProjectIndex(project), ["ru.company.OrderTest.run"], [])
    paths = [h.path for h in hints]
    assert paths == ["src/test/java/ru/company/OrderTest.java"]

    # Python package with __init__.py AND named submodule builder.py
    _write(
        project,
        "tests/api/test_pay.py",
        "from .helpers import builder\ndef test_pay():\n    builder.run()\n",
    )
    _write(project, "tests/api/helpers/__init__.py", "")
    _write(project, "tests/api/helpers/builder.py", "def run(): pass\n")
    py_hints = hints_for_cluster(ProjectIndex(project), ["tests/api/test_pay.py::test_pay"], [])
    assert [h.path for h in py_hints] == [
        "tests/api/test_pay.py",
        "tests/api/helpers/builder.py",
    ]


def test_js_import_scanner_handles_multiline_imports_and_many_exports_fast(tmp_path: Path) -> None:
    import time

    exports = "\n".join(f"export const value{i} = {i};" for i in range(2000))
    _write(
        tmp_path,
        "e2e/big.spec.ts",
        "import {\n  OrderPage,\n  OrderDto,\n} from './pages/orderPage';\n" + exports + "\n",
    )
    _write(tmp_path, "e2e/pages/orderPage.ts", "export class OrderPage {}\n")

    started = time.monotonic()
    hints = hints_for_cluster(ProjectIndex(tmp_path), ["e2e/big.spec.ts > test"], [])
    elapsed = time.monotonic() - started
    assert [h.path for h in hints] == ["e2e/big.spec.ts", "e2e/pages/orderPage.ts"]
    assert elapsed < 0.5


def test_report_renders_multi_hunk_proposal_blocks_separately() -> None:
    from alla_skill_lib import report as report_mod
    from alla_skill_lib.analysis_format import parse_analysis

    proposal = parse_proposal(
        "РЕШЕНИЕ: исправить\n"
        "ФАЙЛ: src/test/java/OrderTest.java:1\n"
        "БЫЛО:\n"
        "package ru.company;\n"
        "СТАЛО:\n"
        "package ru.company;\n"
        "import java.time.Duration;\n"
        "БЫЛО (строка 8):\n"
        "        assertEquals(200, status);\n"
        "СТАЛО:\n"
        "        assertEquals(201, status);\n"
        "ПОЧЕМУ: Контракт возвращает 201.\n"
    )
    analysis = parse_analysis(
        "ЧТО СЛОМАЛОСЬ: Статус 201 вместо 200.\n"
        "ПРИЧИНА: тест — устарело ожидание.\n"
        "КАК ИСПРАВИТЬ:\n1. Ждать 201.\n"
        "КОД: src/test/java/OrderTest.java:8\n"
    )
    problem = report_mod._Problem(
        entry={"file_id": "01", "label": "expected 200", "member_count": 1},
        analysis=analysis,
        flagged=False,
        proposal=proposal,
        state="not_applied",
        bucket=report_mod.AGENT,
    )
    rendered = "\n".join(report_mod._proposal_details([problem], {"01": proposal}))
    assert "**Блок 1 — Было:**" in rendered
    assert "**Блок 1 — Стало:**" in rendered
    assert "**Блок 2 (строка 8) — Было:**" in rendered
    assert "**Блок 2 — Стало:**" in rendered
    assert "**Проверьте:**" in rendered


def test_fix_fact_multi_hunk_round_trip(tmp_path: Path) -> None:
    from alla_skill_lib.fix_facts import FixFact, FixStore, fact_id, proposal_text
    from alla_skill_lib.proposals import ProposalHunk

    hunks = (
        ProposalHunk(["package ru.company;"], ["package ru.company;", "import java.time.Duration;"], 1),
        ProposalHunk(["assertEquals(200, status);"], ["assertEquals(201, status);"], 8),
    )
    before = ["package ru.company;", "", "assertEquals(200, status);"]
    after = ["package ru.company;", "import java.time.Duration;", "", "assertEquals(201, status);"]
    fid = fact_id("v13:abc", "log:123", "src/test/java/OrderTest.java", 1, after)
    fact = FixFact(
        id=fid,
        signature="v13:abc",
        log_digest="log:123",
        tests=["ru.company.OrderTest.create"],
        file="src/test/java/OrderTest.java",
        line=1,
        before=before,
        after=after,
        launch_id=777,
        date="2026-12-06",
        hunks=hunks,
    )
    store = FixStore(tmp_path / "alla-kb")
    store.save(fact)
    loaded = store.get(fid)
    assert loaded is not None
    assert loaded.hunks == hunks
    reparsed = parse_proposal(proposal_text(loaded))
    assert reparsed.is_fix
    assert len(reparsed.hunks) == 2
    assert reparsed.hunks[0].line == 1
    assert reparsed.hunks[1].line == 8
    assert reparsed.hunks[1].before == ["assertEquals(200, status);"]
    assert reparsed.hunks[1].after == ["assertEquals(201, status);"]


def test_parse_proposal_handles_quoted_paths_with_spaces_and_dashes(tmp_path: Path) -> None:
    target = tmp_path / "src" / "My - Tests" / "OrderTest.java"
    target.parent.mkdir(parents=True)
    target.write_text(
        "class OrderTest {\n    void run() {\n        assertEquals(200, status);\n    }\n}\n",
        encoding="utf-8",
    )
    for file_line in (
        '"src/My - Tests/OrderTest.java":3 — проверка ответа',
        '`src/My - Tests/OrderTest.java`:3',
        '"src/My - Tests/OrderTest.java:3"',
    ):
        proposal = parse_proposal(
            "РЕШЕНИЕ: исправить\n"
            f"ФАЙЛ: {file_line}\n"
            "БЫЛО:\n"
            "        assertEquals(200, status);\n"
            "СТАЛО:\n"
            "        assertEquals(201, status);\n"
            "ПОЧЕМУ: Контракт возвращает 201.\n"
        )
        assert proposal.file == "src/My - Tests/OrderTest.java"
        assert proposal.line == 3
        assert validate_proposal(proposal, tmp_path) == []


def test_parse_proposal_gives_clear_error_on_malformed_hunk_line_headers(tmp_path: Path) -> None:
    target = tmp_path / "src" / "OrderTest.java"
    target.parent.mkdir(parents=True)
    target.write_text("assertEquals(200, s);\n", encoding="utf-8")

    bad_after = parse_proposal(
        "РЕШЕНИЕ: исправить\n"
        "ФАЙЛ: src/OrderTest.java:1\n"
        "БЫЛО (строка 1):\n"
        "assertEquals(200, s);\n"
        "СТАЛО (строка 1):\n"
        "assertEquals(201, s);\n"
        "ПОЧЕМУ: Контракт возвращает 201.\n"
    )
    errs_after = validate_proposal(bad_after, tmp_path)
    assert any("не в «СТАЛО»" in err for err in errs_after), errs_after

    bad_range = parse_proposal(
        "РЕШЕНИЕ: исправить\n"
        "ФАЙЛ: src/OrderTest.java:1\n"
        "БЫЛО (строки 1-2):\n"
        "assertEquals(200, s);\n"
        "СТАЛО:\n"
        "assertEquals(201, s);\n"
        "ПОЧЕМУ: Контракт возвращает 201.\n"
    )
    errs_range = validate_proposal(bad_range, tmp_path)
    assert any("не диапазон" in err for err in errs_range), errs_range


def test_code_hints_rejects_symlinks_outside_root_before_reading_package(tmp_path: Path) -> None:
    """[P1] Симлинк .java наружу или в .alla-sut не читается в _match_by_package/_hint_from_frame/best_matches."""
    project = tmp_path / "proj"
    project.mkdir()
    outside = _write(tmp_path, "outside/LeakTest.java", "package ru.company;\nclass LeakTest { void run() {} }\n")
    sut_dir = project / ".alla-sut" / "svc" / "trees" / "abc"
    sut_dir.mkdir(parents=True)
    sut_target = sut_dir / "SutLeakTest.java"
    sut_target.write_text("package ru.company;\nclass SutLeakTest { void run() {} }\n", encoding="utf-8")

    flat_dir = project / "src" / "test" / "kotlin"
    flat_dir.mkdir(parents=True)
    (flat_dir / "LeakTest.java").symlink_to(outside)
    (flat_dir / "SutLeakTest.java").symlink_to(sut_target)

    idx = ProjectIndex(project)
    assert hints_for_cluster(
        idx,
        ["ru.company.LeakTest.run", "ru.company.SutLeakTest.run"],
        [
            "    at ru.company.LeakTest.run(LeakTest.java:2)",
            "    at ru.company.SutLeakTest.run(SutLeakTest.java:2)",
        ],
    ) == []


def test_fix_fact_multi_hunk_identity_and_rejection_distinguish_hunk_locations(tmp_path: Path) -> None:
    """[P1] Две многоблочные правки с одинаковым текстом в разных методах имеют разные fact_id и reject."""
    from alla_skill_lib import workspace as ws
    from alla_skill_lib.fix_facts import FixFact, FixStore, fact_id, rejected_proposal
    from alla_skill_lib.proposals import ProposalHunk

    hunks_a = (
        ProposalHunk(["package ru.company;"], ["package ru.company;", "import java.time.Duration;"], 1),
        ProposalHunk(["assertEquals(200, status);"], ["assertEquals(201, status);"], 12),
    )
    hunks_b = (
        ProposalHunk(["package ru.company;"], ["package ru.company;", "import java.time.Duration;"], 1),
        ProposalHunk(["assertEquals(200, status);"], ["assertEquals(201, status);"], 80),
    )
    flat_before = ["package ru.company;", "assertEquals(200, status);"]
    flat_after = ["package ru.company;", "import java.time.Duration;", "assertEquals(201, status);"]

    id_a = fact_id("v13:sig", "log:1", "src/OrderTest.java", 1, flat_after, hunks=hunks_a)
    id_b = fact_id("v13:sig", "log:1", "src/OrderTest.java", 1, flat_after, hunks=hunks_b)
    assert id_a != id_b

    kb_dir = tmp_path / "alla-kb"
    store = FixStore(kb_dir)
    fact_a = FixFact(
        id=id_a, signature="v13:sig", log_digest="log:1", tests=["ru.company.OrderTest.m1"],
        file="src/OrderTest.java", line=1, before=flat_before, after=flat_after,
        launch_id=777, date="2026-12-06", hunks=hunks_a,
    )
    store.save(fact_a)
    store.forget(id_a, "2026-12-06")

    run_dir = tmp_path / "alla-reports" / "777-run"
    paths = ws.RunPaths(run_dir)
    paths.proposal("01").parent.mkdir(parents=True)
    entry = {"file_id": "01", "kb_dir": str(kb_dir), "signature": "v13:sig", "log_digest": "log:1"}

    # Предложение в том же месте (метод A, строка 12) распознаётся как отвергнутое.
    paths.proposal("01").write_text(
        "РЕШЕНИЕ: исправить\nФАЙЛ: src/OrderTest.java:1\n"
        "БЫЛО (строка 1):\npackage ru.company;\n"
        "СТАЛО:\npackage ru.company;\nimport java.time.Duration;\n"
        "БЫЛО (строка 12):\nassertEquals(200, status);\n"
        "СТАЛО:\nassertEquals(201, status);\n"
        "ПОЧЕМУ: Метод A.\n",
        encoding="utf-8",
    )
    assert rejected_proposal(paths, entry) is True

    # Предложение с тем же текстом, но в другом методе (строка 80) — НЕ отвергнуто.
    paths.proposal("01").write_text(
        "РЕШЕНИЕ: исправить\nФАЙЛ: src/OrderTest.java:1\n"
        "БЫЛО (строка 1):\npackage ru.company;\n"
        "СТАЛО:\npackage ru.company;\nimport java.time.Duration;\n"
        "БЫЛО (строка 80):\nassertEquals(200, status);\n"
        "СТАЛО:\nassertEquals(201, status);\n"
        "ПОЧЕМУ: Метод B.\n",
        encoding="utf-8",
    )
    assert rejected_proposal(paths, entry) is False


def test_apply_preview_computes_weakening_warnings_per_hunk_even_when_offsetting(tmp_path: Path) -> None:
    """[P2] Встречные смены ожидаемых значений (200→201 и 201→200) не обнуляют предупреждение preview."""
    _write(
        tmp_path,
        "src/T.java",
        "class T {\n"
        "    void a() {\n"
        "        assertEquals(200, api.create());\n"
        "    }\n"
        "    void b() {\n"
        "        assertEquals(201, api.update());\n"
        "    }\n"
        "}\n",
    )
    proposal = parse_proposal(
        "РЕШЕНИЕ: исправить\nФАЙЛ: src/T.java:3\n"
        "БЫЛО (строка 3):\n        assertEquals(200, api.create());\n"
        "СТАЛО:\n        assertEquals(201, api.create());\n"
        "БЫЛО (строка 6):\n        assertEquals(201, api.update());\n"
        "СТАЛО:\n        assertEquals(200, api.update());\n"
        "ПОЧЕМУ: Поменялись коды ответа.\n"
    )
    preview = apply_proposal(proposal, tmp_path, confirm=False, files=_files(tmp_path))
    assert preview.status == "diff"
    assert "Проверь:" in preview.text


def test_rejected_multi_hunk_matches_by_resolved_location_and_blocks_legacy_rejected_id(
    tmp_path: Path,
) -> None:
    """[P1] Отвергнутый multi-hunk сверяется по фактическим позициям блоков, а старый flat ID не воскресает."""
    from alla_skill_lib import workspace as ws
    from alla_skill_lib.fix_facts import FixFact, FixStore, fact_id, rejected_proposal
    from alla_skill_lib.proposals import ProposalHunk

    body_lines = (
        ["package ru.company;", "", "class T {"]
        + [f"    // pad {i}" for i in range(6)]
        + ["    void m1() {", "        assertEquals(200, status);", "    }"]
        + [f"    // mid {i}" for i in range(6)]
        + ["    void m2() {", "        assertEquals(200, status);", "    }"]
        + [f"    // tail {i}" for i in range(55)]
        + ["    void m3() {", "        assertEquals(200, status);", "    }", "}"]
    )
    target = _write(tmp_path, "src/T.java", "\n".join(body_lines) + "\n")
    # Строки: package=1, m1 assert=11, m2 assert=20 (9 строк от m1!), m3 assert=78
    m1_line = body_lines.index("        assertEquals(200, status);") + 1
    m2_line = body_lines.index("        assertEquals(200, status);", m1_line) + 1
    m3_line = body_lines.index("        assertEquals(200, status);", m2_line) + 1
    assert m2_line - m1_line < 20
    assert m3_line > 70

    hunks_m3 = (
        ProposalHunk(["package ru.company;"], ["package ru.company;", "import java.time.Duration;"], 1),
        ProposalHunk(["        assertEquals(200, status);"], ["        assertEquals(201, status);"], m3_line),
    )
    hunks_m1 = (
        ProposalHunk(["package ru.company;"], ["package ru.company;", "import java.time.Duration;"], 1),
        ProposalHunk(["        assertEquals(200, status);"], ["        assertEquals(201, status);"], m1_line),
    )
    flat_before = ["package ru.company;", "        assertEquals(200, status);"]
    flat_after = ["package ru.company;", "import java.time.Duration;", "        assertEquals(201, status);"]

    kb_dir = tmp_path / "alla-kb"
    store = FixStore(kb_dir)
    # Сохраним и отвергнем факт для m3 под СТАРЫМ (legacy flat) id, как до обновления fact_id.
    legacy_id = fact_id("v13:sig", "log:1", "src/T.java", 1, flat_after)
    fact_legacy_m3 = FixFact(
        id=legacy_id, signature="v13:sig", log_digest="log:1", tests=["ru.company.T.m3"],
        file="src/T.java", line=1, before=flat_before, after=flat_after,
        launch_id=777, date="2026-12-05", hunks=hunks_m3,
    )
    store.save(fact_legacy_m3)
    store.forget(legacy_id, "2026-12-05")

    # Новый структурированный факт для того же m3 имеет новый ID, но is_rejected_fact обязан его отклонить.
    new_id_m3 = fact_id("v13:sig", "log:1", "src/T.java", 1, flat_after, hunks=hunks_m3)
    assert new_id_m3 != legacy_id
    fact_new_m3 = FixFact(
        id=new_id_m3, signature="v13:sig", log_digest="log:1", tests=["ru.company.T.m3"],
        file="src/T.java", line=1, before=flat_before, after=flat_after,
        launch_id=778, date="2026-12-06", hunks=hunks_m3,
    )
    assert store.is_rejected_fact(fact_new_m3) is True

    # Предложение с ФАЙЛ: src/T.java:<m3_line> и БЕЗ номера строки у первого блока (import на строке 1)
    # после revert должно распознаваться как отвергнутое по разрешённым позициям (1, m3_line).
    run_dir = tmp_path / "alla-reports" / "778-run"
    paths = ws.RunPaths(run_dir)
    paths.proposal("01").parent.mkdir(parents=True)
    entry = {"file_id": "01", "kb_dir": str(kb_dir), "signature": "v13:sig", "log_digest": "log:1"}
    paths.proposal("01").write_text(
        f"РЕШЕНИЕ: исправить\nФАЙЛ: src/T.java:{m3_line}\n"
        "БЫЛО:\npackage ru.company;\n"
        "СТАЛО:\npackage ru.company;\nimport java.time.Duration;\n"
        f"БЫЛО (строка {m3_line}):\n        assertEquals(200, status);\n"
        "СТАЛО:\n        assertEquals(201, status);\n"
        "ПОЧЕМУ: m3.\n",
        encoding="utf-8",
    )
    assert rejected_proposal(paths, entry, tmp_path) is True

    # Отвергнем m1 и проверим, что соседний метод m2 (в 9 строках, < LINE_WINDOW) НЕ считается отвергнутым.
    id_m1 = fact_id("v13:sig", "log:1", "src/T.java", 1, flat_after, hunks=hunks_m1)
    fact_m1 = FixFact(
        id=id_m1, signature="v13:sig", log_digest="log:1", tests=["ru.company.T.m1"],
        file="src/T.java", line=1, before=flat_before, after=flat_after,
        launch_id=778, date="2026-12-06", hunks=hunks_m1,
    )
    store.save(fact_m1)
    store.forget(id_m1, "2026-12-06")

    paths.proposal("01").write_text(
        f"РЕШЕНИЕ: исправить\nФАЙЛ: src/T.java:{m2_line}\n"
        "БЫЛО (строка 1):\npackage ru.company;\n"
        "СТАЛО:\npackage ru.company;\nimport java.time.Duration;\n"
        f"БЫЛО (строка {m2_line}):\n        assertEquals(200, status);\n"
        "СТАЛО:\n        assertEquals(201, status);\n"
        "ПОЧЕМУ: m2.\n",
        encoding="utf-8",
    )
    assert rejected_proposal(paths, entry, tmp_path) is False

    # Вставка несвязанной строки выше обоих блоков (сдвиг на +1) не должна снимать reject для m3.
    target.write_text("// unrelated comment\n" + target.read_text(encoding="utf-8"), encoding="utf-8")
    shifted_m3 = m3_line + 1
    paths.proposal("01").write_text(
        f"РЕШЕНИЕ: исправить\nФАЙЛ: src/T.java:{shifted_m3}\n"
        "БЫЛО (строка 2):\npackage ru.company;\n"
        "СТАЛО:\npackage ru.company;\nimport java.time.Duration;\n"
        f"БЫЛО (строка {shifted_m3}):\n        assertEquals(200, status);\n"
        "СТАЛО:\n        assertEquals(201, status);\n"
        "ПОЧЕМУ: m3 shifted.\n",
        encoding="utf-8",
    )
    assert rejected_proposal(paths, entry, tmp_path) is True


def test_single_hunk_blank_line_rejection_does_not_collide_with_multi_hunk_fact(tmp_path: Path) -> None:
    """[P2] Одноблочный reject с пустой строкой не должен отклонять двухблочный факт в is_rejected_fact."""
    from alla_skill_lib.fix_facts import FixFact, FixStore, fact_id
    from alla_skill_lib.proposals import ProposalHunk

    kb_dir = tmp_path / "alla-kb"
    store = FixStore(kb_dir)
    # _flatten_hunks для двух блоков вставляет "" между блоками:
    flat_before = ["a();", "", "b();"]
    flat_after = ["a2();", "", "b2();"]
    single_id = fact_id("v13:sig", "log:1", "src/T.java", 10, flat_after)
    single_fact = FixFact(
        id=single_id, signature="v13:sig", log_digest="log:1", tests=["ru.company.T.m1"],
        file="src/T.java", line=10, before=flat_before, after=flat_after,
        launch_id=777, date="2026-12-06",
    )
    store.save(single_fact)
    store.forget(single_id, "2026-12-06")

    multi_hunks = (
        ProposalHunk(["a();"], ["a2();"], 10),
        ProposalHunk(["b();"], ["b2();"], 40),
    )
    multi_id = fact_id("v13:sig", "log:1", "src/T.java", 10, flat_after, hunks=multi_hunks)
    multi_fact = FixFact(
        id=multi_id, signature="v13:sig", log_digest="log:1", tests=["ru.company.T.m1"],
        file="src/T.java", line=10, before=flat_before, after=flat_after,
        launch_id=778, date="2026-12-06", hunks=multi_hunks,
    )
    assert store.is_rejected_fact(multi_fact) is False


def test_code_hints_skips_symlink_cycles_without_crashing(tmp_path: Path) -> None:
    """[P2] Циклический симлинк с тем же именем файла не роняет поиск корректного исходника."""
    project = tmp_path / "proj"
    _write(
        project,
        "src/test/java/ru/company/OrderTest.java",
        "package ru.company;\nclass OrderTest { void create() {} }\n",
    )
    bad_dir = project / "misc"
    bad_dir.mkdir(parents=True)
    loop_a = bad_dir / "OrderTest.java"
    loop_b = bad_dir / "Loop.java"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)

    hints = hints_for_cluster(ProjectIndex(project), ["ru.company.OrderTest.create"], [])
    assert [h.path for h in hints] == ["src/test/java/ru/company/OrderTest.java"]
