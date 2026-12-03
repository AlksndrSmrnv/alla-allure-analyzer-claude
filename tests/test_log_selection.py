"""Регрессии общего бюджета логов и временного контекста отбора."""

import asyncio
import json

import pytest

import skill_fixtures  # noqa: F401  # добавляет scripts/ в sys.path
from alla_core.models.clustering import ClusterSignature, FailureCluster
from alla_core.models.testops import AttachmentMeta, FailedTestSummary, TriageReport
from alla_core.services.attachment_handlers import HandlerResult
from alla_core.services.log_extraction_service import LogExtractionConfig, LogExtractionService
from alla_skill_lib.kb import cluster_signature
from alla_skill_lib.report import load_models


class _Provider:
    def __init__(self, sections):
        self.sections = sections

    async def get_attachments_for_test_result(self, _test_id):
        return [AttachmentMeta(id=i + 1, name=f"source-{i}.log", type="text/plain")
                for i in range(len(self.sections))]

    async def get_attachment_content(self, attachment_id):
        return self.sections[attachment_id - 1].encode()


class _WholeText:
    name = "whole-text"
    priority = 1

    def handle(self, ctx):
        return HandlerResult(section=ctx.decoded_text or "", label="файл")


def _summary(**kwargs):
    return FailedTestSummary(test_result_id=1, name="failure", status="failed", **kwargs)


def _enrich(sections, budget=1000, **kwargs):
    summary = _summary(**kwargs)
    service = LogExtractionService(_Provider(sections), LogExtractionConfig(max_snippet_chars=budget),
                                   handlers=[_WholeText()])
    asyncio.run(service.enrich_with_logs([summary]))
    return summary


def _cluster():
    return FailureCluster(cluster_id="c1", label="failure", signature=ClusterSignature(),
                          representative_test_id=1, member_test_ids=[1], member_count=1,
                          example_message="request failed")


def test_late_related_error_replaces_earlier_noise_within_total_budget():
    summary = _enrich(["\n\n".join(f"heartbeat {i} " + "x" * 180 for i in range(30)),
                       "ERROR OrderService request 123456789 failed"],
                      status_message="OrderService 123456789")
    assert "OrderService request 123456789" in summary.log_snippet
    assert len(summary.log_snippet) <= 1000
    assert summary.log_selection_truncated is True
    assert summary.log_snippet.count("[... обрезано:") == 1


def test_short_sections_keep_exact_bytes_and_exclude_selection_fields():
    sections = ["backend pool exhausted\r\n", "raw [... обрезано: application data ...]\n"]
    summary = _enrich(sections, status_message="request failed", status_trace="trace line")
    expected = "\n\n".join(f"--- [файл: source-{i}.log] ---\n{text}"
                           for i, text in enumerate(sections))
    assert summary.log_snippet.encode() == expected.encode()
    assert summary.log_selection_truncated is False
    assert summary.log_selection_error == "request failed\ntrace line"
    assert not any(key.startswith("log_selection_") for key in summary.model_dump())


def test_first_overflow_rescores_all_previously_literal_sections():
    from alla_core.utils.log_focus import StreamingLogSelector
    selector = StreamingLogSelector("OrderService", 700)
    first = "ERROR OrderService early cause\n" + "x" * 250
    selector.add_section("--- [файл: first.log] ---", first)
    assert selector.render() == f"--- [файл: first.log] ---\n{first}"
    selector.add_section("--- [файл: later.log] ---", "heartbeat\n" + "y" * 700)
    assert selector.truncated
    assert "OrderService early cause" in selector.render()
    assert len(selector.render()) <= 700


def test_streaming_state_is_bounded_and_order_ties_stay_earliest():
    from alla_core.utils.log_focus import StreamingLogSelector
    selector = StreamingLogSelector("unrelated", 1000)
    for i in range(1000):
        selector.add_section(f"--- [файл: source-{i}.log] ---", f"heartbeat {i}\n" + "x" * 100)
        assert selector.retained_chars <= 1000
        assert all(len(block.text) <= 500 and not hasattr(block, "original") for block in selector._blocks.values())
    rendered = selector.render()
    assert "heartbeat 0" in rendered
    assert "heartbeat 999" not in rendered
    assert len(rendered) <= 1000


