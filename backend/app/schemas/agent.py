from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.tasks import PriorityLabel, TaskRead


NextActionOwner = Literal["user", "agent", "external", "none"]
AgentState = Literal["backlog", "ready", "in_progress", "blocked", "needs_review", "done", "cancelled"]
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


class AgentChanges(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Title | None = None
    scope: Key | None = None
    priority_label: PriorityLabel | None = None
    notes: str | None = Field(default=None, max_length=10000)
    next_step: Description | None = None
    acceptance_criteria: list[Description] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def require_nonnull_title_and_scope(self):
        for field in ("title", "scope"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null.")
        return self


class AgentEdit(AgentVersionedRequest, AgentChanges):
    execution_state: Literal["ready", "backlog"] | None = None

    @model_validator(mode="after")
    def require_changes(self):
        changed_fields = self.model_fields_set.difference(AgentVersionedRequest.model_fields)
        if not changed_fields:
            raise ValueError("Provide at least one field to edit.")
        if "execution_state" in changed_fields and self.execution_state is None:
            raise ValueError("execution_state cannot be null.")
        return self


class AgentContinuity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: Description
    decisions: list[Description] = Field(max_length=30)
    references: list[Description] = Field(max_length=30)
    open_questions: list[Description] = Field(max_length=30)


class AgentUpdate(AgentVersionedRequest):
    state: Literal["ready", "backlog", "in_progress", "blocked", "needs_review", "done"]
    summary: Description
    coherence_note: Description
    evidence: list[Description] = Field(default_factory=list, max_length=30)
    changes: AgentChanges | None = None
    continuity: AgentContinuity
    next_action_owner: NextActionOwner
    waiting_for: Description | None = None
    blocker: Description | None = None

    @model_validator(mode="after")
    def validate_state_and_owner(self):
        if self.next_action_owner == "external":
            if self.waiting_for is None:
                raise ValueError("A waiting reason is required when the next action owner is external.")
            if self.state == "in_progress":
                raise ValueError("Work waiting for an external action cannot be in progress.")
        elif self.waiting_for is not None:
            raise ValueError("A waiting reason is only valid when the next action owner is external.")
        if self.next_action_owner == "none" and self.state not in {"backlog", "done"}:
            raise ValueError("No next action owner is only valid for backlog or done work.")
        if self.state == "blocked":
            if self.blocker is None:
                raise ValueError("A blocker is required when updating blocked work.")
        elif self.blocker is not None:
            raise ValueError("A blocker is only valid for blocked work.")
        if self.state == "done":
            if self.next_action_owner != "none":
                raise ValueError("Completed work cannot have a next action owner.")
            if not self.evidence:
                raise ValueError("Evidence is required when completing work.")
        return self


class AgentTransfer(AgentVersionedRequest):
    source_project_key: Key
    project_key: Key
    work_key: Key | None = None


class AgentDiscard(AgentVersionedRequest):
    reason: Description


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
    revision: int
    coherence_note: str | None = None


class AgentHistory(BaseModel):
    events: list[AgentEventRead]
    next_before_revision: int | None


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
    continuity: AgentContinuity | None = None
    continuity_stale: bool = False
    continuity_updated_at: str | None = None
    continuity_revision: int | None = None
    continuity_thread_id: str | None = None
    next_action_owner: NextActionOwner | None = None
    waiting_for: str | None = None
    coherence_warnings: list[str] = Field(default_factory=list)


class AgentTaskList(BaseModel):
    tasks: list[AgentTaskRead]


class AgentCatalog(BaseModel):
    tasks: list[TaskRead]
    next_offset: int | None
