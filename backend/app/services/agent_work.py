import hashlib
import json
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.agent import AgentClient, AgentEvent, AgentOperation, AgentTask
from app.models.auth import User
from app.models.tasks import Task
from app.schemas.agent import (
    AgentCatalog,
    AgentClaim,
    AgentComplete,
    AgentDiscard,
    AgentEdit,
    AgentEventRead,
    AgentHistory,
    AgentReport,
    AgentRequest,
    AgentState,
    AgentTaskList,
    AgentTaskRead,
    AgentTransfer,
    AgentUpdate,
    AgentUpsert,
    AgentVersionedRequest,
)
from app.schemas.tasks import TaskRead
from app.services import tasks


RECENT_EVENT_LIMIT = 10
Mutation = Callable[[Session, AgentClient, str], tuple[AgentTask, Task]]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def eligible_agent_user():
    if settings.deployment_mode == "local" and not settings.auth_enabled:
        return or_(User.status == "active", and_(User.status == "bootstrap_required", User.role == "owner"))
    return User.status == "active"


def authenticate(db: Session, token_hash: str | None) -> AgentClient:
    client = db.scalar(
        select(AgentClient)
        .join(User, AgentClient.user_id == User.id)
        .where(AgentClient.token_hash == token_hash, AgentClient.revoked_at.is_(None), eligible_agent_user())
        .execution_options(populate_existing=True)
    ) if token_hash else None
    if not client:
        raise HTTPException(401, "Invalid agent bearer credential.", headers={"WWW-Authenticate": "Bearer"})
    return client


def require_access(client: AgentClient, *, write: bool = False, project_key: str | None = None) -> None:
    allowed = client.can_write if write else client.can_read
    if not allowed or (
        project_key is not None
        and client.project_allowlist is not None
        and project_key not in client.project_allowlist
    ):
        raise HTTPException(403, "Agent credential does not permit this operation.")


def lock_writes(db: Session, user_id: str | None = None) -> None:
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    elif user_id is not None:
        db.execute(select(User.id).where(User.id == user_id).with_for_update())


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def lease_until(now: str, seconds: int) -> str:
    return (datetime.fromisoformat(now) + timedelta(seconds=seconds)).isoformat(timespec="microseconds")


def has_active_lease(work: AgentTask, now: str) -> bool:
    return bool(work.claim_client_id and work.lease_expires_at and datetime.fromisoformat(work.lease_expires_at) > datetime.fromisoformat(now))


def release_lease(work: AgentTask) -> None:
    work.claim_client_id = None
    work.claim_thread_id = None
    work.lease_expires_at = None
    work.lease_seconds = None


def _clear_next_action(work: AgentTask) -> None:
    work.next_action_owner = None
    work.waiting_for = None


def _mark_continuity_stale(work: AgentTask) -> None:
    if work.continuity is not None:
        work.continuity_stale = True


def mark_external_completion(work: AgentTask) -> None:
    _mark_continuity_stale(work)
    work.execution_state = "done"
    work.next_step = None
    work.blocker = None
    _clear_next_action(work)
    release_lease(work)


def _work_query(user_id: str):
    return (
        select(AgentTask, Task)
        .join(Task, and_(Task.id == AgentTask.task_id, Task.user_id == AgentTask.user_id))
        .where(AgentTask.user_id == user_id)
    )


