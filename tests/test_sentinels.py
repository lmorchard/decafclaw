"""Tests for the shared response sentinels (``HEARTBEAT_OK``, ``BACKGROUND_WAKE_OK``).

These markers survive the heartbeat-timer excision (#2350): schedules and
other unattended turns still use them to report a quiet cycle, so they live
in ``sentinels.py`` with their behavior tests here.
"""

from decafclaw.media import ToolResult
from decafclaw.sentinels import (
    is_background_wake_ok,
    is_heartbeat_ok,
    response_starts_with_sentinel,
)

# -- HEARTBEAT_OK detection tests --


def test_is_heartbeat_ok_present():
    assert is_heartbeat_ok(ToolResult(text="HEARTBEAT_OK")) is True


def test_is_heartbeat_ok_case_insensitive():
    assert is_heartbeat_ok(ToolResult(text="heartbeat_ok")) is True
    assert is_heartbeat_ok(ToolResult(text="Heartbeat_OK — nothing to report")) is True


def test_is_heartbeat_ok_ignores_mid_response_mention():
    """Tightened in #450: merely *mentioning* the sentinel is not a quiet cycle.

    The old substring rule is what forced agent.py to order the loop-breaker
    note ahead of accumulated preambles — a preamble mentioning HEARTBEAT_OK
    landed in the 300-char window and suppressed the alert.
    """
    assert is_heartbeat_ok(ToolResult(text="Everything is fine. heartbeat_ok")) is False
    assert is_heartbeat_ok(ToolResult(text="I could say HEARTBEAT_OK but things changed")) is False


def test_is_heartbeat_ok_allows_leading_whitespace():
    assert is_heartbeat_ok(ToolResult(text="  \n HEARTBEAT_OK")) is True


def test_is_heartbeat_ok_requires_a_word_boundary():
    """HEARTBEAT_OKAY is not HEARTBEAT_OK — the property BACKGROUND_WAKE_OK
    already had, now shared rather than duplicated."""
    assert is_heartbeat_ok(ToolResult(text="HEARTBEAT_OKAY then more")) is False


def test_is_heartbeat_ok_beyond_300_chars():
    padding = "x" * 300
    assert is_heartbeat_ok(ToolResult(text=padding + "HEARTBEAT_OK")) is False


def test_is_heartbeat_ok_not_present():
    assert is_heartbeat_ok(ToolResult(text="Something happened that needs attention.")) is False


def test_is_heartbeat_ok_none_result():
    assert is_heartbeat_ok(None) is False


def test_is_heartbeat_ok_false_on_abnormal_termination():
    """An abnormally-terminated heartbeat/scheduled turn must never be reported
    as OK, however its text reads (#710).

    `_finalize_with_note` in agent.py delivers the termination note first and
    the turn's accumulated mid-turn preambles after it, so an abnormally
    terminated turn's `ToolResult.text` always carries one of the two markers.
    polling.py instructs the agent to say "HEARTBEAT_OK" when there is nothing
    to report, which makes a sentinel-bearing preamble a plausible utterance.

    The sentinel is placed FIRST here, with the marker after it. #450 tightened
    the sentinel match to start-anchored, which already rejects the original
    note-first fixture — so a note-first fixture no longer exercises the
    override at all, and this guard would pass with
    `_ABNORMAL_TERMINATION_MARKERS` deleted. Sentinel-first is the arrangement
    only the whole-response marker check can catch, which is exactly why #714
    scoped that check to the whole response rather than to the scan window.
    Both markers are covered; asserting only the max-iterations one would let
    the loop-breaker path stay broken.
    """
    # Markers mirror _finalize_max_iterations / _finalize_loop_break (agent.py).
    max_iterations_text = (
        "HEARTBEAT_OK — nothing new since the last check."
        "\n\n[Agent reached max tool iterations (30) without a final response]"
    )
    loop_breaker_text = (
        "HEARTBEAT_OK — nothing new since the last check."
        "\n\n[loop-breaker] Stopped after repeated failures: you called "
        "vault_search 3 times with identical arguments without progress."
    )

    # Premise guards: the markers really are present, verbatim.
    assert "[Agent reached max tool iterations" in max_iterations_text
    assert "[loop-breaker] Stopped" in loop_breaker_text

    for label, text in (
        ("max-iterations", max_iterations_text),
        ("loop-breaker", loop_breaker_text),
    ):
        # Premise guard: absent the override, the tightened matcher WOULD call
        # this OK — so the assertion below is discriminating, not incidental.
        assert response_starts_with_sentinel(text, "HEARTBEAT_OK") is True, (
            f"{label}: fixture no longer exercises the override"
        )
        assert is_heartbeat_ok(ToolResult(text=text, termination_reason=label)) is False, (
            f"{label}: abnormal termination reported as OK"
        )


