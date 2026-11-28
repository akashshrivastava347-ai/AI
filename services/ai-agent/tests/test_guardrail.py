"""The guardrail.

A control that has never been shown to reject anything is an assumption. These tests
feed it output a real model could plausibly produce and assert what gets through.
"""

from __future__ import annotations

from logsense_ai.agent.guardrail import grounded_numbers, verify
from logsense_ai.agent.schemas import (
    HYPOTHESIS_DISCLAIMER,
    AnswerBlock,
    BlockLabel,
    Citation,
    HypothesisConfidence,
)

TOOL_RESULTS = {
    "downtime_stats": {
        "values": {
            "total_downtime_hours": 18.7,
            "mean_downtime_hours": 2.67,
            "record_count": 7,
        },
        "coverage": {"considered": 7, "with_value": 7, "percent": 100.0, "thin": False},
        "record_ids": ["rec-1", "rec-2"],
    }
}
VALID_IDS = {"rec-1", "rec-2"}


# --- numeric grounding --------------------------------------------------------------


def test_grounded_number_passes() -> None:
    blocks = [
        AnswerBlock(
            label=BlockLabel.CALCULATED,
            text="Total downtime was 18.7 hours across 7 records.",
            tool="downtime_stats",
            coverage="7 records · 7/7 with a value",
        )
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)

    assert len(report.blocks) == 1
    assert not report.fired


def test_fabricated_number_is_dropped() -> None:
    """The failure that would end a deal: a confident, invented figure."""
    blocks = [
        AnswerBlock(
            label=BlockLabel.CALCULATED,
            text="Total downtime was 999.9 hours.",
            tool="downtime_stats",
            coverage="7 records",
        )
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)

    assert report.blocks == []
    assert any("999.9" in action for action in report.actions)


def test_rounded_restatement_is_allowed() -> None:
    """Rounding is a presentation choice a model may legitimately make."""
    blocks = [
        AnswerBlock(
            label=BlockLabel.CALCULATED,
            text="Downtime was about 19 hours.",
            tool="downtime_stats",
            coverage="7 records",
        )
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)
    assert len(report.blocks) == 1


def test_years_are_not_treated_as_operational_figures() -> None:
    blocks = [
        AnswerBlock(
            label=BlockLabel.FACT,
            text="Records since 2024 show repeated bearing failures.",
            citations=[Citation(record_id="rec-1")],
        )
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)
    assert len(report.blocks) == 1


def test_grounded_numbers_includes_rounded_forms() -> None:
    allowed = grounded_numbers(TOOL_RESULTS)
    assert "18.7" in allowed
    assert "19" in allowed  # rounded
    assert "7" in allowed


# --- citations ----------------------------------------------------------------------


def test_uncited_fact_block_is_dropped() -> None:
    """An unverifiable claim is worth less than no claim."""
    blocks = [AnswerBlock(label=BlockLabel.FACT, text="The motor was repaired.")]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)

    assert report.blocks == []
    assert "dropped_fact_block_without_citation" in report.actions


def test_citation_to_an_unknown_record_is_stripped() -> None:
    blocks = [
        AnswerBlock(
            label=BlockLabel.FACT,
            text="The motor was repaired.",
            citations=[Citation(record_id="rec-1"), Citation(record_id="not-a-record")],
        )
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)

    assert [c.record_id for c in report.blocks[0].citations] == ["rec-1"]


def test_fact_with_only_invalid_citations_is_dropped() -> None:
    blocks = [
        AnswerBlock(
            label=BlockLabel.FACT,
            text="The motor was repaired.",
            citations=[Citation(record_id="fabricated")],
        )
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)
    assert report.blocks == []


# --- label integrity ----------------------------------------------------------------


def test_causal_language_is_forced_into_a_hypothesis() -> None:
    """ "It failed because of X" is a theory, however confidently it is phrased."""
    blocks = [
        AnswerBlock(
            label=BlockLabel.SUMMARY,
            text="The bearing failed because of shaft misalignment.",
        )
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)

    assert report.blocks[0].label is BlockLabel.HYPOTHESIS
    assert report.blocks[0].disclaimer == HYPOTHESIS_DISCLAIMER
    assert report.blocks[0].confidence is HypothesisConfidence.POSSIBLE
    assert any("relabelled" in action for action in report.actions)


def test_hinglish_causal_language_is_caught() -> None:
    blocks = [
        AnswerBlock(label=BlockLabel.SUMMARY, text="Bearing kharab hua alignment ki wajah se.")
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)
    assert report.blocks[0].label is BlockLabel.HYPOTHESIS


def test_devanagari_causal_language_is_caught() -> None:
    blocks = [AnswerBlock(label=BlockLabel.SUMMARY, text="बेयरिंग खराब हुआ अलाइनमेंट की वजह से।")]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)
    assert report.blocks[0].label is BlockLabel.HYPOTHESIS


def test_hypothesis_always_carries_the_fixed_disclaimer() -> None:
    """Wording is not the model's to paraphrase."""
    blocks = [
        AnswerBlock(
            label=BlockLabel.HYPOTHESIS,
            text="Possibly an alignment issue.",
            disclaimer="probably fine honestly",
        )
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)
    assert report.blocks[0].disclaimer == HYPOTHESIS_DISCLAIMER


# --- hypothesis purity --------------------------------------------------------------


def test_hypothesis_cannot_introduce_numbers() -> None:
    """Speculation must not smuggle in a figure that looks computed."""
    blocks = [
        AnswerBlock(
            label=BlockLabel.HYPOTHESIS,
            text="Misalignment may be adding 45.5 hours of downtime a year.",
            confidence=HypothesisConfidence.LIKELY,
        )
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)

    assert "45.5" not in report.blocks[0].text
    assert "[unavailable]" in report.blocks[0].text
    assert any("stripped_ungrounded_numbers" in action for action in report.actions)


def test_hypothesis_may_restate_a_grounded_number() -> None:
    blocks = [
        AnswerBlock(
            label=BlockLabel.HYPOTHESIS,
            text="The 18.7 hours lost may be concentrated in one failure mode.",
            confidence=HypothesisConfidence.POSSIBLE,
        )
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)
    assert "18.7" in report.blocks[0].text


# --- coverage -----------------------------------------------------------------------


def test_calculated_block_without_coverage_is_flagged() -> None:
    blocks = [
        AnswerBlock(
            label=BlockLabel.CALCULATED, text="Downtime was 18.7 hours.", tool="downtime_stats"
        )
    ]
    report = verify(blocks, tool_results=TOOL_RESULTS, valid_record_ids=VALID_IDS)

    assert len(report.blocks) == 1  # kept, but reported
    assert "calculated_block_missing_coverage" in report.actions
