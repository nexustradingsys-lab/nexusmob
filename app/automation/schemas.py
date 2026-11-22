from datetime import datetime
from enum import StrEnum
from typing import Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RunStatus(StrEnum):
    CREATED = "CREATED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    NO_TRADE = "NO_TRADE"
    AWAITING_STAGE_1 = "AWAITING_STAGE_1"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class StageStatus(StrEnum):
    NOT_STARTED = "NOT_STARTED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"


class StageStatuses(BaseModel):
    model_config = ConfigDict(extra="forbid")

    STAGE_0: StageStatus = StageStatus.NOT_STARTED
    STAGE_1: StageStatus = StageStatus.NOT_STARTED
    STAGE_2: StageStatus = StageStatus.NOT_STARTED


class RunMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(pattern=r"^NX-\d{8}-\d{3}$")
    schema_version: Literal["nexus_analysis_run_v1"] = "nexus_analysis_run_v1"
    created_at_utc: datetime
    created_at_ist: datetime
    updated_at_utc: datetime
    updated_at_ist: datetime
    status: RunStatus = RunStatus.CREATED
    current_stage: Optional[Literal["STAGE_0", "STAGE_1", "STAGE_2"]] = None
    sop_id: str
    sop_version: str
    sop_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    stage_status: StageStatuses = Field(default_factory=StageStatuses)
    error: Optional[str] = None
    timestamps: Dict[str, datetime] = Field(default_factory=dict)

    @field_validator(
        "created_at_utc",
        "created_at_ist",
        "updated_at_utc",
        "updated_at_ist",
    )
    @classmethod
    def require_aware_timestamps(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must include a timezone")
        return value

    @field_validator("timestamps")
    @classmethod
    def require_aware_event_timestamps(
        cls, value: Dict[str, datetime]
    ) -> Dict[str, datetime]:
        for timestamp in value.values():
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError("timestamps must include a timezone")
        return value


class RunListing(BaseModel):
    run_id: str
    status: Optional[RunStatus] = None
    current_stage: Optional[str] = None
    created_at_utc: Optional[datetime] = None
    updated_at_utc: Optional[datetime] = None
    incomplete: bool
    interrupted: bool


class ArtifactInfo(BaseModel):
    name: str
    size_bytes: int


class ArtifactListing(BaseModel):
    run_id: str
    artifacts: list[ArtifactInfo]
