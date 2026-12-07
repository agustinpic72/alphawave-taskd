from typing import Any

from sqlalchemy import JSON, ForeignKey, Index, Integer, Text, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base


class AgentClient(Base):
    __tablename__ = "agent_clients"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(Text)
    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    can_read: Mapped[bool]
    can_write: Mapped[bool]
    project_allowlist: Mapped[list[str] | None] = mapped_column(JSON)
    created_at: Mapped[str] = mapped_column(Text)
    revoked_at: Mapped[str | None] = mapped_column(Text)


class AgentTask(Base):
    __tablename__ = "agent_tasks"
    __table_args__ = (
        UniqueConstraint("user_id", "project_key", "work_key"),
        Index("ix_agent_tasks_user_state", "user_id", "execution_state"),
    )

    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    project_key: Mapped[str] = mapped_column(Text)
    work_key: Mapped[str] = mapped_column(Text)
    execution_state: Mapped[str] = mapped_column(Text)
    next_step: Mapped[str | None] = mapped_column(Text)
    acceptance_criteria: Mapped[list[str]] = mapped_column(JSON)
    blocker: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer)
    last_progress_at: Mapped[str | None] = mapped_column(Text)
    last_seen_at: Mapped[str] = mapped_column(Text)
    claim_client_id: Mapped[str | None] = mapped_column(ForeignKey("agent_clients.id"))
    claim_thread_id: Mapped[str | None] = mapped_column(Text)
    lease_expires_at: Mapped[str | None] = mapped_column(Text)
    lease_seconds: Mapped[int | None] = mapped_column(Integer)
    threads: Mapped[list[dict[str, str | None]]] = mapped_column(JSON)
    continuity: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    continuity_stale: Mapped[bool] = mapped_column(default=False, server_default=false())
    continuity_updated_at: Mapped[str | None] = mapped_column(Text)
    continuity_revision: Mapped[int | None] = mapped_column(Integer)
    continuity_thread_id: Mapped[str | None] = mapped_column(Text)
    next_action_owner: Mapped[str | None] = mapped_column(Text)
    waiting_for: Mapped[str | None] = mapped_column(Text)


class AgentEvent(Base):
    __tablename__ = "agent_events"
    __table_args__ = (Index("ix_agent_events_task_revision", "task_id", "revision"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.task_id", ondelete="CASCADE"))
    work: Mapped[AgentTask] = relationship()
    client_id: Mapped[str] = mapped_column(ForeignKey("agent_clients.id"))
    thread_id: Mapped[str] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    summary: Mapped[str | None] = mapped_column(Text)
    coherence_note: Mapped[str | None] = mapped_column(Text)
    evidence: Mapped[list[str]] = mapped_column(JSON)
    revision: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[str] = mapped_column(Text)


class AgentOperation(Base):
    __tablename__ = "agent_operations"

    client_id: Mapped[str] = mapped_column(ForeignKey("agent_clients.id"), primary_key=True)
    request_id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("agent_tasks.task_id", ondelete="SET NULL"), index=True)
    payload_hash: Mapped[str] = mapped_column(Text)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[str] = mapped_column(Text)
