from datetime import datetime, timedelta, timezone

from app.models.agent import AgentClient, AgentTask
from app.models.auth import User
from app.schemas.tasks import TaskCreate
from app.services.planning import apply_sort, now_plan, propose_sort, today_plan
from app.services.tasks import create_task, list_tasks


def _user(db, user_id):
    now = datetime.now(timezone.utc).isoformat()
    db.add(User(
        id=user_id,
        email=f"{user_id}@example.test",
        password_hash="unusable",
        created_at=now,
        updated_at=now,
    ))
    db.add(AgentClient(
        id=f"agent-{user_id}",
        user_id=user_id,
        name="Alpha agent",
        token_hash=f"hash-{user_id}",
        can_read=True,
        can_write=True,
        created_at=now,
    ))
    db.commit()


def _task(db, title, *, user_id="alpha", scope="Work", **fields):
    return create_task(
        db, TaskCreate(title=title, scope=scope, auto_classify=False, **fields), user_id=user_id,
    )


def _manage(db, task, state, *, user_id=None, lease_offset=None, next_step=None, blocker=None):
    now = datetime.now(timezone.utc)
    owner = user_id or task.user_id
    db.add(AgentTask(
        task_id=task.id,
        user_id=owner,
        project_key="alpha",
        work_key=task.id,
        execution_state=state,
        next_step=next_step,
        acceptance_criteria=[],
        blocker=blocker,
        revision=1,
        last_seen_at=now.isoformat(),
        claim_client_id=f"agent-{owner}" if lease_offset is not None else None,
        lease_expires_at=(now + timedelta(minutes=lease_offset)).isoformat() if lease_offset is not None else None,
        threads=[],
    ))
    db.commit()


def test_plans_and_sort_share_agent_actionability(db_session):
    db = db_session
    _user(db, "alpha")
    overdue = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    managed = {}
    for key, state, offset, step, blocker in (
        ("Running", "in_progress", 10, None, None),
        ("Claimed ready", "ready", 10, None, None),
        ("Expired", "in_progress", -10, None, None),
        ("Blocked", "blocked", None, None, "Esperar confirmación"),
        ("Deferred", "backlog", None, None, None),
        ("Finished", "done", None, None, None),
        ("Cancelled", "cancelled", None, None, None),
        ("Review", "needs_review", None, "Comprobar el resultado", None),
    ):
        task = _task(db, key, due_at=overdue, priority_label="high", estimated_minutes=15, context_bucket="review")
        _manage(db, task, state, lease_offset=offset, next_step=step, blocker=blocker)
        managed[key] = task

    ready = _task(db, "Prepare file", estimated_minutes=90)
    _manage(db, ready, "ready", next_step="Reunir los archivos")
    unmanaged = _task(db, "Buy paper", scope="Home", estimated_minutes=15)
    review = managed["Review"]

    today = today_plan(db, user_id="alpha")
    groups = {group.key: group for group in today.groups}
    assert [item.task.id for item in groups["agent_work"].items] == [
        managed["Running"].id, managed["Claimed ready"].id,
    ]
    assert [item.activity_state for item in groups["agent_work"].items] == ["running", "running"]
    assert {item.task.id for item in groups["waiting"].items} == {managed["Blocked"].id, managed["Expired"].id}
    assert groups["review"].items[0].task.id == review.id
    assert {item.task.id for item in today.recommendations} == {review.id, ready.id, unmanaged.id}
    assert today.deferred_count == 1
    assert "vencidas" not in today.summary

    now = now_plan(db, user_id="alpha")
    assert now.recommended[0].task.id == review.id
    assert now.recommended[0].execution_state == "needs_review"
    assert now.recommended[0].next_step == "Comprobar el resultado"
    assert "Revisión pendiente" in now.recommended[0].reason
    assert now.summary == f"Pendiente de tu revisión: {review.title}."
    assert {item.task.id for item in now.afterwards} == {ready.id, unmanaged.id}
    assert {item.task.id for item in now.delegated} == {managed["Running"].id, managed["Claimed ready"].id}
    waiting = {item.task.id: item for item in now.waiting}
    assert waiting[managed["Expired"].id].activity_state == "stale"
    assert "Revisá el estado" in waiting[managed["Expired"].id].reason
    assert waiting[managed["Blocked"].id].reason == "Esperar confirmación"
    assert all(item.priority is None for item in [*now.delegated, *now.waiting])
    assert now.deferred_count == 1
    alternatives = {item.task.id: item for item in now.alternatives}
    assert set(alternatives) <= {review.id, ready.id, unmanaged.id}
    assert "Comprobar el resultado" in alternatives[review.id].reason

    original_order = [task.id for task in list_tasks(db, user_id="alpha")]
    sortable = {review.id, ready.id, unmanaged.id}
    sort = propose_sort(db, user_id="alpha")
    assert {item.task_id for item in sort.items} == sortable
    assert "Comprobar el resultado" in next(item.reason for item in sort.items if item.task_id == review.id)
    assert sort.task_ids[3:] == [task_id for task_id in original_order if task_id not in sortable]
    assert [task.id for task in apply_sort(db, sort.confirmation_id, user_id="alpha")] == sort.task_ids


def test_planner_with_only_unavailable_work_has_no_urgency_warnings(db_session):
    db = db_session
    _user(db, "alpha")
    for title, scope, state in (
        ("Review documents", "Work", "blocked"),
        ("Draft notes", "Inbox", "backlog"),
    ):
        _manage(db, _task(db, title, scope=scope, due_at="2020-01-01T00:00:00+00:00"), state)
    today = today_plan(db, user_id="alpha")
    now = now_plan(db, user_id="alpha")

    assert [group.key for group in today.groups] == ["waiting"]
    assert today.deferred_count == now.deferred_count == 1
    assert not today.recommendations and not today.warnings
    assert not now.recommended and not now.alternatives and not now.avoid and not now.warnings
    assert "No hay una tarea disponible" in now.summary


def test_sidecar_ownership_and_existing_exclusions(db_session):
    db = db_session
    _user(db, "alpha")
    _user(db, "beta")
    own = _task(db, "Buy paper", scope="Home")
    foreign = _task(db, "Draft notes", user_id="beta")
    _manage(db, foreign, "in_progress", lease_offset=10)
    # A mismatched sidecar cannot classify a task owned by someone else.
    _manage(db, own, "blocked", user_id="beta")
    for state in ("completed", "ignored"):
        task = _task(db, f"Remote {state}")
        task.trello_state = state
        _manage(db, task, "in_progress", lease_offset=10)
    snoozed = _task(db, "Check later")
    snoozed.snoozed_until = (datetime.now(timezone.utc) + timedelta(days=8)).isoformat()
    _manage(db, snoozed, "ready")
    inbox = _task(db, "New item", scope="Inbox")

    today = today_plan(db, user_id="alpha")
    now = now_plan(db, user_id="alpha")
    sort = propose_sort(db, user_id="alpha")

    assert {item.task.id for group in today.groups for item in group.items} == {own.id, inbox.id}
    assert now.recommended[0].task.id == own.id
    assert now.recommended[0].execution_state is None
    assert not now.delegated and not now.waiting
    assert {item.task.id for item in now.avoid} == {snoozed.id, inbox.id}
    assert any(item.kind == "inbox_cleanup" for item in now.alternatives)
    assert {item.task_id for item in sort.items} == {own.id, inbox.id}
    assert foreign.id not in sort.task_ids
    assert [item.task.id for item in now_plan(db, user_id="beta").delegated] == [foreign.id]
    assert [item.task.id for item in now_plan(db).delegated] == [foreign.id]