def test_is_heartbeat_ok_abnormal_marker_matched_beyond_scan_window():
    """The marker check spans the whole response, not `_SENTINEL_SCAN_CHARS`.

    #707 puts the termination note first, but scoping the marker check to the
    window would re-couple this to that ordering — the length-contingency #710
    exists to remove.
    """
    text = (
        "HEARTBEAT_OK — nothing to report.\n\n"
        + "detail. " * 60
        + ("\n\n[Agent reached max tool iterations (30) without a final response]")
    )
    assert text.index("[Agent reached max tool iterations") > 300
    assert is_heartbeat_ok(ToolResult(text=text, termination_reason="max_iterations")) is False


# -- shared sentinel matcher --


def test_sentinel_helper_is_start_anchored():
    assert response_starts_with_sentinel("FOO_OK trailing", "foo_ok") is True
    assert response_starts_with_sentinel("  \n FOO_OK", "FOO_OK") is True
    assert response_starts_with_sentinel("prefix FOO_OK", "FOO_OK") is False
    assert response_starts_with_sentinel("x" * 300 + "FOO_OK", "FOO_OK") is False
    assert response_starts_with_sentinel(None, "FOO_OK") is False
    assert response_starts_with_sentinel("", "FOO_OK") is False


def test_sentinel_helper_word_boundary_only_for_word_endings():
    """A sentinel ending in a word char gets \\b; one ending in punctuation
    can't (\\b after ']' would demand a following word char, so "[SILENT] x"
    would match but "[SILENT]" alone would not)."""
    assert response_starts_with_sentinel("FOO_OKAY", "FOO_OK") is False
    assert response_starts_with_sentinel("[SILENT]", "[SILENT]") is True
    assert response_starts_with_sentinel("[SILENT] nothing changed", "[SILENT]") is True
    assert response_starts_with_sentinel("[SILENTLY] hmm", "[SILENT]") is False


def test_sentinel_helper_rejects_an_empty_sentinel():
    """An empty sentinel compiles to `^\\s*`, which matches everything — a
    config-driven empty value would silently suppress every response."""
    assert response_starts_with_sentinel("anything at all", "") is False
    assert response_starts_with_sentinel("anything at all", "   ") is False


# -- BACKGROUND_WAKE_OK detection tests --


def test_is_background_wake_ok_detects_sentinel():
    # Sentinel at start — TRUE
    assert is_background_wake_ok(ToolResult(text="BACKGROUND_WAKE_OK"))
    assert is_background_wake_ok(ToolResult(text="background_wake_ok — nothing to report"))
    assert is_background_wake_ok(ToolResult(text="Background_Wake_OK"))  # case-insensitive
    assert not is_background_wake_ok(ToolResult(text="Something else"))
    assert not is_background_wake_ok(ToolResult(text=""))
    assert not is_background_wake_ok(None)
    # Only check first 300 chars.
    assert not is_background_wake_ok(ToolResult(text="x" * 300 + "BACKGROUND_WAKE_OK"))


def test_is_background_wake_ok_requires_prefix():
    # Prefix with leading whitespace — TRUE
    assert is_background_wake_ok(ToolResult(text="BACKGROUND_WAKE_OK"))
    assert is_background_wake_ok(ToolResult(text="  BACKGROUND_WAKE_OK — noted"))
    assert is_background_wake_ok(ToolResult(text="\n  background_wake_ok trailing text"))
    # Case-insensitive
    assert is_background_wake_ok(ToolResult(text="Background_Wake_OK noted"))
    # Mid-text mention — FALSE (this is the stricter behavior)
    assert not is_background_wake_ok(ToolResult(text="I could say BACKGROUND_WAKE_OK but I won't"))
    assert not is_background_wake_ok(ToolResult(text="The agent replied with BACKGROUND_WAKE_OK at the end"))
    # Empty/None — FALSE
    assert not is_background_wake_ok(ToolResult(text=""))
    assert not is_background_wake_ok(None)
    # Word boundary: "BACKGROUND_WAKE_OKAY" must be FALSE
    assert not is_background_wake_ok(ToolResult(text="BACKGROUND_WAKE_OKAY"))
