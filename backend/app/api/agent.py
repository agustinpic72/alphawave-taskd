from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.api.deps import RequestContext, auth_gate, get_request_context
from app.core.db import get_db
from app.models.agent import AgentClient
from app.schemas.agent import (
    AgentCatalog,
    AgentClaim,
    AgentComplete,
    AgentDiscard,
    AgentEdit,
    AgentHistory,
    AgentReport,
    AgentState,
    AgentTaskList,
    AgentTaskRead,
    AgentTransfer,
    AgentUpdate,
    AgentUpsert,
    Key,
)
from app.services import agent_work


agent_router = APIRouter(prefix="/api/agent/v1", tags=["agent"])
web_router = APIRouter(dependencies=[Depends(auth_gate)])
bearer = HTTPBearer(auto_error=False)
DB = Annotated[Session, Depends(get_db)]


def get_agent_client(db: DB, credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)]) -> AgentClient:
    token_hash = agent_work.hash_token(credentials.credentials) if credentials else None
    return agent_work.authenticate(db, token_hash)


Client = Annotated[AgentClient, Depends(get_agent_client)]


@web_router.get("/api/agent-work")
def session_work(db: DB, ctx: Annotated[RequestContext, Depends(get_request_context)]) -> AgentTaskList:
    return agent_work.list_work(db, ctx.user_id)


@agent_router.get("/catalog")
def catalog(
    db: DB,
    client: Client,
    status: Literal["active", "completed"] = "active",
    q: Annotated[str | None, Query(max_length=200)] = None,
    scope: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AgentCatalog:
    return agent_work.catalog(
        db, client, status=status, q=(q or "").strip(),
        scope=(scope or "").strip(), limit=limit, offset=offset,
    )


@agent_router.get("/tasks")
def list_tasks(
    db: DB,
    client: Client,
    project_key: Key | None = None,
    thread_id: Key | None = None,
    state: AgentState | None = None,
) -> AgentTaskList:
    return agent_work.list_work(
        db, client.user_id, client=client, project_key=project_key, thread_id=thread_id, state=state,
    )


@agent_router.get("/tasks/{task_id}")
def get_task(task_id: str, db: DB, client: Client) -> AgentTaskRead:
    return agent_work.get_work(db, client, task_id)


@agent_router.get("/tasks/{task_id}/history")
def get_task_history(
    task_id: str,
    db: DB,
    client: Client,
    before_revision: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> AgentHistory:
    return agent_work.history(db, client, task_id, before_revision=before_revision, limit=limit)


@agent_router.post("/tasks/{task_id}/update")
def update_task(task_id: str, payload: AgentUpdate, db: DB, client: Client) -> AgentTaskRead:
    return agent_work.write(
        db, client, "update", task_id, payload,
        lambda db, client, now: agent_work.update_work(db, client, task_id, payload, now),
    )


@agent_router.post("/tasks/upsert")
def upsert_task(payload: AgentUpsert, db: DB, client: Client) -> AgentTaskRead:
    return agent_work.write(
        db, client, "upsert", None, payload,
        lambda db, client, now: agent_work.upsert(db, client, payload, now),
    )


@agent_router.post("/tasks/{task_id}/claim")
def claim_task(task_id: str, payload: AgentClaim, db: DB, client: Client) -> AgentTaskRead:
    return agent_work.write(
        db, client, "claim", task_id, payload,
        lambda db, client, now: agent_work.claim(db, client, task_id, payload, now),
    )


@agent_router.post("/tasks/{task_id}/report")
def report_task(task_id: str, payload: AgentReport, db: DB, client: Client) -> AgentTaskRead:
    return agent_work.write(
        db, client, "report", task_id, payload,
        lambda db, client, now: agent_work.report(db, client, task_id, payload, now),
    )


@agent_router.post("/tasks/{task_id}/complete")
def complete_task(task_id: str, payload: AgentComplete, db: DB, client: Client) -> AgentTaskRead:
    return agent_work.write(
        db, client, "complete", task_id, payload,
        lambda db, client, now: agent_work.complete(db, client, task_id, payload, now),
    )


@agent_router.post("/tasks/{task_id}/edit")
def edit_task(task_id: str, payload: AgentEdit, db: DB, client: Client) -> AgentTaskRead:
    return agent_work.write(
        db, client, "edit", task_id, payload,
        lambda db, client, now: agent_work.edit(db, client, task_id, payload, now),
    )


@agent_router.post("/tasks/{task_id}/transfer")
def transfer_task(task_id: str, payload: AgentTransfer, db: DB, client: Client) -> AgentTaskRead:
    return agent_work.write(
        db, client, "transfer", task_id, payload,
        lambda db, client, now: agent_work.transfer(db, client, task_id, payload, now),
    )


@agent_router.post("/tasks/{task_id}/discard")
def discard_task(task_id: str, payload: AgentDiscard, db: DB, client: Client) -> AgentTaskRead:
    return agent_work.write(
        db, client, "discard", task_id, payload,
        lambda db, client, now: agent_work.discard(db, client, task_id, payload, now),
    )
