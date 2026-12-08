from uuid import UUID

from pydantic import BaseModel, Field


class WorkingHoursIn(BaseModel):
    enabled: bool = True
    start: str
    end: str
    timezone: str


class InviteIn(BaseModel):
    node_id: str
    display_name: str = ""
    allowed_queues: list[str]
    working_hours: WorkingHoursIn


class RegisterIn(BaseModel):
    queues: list[str]
    hardware: dict
    working_hours: WorkingHoursIn
    mode: str = Field(default="production", description="prototype | production (#107): prototype nodes only claim pinned jobs")


class PatchIn(BaseModel):
    display_name: str | None = None
    allowed_queues: list[str] | None = None
    working_hours: WorkingHoursIn | None = None


class ProbeIn(BaseModel):
    worker_type: str


class ProbeFailIn(BaseModel):
    result: str
    detail: str = ""


class WorkerRegisterIn(BaseModel):
    worker_id: UUID
    node_id: str
    type: str
    capabilities: dict = Field(default_factory=dict)
    queues: list[str]
    working_hours: dict | None = None
    probe_id: UUID | None = None


class WorkerHeartbeatIn(BaseModel):
    status: str
    current_job: str | None = None
    queue_depth: int | None = None


class JobSubmitIn(BaseModel):
    type: str
    prep_job_id: str | None = Field(
        default=None,
        description="Convert only (#126): the completed prep job whose package is converted; the package is admission-validated before the job is queued",
    )
    input_format: str | None = Field(
        default=None, description="Prep only: source format (pdf or epub)"
    )
    input_url: str | None = Field(
        default=None, description="Prep only: source file location"
    )
    metadata: dict = Field(default_factory=dict)
    page_range: list[int] | None = Field(default=None, description="Optional 1-based inclusive page range [start, end] for PDF processing")
    target_worker: str | None = Field(
        default=None,
        description="#107 operator-only: worker_id pinned to this job; only that worker may claim it",
    )
    bypass_constraints: list[str] | None = Field(
        default=None,
        description="#107 operator-only: constraints to bypass; valid only on a pinned job ('working_hours' is forward-compatible plumbing, not yet enforced)",
    )


class JobProgressIn(BaseModel):
    stage: str
    percent: int | None = None
    current_page: int | None = None
    total_pages: int | None = None
    current_chapter: int | None = None
    total_chapters: int | None = None
    current_segment: int | None = None
    total_segments: int | None = None
    estimated_minutes_remaining: int | None = None
    message: str | None = None
    claim_token: str | None = None


class JobStartIn(BaseModel):
    worker_id: str
    stage: str = "prep"
    claim_token: str | None = None


class JobClaimIn(BaseModel):
    worker_id: str


class JobCompleteIn(BaseModel):
    package_url: str | None = None
    output_url: str | None = None
    total_pages: int | None = None
    kept_pages: int | None = None
    skipped_pages: int | None = None
    voice_recipe: dict | None = None
    performance_style: str | None = None
    error: str | None = None
    claim_token: str | None = None


class PresignObjectIn(BaseModel):
    key: str
    method: str = "get"
    expires_in: int | None = None
    part_number: int | None = None
    upload_id: str | None = None


class PresignIn(BaseModel):
    objects: list[PresignObjectIn] = Field(min_length=1, max_length=50)
    claim_token: str | None = None
