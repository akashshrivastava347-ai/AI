"""Request and response models for the HTTP API."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from logsense_ai.domain.enums import RecordSource, StagedStatus


class IngestMessageRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    plant_id: str
    text: str = Field(min_length=1, max_length=8000)
    source: RecordSource = RecordSource.WHATSAPP
    external_id: str | None = Field(
        default=None,
        max_length=200,
        description="Provider message id. Supplying it makes ingestion idempotent.",
    )
    reporter: str | None = Field(default=None, max_length=200)


class IngestMessageResponse(BaseModel):
    raw_record_id: str
    staged_record_id: str | None
    maintenance_record_id: str | None
    status: StagedStatus
    auto_approved: bool
    overall_confidence: float
    machine_id: str | None
    machine_name: str | None
    review_reasons: list[str]
    duplicate: bool
    error: str | None = None


class MachineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    asset_code: str
    line: str | None
    machine_type: str | None


class RecordOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    machine_id: str | None
    machine_text: str | None
    failure_mode: str | None
    action: str | None
    parts: list[str]
    downtime_hours: float | None
    technician: str | None
    confidence: float
    raw_record_id: str


class ReviewItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    raw_record_id: str
    machine_text: str | None
    machine_id: str | None
    failure_mode: str | None
    action: str | None
    downtime_hours: float | None
    overall_confidence: float
    review_reasons: list[str]


class AskRequest(BaseModel):
    """A question for the Copilot. Shaped for both mobile and web clients."""

    model_config = ConfigDict(str_strip_whitespace=True)

    plant_id: str
    question: str = Field(min_length=2, max_length=1000)
    # Engineers and above may request the step trace. Mobile clients normally omit it:
    # a trace is far larger than the answer and is not shown on a phone.
    include_trace: bool = False


class CitationOut(BaseModel):
    record_id: str
    raw_record_id: str | None = None
    occurred_on: str | None = None
    excerpt: str | None = None


class AnswerBlockOut(BaseModel):
    label: str
    text: str
    citations: list[CitationOut] = Field(default_factory=list)
    tool: str | None = None
    coverage: str | None = None
    confidence: str | None = None
    disclaimer: str | None = None


class AskResponse(BaseModel):
    """The verified answer.

    ``blocks[].label`` is the trust contract: a client renders its badge directly from
    the label and never decides for itself whether something is a fact.
    """

    question: str
    intent: str
    language: str
    blocks: list[AnswerBlockOut]
    machine_id: str | None = None
    machine_name: str | None = None
    tools_used: list[str] = Field(default_factory=list)
    citation_count: int = 0
    guardrail_actions: list[str] = Field(default_factory=list)
    degraded: bool = False
    degraded_reason: str | None = None
    latency_ms: int = 0
    cost_inr: float = 0.0
    steps: int = 0
    trace: list[dict] | None = None
