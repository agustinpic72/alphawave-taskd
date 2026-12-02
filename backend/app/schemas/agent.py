from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.tasks import TaskRead


AgentState = Literal["backlog", "ready", "in_progress", "blocked", "needs_review", "done"]
Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class AgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: Key
    thread_id: Key


class AgentUpsert(AgentRequest):
    project_key: Key
    work_key: Key
    title: Title
    scope: Key = "Inbox"
    task_id: Key | None = None
    acceptance_criteria: list[Description] = Field(default_factory=list, max_length=30)
    next_step: Description | None = None
    thread_title: Title | None = None


class AgentVersionedRequest(AgentRequest):
    expected_revision: int = Field(ge=1)


class AgentClaim(AgentVersionedRequest):
    lease_seconds: int = Field(default=900, ge=1, le=3600)


class AgentReport(AgentVersionedRequest):
    state: Literal["in_progress", "blocked", "needs_review", "ready"]
    summary: Description
    next_step: Description
    blocker: Description | None = None
    evidence: list[Description] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def require_blocker(self):
        if self.state == "blocked" and self.blocker is None:
            raise ValueError("A blocker is required when reporting blocked work.")
        return self


class AgentComplete(AgentVersionedRequest):
    summary: Description
    evidence: list[Description] = Field(min_length=1, max_length=30)


class AgentThreadRead(BaseModel):
    thread_id: str
    title: str | None


class AgentEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    client_id: str
    thread_id: str
    event_type: str
    state: AgentState
    summary: str | None
    evidence: list[str]
    created_at: str


class AgentTaskRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    task: TaskRead
    project_key: str
    work_key: str
    execution_state: AgentState
    next_step: str | None
    acceptance_criteria: list[str]
    blocker: str | None
    revision: int
    last_progress_at: str | None
    last_seen_at: str
    claim_client_id: str | None
    claim_thread_id: str | None
    lease_expires_at: str | None
    activity_state: Literal["idle", "running", "stale"]
    remote_status: Literal["pending", "completed"] | None
    threads: list[AgentThreadRead]
    events: list[AgentEventRead]


class AgentTaskList(BaseModel):
    tasks: list[AgentTaskRead]

class AgentCatalog(BaseModel):
    tasks: list[TaskRead]
    next_offset: int | None
