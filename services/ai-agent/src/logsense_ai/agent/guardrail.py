"""The guardrail.

This module is why a plant head can act on what the product says. It runs after the
model has composed an answer and before any human sees it, and it is not optional.

Four checks, all deterministic:

1. **Numeric grounding.** Every numeral in a FACT or CALCULATED block must appear in
   this run's tool output. A number the model invented is removed, and the removal is
   reported — never silently corrected.
2. **Citation completeness.** A FACT block with no resolvable citation is dropped. An
   unverifiable claim is worth less than no claim.
3. **Label integrity.** Causal language outside a HYPOTHESIS block is forced into one.
   "The bearing failed because of misalignment" is a theory, however confidently a
   model phrases it.
4. **Hypothesis purity.** A HYPOTHESIS may contain no numerals of its own, so
   speculation cannot smuggle in a figure that looks computed.

An LLM is never the authority here. A critic model would fail in the same way the
author model did; arithmetic over tool output does not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from logsense_ai.agent.schemas import (
    HYPOTHESIS_DISCLAIMER,
    AnswerBlock,
    BlockLabel,
    Citation,
    HypothesisConfidence,
)

# Numerals, including decimals and thousands separators: 18.7, 1,250, 92
_NUMERAL_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")

# Causal markers across the languages this product actually receives. A claim of cause
# belongs in a HYPOTHESIS regardless of which language asserts it.
_CAUSAL_PATTERNS = [
    r"\bbecause\b",
    r"\bdue to\b",
    r"\bcaused by\b",
    r"\bcausing\b",
    r"\bas a result of\b",
    r"\bleads? to\b",
    r"\bresulted? (?:in|from)\b",
    r"\bthe root cause\b",
    r"\bthis is why\b",
    r"\bki wajah se\b",
    r"\bkyunki\b",
    r"\bisliye\b",
    r"की वजह से",
    r"क्योंकि",
    r"इसलिए",
    r"कारणामुळे",
    r"त्यामुळे",
]
_CAUSAL_RE = re.compile("|".join(_CAUSAL_PATTERNS), re.IGNORECASE)

# Years and dates are legitimate in prose and are not operational figures; excluding
# them keeps the numeric check from firing on "since 2024".
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")


@dataclass(slots=True)
class GuardrailReport:
    blocks: list[AnswerBlock] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)

    @property
    def fired(self) -> bool:
        return bool(self.actions)


def _collect_numbers(payload: Any, into: set[str]) -> None:
    """Gather every numeric value appearing anywhere in the tool output.

    Both the raw and the trimmed form are stored ("2.0" and "2"), because a model
    legitimately writes 2 hours for a stored 2.0 and that must not read as a
    fabrication.
    """
    if isinstance(payload, bool):
        return
    if isinstance(payload, int | float):
        text = str(payload)
        into.add(text)
        into.add(text.rstrip("0").rstrip(".") if "." in text else text)
        # Rounding is a presentation choice a model is allowed to make.
        into.add(str(round(float(payload))))
        into.add(f"{float(payload):.1f}")
        into.add(f"{float(payload):.2f}")
        return
    if isinstance(payload, str):
        for match in _NUMERAL_RE.findall(payload):
            into.add(match.replace(",", ""))
        return
    if isinstance(payload, dict):
        for value in payload.values():
            _collect_numbers(value, into)
        return
    if isinstance(payload, list | tuple):
        for item in payload:
            _collect_numbers(item, into)


def grounded_numbers(tool_results: dict[str, Any]) -> set[str]:
    """Every number this run is permitted to state."""
    found: set[str] = set()
    _collect_numbers(tool_results, found)
    # Small integers are counts a model derives legitimately from a list it was given
    # ("three of these records"), so they are not treated as fabricated.
    found.update(str(n) for n in range(0, 11))
    return found


def _ungrounded_numerals(text: str, allowed: set[str]) -> list[str]:
    offenders: list[str] = []
    for raw in _NUMERAL_RE.findall(text):
        if _YEAR_RE.fullmatch(raw):
            continue
        normalised = raw.replace(",", "")
        if normalised in allowed:
            continue
        # Accept a rounded restatement of a grounded value.
        try:
            as_float = float(normalised)
        except ValueError:
            offenders.append(raw)
            continue
        if any(
            candidate in allowed
            for candidate in (
                str(as_float),
                str(round(as_float)),
                f"{as_float:.1f}",
                f"{as_float:.2f}",
                normalised.rstrip("0").rstrip("."),
            )
        ):
            continue
        offenders.append(raw)
    return offenders


def verify(
    blocks: list[AnswerBlock],
    *,
    tool_results: dict[str, Any],
    valid_record_ids: set[str],
) -> GuardrailReport:
    """Apply every check. Returns the blocks a user may see, plus what was changed."""
    allowed = grounded_numbers(tool_results)
    report = GuardrailReport()

    for block in blocks:
        kept = block.model_copy(deep=True)

        # --- 3. label integrity: causal language must be a hypothesis ---------------
        if kept.label is not BlockLabel.HYPOTHESIS and _CAUSAL_RE.search(kept.text):
            report.actions.append(
                f"relabelled_{kept.label.value.lower()}_to_hypothesis: causal language"
            )
            kept = AnswerBlock(
                label=BlockLabel.HYPOTHESIS,
                text=kept.text,
                citations=kept.citations,
                confidence=HypothesisConfidence.POSSIBLE,
                disclaimer=HYPOTHESIS_DISCLAIMER,
            )

        # --- 4. hypothesis purity: no new numbers in speculation -------------------
        if kept.label is BlockLabel.HYPOTHESIS:
            offenders = _ungrounded_numerals(kept.text, allowed)
            if offenders:
                report.actions.append(
                    f"stripped_ungrounded_numbers_from_hypothesis: {', '.join(offenders)}"
                )
                for bad in offenders:
                    kept.text = kept.text.replace(bad, "[unavailable]")
            kept.confidence = kept.confidence or HypothesisConfidence.POSSIBLE
            # Fixed wording, not the model's to paraphrase.
            kept.disclaimer = HYPOTHESIS_DISCLAIMER
            kept.citations = [c for c in kept.citations if c.record_id in valid_record_ids]
            report.blocks.append(kept)
            continue

        # --- 1. numeric grounding ---------------------------------------------------
        if kept.label in {BlockLabel.FACT, BlockLabel.CALCULATED}:
            offenders = _ungrounded_numerals(kept.text, allowed)
            if offenders:
                report.actions.append(
                    f"dropped_{kept.label.value.lower()}_block_ungrounded_numbers: "
                    f"{', '.join(offenders)}"
                )
                # Dropped rather than patched: a sentence built around a number that
                # does not exist cannot be repaired by substitution.
                continue

        # --- 2. citation completeness ----------------------------------------------
        kept.citations = [c for c in kept.citations if c.record_id in valid_record_ids]
        if kept.label is BlockLabel.FACT and not kept.citations:
            report.actions.append("dropped_fact_block_without_citation")
            continue

        if kept.label is BlockLabel.CALCULATED and not kept.coverage:
            report.actions.append("calculated_block_missing_coverage")

        report.blocks.append(kept)

    return report


def fallback_blocks(tool_results: dict[str, Any], citations: list[Citation]) -> list[AnswerBlock]:
    """Deterministic answer used when the model is unavailable or produced nothing.

    The product degrades to numbers without prose rather than going dark. A plant that
    can still see "47.2 hours across 12 records" has lost polish, not the answer.
    """
    blocks: list[AnswerBlock] = []

    # No data is not the same as a zero reading. Reporting "0 hours of downtime" for a
    # plant we have no records for would tell a maintenance manager their line ran
    # perfectly — the opposite of the truth, and the kind of wrong answer that is
    # worse than no answer because it looks authoritative.
    has_evidence = any((payload.get("record_ids") or []) for payload in tool_results.values())
    if not has_evidence:
        return [
            AnswerBlock(
                label=BlockLabel.SUMMARY,
                text=(
                    "No maintenance records match this question, so there is nothing to "
                    "report. This means no data, not zero downtime."
                ),
            )
        ]

    downtime = tool_results.get("downtime_stats", {}).get("values", {})
    if downtime.get("total_downtime_hours") is not None and downtime.get("record_count"):
        coverage = tool_results["downtime_stats"]["coverage"]
        blocks.append(
            AnswerBlock(
                label=BlockLabel.CALCULATED,
                text=(
                    f"Total downtime: {downtime['total_downtime_hours']} hours "
                    f"across {downtime.get('record_count', 0)} records."
                ),
                tool="downtime_stats",
                coverage=(
                    f"{coverage['considered']} records · "
                    f"{coverage['with_value']}/{coverage['considered']} with a value"
                ),
                citations=citations[:10],
            )
        )

    kpis = tool_results.get("reliability_kpis", {}).get("values", {})
    if kpis.get("mtbf_days") is not None:
        blocks.append(
            AnswerBlock(
                label=BlockLabel.CALCULATED,
                text=(
                    f"Mean time between breakdowns: {kpis['mtbf_days']} days "
                    f"across {kpis.get('breakdown_count', 0)} breakdowns."
                ),
                tool="reliability_kpis",
                coverage=f"{kpis.get('breakdown_count', 0)} breakdowns",
                citations=citations[:10],
            )
        )

    history = tool_results.get("machine_history", {}).get("values", {})
    if history.get("records"):
        lines = [
            f"- {row.get('occurred_on') or 'undated'}: "
            f"{row.get('failure_mode') or 'unspecified'}"
            f"{' — ' + row['action'] if row.get('action') else ''}"
            for row in history["records"][:5]
        ]
        blocks.append(
            AnswerBlock(
                label=BlockLabel.FACT,
                text="Most recent records:\n" + "\n".join(lines),
                citations=citations[:10],
            )
        )

    if not blocks:
        blocks.append(
            AnswerBlock(
                label=BlockLabel.SUMMARY,
                text="No matching maintenance records were found for this question.",
            )
        )
    return blocks