def test_core_http_sections_keep_their_headers_when_truncated():
    from alla_core.utils.log_focus import StreamingLogSelector
    from alla_core.utils.log_utils import parse_log_sections
    selector = StreamingLogSelector("request", 500)
    selector.add_section("--- [HTTP: response.json] ---", "request failed\n" + "x" * 3000)
    snippet = selector.render()
    assert snippet.startswith("--- [HTTP: response.json] ---\n")
    assert parse_log_sections(snippet, include_http=False) == []


def test_prompt_many_core_gaps_keeps_content_and_single_footer():
    from alla_core.utils.log_focus import focus_log
    footer = "[... обрезано: было 9000 символов, оставлено 5000 ...]"
    snippet = "\n\n".join(f"--- [файл: file-{i}.log] ---\n[…]\n\nERROR OrderService cause {i}\n\n[…]"
                           for i in range(30)) + "\n\n" + footer
    focused = focus_log(snippet, "OrderService", 450, log_selection_truncated=True)
    assert "OrderService cause" in focused
    assert focused.count(footer) == 1
    assert "[… пропущено блоков:" in focused or "[…]" not in focused
    assert len(focused) <= 450


@pytest.mark.parametrize("literal", [
    "[... обрезано: " + "noise " * 80 + "]",
    "[... обрезано: было 9000 символов, оставлено 5000 ...]",
])
def test_marker_like_untruncated_text_is_not_pinned(literal):
    from alla_core.utils.log_focus import focus_log
    focused = focus_log("--- [файл: app.log] ---\nheartbeat " + "x" * 2000
                        + f"\n\nERROR OrderService cause\n\n{literal}",
                        "OrderService", 200)
    assert "OrderService cause" in focused
    assert "[... обрезано:" not in focused


def test_generated_markers_do_not_change_feedback_anchor_but_raw_markers_do():
    body = "--- [файл: app.log] ---\nbackend pool exhausted"
    baseline = cluster_signature(_cluster(), {1: _summary(status_message="request failed", log_snippet=body)})
    marked = _summary(status_message="request failed", log_snippet=body + "\n\n[…]\n\n[... обрезано: было 9000 символов, оставлено 1000 ...]",
                      log_selection_truncated=True)
    assert cluster_signature(_cluster(), {1: marked}) == baseline
    raw = _summary(status_message="request failed", log_snippet=body + "\n[... обрезано: literal application data ...]")
    assert cluster_signature(_cluster(), {1: raw}) != baseline


def test_untruncated_full_model_json_roundtrip_preserves_signature():
    summary = _enrich(["backend pool exhausted"], status_message="request failed")
    cluster = _cluster()
    triage = TriageReport(launch_id=1, total_results=1, failed_count=1, broken_count=0,
                          failed_tests=[summary])
    run = json.loads(json.dumps({"triage": triage.model_dump(mode="json")}))
    restored, _ = load_models(run)
    assert cluster_signature(cluster, {1: summary}) == cluster_signature(cluster, {1: restored.failed_tests[0]})
    assert not any(key.startswith("log_selection_") for key in run["triage"]["failed_tests"][0])


def test_selection_context_freezes_first_twenty_trace_lines_and_known_hint():
    class LateHint(_WholeText):
        def handle(self, ctx):
            return HandlerResult(section=ctx.decoded_text or "", label="файл", correlation_hint="late hint")

    trace = "\n".join(f"trace {i}" for i in range(21))
    summary = _summary(status_message="symptom", status_trace=trace, correlation_hint="known hint")
    service = LogExtractionService(_Provider(["short log"]), handlers=[LateHint()])
    asyncio.run(service.enrich_with_logs([summary]))
    assert summary.log_selection_error == "symptom\n" + "\n".join(trace.splitlines()[:20]) + "\nknown hint"
    assert "trace 20" not in summary.log_selection_error
    assert "late hint" not in summary.log_selection_error
    assert summary.correlation_hint == "late hint"


def test_first_correlation_hint_survives_eviction_and_empty_section():
    class EmptyHint(_WholeText):
        def handle(self, ctx):
            if ctx.att.id == 1:
                return HandlerResult(section="", label="HTTP", correlation_hint="first hint")
            return HandlerResult(section=ctx.decoded_text or "", label="файл", correlation_hint="later hint")

    summary = _summary(status_message="OrderService")
    service = LogExtractionService(_Provider(["empty", "heartbeat\n" + "x" * 3000,
                                             "ERROR OrderService cause"]),
                                   LogExtractionConfig(max_snippet_chars=500), handlers=[EmptyHint()])
    asyncio.run(service.enrich_with_logs([summary]))
    assert summary.correlation_hint == "first hint"
    assert "OrderService cause" in summary.log_snippet


