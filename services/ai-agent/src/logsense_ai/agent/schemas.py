"""The answer contract.

Trust is a **wire-format property**, not a UI decision. Every block carries a label,
and the client renders its badge straight from that label. A frontend cannot
accidentally present a guess as a finding, because it never gets to choose.

Three labels, with different obligations:

* ``FACT``       — restates retrieved records. Must carry at least one citation.
* ``CALCULATED`` — a computed figure. Must name its tool and its coverage.
* ``HYPOTHESIS`` — speculation. Must carry a confidence and the fixed disclaimer,
  and may contain no new numbers.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class Intent(StrEnum):
    """Closed set. An unrecognised question becomes OUT_OF_SCOPE rather than a guess."""

    MACHINE_HISTORY = "MACHINE_HISTORY"
    STAT_QUERY = "STAT_QUERY"
    REPEATED_FAILURES = "REPEATED_FAILURES"
    PART_USAGE = "PART_USAGE"
    TOP_MACHINES = "TOP_MACHINES"
    FAILURE_BREAKDOWN = "FAILURE_BREAKDOWN"
    DOWNTIME_COST = "DOWNTIME_COST"
    ROOT_CAUSE_INVESTIGATION = "ROOT_CAUSE_INVESTIGATION"
    OUT_OF_SCOPE = "OUT_OF_SCOPE"


class BlockLabel(StrEnum):
    SUMMARY = "SUMMARY"
    FACT = "FACT"
    CALCULATED = "CALCULATED"
    HYPOTHESIS = "HYPOTHESIS"


class HypothesisConfidence(StrEnum):
    POSSIBLE = "POSSIBLE"
    LIKELY = "LIKELY"


# Fixed wording. Not the model's to paraphrase: a hypothesis that reads like a
# conclusion is the single failure mode that would end a deal.
HYPOTHESIS_DISCLAIMER = "This is a hypothesis and requires engineering validation."


class Citation(BaseModel):
    """A link from a claim to the record that supports it."""

    model_config = ConfigDict(extra="forbid")

    record_id: str
    raw_record_id: str | None = None
    occurred_on: str | None = None
    excerpt: str | None = Field(default=None, max_length=300)


class AnswerBlock(BaseModel):
    """One labelled section of an answer."""

    model_config = ConfigDict(extra="forbid")

    label: BlockLabel
    text: str
    citations: list[Citation] = Field(default_factory=list)

    # CALCULATED only: which tool produced the figures, and how much data they rest on.
    tool: str | None = None
    coverage: str | None = None

    # HYPOTHESIS only.
    confidence: HypothesisConfidence | None = None
    disclaimer: str | None = None


class QueryUnderstanding(BaseModel):
    """What the model extracted from the question. Entities only — never numbers."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    intent: Intent = Intent.OUT_OF_SCOPE
    machine_text: str | None = Field(default=None, max_length=300)
    failure_mode: str | None = Field(default=None, max_length=200)
    part_code: str | None = Field(default=None, max_length=100)
    line: str | None = Field(default=None, max_length=100)
    # Relative windows are expressed in months so "pichle 2 saal" needs no date maths
    # from the model, which is exactly the kind of arithmetic it gets wrong.
    months_back: int | None = Field(default=None, ge=1, le=240)
    language: str = Field(default="en", max_length=16)


class ComposedAnswer(BaseModel):
    """What the model returns at composition time, before verification."""

    model_config = ConfigDict(extra="ignore")

    blocks: list[AnswerBlock] = Field(default_factory=list)


class AssistantAnswer(BaseModel):
    """The verified, user-facing answer."""

    model_config = ConfigDict(extra="forbid")

    question: str
    intent: Intent
    language: str
    blocks: list[AnswerBlock]
    machine_id: str | None = None
    machine_name: str | None = None

    tools_used: list[str] = Field(default_factory=list)
    citation_count: int = 0

    # Set when the guardrail altered or dropped generated content. Surfaced rather
    # than hidden: a rising rate is the signal to roll back a prompt or model.
    guardrail_actions: list[str] = Field(default_factory=list)

    degraded: bool = False
    degraded_reason: str | None = None

    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    cost_inr: float = 0.0
    steps: int = 0
