#!/usr/bin/env python3
"""Local stdio MCP adapter for TaskD."""

import json
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import ConfigDict, Field, StringConstraints, with_config
from typing_extensions import TypedDict

from taskd_client import TaskDClient, TaskDError


mcp = MCPServer("AlphaWave TaskD")
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
State = Literal["backlog", "ready", "in_progress", "blocked", "needs_review", "done", "cancelled"]
ReportState = Literal["in_progress", "blocked", "needs_review", "ready"]
Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Revision = Annotated[int, Field(ge=1)]
Lease = Annotated[int, Field(ge=1, le=3600)]
CompletionEvidence = Annotated[list[str], Field(min_length=1, max_length=30)]
Scope = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
    Field(description=(
        "Short TaskD UI category such as Work, Home, or Inbox. "
        "Put work details in acceptance criteria or task notes."
    )),
]


@with_config(ConfigDict(extra="forbid", json_schema_extra={"minProperties": 1}))
class TaskEdits(TypedDict, total=False):
    title: Annotated[str, Field(min_length=1, max_length=500)]
    scope: Scope
    priority_label: Literal["high", "medium_high", "medium", "low"] | None
    notes: Annotated[str, Field(max_length=10000)] | None
    next_step: Annotated[str, Field(min_length=1, max_length=4000)] | None
    acceptance_criteria: Annotated[list[str], Field(max_length=30)]
    execution_state: Literal["ready", "backlog"]


def invoke(method, *args, **kwargs):
    try:
        result = getattr(TaskDClient(), method)(*args, **kwargs)
    except TaskDError as exc:
        result = {"error": exc.as_dict()}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
        structuredContent=result,
        isError="error" in result or (method == "flush" and "stopped" in result),
    )


@mcp.tool(annotations=READ_ONLY)
def list_tasks(project_key: str | None = None, thread_id: str | None = None, state: State | None = None):
    """List TaskD agent tasks by project, thread, or execution state."""
    return invoke("list_tasks", project_key, thread_id, state)


@mcp.tool(annotations=READ_ONLY)
def search_existing_tasks(
    status: Literal["active", "completed"] = "active", q: str | None = None,
    scope: str | None = None, limit: Annotated[int, Field(ge=1, le=100)] = 100,
    offset: Annotated[int, Field(ge=0)] = 0,
):
    """Search existing TaskD cards before creating work. Follow next_offset to read another page."""
    return invoke("search_existing_tasks", status, q, scope, limit, offset)


@mcp.tool(annotations=READ_ONLY)
def get_task(task_id: str):
    """Read the current TaskD task, revision, claim, acceptance criteria, and progress."""
    return invoke("get_task", task_id)


@mcp.tool()
def upsert_task(
    project_key: str,
    work_key: str,
    title: str,
    thread_id: str,
    scope: Scope = "Inbox",
    task_id: str | None = None,
    acceptance_criteria: list[str] | None = None,
    next_step: str | None = None,
    thread_title: str | None = None,
    request_id: str | None = None,
):
    """Create canonical work or attach this thread to existing work. Supply task_id to adopt an existing TaskD card."""
    return invoke(
        "mutate", "upsert", task_id=task_id, request_id=request_id, project_key=project_key,
        work_key=work_key, title=title, thread_id=thread_id, scope=scope,
        acceptance_criteria=acceptance_criteria or [], next_step=next_step, thread_title=thread_title,
    )


@mcp.tool()
def claim_task(
    task_id: str, expected_revision: Revision, thread_id: str,
    lease_seconds: Lease = 900, request_id: str | None = None,
):
    """Acquire a task lease before working, using the current revision."""
    return invoke(
        "mutate", "claim", task_id=task_id, expected_revision=expected_revision,
        thread_id=thread_id, lease_seconds=lease_seconds, request_id=request_id,
    )


@mcp.tool()
def report_task(
    task_id: str, expected_revision: Revision, thread_id: str, state: ReportState,
    summary: str, next_step: str, blocker: str | None = None,
    evidence: list[str] | None = None, request_id: str | None = None,
):
    """Record a milestone, blocker, or handoff against the active claim and current revision."""
    return invoke(
        "mutate", "report", task_id=task_id, expected_revision=expected_revision,
        thread_id=thread_id, state=state, summary=summary, next_step=next_step,
        blocker=blocker, evidence=evidence or [], request_id=request_id,
    )


@mcp.tool()
def complete_task(
    task_id: str, expected_revision: Revision, thread_id: str, summary: str,
    evidence: CompletionEvidence, request_id: str | None = None,
):
    """Complete a task against the active claim and current revision with concrete evidence."""
    return invoke(
        "mutate", "complete", task_id=task_id, expected_revision=expected_revision,
        thread_id=thread_id, summary=summary, evidence=evidence, request_id=request_id,
    )


@mcp.tool()
def edit_task(
    task_id: str, expected_revision: Revision, thread_id: str, changes: TaskEdits,
    request_id: str | None = None,
):
    """Edit a claimed card using its current revision. Omitted fields stay as they are.
    Use null to clear notes, next_step, or priority_label, and [] to clear acceptance_criteria.
    Setting execution_state to ready or backlog releases the claim.
    """
    return invoke(
        "mutate", "edit", task_id=task_id, expected_revision=expected_revision,
        thread_id=thread_id, request_id=request_id, **changes,
    )


@mcp.tool()
def transfer_task(
    task_id: str, expected_revision: Revision, thread_id: str,
    source_project_key: Key, project_key: Key, work_key: Key | None = None,
    request_id: str | None = None,
):
    """Move claimed work from source_project_key to project_key, keeping the card and lease.
    Omit work_key to keep its current value. The credential needs write access to both projects.
    """
    return invoke(
        "mutate", "transfer", task_id=task_id, expected_revision=expected_revision,
        thread_id=thread_id, source_project_key=source_project_key, project_key=project_key,
        work_key=work_key, request_id=request_id,
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=False))
def discard_task(
    task_id: str, expected_revision: Revision, thread_id: str,
    reason: Annotated[str, Field(min_length=1, max_length=4000)], request_id: str | None = None,
):
    """Move a claimed card to TaskD trash, record why it was discarded, and release the claim."""
    return invoke(
        "mutate", "discard", task_id=task_id, expected_revision=expected_revision,
        thread_id=thread_id, reason=reason, request_id=request_id,
    )


@mcp.tool()
def flush_outbox():
    """Explicitly replay queued changes in order with their original IDs. Stop on the first unconfirmed request."""
    return invoke("flush")


@mcp.tool()
def discard_outbox_request(request_id: str):
    """Remove a reviewed request from the local outbox without changing TaskD."""
    return invoke("discard", request_id)


if __name__ == "__main__":
    mcp.run(transport="stdio")