def test_prompt_uses_actual_member_frozen_context_and_flag(monkeypatch):
    from alla_core.config import Settings
    from alla_skill_lib import cluster_task
    cluster = _cluster()
    cluster.member_test_ids = [1, 2]
    source = FailedTestSummary(test_result_id=2, name="member", status="failed", log_snippet="selected log",
                               log_selection_error="frozen member context", log_selection_truncated=True)
    seen = []

    def focus(snippet, error, budget, *, log_selection_truncated=False):
        seen.append((snippet, error, log_selection_truncated))
        return snippet

    monkeypatch.setattr(cluster_task, "focus_log", focus)
    cluster_task.build_cluster_task(cluster=cluster, position=1, total=1, launch_id=1,
                                   answer_path="/tmp/answer.md", next_command="next", tests_by_id={1: _summary(), 2: source},
                                   log_snippet="selected log", full_trace="representative trace", frames=[], hints=[],
                                   settings=Settings(endpoint="https://example.test", token="test"))
    assert seen == [("selected log", "frozen member context", True)]
    cluster_task.build_cluster_task(cluster=cluster, position=1, total=1, launch_id=1,
                                   answer_path="/tmp/answer.md", next_command="next", tests_by_id={1: _summary(), 2: source},
                                   log_snippet="custom log", full_trace="representative trace", frames=[], hints=[],
                                   settings=Settings())
    assert seen[-1] == ("custom log", "request failed\nrepresentative trace", False)


def test_streaming_no_headerless_fallback_when_source_metadata_exceeds_budget():
    from alla_core.utils.log_focus import StreamingLogSelector
    selector = StreamingLogSelector("OrderService", 500)
    selector.add_section("--- [HTTP: " + "x" * 600 + "] ---", "ERROR OrderService cause")
    assert selector.truncated is True
    assert selector.render() == ""


def test_streaming_accounting_matches_render_across_insertions_and_evictions():
    from alla_core.utils.log_focus import StreamingLogSelector
    selector = StreamingLogSelector("OrderService 123456789", 1000)
    for section in range(40):
        body = "\n\n".join(
            ("ERROR OrderService 123456789" if (section + block) % 5 == 0 else "heartbeat")
            + " x" * (5 + (section * 7 + block * 13) % 80)
            for block in range(15)
        )
        selector.add_section(f"--- [файл: source-{section}.log] ---", body)
        assert selector._render_size() == len(selector.render())
        assert len(selector.render()) <= 1000


def test_short_block_stream_has_no_per_candidate_full_render(monkeypatch):
    from alla_core.utils.log_focus import StreamingLogSelector
    selector = StreamingLogSelector("unrelated", 65536)
    renders = []
    original = selector._render_retained

    def render():
        renders.append(True)
        return original()

    monkeypatch.setattr(selector, "_render_retained", render)
    selector.add_section("--- [файл: tiny.log] ---", "\n\n".join("x" for _ in range(23000)))
    assert renders == []
    assert len(selector.render()) <= 65536
    assert len(renders) == 1


def test_huge_unrelated_first_line_does_not_displace_late_matching_line():
    summary = _enrich(["INFO payload=" + "x" * 9000 + "\nERROR OrderService cause"],
                      status_message="OrderService")
    assert "ERROR OrderService cause" in summary.log_snippet
    assert len(summary.log_snippet) <= 1000


@pytest.mark.parametrize("level", ["ERROR", "INFO"])
@pytest.mark.parametrize("context", ["", "\ncontext " + "y" * 22])
def test_huge_first_anchor_preserves_later_signal_line(level, context):
    from alla_core.utils.log_focus import StreamingLogSelector
    selector = StreamingLogSelector("OrderService", 1000)
    selector.add_section("--- [файл: app.log] ---", f"{level} OrderService payload=" + "x" * 9000
                         + context + "\nERROR OrderService root cause pool exhausted")
    result = selector.render()
    assert f"{level} OrderService payload=" in result
    assert "ERROR OrderService root cause pool exhausted" in result
    assert len(result) <= 1000


