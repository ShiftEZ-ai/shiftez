"""Unit tests for order-independent hashed domain revision stamps."""
from types import SimpleNamespace

import pytest

from apps.api.services.published_limit_notices import _published_before_todays_lists
from packages.domain import fairness, finding_causes, generation, score, solver_rules, validation
from packages.domain.versioning import STAMP_HEX_LENGTH, is_revision_stamp, revision_stamp


def test_revision_stamp_is_order_independent_and_idempotent():
    a = revision_stamp("manual-core", ["manual-core-166", "pr-alpha", "pr-beta"])
    b = revision_stamp("manual-core", frozenset({"pr-beta", "manual-core-166", "pr-alpha"}))
    c = revision_stamp("manual-core", [" pr-alpha ", "manual-core-166", "pr-beta", "pr-alpha"])
    assert a == b == c
    assert is_revision_stamp(a, "manual-core")
    assert len(a.removeprefix("manual-core-")) == STAMP_HEX_LENGTH


def test_revision_stamp_changes_when_token_added_or_prefix_differs():
    base = revision_stamp("cp-sat", frozenset({"cp-sat-169"}))
    extended = revision_stamp("cp-sat", frozenset({"cp-sat-169", "pr-new-constraint"}))
    other_prefix = revision_stamp("manual-core", frozenset({"cp-sat-169"}))
    assert base != extended
    assert base != other_prefix
    assert extended != other_prefix


@pytest.mark.parametrize("bad_revisions", [
    [],
    frozenset(),
    ["", "   "],
    ["valid-token", "line-one\nline-two"],
    ["line-one\rline-two"],
])
def test_revision_stamp_fails_closed_on_empty_or_multiline_tokens(bad_revisions):
    with pytest.raises(ValueError):
        revision_stamp("manual-core", bad_revisions)


@pytest.mark.parametrize("bad_prefix", ["", "   ", None, 123])
def test_revision_stamp_fails_closed_on_invalid_prefix(bad_prefix):
    with pytest.raises(ValueError):
        revision_stamp(bad_prefix, {"token"})


@pytest.mark.parametrize("bad_tokens", [[None], [123], ["ok", 456]])
def test_revision_stamp_rejects_non_string_tokens(bad_tokens):
    with pytest.raises(TypeError):
        revision_stamp("manual-core", bad_tokens)


@pytest.mark.parametrize("bad_revisions", ["manual-core-163", "", b"manual-core-163", b""])
def test_revision_stamp_rejects_bare_string_or_bytes_revisions(bad_revisions):
    with pytest.raises(TypeError):
        revision_stamp("manual-core", bad_revisions)


def test_is_revision_stamp_distinguishes_hashed_stamps_from_legacy_numbers():
    stamp = revision_stamp("manual-core", {"manual-core-166"})
    assert is_revision_stamp(stamp, "manual-core")
    assert not is_revision_stamp(stamp, "cp-sat")
    assert not is_revision_stamp("manual-core-166", "manual-core")
    assert not is_revision_stamp("manual-core-96", "manual-core")
    assert not is_revision_stamp("manual-core-earlier", "manual-core")
    assert not is_revision_stamp("manual-core-ABCDEF012345", "manual-core")
    assert not is_revision_stamp("manual-core-0123456789ab0", "manual-core")
    assert not is_revision_stamp("manual-core-0123456789ag", "manual-core")
    assert not is_revision_stamp(None, "manual-core")
    assert not is_revision_stamp(stamp, "")


@pytest.mark.parametrize("prefix,revisions,current,legacy_baselines", [
    ("manual-core", validation.ENGINE_REVISIONS, validation.ENGINE_VERSION, ("manual-core-166", "manual-core-163", "manual-core-168")),
    ("cp-sat", solver_rules.COMPILER_REVISIONS, solver_rules.COMPILER_VERSION, ("cp-sat-169", "cp-sat-164", "cp-sat-171")),
    ("finding-causes", finding_causes.DIAGNOSTIC_REVISIONS, finding_causes.DIAGNOSTIC_VERSION, ("finding-causes-v8",)),
    ("bounded-greedy", generation.ALGORITHM_REVISIONS, generation.ALGORITHM_VERSION, ("bounded-greedy-130", "bounded-greedy-127", "bounded-greedy-132")),
    ("score", score.SCORE_REVISIONS, score.VERSION, ("score-v16",)),
    ("fairness", fairness.FAIRNESS_REVISIONS, fairness.VERSION, ("fairness-v15",)),
])
def test_domain_version_constants_use_hashed_revision_stamps(prefix, revisions, current, legacy_baselines):
    assert isinstance(revisions, frozenset)
    for legacy_baseline in legacy_baselines:
        assert legacy_baseline in revisions
        assert current != legacy_baseline
    assert current == revision_stamp(prefix, revisions)
    assert is_revision_stamp(current, prefix)


@pytest.mark.parametrize("engine_version,expected", [
    (validation.ENGINE_VERSION, False),
    ("manual-core-000000000042", False),  # 12-hex stamp that happens to be all decimal digits
    ("manual-core-166", False),
    ("manual-core-96", False),
    ("manual-core-95", True),
    ("manual-core-77", True),
    ("manual-core-earlier", True),
    (None, True),
])
def test_published_before_todays_lists_recognizes_hashed_engine_stamps(engine_version, expected):
    pub = SimpleNamespace(snapshot={}, validation={"engine_version": engine_version})
    assert _published_before_todays_lists(pub) is expected
