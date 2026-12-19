"""Versioned contracts, enums and request validation for ClawBack."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

API_SCHEMA_VERSION = "clawback.api.v1"
CLI_SCHEMA_VERSION = "clawback.cli.v1"
MANIFEST_SCHEMA_VERSION = "clawback.manifest.v1"
REPORT_SCHEMA_VERSION = "clawback.report.v1"
CHALLENGE_SCHEMA_VERSION = "clawback.challenge.v1"

# Fixed synthetic fixture clock: 16 December 2026, 12:00:00 UTC.
REFERENCE_TIME = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)

SCENARIOS: tuple[str, ...] = ("standard", "clean", "exhausted")
TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"verified", "exhausted", "inconclusive", "interrupted", "incomplete"}
)
ATTEMPT_PHASES: tuple[str, ...] = ("preflight", "restore", "integrity", "application", "cleanup")
CLAIMED_STATUSES: tuple[str, ...] = ("verified", "exhausted", "inconclusive", "incomplete")
PROBE_REASON_CODES: tuple[str, ...] = ("locate_donor_copy", "compare_against_target", "operator_request")
RECONSTRUCTION_REASON_CODES: tuple[str, ...] = (
    "repair_missing_document",
    "repair_altered_document",
    "complete_document_set",
    "operator_request",
)
FAULT_TYPES: tuple[str, ...] = ("missing_document", "altered_document", "damaged_dump")
MAX_CUSTOM_FAULTS = 64
MAX_PROBES_PER_RUN = 64
MAX_RECONSTRUCTIONS_PER_RUN = 3

Scenario = Literal["standard", "clean", "exhausted"]
ReasonCode = Literal["newest_first", "previous_failed", "retry_infra_error", "operator_request"]
RunStatus = Literal["queued", "active", "verified", "exhausted", "inconclusive", "interrupted", "incomplete"]
AttemptOutcome = Literal["passed", "failed", "infra_error"]
ClaimedStatus = Literal["verified", "exhausted", "inconclusive", "incomplete"]
CheckOutcome = Literal["pass", "fail", "skipped"]
FaultType = Literal["missing_document", "altered_document", "damaged_dump"]
ProbeReasonCode = Literal["locate_donor_copy", "compare_against_target", "operator_request"]
ReconstructionReasonCode = Literal[
    "repair_missing_document", "repair_altered_document", "complete_document_set", "operator_request"
]
ProbeOutcome = Literal[
    "valid",
    "missing",
    "document_size_mismatch",
    "document_digest_mismatch",
    "identity_mismatch",
    "unsafe",
]

JsonDict = dict[str, Any]

OPERATION_KEY_PATTERN = r"^[A-Za-z0-9_.:-]+$"


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CreateRunRequest(ApiModel):
    scenario: Scenario | None = None
    challenge_id: UUID | None = None
    target_hours: int = Field(ge=1, le=168)
    operation_key: str = Field(min_length=8, max_length=128, pattern=OPERATION_KEY_PATTERN)

    @model_validator(mode="after")
    def _exactly_one_mode(self) -> CreateRunRequest:
        if (self.scenario is None) == (self.challenge_id is None):
            raise ValueError("Provide exactly one of scenario or challenge_id.")
        return self


class CustomFaultInput(ApiModel):
    day_index: int = Field(ge=0, le=6)
    document: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    fault_type: FaultType


class CreateChallengeRequest(ApiModel):
    mode: Literal["random", "custom"] = "random"
    seed: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]{8,64}$")
    faults: list[CustomFaultInput] | None = Field(default=None, max_length=MAX_CUSTOM_FAULTS)
    operation_key: str = Field(min_length=8, max_length=128, pattern=OPERATION_KEY_PATTERN)

    @model_validator(mode="after")
    def _valid_mode_inputs(self) -> CreateChallengeRequest:
        if self.mode == "random":
            if self.faults is not None:
                raise ValueError("Random challenges do not accept explicit faults.")
        else:
            if not self.faults:
                raise ValueError("Custom challenges require at least one bounded fault.")
            if self.seed is not None:
                raise ValueError("Custom challenges do not accept a random seed.")
        return self


class CreateAttemptRequest(ApiModel):
    candidate_id: UUID
    operation_key: str = Field(min_length=8, max_length=128, pattern=OPERATION_KEY_PATTERN)
    reason_code: ReasonCode


class CreateProbeRequest(ApiModel):
    base_snapshot_id: UUID
    donor_snapshot_id: UUID
    invoice_id: UUID
    reason_code: ProbeReasonCode
    operation_key: str = Field(min_length=8, max_length=128, pattern=OPERATION_KEY_PATTERN)


class MappingEntry(ApiModel):
    invoice_id: UUID
    donor_snapshot_id: UUID


class CreateReconstructionRequest(ApiModel):
    base_snapshot_id: UUID
    mapping: list[MappingEntry] = Field(min_length=1, max_length=8)
    reason_code: ReconstructionReasonCode
    operation_key: str = Field(min_length=8, max_length=128, pattern=OPERATION_KEY_PATTERN)


class FinishRunRequest(ApiModel):
    operation_key: str = Field(min_length=8, max_length=128, pattern=OPERATION_KEY_PATTERN)
    claimed_status: ClaimedStatus | None = None


class LiveChallengeRequest(ApiModel):
    access_code: str = Field(min_length=1, max_length=256)


class ApiError(Exception):
    """Domain error mapped to a bounded JSON API error."""

    def __init__(self, status_code: int, code: str, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers or {}


def is_terminal(status: str) -> bool:
    return status in TERMINAL_STATUSES


def error_body(code: str, message: str) -> JsonDict:
    return {"error": {"code": code, "message": message}}


class ScenarioName(StrEnum):
    STANDARD = "standard"
    CLEAN = "clean"
    EXHAUSTED = "exhausted"