def test_only_last_extraction_footer_is_metadata_and_earlier_raw_footer_is_evidence():
    from alla_core.utils.log_focus import focus_log, strip_log_selection_metadata
    raw = "[... обрезано: было 42 символов, оставлено 24 ...]"
    generated = "[... обрезано: было 9000 символов, оставлено 5000 ...]"
    snippet = "--- [файл: app.log] ---\nbackend pool exhausted\n\n" + raw + "\n\n[…]\n\n" + generated
    stripped = strip_log_selection_metadata(snippet)
    assert raw in stripped
    assert generated not in stripped
    assert "[…]" not in stripped
    baseline = _summary(status_message="request failed", log_snippet="--- [файл: app.log] ---\nbackend pool exhausted\n\n" + raw)
    marked = _summary(status_message="request failed", log_snippet=snippet, log_selection_truncated=True)
    assert cluster_signature(_cluster(), {1: marked}) == cluster_signature(_cluster(), {1: baseline})
    focused = focus_log(snippet + "\n", "символов оставлено", 170, log_selection_truncated=True)
    assert raw in focused
    assert focused.count(generated) == 1


@pytest.mark.parametrize("budget", [100, 150])
def test_prompt_tiny_fallback_drops_footer_before_meaningful_content(budget):
    from alla_core.utils.log_focus import focus_log
    footer = "[... обрезано: было 9000 символов, оставлено 5000 ...]"
    snippet = "--- [файл: app.log] ---\nERROR OrderService cause " + "x" * 3000 + "\n\n" + footer
    result = focus_log(snippet, "OrderService", budget, log_selection_truncated=True)
    assert "OrderService cause" in result
    assert len(result) <= budget


@pytest.mark.parametrize("frames", [
    [],
    ["at ru.company.orders.OrderTest.createOrder(OrderTest.java:6)"],
    ["Caused by: java.net.ConnectException: Connection refused"],
    ["at ru.company.Job.run(Unknown Source)"],
])
def test_task_without_code_hints_says_code_not_found_and_forbids_searching(frames):
    # «Правила» велят открывать только файлы из раздела «Где искать код автотеста»; без него
    # субагенты искали код сами через ls/find (стенд Qwen, P04). Подсказок нет — кадры тоже не
    # сопоставились: «открой файлы из кадров» вело к glob (E07).
    from alla_core.config import Settings
    from alla_skill_lib import cluster_task
    task = cluster_task.build_cluster_task(
        cluster=_cluster(), position=1, total=1, launch_id=1, answer_path="/tmp/answer.md",
        next_command="next", tests_by_id={1: _summary()}, log_snippet=None,
        full_trace=None, frames=frames, hints=[], settings=Settings())
    section = task.split("--- Где искать код автотеста (пути от корня проекта) ---\n")[1]
    assert section.startswith("- не найден:") and "код не ищи" in section
    assert "Открой файлы" not in section and "без строки «КОД:»" in section
    # подсказок нет и при нераспознанном или неоднозначном имени теста — исходник может быть
    assert "не удалось сопоставить" in section and "файлов с этими тестами" not in section
    head = task.split("--- Где искать")[0]
    if cluster_task.has_frame_files(frames):
        assert "Кадры стека из кода проекта" in head
    else:
        assert "Кадры стека из кода проекта" not in head
        for line in frames:  # «Caused by» остаётся в задании как данные о причине
            assert line in head


def test_error_events_outrank_matching_info_events_in_streaming_and_focus():
    """Ошибки лога важнее обычных INFO-записей, даже если INFO совпадает со словами ассерта."""
    from alla_core.utils.log_focus import StreamingLogSelector, focus_log

    info_blocks = [
        f"[строка {i + 1}]\n2026-10-03 11:00:{i:02d}.100 [INFO] OrderService createOrder "
        f"retry_on_error=false payload {'x' * 80}"
        for i in range(12)
    ]
    multiline_info = (
        "[строки 13–14]\n2026-10-03 11:00:13.000 [INFO] OrderService payload:\n"
        '{"order": "ORD-11",\n\n'
        '[строки 15–16]\n"detail": "OrderService createOrder ' + "z" * 90 + '"}'
    )
    error_block = (
        "[строка 20]\n2026-10-03 11:00:20.000 [ERROR] DiscountEngine: rule DR-5 missing"
    )
    business_error = (
        '[строка 21]\n2026-10-03 11:00:21.000 [INFO] AccountClient - Response '
        '{"status":"REJECTED","errorCode":6,"errorMessage":"счет закрыт"}'
    )
    body = "\n\n".join([*info_blocks, multiline_info, error_block, business_error])
    error_text = "OrderService createOrder ORD-11 detail mismatch"

    selector = StreamingLogSelector(error_text, 750)
    selector.add_section("--- [файл: service.log] ---", body)
    streamed = selector.render()
    assert len(streamed) <= 750
    assert "rule DR-5 missing" in streamed
    assert '"errorCode":6' in streamed

    focused = focus_log(f"--- [файл: service.log] ---\n{body}", error_text, 750)
    assert len(focused) <= 750
    assert "rule DR-5 missing" in focused
    assert '"errorCode":6' in focused


