"""Regression checks for condensed distances and disabling the log channel."""

from unittest.mock import patch

import numpy as np
import pytest
import skill_fixtures  # noqa: F401  # добавляет scripts/ в sys.path

from alla_core.services import clustering_service as clustering
from alla_core.models.testops import FailedTestSummary


@pytest.mark.parametrize("documents", [["a !", "word tokens"], ["a !", "", "word tokens"]])
def test_tokenless_nonempty_documents_keep_unit_diagonal(documents: list[str]) -> None:
    matrix = clustering.ClusteringService()._pairwise_similarity(documents)
    np.testing.assert_array_equal(matrix, np.eye(len(documents)))


def test_disabled_logs_do_not_change_step_penalty_or_build_similarity() -> None:
    service = clustering.ClusteringService(clustering.ClusteringConfig(
        similarity_threshold=0.8, log_similarity_weight=0.0, step_path_strict_threshold=0.0,
    ))
    log_calls: list[list[str]] = []

    def similarity(documents: list[str]) -> np.ndarray:
        if documents[0] == "log":
            log_calls.append(documents)
        return np.array([[1.0, 0.5], [0.5, 1.0]]) if documents[0] == "step" else np.ones((2, 2))

    with patch.object(service, "_pairwise_similarity", side_effect=similarity):
        with_log = service._cluster_texts(["message"] * 2, [""] * 2, ["log"] * 2, ["step"] * 2)
        without_log = service._cluster_texts(["message"] * 2, [""] * 2, None, ["step"] * 2)
    assert with_log == without_log
    assert len(set(with_log)) == 2
    assert log_calls == []


@pytest.mark.parametrize("strict", [0.0, 0.5])
def test_condensed_distances_preserve_gates_fallback_and_step_penalties(strict: float) -> None:
    # Captured from the original algorithm: message/log gates, missing channels,
    # assertion gate and step penalties all contribute to this small example.
    matrices = [
        [[1, .75, .2, .1, .65], [.75, 1, .4, .2, .9], [.2, .4, 1, .3, .1],
         [.1, .2, .3, 1, .5], [.65, .9, .1, .5, 1]],
        [[1, .4, .8, .7, .2], [.4, 1, .3, .1, 0], [.8, .3, 1, .6, .4],
         [.7, .1, .6, 1, .2], [.2, 0, .4, .2, 1]],
        [[1, .8, .2, .9, .95], [.8, 1, .1, .7, .4], [.2, .1, 1, .2, .1],
         [.9, .7, .2, 1, .6], [.95, .4, .1, .6, 1]],
        [[1, .8, .2, .5, .9], [.8, 1, .3, .5, .8], [.2, .3, 1, .5, .1],
         [.5, .5, .5, 1, .5], [.9, .8, .1, .5, 1]],
    ]
    expected = [0.2884782608695652, 1.0, 0.2, 0.33336956521739125,
                1.0 if strict else 0.915, 0.3, 0.2102173913043478, 1.0, 1.0, 0.4]
    service = clustering.ClusteringService(clustering.ClusteringConfig(
        log_similarity_weight=0.15, step_path_strict_threshold=strict,
    ))
    with patch.object(service, "_pairwise_similarity", side_effect=[np.array(m) for m in matrices]):
        with patch.object(clustering, "linkage", wraps=clustering.linkage) as linkage:
            service._cluster_texts(
                ["m0", "m1", "m2", "", "m4"], ["t0", "", "t2", "t3", ""],
                ["l0", "l1", "", "l3", "l4"], ["s0", "s1", "s2", "", "s4"],
                assertion_actuals=[None, None, "x", "y", None],
            )
    np.testing.assert_allclose(linkage.call_args.args[0], expected, atol=1e-14)


def test_non_debug_clustering_does_not_compute_similarity_statistics() -> None:
    service = clustering.ClusteringService()
    with patch.object(service, "_similarity_stats", side_effect=AssertionError("unexpected stats")):
        assert service._cluster_texts(["same message"] * 2, [""] * 2) == [1, 1]


@pytest.mark.parametrize("truncated", [False, True])
def test_log_document_strips_selection_markers_only_for_core_truncation(truncated: bool) -> None:
    failure = FailedTestSummary(
        test_result_id=1, name="test", status="failed", log_selection_truncated=truncated,
        log_snippet="--- [файл: app.log] ---\nbackend pool exhausted\n\n"
                    "[... обрезано: было 123456 символов, оставлено 1000 ...]",
    )
    document = clustering._build_log_document(failure, head_lines=50, tail_lines=50)
    assert "backend pool exhausted" in document
    assert ("обрезано" in document) is not truncated