def _get_work(
    db: Session, client: AgentClient, task_id: str, *, write: bool = False,
) -> tuple[AgentTask, Task]:
    row = db.execute(_work_query(client.user_id).where(AgentTask.task_id == task_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "Agent task not found.")
    work, task = row
    if client.project_allowlist is not None and work.project_key not in client.project_allowlist:
        raise HTTPException(404, "Agent task not found.")
    require_access(client, write=write)
    if task.status == "deleted":
        if write:
            raise HTTPException(409, "Agent task has been deleted.")
        raise HTTPException(404, "Agent task not found.")
    return work, task


def _recent_events(db: Session, task_ids: list[str]) -> dict[str, list[AgentEventRead]]:
    if not task_ids:
        return {}
    ranked = (
        select(
            AgentEvent.id,
            func.row_number().over(
                partition_by=AgentEvent.task_id,
                order_by=(AgentEvent.revision.desc(), AgentEvent.id.desc()),
            ).label("position"),
        )
        .where(AgentEvent.task_id.in_(task_ids))
        .subquery()
    )
    events = db.scalars(
        select(AgentEvent)
        .join(ranked, ranked.c.id == AgentEvent.id)
        .where(ranked.c.position <= RECENT_EVENT_LIMIT)
        .order_by(ranked.c.position)
    )
    by_task = defaultdict(list)
    for event in events:
        by_task[event.task_id].append(AgentEventRead.model_validate(event))
    return by_task


def _read(work: AgentTask, task: Task, events: list[AgentEventRead], now: str) -> AgentTaskRead:
    activity = "idle"
    if work.execution_state == "in_progress":
        activity = "running" if has_active_lease(work, now) else "stale"
    remote_status = None
    if task.source_type == "trello":
        if task.trello_state == "completed":
            remote_status = "completed"
        elif work.execution_state == "done":
            remote_status = "pending"
    warnings = ["continuity_needs_review"] if work.continuity_stale else []
    if work.execution_state not in {"done", "cancelled", "backlog"}:
        if not work.acceptance_criteria:
            warnings.append("missing_acceptance_criteria")
        if not work.continuity:
            warnings.append("missing_continuity")
        if not work.next_step and work.execution_state != "blocked":
            warnings.append("missing_next_step")
    return AgentTaskRead(
        task=TaskRead.model_validate(task),
        project_key=work.project_key,
        work_key=work.work_key,
        execution_state=work.execution_state,
        next_step=work.next_step,
        acceptance_criteria=work.acceptance_criteria,
        blocker=work.blocker,
        revision=work.revision,
        last_progress_at=work.last_progress_at,
        last_seen_at=work.last_seen_at,
        claim_client_id=work.claim_client_id,
        claim_thread_id=work.claim_thread_id,
        lease_expires_at=work.lease_expires_at,
        activity_state=activity,
        remote_status=remote_status,
        threads=work.threads,
        events=events,
        continuity=work.continuity,
        continuity_stale=work.continuity_stale,
        continuity_updated_at=work.continuity_updated_at,
        continuity_revision=work.continuity_revision,
        continuity_thread_id=work.continuity_thread_id,
        next_action_owner=work.next_action_owner,
        waiting_for=work.waiting_for,
        coherence_warnings=warnings,
    )


def list_work(
    db: Session,
    user_id: str,
    *,
    client: AgentClient | None = None,
    project_key: str | None = None,
    thread_id: str | None = None,
    state: AgentState | None = None,
) -> AgentTaskList:
    query = _work_query(user_id).where(Task.status != "deleted").order_by(AgentTask.last_seen_at.desc(), AgentTask.task_id)
    if client is not None:
        require_access(client, project_key=project_key)
        if client.project_allowlist is not None:
            query = query.where(AgentTask.project_key.in_(client.project_allowlist))
    if project_key is not None:
        query = query.where(AgentTask.project_key == project_key)
    if state is not None:
        query = query.where(AgentTask.execution_state == state)
    rows = [
        (work, task)
        for work, task in db.execute(query)
        if thread_id is None or any(thread["thread_id"] == thread_id for thread in work.threads)
    ]
    events = _recent_events(db, [work.task_id for work, _ in rows])
    now = utc_now()
    return AgentTaskList(tasks=[_read(work, task, events.get(work.task_id, []), now) for work, task in rows])


def catalog(
    db: Session,
    client: AgentClient,
    *,
    status: str,
    q: str | None,
    scope: str | None,
    limit: int,
    offset: int,
) -> AgentCatalog:
    require_access(client)
    query = select(Task).where(Task.user_id == client.user_id, Task.status == status)
    if client.project_allowlist is not None:
        query = query.join(AgentTask, AgentTask.task_id == Task.id).where(
            AgentTask.user_id == client.user_id,
            AgentTask.project_key.in_(client.project_allowlist),
        )
    if q:
        query = query.where(Task.title.icontains(q, autoescape=True))
    if scope:
        query = query.where(Task.scope == scope)
    rows = list(db.scalars(
        query.order_by(Task.manual_order, Task.created_at, Task.id).limit(limit + 1).offset(offset)
    ))
    return AgentCatalog(
        tasks=[TaskRead.model_validate(task) for task in rows[:limit]],
        next_offset=offset + limit if len(rows) > limit else None,
    )


def get_work(db: Session, client: AgentClient, task_id: str) -> AgentTaskRead:
    require_access(client)
    work, task = _get_work(db, client, task_id)
    return _read(work, task, _recent_events(db, [task_id]).get(task_id, []), utc_now())


def history(
    db: Session,
    client: AgentClient,
    task_id: str,
    *,
    before_revision: int | None,
    limit: int,
) -> AgentHistory:
    require_access(client)
    _get_work(db, client, task_id)
    query = select(AgentEvent).where(AgentEvent.task_id == task_id)
    if before_revision is not None:
        query = query.where(AgentEvent.revision < before_revision)
    events = list(db.scalars(query.order_by(AgentEvent.revision.desc()).limit(limit + 1)))
    return AgentHistory(
        events=[AgentEventRead.model_validate(event) for event in events[:limit]],
        next_before_revision=events[limit - 1].revision if len(events) > limit else None,
    )


def write(
    db: Session,
    client: AgentClient,
    operation: str,
    task_id: str | None,
    payload: AgentRequest,
    mutate: Mutation,
) -> AgentTaskRead:
    require_access(client, write=True)
    fields = payload.model_dump(mode="json", exclude_unset=isinstance(payload, (AgentEdit, AgentUpdate)))
    fingerprint = hash_token(json.dumps([operation, task_id, fields], sort_keys=True))
    try:
        lock_writes(db, client.user_id)
        client = authenticate(db, client.token_hash)
        project_key = payload.project_key if isinstance(payload, (AgentUpsert, AgentTransfer)) else None
        require_access(client, write=True, project_key=project_key)
        if isinstance(payload, AgentTransfer):
            require_access(client, write=True, project_key=payload.source_project_key)
        previous = db.get(AgentOperation, (client.id, payload.request_id))
        if previous is not None:
            if previous.payload_hash != fingerprint:
                raise HTTPException(409, "Request ID already used with a different payload.")
            if previous.task_id is None or previous.response is None:
                raise HTTPException(410, "The task for this operation was permanently deleted.")
            require_access(client, write=True, project_key=previous.response["project_key"])
            if client.project_allowlist is not None:
                # A transfer may have moved this task beyond the scope of an older response.
                current = db.get(AgentTask, previous.task_id)
                if current is None:
                    raise HTTPException(410, "The task for this operation was permanently deleted.")
                require_access(client, write=True, project_key=current.project_key)
            response = previous.response
            legacy_ids = [event["id"] for event in response["events"] if "revision" not in event]
            if legacy_ids:
                revisions = dict(db.execute(
                    select(AgentEvent.id, AgentEvent.revision)
                    .where(AgentEvent.task_id == previous.task_id, AgentEvent.id.in_(legacy_ids))
                ).all())
                response = {
                    **response,
                    "events": [
                        {**event, "revision": revisions[event["id"]]} if "revision" not in event else event
                        for event in response["events"]
                    ],
                }
            return AgentTaskRead.model_validate(response)

        now = utc_now()
        work, task = mutate(db, client, now)
        db.flush()
        result = _read(work, task, _recent_events(db, [task.id]).get(task.id, []), now)
        db.add(
            AgentOperation(
                client_id=client.id,
                request_id=payload.request_id,
                task_id=task.id,
                payload_hash=fingerprint,
                response=result.model_dump(mode="json"),
                created_at=now,
            )
        )
        db.commit()
        return result
    finally:
        if db.in_transaction():
            db.rollback()


def _add_thread(work: AgentTask, thread_id: str, title: str | None = None) -> bool:
    for thread in work.threads:
        if thread["thread_id"] == thread_id:
            if title is None or title == thread["title"]:
                return False
            work.threads = [
                {"thread_id": thread_id, "title": title} if ref["thread_id"] == thread_id else ref
                for ref in work.threads
            ]
            return True
    work.threads = [*work.threads, {"thread_id": thread_id, "title": title}]
    return True


def _record(
    db: Session,
    work: AgentTask,
    client: AgentClient,
    thread_id: str,
    event_type: str,
    now: str,
    *,
    summary: str | None = None,
    evidence: list[str] | None = None,
    coherence_note: str | None = None,
) -> None:
    work.revision += 1
    work.last_seen_at = now
    db.add(
        AgentEvent(
            id=str(uuid4()),
            work=work,
            client_id=client.id,
            thread_id=thread_id,
            event_type=event_type,
            state=work.execution_state,
            summary=summary,
            coherence_note=coherence_note,
            evidence=evidence or [],
            revision=work.revision,
            created_at=now,
        )
    )


def upsert(db: Session, client: AgentClient, payload: AgentUpsert, now: str) -> tuple[AgentTask, Task]:
    work = db.scalar(
        select(AgentTask).where(
            AgentTask.user_id == client.user_id,
            AgentTask.project_key == payload.project_key,
            AgentTask.work_key == payload.work_key,
        )
    )
    if payload.task_id is not None:
        if client.project_allowlist is not None:
            linked = db.get(AgentTask, payload.task_id)
            if linked is None or linked.user_id != client.user_id or linked.project_key != payload.project_key:
                raise HTTPException(403, "Agent credential cannot adopt this task.")
        task = tasks.get_task(db, payload.task_id, user_id=client.user_id)
        if task is None:
            raise HTTPException(404, "Task to adopt not found.")
        if task.status == "deleted":
            raise HTTPException(409, "Deleted tasks cannot be adopted.")
        if work is not None and task.id != work.task_id:
            raise HTTPException(409, "Work key is already associated with another task.")

    if work is not None:
        task = tasks.get_task(db, work.task_id, user_id=client.user_id)
        if task is None or task.status == "deleted":
            raise HTTPException(409, "Work key is associated with an unavailable task.")
        thread_changed = _add_thread(work, payload.thread_id, payload.thread_title)
        if not work.acceptance_criteria and payload.acceptance_criteria and work.execution_state != "done":
            work.acceptance_criteria = payload.acceptance_criteria
            _mark_continuity_stale(work)
            _record(db, work, client, payload.thread_id, "criteria_added", now)
        elif thread_changed:
            _record(db, work, client, payload.thread_id, "thread_linked", now)
        work.last_seen_at = now
        return work, task

    if payload.task_id is None:
        task = tasks.add_agent_work_task(db, title=payload.title, scope=payload.scope, user_id=client.user_id, now=now)
    elif db.get(AgentTask, task.id) is not None:
        raise HTTPException(409, "Task is already associated with another work key.")

    work = AgentTask(
        task_id=task.id,
        user_id=client.user_id,
        project_key=payload.project_key,
        work_key=payload.work_key,
        execution_state="ready" if payload.next_step else "backlog",
        next_step=payload.next_step,
        acceptance_criteria=payload.acceptance_criteria,
        revision=0,
        threads=[],
    )
    if task.status == "completed":
        mark_external_completion(work)
    _add_thread(work, payload.thread_id, payload.thread_title)
    db.add(work)
    _record(db, work, client, payload.thread_id, "adopted" if payload.task_id else "created", now)
    return work, task


def _versioned_work(
    db: Session, client: AgentClient, task_id: str, payload: AgentVersionedRequest,
) -> tuple[AgentTask, Task]:
    work, task = _get_work(db, client, task_id, write=True)
    if work.revision != payload.expected_revision:
        raise HTTPException(409, "Agent task revision has changed.")
    if work.execution_state == "done" or task.status == "completed":
        raise HTTPException(409, "Agent task is already completed.")
    return work, task


def claim(
    db: Session, client: AgentClient, task_id: str, payload: AgentClaim, now: str,
) -> tuple[AgentTask, Task]:
    work, task = _versioned_work(db, client, task_id, payload)
    if has_active_lease(work, now):
        raise HTTPException(409, "Agent task already has an active claim.")
    work.claim_client_id = client.id
    work.claim_thread_id = payload.thread_id
    work.lease_seconds = payload.lease_seconds
    work.lease_expires_at = lease_until(now, payload.lease_seconds)
    if work.execution_state != "in_progress":
        _clear_next_action(work)
    work.execution_state = "in_progress"
    work.blocker = None
    _add_thread(work, payload.thread_id)
    _record(db, work, client, payload.thread_id, "claimed", now)
    return work, task


def _require_claim(work: AgentTask, client: AgentClient, thread_id: str, now: str) -> None:
    if not has_active_lease(work, now) or work.claim_client_id != client.id or work.claim_thread_id != thread_id:
        raise HTTPException(409, "An active claim held by this credential and thread is required.")


def report(
    db: Session, client: AgentClient, task_id: str, payload: AgentReport, now: str,
) -> tuple[AgentTask, Task]:
    work, task = _versioned_work(db, client, task_id, payload)
    _require_claim(work, client, payload.thread_id, now)
    blocker = payload.blocker if payload.state == "blocked" else None
    if (work.execution_state, work.next_step, work.blocker) != (payload.state, payload.next_step, blocker):
        _clear_next_action(work)
    work.execution_state = payload.state
    work.next_step = payload.next_step
    work.blocker = blocker
    work.last_progress_at = now
    _mark_continuity_stale(work)
    if payload.state == "in_progress":
        work.lease_expires_at = lease_until(now, work.lease_seconds)
    else:
        release_lease(work)
    _record(db, work, client, payload.thread_id, "reported", now, summary=payload.summary, evidence=payload.evidence)
    return work, task


def complete(
    db: Session, client: AgentClient, task_id: str, payload: AgentComplete, now: str,
) -> tuple[AgentTask, Task]:
    work, task = _versioned_work(db, client, task_id, payload)
    _require_claim(work, client, payload.thread_id, now)
    if not work.acceptance_criteria:
        raise HTTPException(409, "Acceptance criteria are required to complete agent work.")
    mark_external_completion(work)
    work.last_progress_at = now
    tasks.mark_task_completed(db, task, now=now)
    _record(db, work, client, payload.thread_id, "completed", now, summary=payload.summary, evidence=payload.evidence)
    return work, task


def _apply_work_changes(
    db: Session, work: AgentTask, task: Task, changes: dict, now: str,
) -> None:
    task_changes = {key: changes[key] for key in ("title", "scope", "priority_label", "notes") if key in changes}
    if task_changes:
        tasks.mark_trello_overrides(task, {"title", "scope", "priority_label"}.intersection(task_changes))
        tasks.apply_task_update(db, task, task_changes, now=now)
    for field in ("next_step", "acceptance_criteria"):
        if field in changes:
            setattr(work, field, changes[field])


def edit(
    db: Session, client: AgentClient, task_id: str, payload: AgentEdit, now: str,
) -> tuple[AgentTask, Task]:
    work, task = _versioned_work(db, client, task_id, payload)
    _require_claim(work, client, payload.thread_id, now)
    changes = payload.model_dump(exclude_unset=True, exclude=set(AgentVersionedRequest.model_fields))
    action_changed = any(
        field in changes and changes[field] != getattr(work, field) for field in ("next_step", "execution_state")
    )
    if action_changed:
        _clear_next_action(work)
    criteria_changed = changes.get("acceptance_criteria", work.acceptance_criteria) != work.acceptance_criteria
    details_changed = any(
        field in changes and changes[field] != getattr(task, field) for field in ("title", "scope", "priority_label")
    )
    notes_changed = "notes" in changes and (changes["notes"] or "") != tasks.task_notes(task)
    if action_changed or criteria_changed or details_changed or notes_changed:
        _mark_continuity_stale(work)
    _apply_work_changes(db, work, task, changes, now)
    if "execution_state" in changes:
        work.execution_state = changes["execution_state"]
        work.blocker = None
        release_lease(work)
    _record(db, work, client, payload.thread_id, "edited", now, summary=", ".join(sorted(changes)))
    return work, task


def update_work(
    db: Session, client: AgentClient, task_id: str, payload: AgentUpdate, now: str,
) -> tuple[AgentTask, Task]:
    work, task = _versioned_work(db, client, task_id, payload)
    _require_claim(work, client, payload.thread_id, now)
    changes = payload.changes.model_dump(exclude_unset=True) if payload.changes is not None else {}
    next_step = changes.get("next_step", work.next_step)
    criteria = changes.get("acceptance_criteria", work.acceptance_criteria)
    if payload.state in {"ready", "needs_review", "in_progress", "done"} and not criteria:
        raise HTTPException(422, "Acceptance criteria are required for this state.")
    if payload.state in {"ready", "needs_review", "in_progress"} and not next_step:
        raise HTTPException(422, "A next step is required for this state.")
    if payload.state == "done" and next_step is not None:
        raise HTTPException(422, "Clear the next step when completing work.")

    _apply_work_changes(db, work, task, changes, now)
    work.execution_state = payload.state
    work.blocker = payload.blocker if payload.state == "blocked" else None
    work.last_progress_at = now
    if payload.state == "done":
        mark_external_completion(work)
        tasks.mark_task_completed(db, task, now=now)
    elif payload.state == "in_progress":
        work.lease_expires_at = lease_until(now, work.lease_seconds)
    else:
        release_lease(work)
    work.next_action_owner = payload.next_action_owner
    work.waiting_for = payload.waiting_for
    work.continuity = payload.continuity.model_dump()
    work.continuity_stale = False
    work.continuity_updated_at = now
    work.continuity_thread_id = payload.thread_id
    _record(
        db, work, client, payload.thread_id, "updated", now,
        summary=payload.summary, evidence=payload.evidence, coherence_note=payload.coherence_note,
    )
    work.continuity_revision = work.revision
    return work, task


def transfer(
    db: Session, client: AgentClient, task_id: str, payload: AgentTransfer, now: str,
) -> tuple[AgentTask, Task]:
    work, task = _versioned_work(db, client, task_id, payload)
    _require_claim(work, client, payload.thread_id, now)
    if work.project_key != payload.source_project_key:
        raise HTTPException(409, "Task is in a different source project.")
    if work.project_key == payload.project_key:
        raise HTTPException(409, "Destination project must differ from the source project.")

    work_key = payload.work_key or work.work_key
    if db.scalar(select(AgentTask.task_id).where(
        AgentTask.user_id == client.user_id,
        AgentTask.project_key == payload.project_key,
        AgentTask.work_key == work_key,
    )) is not None:
        raise HTTPException(409, "Destination work key is already associated with another task.")

    summary = f"{work.project_key}/{work.work_key} → {payload.project_key}/{work_key}"
    result = db.execute(
        update(AgentTask)
        .where(AgentTask.task_id == task_id, AgentTask.revision == payload.expected_revision)
        .values(project_key=payload.project_key, work_key=work_key)
    )
    if result.rowcount != 1:
        raise HTTPException(409, "Agent task revision has changed.")
    _record(db, work, client, payload.thread_id, "transferred", now, summary=summary)
    return work, task


def discard(
    db: Session, client: AgentClient, task_id: str, payload: AgentDiscard, now: str,
) -> tuple[AgentTask, Task]:
    work, task = _versioned_work(db, client, task_id, payload)
    _require_claim(work, client, payload.thread_id, now)
    tasks.mark_task_deleted(db, task, now=now)
    work.execution_state = "cancelled"
    _mark_continuity_stale(work)
    work.blocker = None
    _clear_next_action(work)
    release_lease(work)
    _record(db, work, client, payload.thread_id, "discarded", now, summary=payload.reason)
    return work, task