def test_two_stage_truncation_keeps_error_above_shrunk_info_tail():
    """Повторная обрезка StreamingLogSelector → focus_log не отдаёт хвосту сокращённого INFO
    после внутриблочного «[…]» приоритет ошибки."""
    from alla_core.utils.log_focus import StreamingLogSelector, focus_log

    filler = "\n".join(f"  field_{i}: value_{i} " + "a" * 35 for i in range(25))
    big_info = (
        "[строки 1–30]\n"
        "2026-10-03 11:00:00.100 [INFO] [operUID=op-1] Request accepted\n"
        f"{filler}\n"
        "  OrderService createOrder ORD-11 status mismatch payload detail " + "b" * 100
    )
    error_block = (
        "[строка 31]\n"
        "2026-10-03 11:00:01.000 [ERROR] [operUID=op-1] DiscountEngine: rule DR-5 missing"
    )
    error_text = "OrderService createOrder ORD-11 status mismatch payload detail"

    selector = StreamingLogSelector(error_text, 1000)
    selector.add_section("--- [файл: service.log] ---", f"{big_info}\n\n{error_block}")
    streamed = selector.render()
    assert selector.truncated is True
    assert "rule DR-5 missing" in streamed
    assert "[…]" in streamed

    focused = focus_log(streamed, error_text, 450, log_selection_truncated=True)
    assert len(focused) <= 450
    assert "rule DR-5 missing" in focused


@pytest.mark.parametrize("budget", [1000, 2000, 4000])
def test_structured_json_journal_keeps_error_over_matching_info_entries(budget: int):
    """В структурированном JSON-журнале ERROR-запись в конце не вытесняется ранними INFO,
    совпавшими по словам с текстом ассерта (и при потоковом отборе, и в focus_log)."""
    from alla_core.utils.log_focus import StreamingLogSelector, focus_log

    entries = [
        {
            "deploymentUnit": "orders",
            "tenantCode": "t1",
            "operUID": "op-1",
            "logLevel": "INFO",
            "message": f"OrderService createOrder step {i} payload " + "x" * 40,
        }
        for i in range(20)
    ]
    entries.append({
        "deploymentUnit": "orders",
        "tenantCode": "t1",
        "operUID": "op-1",
        "logLevel": "ERROR",
        "message": "NullPointerException: discount table is null",
    })
    body = json.dumps(entries, ensure_ascii=False, indent=2)
    error_text = "OrderService createOrder step payload"

    selector = StreamingLogSelector(error_text, budget)
    selector.add_section("--- [журнал: journal.json] ---", body)
    streamed = selector.render()
    assert len(streamed) <= budget
    assert "NullPointerException: discount table is null" in streamed

    focused = focus_log(f"--- [журнал: journal.json] ---\n{body}", error_text, budget)
    assert len(focused) <= budget
    assert "NullPointerException: discount table is null" in focused


def test_error_tokens_keeps_three_letter_domain_terms_and_short_composite_ids():
    from alla_core.utils.log_focus import ID_WEIGHT, error_tokens

    tokens = error_tokens("HSM key error for ORD-11 and D-4410 via SQL on 2026-10-14 for the user")
    assert tokens["hsm"] == 1.0
    assert tokens["key"] == 1.0
    assert tokens["sql"] == 1.0
    assert tokens["ord-11"] == ID_WEIGHT
    assert tokens["d-4410"] == ID_WEIGHT
    assert "for" not in tokens and "the" not in tokens
    assert "2026-10-14" not in tokens