def test_channel_similarity_matches_full_n_tfidf_with_duplicates_and_max_features() -> None:
    """Дедуплицированный _ChannelSimilarity даёт точный IDF и max_features по полному N."""
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.metrics.pairwise import cosine_similarity

    rng = np.random.default_rng(7)
    vocab = [f"tok{k:03d}" for k in range(40)]
    base = [" ".join(rng.choice(vocab, size=10)) for _ in range(15)]
    docs = [base[int(i)] if i >= 0 else "" for i in rng.choice(list(range(15)) + [-1, -1], size=80)]
    docs[0] = "a !"
    docs[1] = "a !"

    cfg = clustering.ClusteringConfig(tfidf_max_features=30, tfidf_ngram_range=(1, 2))
    sim = clustering.ClusteringService(cfg)._pairwise_similarity(docs)

    non_empty = [i for i, d in enumerate(docs) if d.strip()]
    ref_vec = TfidfVectorizer(
        max_features=30, ngram_range=(1, 2), token_pattern=r"(?u)\b\w\w+\b", lowercase=True,
    )
    ref_sub = cosine_similarity(ref_vec.fit_transform([docs[i] for i in non_empty]))
    np.clip(ref_sub, 0.0, 1.0, out=ref_sub)
    np.fill_diagonal(ref_sub, 1.0)
    ref = np.eye(len(docs), dtype=np.float64)
    ref[np.ix_(non_empty, non_empty)] = ref_sub

    np.testing.assert_allclose(np.asarray(sim), ref, atol=1e-14)
    # Два одинаковых документа без токенов не имеют сходства 1.0 между собой (только диагональ).
    assert sim[0, 0] == 1.0
    assert sim[0, 1] == 0.0


def test_sparse_fallback_matches_dense_unique_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """При U > _DENSE_UNIQUE_LIMIT разреженный путь даёт те же кластеры, gates и near_pairs."""
    failures = [
        FailedTestSummary(
            test_result_id=100 + i,
            name=f"t{i}",
            status="failed",
            status_message=f"expected: <200> but was: <{500 + (i % 2)}> on order {i}",
            status_trace=f"AssertionError\n  at Service{i % 3}.call(Service.java:{10 + i})",
            failed_step_path=f"Step {i % 2}",
            log_snippet=(
                "--- [файл: app.log] ---\n"
                f"[строка {i + 1}]\n"
                f"2026-10-14 12:30:01,220 ERROR [com.app.Svc] (task-1) "
                f"unique_err_{i % 4} details {i}"
            ),
        )
        for i in range(12)
    ]
    cfg = clustering.ClusteringConfig(log_similarity_weight=0.15)
    dense_svc = clustering.ClusteringService(cfg)
    dense_report = dense_svc.cluster_failures(1, failures)
    dense_condensed = dense_svc._last_condensed

    monkeypatch.setattr(clustering._ChannelSimilarity, "_DENSE_UNIQUE_LIMIT", 1)
    monkeypatch.setattr(clustering._LogErrorGate, "_DENSE_UNIQUE_LIMIT", 1)
    sparse_svc = clustering.ClusteringService(cfg)
    sparse_report = sparse_svc.cluster_failures(1, failures)
    sparse_condensed = sparse_svc._last_condensed

    assert dense_condensed is not None and sparse_condensed is not None
    np.testing.assert_allclose(sparse_condensed, dense_condensed, atol=1e-14)
    assert [c.member_test_ids for c in sparse_report.clusters] == [
        c.member_test_ids for c in dense_report.clusters
    ]
    assert sparse_report.gates == dense_report.gates
    assert sparse_report.near_pairs == dense_report.near_pairs


def test_cluster_failures_caches_file_error_text_once_per_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_file_error_text вызывается один раз на падение вместо трёх проходов."""
    calls = 0
    real_fn = clustering._file_error_text

    def spy(body: str) -> str:
        nonlocal calls
        calls += 1
        return real_fn(body)

    monkeypatch.setattr(clustering, "_file_error_text", spy)
    failures = [
        FailedTestSummary(
            test_result_id=1 + i,
            name=f"t{i}",
            status="failed",
            status_message="expected: <200> but was: <500>",
            failed_step_path="POST /orders",
            log_snippet=(
                "--- [файл: app.log] ---\n"
                "[строка 1]\n"
                f"2026-10-14 12:00:01,000 ERROR [com.app.Svc] failure kind {i % 2}"
            ),
        )
        for i in range(6)
    ]
    clustering.ClusteringService(
        clustering.ClusteringConfig(log_similarity_weight=0.15)
    ).cluster_failures(1, failures)
    assert calls == len(failures)


def test_sparse_log_error_gate_does_not_cache_unique_singleton_pairs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """В разреженном режиме _LogErrorGate не хранит O(U^2) кэш для уникальных наборов."""
    import numpy as np
    from alla_core.services.clustering_service import _ErrorBlock, _LogErrorGate

    monkeypatch.setattr(_LogErrorGate, "_DENSE_UNIQUE_LIMIT", 2)
    blocks = [
        (_ErrorBlock(f"unique error servicealpha{i} failure", frozenset(), 1),)
        for i in range(10)
    ]
    gate = _LogErrorGate(blocks, threshold=0.30, ngram_range=(1, 2))
    for i in range(len(blocks) - 1):
        gate.row_verdicts(i, np.arange(i + 1, len(blocks)))
    assert len(gate._verdict_cache) == 0