def test_focus_log_equal_score_keeps_both_head_and_tail_blocks():
    """При равном score без пересечения с ошибкой сохраняются и начало, и хвост лога."""
    from alla_core.utils.log_focus import focus_log

    blocks = [
        f"[строка {i + 1}]\n2026-10-14 10:00:{i:02d} [ERROR] Background failure #{i} " + "z" * 45
        for i in range(10)
    ]
    snippet = "--- [файл: app.log] ---\n" + "\n\n".join(blocks)
    focused = focus_log(snippet, "unrelated assertion", 500)
    assert len(focused) <= 500
    assert "Background failure #0" in focused
    assert "Background failure #9" in focused


def test_focus_log_block_overhead_enforces_total_budget_in_one_pass():
    """``block_overhead`` учитывает стоимость заголовка каждого куска за один проход."""
    from alla_core.utils.log_focus import focus_log, log_pieces

    blocks = [
        f"[строка {i + 1}]\n2026-10-14 10:00:{i:02d} [ERROR] Short err {i}"
        for i in range(25)
    ]
    snippet = "--- [файл: app.log] ---\n" + "\n\n".join(blocks)
    overhead = 60
    budget = 900
    # Сам snippet меньше budget (или близок), но с 25 заголовками по 60 символов сильно превышает его.
    focused = focus_log(snippet, "unrelated", budget, block_overhead=overhead)
    data_pieces = [piece for piece in log_pieces(focused) if not piece.meta]
    assert data_pieces
    assert len(focused) + len(data_pieces) * overhead <= budget


def test_warn_outranks_info_and_error_outranks_warn_in_streaming_and_focus():
    """Приоритет отбора: ERROR (2) > WARN (1) > INFO/DEBUG (0) — и в потоке, и в focus_log."""
    from alla_core.utils.log_focus import StreamingLogSelector, focus_log

    info_blocks = [
        f"[строка {i + 1}]\n2026-10-14 11:00:{i:02d}.100 [INFO] OrderService createOrder "
        f"ORD-11 payload {'x' * 90}"
        for i in range(15)
    ]
    warn_block = (
        "[строка 20]\n2026-10-14 11:00:20.000 [WARN] CircuitBreaker: upstream latency spike"
    )
    error_block = (
        "[строка 25]\n2026-10-14 11:00:25.000 [ERROR] LedgerEngine: invariant violation"
    )
    body = "\n\n".join([*info_blocks, warn_block, error_block])
    error_text = "OrderService createOrder ORD-11 payload"

    # Бюджет хватает на ERROR + WARN, но не на все INFO (несмотря на совпадение слов в INFO)
    selector = StreamingLogSelector(error_text, 600)
    selector.add_section("--- [файл: service.log] ---", body)
    streamed = selector.render()
    assert len(streamed) <= 600
    assert "invariant violation" in streamed
    assert "upstream latency spike" in streamed

    focused = focus_log(f"--- [файл: service.log] ---\n{body}", error_text, 600)
    assert len(focused) <= 600
    assert "invariant violation" in focused
    assert "upstream latency spike" in focused

    # Очень тесный бюджет (влезает только ERROR): ERROR строго вытесняет WARN
    padded_warn = warn_block + " " + ("w" * 160)
    padded_error = error_block + " " + ("e" * 160)
    tight_selector = StreamingLogSelector(error_text, 380)
    tight_selector.add_section("--- [файл: service.log] ---", f"{padded_warn}\n\n{padded_error}")
    tight_streamed = tight_selector.render()
    assert "invariant violation" in tight_streamed
    assert "upstream latency spike" not in tight_streamed

    tight_focused = focus_log(
        f"--- [файл: service.log] ---\n{padded_warn}\n\n{padded_error}", error_text, 380,
    )
    assert "invariant violation" in tight_focused
    assert "upstream latency spike" not in tight_focused


def test_structured_json_journal_ranks_error_above_warn_above_info():
    """В JSON-журнале WARN-запись побеждает INFO с совпавшими словами, а ERROR побеждает WARN."""
    from alla_core.utils.log_focus import focus_log

    entries = [
        {
            "deploymentUnit": "payhub",
            "logLevel": "INFO",
            "message": f"OrderService createOrder step {i} " + ("x" * 70),
        }
        for i in range(18)
    ]
    entries[9] = {
        "deploymentUnit": "payhub",
        "logLevel": "WARN",
        "message": "SettlementLock: retry contention detected",
    }
    body = json.dumps(entries, ensure_ascii=False, indent=2)
    focused = focus_log(
        f"--- [журнал: journal.json] ---\n{body}",
        "OrderService createOrder step",
        900,
    )
    assert len(focused) <= 900
    assert "SettlementLock: retry contention detected" in focused


def test_low_priority_budget_and_line_cap_trim_info_without_shrinking_error_or_warn():
    """``low_priority_budget`` и ``low_priority_max_lines`` режут INFO-шум даже внутри общего
    лимита 20 КБ, но сохраняют полный бюджет для ERROR/WARN."""
    from alla_core.utils.log_focus import focus_log

    # 1) 14 КБ чистых INFO (< 20 КБ) всё равно подрезаются до low_priority_budget
    info_blocks = [
        f"[строка {i}]\n2026-10-14 10:00:{i % 60:02d} [INFO] Pipeline stage={i:03d} " + ("a" * 160)
        for i in range(1, 71)
    ]
    info_snippet = "--- [файл: app.log] ---\n" + "\n\n".join(info_blocks)
    assert len(info_snippet) < 20_000
    capped = focus_log(
        info_snippet, "unrelated", 20_000,
        low_priority_budget=4_000, low_priority_max_lines=60,
    )
    assert len(capped) < 5_000
    assert "stage=001" in capped and "stage=070" in capped
    assert "stage=035" not in capped
    assert "[… пропущено блоков:" in capped

    # 2) Короткие INFO-строки (мало символов, много строк) режутся по low_priority_max_lines
    from alla_core.utils.log_focus import log_pieces

    short_info = "--- [файл: short.log] ---\n" + "\n\n".join(
        f"[строка {i}]\n2026-10-14 10:00:{i % 60:02d} [INFO] tick {i}" for i in range(1, 121)
    )
    capped_lines = focus_log(
        short_info, "unrelated", 20_000,
        low_priority_budget=6_000, low_priority_max_lines=30,
    )
    kept_short_blocks = [piece for piece in log_pieces(capped_lines) if not piece.meta]
    assert len(kept_short_blocks) == 15  # 15 однострочных блоков × 2 строки в clusters/NN.md = 30
    assert "tick 1\n" in capped_lines or "tick 1" in capped_lines
    assert "tick 120" in capped_lines
    assert "tick 60" not in capped_lines

    # 3) ERROR и WARN сохраняют полный 20 КБ бюджет без урезания по low_priority_budget
    error_blocks = [
        f"[строка {i}]\n2026-10-14 10:00:{i % 60:02d} [ERROR] Failure #{i:03d} " + ("e" * 160)
        for i in range(1, 71)
    ]
    error_snippet = "--- [файл: err.log] ---\n" + "\n\n".join(error_blocks)
    kept_errors = focus_log(
        error_snippet, "unrelated", 20_000,
        low_priority_budget=4_000, low_priority_max_lines=30,
    )
    assert kept_errors == error_snippet

    warn_blocks = [
        f"[строка {i}]\n2026-10-14 10:00:{i % 60:02d} [WARN] Warning #{i:03d} " + ("w" * 160)
        for i in range(1, 71)
    ]
    warn_snippet = "--- [файл: warn.log] ---\n" + "\n\n".join(warn_blocks)
    kept_warns = focus_log(
        warn_snippet, "unrelated", 20_000,
        low_priority_budget=4_000, low_priority_max_lines=30,
    )
    assert kept_warns == warn_snippet

    # 4) Одиночный гигантский многострочный INFO-блок урезается с сохранением пометки, головы и хвоста
    huge_info = (
        "--- [файл: big.log] ---\n[строки 1–160]\n"
        "2026-10-14 10:00:01 [INFO] Huge dump head\n"
        + "\n".join(f"  item_{i:03d}=ok" for i in range(1, 159))
        + "\n  item_tail=done"
    )
    capped_single = focus_log(
        huge_info, "unrelated", 20_000,
        low_priority_budget=4_800, low_priority_max_lines=24,
    )
    assert "[строки 1–160]" in capped_single
    assert "Huge dump head" in capped_single
    assert "item_tail=done" in capped_single
    assert len(capped_single.splitlines()) <= 32
