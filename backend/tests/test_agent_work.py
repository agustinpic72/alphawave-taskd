import asyncio
import json
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from app.agent_admin import issue, resolve_owner, revoke
from app.core.config import settings
from app.core.db import get_db
from app.main import create_app
from app.models.agent import AgentClient, AgentEvent, AgentOperation, AgentTask
from app.models.auth import User
from app.models.tasks import Task
from app.services import agent_work, auth
from app.schemas.tasks import TaskCreate
from app.services.tasks import complete_task, create_task, permanent_delete_task, restore_task, soft_delete_task
from app.services.trello_sync import _sync_board, board_configs, run_trello_sync
from test_trello_sync import FakeTrelloClient, configure_trello


API = "/api/agent/v1/tasks"


@pytest.fixture
def agent_setup(db_session, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    engine = db_session.get_bind()

    @event.listens_for(engine, "checkout")
    def enforce_agent_foreign_keys(connection, _record, _proxy):
        connection.execute("PRAGMA foreign_keys=ON")

    now = agent_work.utc_now()
    for owner in ("one", "two"):
        db_session.add(User(
            id=owner, email=f"{owner}@example.test", role="owner", password_hash="unusable",
            status="active", created_at=now, updated_at=now,
        ))
    db_session.flush()
    for name, owner, read, write, projects in (
        ("alpha", "one", True, True, None),
        ("beta", "one", True, True, None),
        ("other", "two", True, True, None),
        ("read", "one", True, False, ["p"]),
        ("restricted", "one", True, True, ["q"]),
        ("write", "one", False, True, ["p"]),
    ):
        db_session.add(AgentClient(
            id=name, user_id=owner, name=name, token_hash=agent_work.hash_token(name),
            can_read=read, can_write=write, project_allowlist=projects, created_at=now,
        ))
    db_session.commit()
    app = create_app()

    def isolated_db():
        with Session(db_session.get_bind(), autoflush=False) as session:
            yield session

    app.dependency_overrides[get_db] = isolated_db
    return TestClient(app)


def headers(token="alpha"):
    return {"Authorization": f"Bearer {token}"}


def upsert(client, *, token="alpha", **changes):
    body = {
        "project_key": "p", "work_key": "item", "title": "Original title",
        "thread_id": "chat-a", "thread_title": "Primary chat", "request_id": "new",
        "next_step": "Prepare report", "acceptance_criteria": ["Report is attached"],
    }
    return client.post(f"{API}/upsert", headers=headers(token), json=body | changes)


def mutate(client, item, action, *, token="alpha", **changes):
    body = {
        "thread_id": "chat-a", "request_id": action, "expected_revision": item["revision"],
    }
    return client.post(f"{API}/{item['task']['id']}/{action}", headers=headers(token), json=body | changes)


def test_idempotent_lifecycle_with_revision_and_evidence(agent_setup, db_session):
    client = agent_setup
    created = upsert(client).json()
    assert created["execution_state"] == "ready"
    assert created["revision"] == 1
    assert upsert(client).json() == created
    assert upsert(client, title="Changed payload").status_code == 409

    claimed = mutate(client, created, "claim").json()
    assert claimed["execution_state"] == "in_progress"
    assert claimed["activity_state"] == "running"
    assert claimed["last_progress_at"] is None
    assert claimed["claim_client_id"] == "alpha"

    linked = upsert(client, request_id="link", thread_id="chat-b", title="Ignored", next_step="Ignored").json()
    assert linked["task"]["title"] == "Original title"
    assert linked["next_step"] == "Prepare report"
    assert len(linked["threads"]) == 2
    assert client.get(API, headers=headers(), params={"thread_id": "chat-b"}).json()["tasks"] == [linked]

    assert mutate(client, claimed, "complete", summary="Published", evidence=["output"]).status_code == 409
    assert mutate(client, linked, "complete", summary="Published", evidence=[]).status_code == 422
    assert mutate(client, linked, "complete", summary="Published", evidence=["  "]).status_code == 422
    assert mutate(client, linked, "complete", token="beta", summary="Published", evidence=["output"]).status_code == 409
    assert mutate(client, linked, "complete", thread_id="chat-b", summary="Published", evidence=["output"]).status_code == 409

    done = mutate(client, linked, "complete", summary="Published", evidence=["output"]).json()
    assert done["execution_state"] == "done"
    assert done["task"]["status"] == "completed"
    assert done["task"]["source_type"] == "local"
    assert done["claim_client_id"] is None
    assert done["last_progress_at"] == done["task"]["completed_at"]
    assert done["events"][0]["client_id"] == "alpha"
    assert done["events"][0]["evidence"] == ["output"]
    assert mutate(client, linked, "complete", summary="Published", evidence=["output"]).json() == done
    assert mutate(client, linked, "complete", summary="Different", evidence=["output"]).status_code == 409
    assert mutate(client, done, "claim", request_id="claim-again").status_code == 409
    assert upsert(client).json() == created
    assert db_session.scalar(select(func.count(Task.id))) == 1
    assert db_session.scalar(select(func.count(AgentEvent.id))) == 4
    assert db_session.scalar(select(func.count(AgentOperation.request_id))) == 4


def test_competing_claims_expire_and_reports_release(agent_setup, db_session):
    client = agent_setup
    created = upsert(client).json()
    gate = Barrier(2)

    def contender(token):
        gate.wait(timeout=5)
        return token, mutate(client, created, "claim", token=token, thread_id=f"chat-{token}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(contender, ["alpha", "beta"]), key=lambda result: result[1].status_code)
    winner, success = results[0]
    loser, conflict = results[1]
    assert success.status_code == 200
    assert conflict.status_code == 409
    claimed = success.json()
    assert claimed["claim_client_id"] == winner
    assert claimed["revision"] == created["revision"] + 1
    assert mutate(client, claimed, "claim", token=loser, request_id="active-race").status_code == 409

    wait = mutate(
        client, claimed, "report", token=winner, thread_id=f"chat-{winner}",
        state="in_progress", summary="Inspected the report", next_step="Publish",
    ).json()
    assert wait["lease_expires_at"] >= claimed["lease_expires_at"]
    assert wait["last_progress_at"] is not None

    sidecar = db_session.get(AgentTask, wait["task"]["id"])
    sidecar.lease_expires_at = "2020-01-01T00:00:00+00:00"
    db_session.commit()
    stale = client.get(f"{API}/{sidecar.task_id}", headers=headers()).json()
    assert stale["activity_state"] == "stale"
    assert stale["execution_state"] == "in_progress"
    assert mutate(
        client, stale, "report", token=winner, request_id="expired-report", thread_id=f"chat-{winner}",
        state="in_progress", summary="Late", next_step="Publish",
    ).status_code == 409

    reclaimed = mutate(client, stale, "claim", token=loser, request_id="reclaim").json()
    assert reclaimed["claim_client_id"] == loser
    assert reclaimed["activity_state"] == "running"
    assert mutate(
        client, reclaimed, "report", token=loser,
        state="blocked", summary="Missing file", next_step="Wait",
    ).status_code == 422
    blocked = mutate(
        client, reclaimed, "report", token=loser,
        state="blocked", summary="Missing file", next_step="Wait", blocker="Input unavailable",
        evidence=["Build log"],
    ).json()
    assert blocked["activity_state"] == "idle"
    assert blocked["blocker"] == "Input unavailable"
    assert blocked["lease_expires_at"] is None


def test_authentication_scope_ownership_and_deleted_tasks(agent_setup, db_session):
    client = agent_setup
    item = upsert(client).json()
    task_id = item["task"]["id"]
    assert client.get(API).status_code == 401
    assert client.get(API, headers=headers("bad-token")).status_code == 401
    assert client.get("/api/agent-work", headers=headers()).status_code == 401
    assert client.get(API, headers=headers("other")).json() == {"tasks": []}
    assert client.get(f"{API}/{task_id}", headers=headers("other")).status_code == 404
    assert upsert(client, token="other", task_id=task_id).status_code == 404
    assert upsert(client, token="read").status_code == 403
    assert client.get(API, headers=headers("write")).status_code == 403
    assert upsert(client, token="write").status_code == 200
    assert client.get(API, headers=headers("restricted")).json() == {"tasks": []}
    assert client.get(API, headers=headers("restricted"), params={"project_key": "p"}).status_code == 403
    assert client.get(f"{API}/{task_id}", headers=headers("restricted")).status_code == 404
    assert upsert(client, token="restricted").status_code == 403
    assert upsert(client, token="other").json()["task"]["id"] != task_id

    owner = db_session.get(User, "one")
    session = auth.create_session(db_session, owner)
    client.cookies.set(settings.auth_cookie_name, session.session_token)
    assert client.get(API).status_code == 401
    assert client.get("/api/agent-work").json()["tasks"][0]["task"]["id"] == task_id
    assert client.get("/api/tasks").json()["tasks"][0]["id"] == task_id

    soft_delete_task(db_session, db_session.get(Task, task_id))
    assert client.get("/api/agent-work").json()["tasks"] == []
    assert mutate(client, item, "claim").status_code == 409


def test_cli_issue_revoke_and_credentials_at_rest(agent_setup, db_session, tmp_path):
    owner = db_session.get(User, "one")
    path = tmp_path / "secret"
    args = Namespace(name="cli", token_file=path, access="read-write", project=["p"])
    client_id = issue(db_session, owner, args)
    token = path.read_text().strip()
    assert path.stat().st_mode & 0o777 == 0o600
    stored = db_session.get(AgentClient, client_id)
    assert stored.token_hash == agent_work.hash_token(token)
    assert stored.token_hash != token
    item = upsert(agent_setup, token=token).json()
    leased = mutate(agent_setup, item, "claim", token=token).json()
    assert leased["claim_client_id"] == client_id
    revoke(db_session, owner, client_id)
    assert agent_setup.get(API, headers=headers(token)).status_code == 401
    assert agent_setup.get(f"{API}/{item['task']['id']}", headers=headers()).json()["activity_state"] == "stale"


def test_adopted_trello_work_keeps_done_during_repeated_sync(agent_setup, db_session, monkeypatch):
    configure_trello(monkeypatch)
    trello = FakeTrelloClient()
    assert asyncio.run(run_trello_sync(db_session, trello, user_id="one")).status == "ok"

    def adopt(card_id, work_key):
        local = db_session.scalar(select(Task).where(Task.source_id == card_id))
        return upsert(agent_setup, request_id=work_key, work_key=work_key, task_id=local.id).json()

    adopted = adopt("assigned-pending", "local-complete")
    assert adopted["task"]["source_type"] == "trello"
    assert adopted["task"]["title"] == "Reportes de optimizacion"
    claimed = mutate(agent_setup, adopted, "claim", request_id="claim-local").json()
    done = mutate(agent_setup, claimed, "complete", summary="Built", evidence=["artifact"]).json()
    assert done["remote_status"] == "pending"
    assert done["task"]["trello_state"] == "pending"

    external = adopt("assigned-process", "remote-complete")
    external_claimed = mutate(agent_setup, external, "claim", request_id="claim-remote").json()
    trello.cards["alpha-board"][1]["idList"] = "list-hechas"

    for _ in range(2):
        assert asyncio.run(run_trello_sync(db_session, trello, user_id="one")).status == "ok"
        local_done = agent_setup.get(f"{API}/{done['task']['id']}", headers=headers()).json()
        assert local_done["task"]["status"] == "completed"
        assert local_done["execution_state"] == "done"
        assert local_done["task"]["trello_state"] == "pending"
        assert local_done["remote_status"] == "pending"
        assert local_done["revision"] == done["revision"]
        assert local_done["last_progress_at"] == done["last_progress_at"]
        assert local_done["last_seen_at"] == done["last_seen_at"]
        assert local_done["events"] == done["events"]

        remote_done = agent_setup.get(f"{API}/{external['task']['id']}", headers=headers()).json()
        assert remote_done["task"]["status"] == "completed"
        assert remote_done["execution_state"] == "done"
        assert remote_done["claim_client_id"] is None
        assert remote_done["remote_status"] == "completed"
        assert remote_done["revision"] == external_claimed["revision"] + 1
        assert remote_done["events"] == external_claimed["events"]


def test_bootstrap_owner_eligible_only_for_local_auth_disabled(agent_setup, db_session, monkeypatch):
    owner = db_session.get(User, "one")
    owner.status = "bootstrap_required"
    db_session.commit()
    assert agent_setup.get(API, headers=headers()).status_code == 401
    with pytest.raises(ValueError):
        resolve_owner(db_session, owner.id)

    monkeypatch.setattr(settings, "deployment_mode", "local")
    monkeypatch.setattr(settings, "auth_enabled", False)
    assert resolve_owner(db_session, owner.email).id == owner.id
    assert agent_setup.get(API, headers=headers()).status_code == 200
    assert upsert(agent_setup).status_code == 200

    monkeypatch.setattr(settings, "deployment_mode", "private")
    assert agent_setup.get(API, headers=headers()).status_code == 401
    monkeypatch.setattr(settings, "deployment_mode", "local")
    owner.status = "inactive"
    db_session.commit()
    assert agent_setup.get(API, headers=headers()).status_code == 401


def test_catalog_discovers_owned_tasks_without_expanding_project_scope(agent_setup, db_session):
    legacy = create_task(db_session, TaskCreate(title="Legacy call", scope="Legacy"), user_id="one")
    legacy_id = legacy.id
    create_task(db_session, TaskCreate(title="Foreign call", scope="Legacy"), user_id="two")
    managed = upsert(agent_setup).json()["task"]
    url = "/api/agent/v1/catalog"

    first = agent_setup.get(url, headers=headers(), params={"limit": 1}).json()
    assert [task["id"] for task in first["tasks"]] == [legacy_id]
    assert first["next_offset"] == 1
    second = agent_setup.get(url, headers=headers(), params={"limit": 1, "offset": 1}).json()
    assert [task["id"] for task in second["tasks"]] == [managed["id"]]
    assert second["next_offset"] is None
    filtered = agent_setup.get(url, headers=headers(), params={"q": "LEGACY", "scope": "Legacy"}).json()
    assert [task["id"] for task in filtered["tasks"]] == [legacy_id]
    restricted = agent_setup.get(url, headers=headers("read")).json()
    assert [task["id"] for task in restricted["tasks"]] == [managed["id"]]
    assert upsert(agent_setup, token="write", task_id=legacy_id).status_code == 403
    assert upsert(agent_setup, token="write", task_id=managed["id"]).status_code == 200

    complete_task(db_session, legacy)
    completed = agent_setup.get(url, headers=headers(), params={"status": "completed"}).json()
    assert [task["id"] for task in completed["tasks"]] == [legacy_id]


def test_manual_complete_restore_and_permanent_delete_reconcile_agent_work(agent_setup, db_session):
    initial = upsert(agent_setup).json()
    claimed = mutate(agent_setup, initial, "claim").json()
    task_id = claimed["task"]["id"]
    task = db_session.get(Task, task_id)
    complete_task(db_session, task)
    route = f"{API}/{task_id}"
    done = agent_setup.get(route, headers=headers()).json()
    assert done["execution_state"] == "done"
    assert done["revision"] == claimed["revision"] + 1
    assert done["claim_client_id"] is None
    assert done["last_progress_at"] is None
    assert mutate(agent_setup, claimed, "complete", summary="Stale", evidence=["log"]).status_code == 409

    restore_task(db_session, task)
    reopened = agent_setup.get(route, headers=headers()).json()
    assert reopened["execution_state"] == "ready"
    assert reopened["task"]["status"] == "active"
    assert reopened["revision"] == done["revision"] + 1

    soft_delete_task(db_session, task)
    permanent_delete_task(db_session, task)
    assert db_session.get(AgentTask, task_id) is None
    assert db_session.scalar(select(func.count(AgentEvent.id))) == 0
    operations = list(db_session.scalars(select(AgentOperation)))
    assert {operation.request_id for operation in operations} == {"new", "claim"}
    assert all(operation.task_id is None and operation.response is None for operation in operations)
    assert upsert(agent_setup).status_code == 410
    assert upsert(agent_setup, title="Changed payload after deletion").status_code == 409
    assert db_session.scalar(select(func.count(Task.id))) == 0
    assert upsert(agent_setup, request_id="replacement").json()["task"]["id"] != task_id


def test_edit_is_partial_and_idempotent_against_current_claim(agent_setup):
    client = agent_setup
    created = upsert(client).json()
    assert mutate(client, created, "edit", title="No claim").status_code == 409
    claimed = mutate(client, created, "claim").json()
    for token, status in (("other", 404), ("restricted", 404), ("read", 403), ("beta", 409)):
        assert mutate(client, claimed, "edit", token=token, title="Forbidden").status_code == status
    assert mutate(client, claimed, "edit", thread_id="another-chat", title="Forbidden").status_code == 409
    assert mutate(client, created, "edit", title="Stale revision").status_code == 409
    for changes in ({}, {"title": None}, {"scope": None}, {"execution_state": None},
                    {"priority_label": "urgent"}, {"acceptance_criteria": None}, {"project_key": "q"}):
        assert mutate(client, claimed, "edit", **changes).status_code == 422

    changed = mutate(client, claimed, "edit", title=" Updated title ", priority_label="low").json()
    assert changed["task"]["title"] == "Updated title"
    assert changed["task"]["priority_label"] == "low"
    assert changed["task"]["scope"] == claimed["task"]["scope"]
    assert changed["next_step"] == claimed["next_step"]
    assert changed["acceptance_criteria"] == claimed["acceptance_criteria"]
    assert changed["claim_thread_id"] == claimed["claim_thread_id"]
    assert changed["revision"] == claimed["revision"] + 1
    assert changed["project_key"] == claimed["project_key"]
    assert changed["events"][0]["event_type"] == "edited"
    assert changed["events"][0]["client_id"] == "alpha"
    assert changed["last_progress_at"] == claimed["last_progress_at"]
    assert mutate(client, claimed, "edit", title="Updated title", priority_label="low").json() == changed

    clear = {"execution_state": "backlog", "next_step": None, "priority_label": None, "acceptance_criteria": []}
    edited = mutate(client, changed, "edit", request_id="clear", **clear).json()
    assert edited["execution_state"] == "backlog"
    assert edited["next_step"] is None
    assert edited["task"]["priority_label"] is None
    assert edited["acceptance_criteria"] == []
    assert edited["lease_expires_at"] is None
    assert edited["claim_client_id"] is None
    assert mutate(client, changed, "edit", request_id="clear", **clear).json() == edited
    del clear["next_step"]
    assert mutate(client, changed, "edit", request_id="clear", **clear).status_code == 409


def test_edit_trello_overrides_preserve_identity_and_metadata(agent_setup, db_session, monkeypatch):
    configure_trello(monkeypatch)
    trello = FakeTrelloClient()
    assert asyncio.run(run_trello_sync(db_session, trello, user_id="one")).status == "ok"
    local = db_session.scalar(select(Task).where(Task.source_id == "assigned-pending"))
    metadata = json.loads(local.metadata_json)
    metadata["other_metadata"] = {"unrelated": True}
    local.metadata_json = json.dumps(metadata)
    db_session.commit()
    adopted = upsert(agent_setup, task_id=local.id).json()
    claimed = mutate(agent_setup, adopted, "claim").json()
    edited = mutate(
        agent_setup, claimed, "edit", title="Curated local title", scope="Curated local scope",
        priority_label=None, notes="Curated notes", next_step="New next step",
        acceptance_criteria=["New criterion"], execution_state="ready",
    ).json()
    assert edited["next_step"] == "New next step"
    assert edited["acceptance_criteria"] == ["New criterion"]
    assert edited["claim_client_id"] is None

    remote = trello.cards["alpha-board"][0]
    remote["desc"] = "Updated remote description"
    remote["name"] = "Updated remote title"
    assert asyncio.run(run_trello_sync(db_session, trello, user_id="one")).status == "ok"
    synced = agent_setup.get(f"{API}/{local.id}", headers=headers()).json()
    task = synced["task"]
    assert task["id"] == adopted["task"]["id"]
    for field in ("source_type", "source_id", "source_url", "trello_board_id", "origin_label"):
        assert task[field] == adopted["task"][field]
    assert task["title"] == "Curated local title"
    assert task["scope"] == "Curated local scope"
    assert task["priority_label"] is None
    read_metadata = json.loads(task["metadata_json"])
    assert read_metadata["notes"] == "Curated notes"
    assert read_metadata["other_metadata"] == {"unrelated": True}
    assert read_metadata["manual_detail_overrides"] == ["priority_label", "scope", "title"]
    assert read_metadata["trello"]["description"] == "Updated remote description"
    assert synced["revision"] == edited["revision"]
    assert synced["last_progress_at"] == claimed["last_progress_at"]

    reclaimed = mutate(agent_setup, synced, "claim", request_id="claim-clear").json()
    cleared = mutate(agent_setup, reclaimed, "edit", request_id="clear-notes", notes=None).json()
    cleared_metadata = json.loads(cleared["task"]["metadata_json"])
    assert cleared_metadata == read_metadata | {"notes": ""}


def test_discard_stays_in_trash_without_suppressing_another_owners_trello_card(
    agent_setup, db_session, monkeypatch,
):
    configure_trello(monkeypatch)
    client = agent_setup
    trello = FakeTrelloClient()
    assert asyncio.run(run_trello_sync(db_session, trello, user_id="one")).status == "ok"
    local = db_session.scalar(select(Task).where(Task.source_id == "assigned-pending"))
    adopted = upsert(client, task_id=local.id).json()
    claimed = mutate(client, adopted, "claim").json()
    reason = "Duplicate of canonical work"
    assert mutate(client, adopted, "discard", reason=reason).status_code == 409
    assert mutate(client, claimed, "discard", reason=" ").status_code == 422
    for token, status in (("other", 404), ("restricted", 404), ("read", 403), ("beta", 409)):
        assert mutate(client, claimed, "discard", token=token, reason=reason).status_code == status
    assert mutate(client, claimed, "discard", thread_id="another-chat", reason=reason).status_code == 409

    result = mutate(client, claimed, "discard", reason=reason).json()
    assert result["execution_state"] == "cancelled"
    assert result["task"]["status"] == "deleted"
    assert result["task"]["deleted_at"]
    assert result["task"]["completed_at"] is None
    assert result["task"]["source_id"] == "assigned-pending"
    assert result["claim_client_id"] is None
    assert result["lease_expires_at"] is None
    assert result["revision"] == claimed["revision"] + 1
    assert result["events"][0]["event_type"] == "discarded"
    assert result["events"][0]["summary"] == reason
    assert result["events"][0]["client_id"] == "alpha"
    assert result["events"][0]["thread_id"] == "chat-a"
    assert client.get(f"{API}/{local.id}", headers=headers()).status_code == 404
    assert client.get(API, headers=headers()).json() == {"tasks": []}
    assert client.get("/api/agent/v1/catalog", headers=headers()).json()["tasks"]
    assert all(
        card["id"] != local.id
        for card in client.get("/api/agent/v1/catalog", headers=headers()).json()["tasks"]
    )
    assert mutate(client, claimed, "discard", reason=reason).json() == result
    assert mutate(client, claimed, "discard", reason="Changed reason").status_code == 409

    assert asyncio.run(run_trello_sync(db_session, trello, user_id="one")).tasks_created == 0
    board = next(board for board in board_configs(db_session, user_id="one") if board.board_id == "alpha-board")
    asyncio.run(_sync_board(db_session, trello, board, user_id="two", member_id="member-1"))
    statuses = dict(db_session.execute(
        select(Task.user_id, Task.status).where(Task.source_id == "assigned-pending")
    ).all())
    assert statuses == {"one": "deleted", "two": "active"}

    trello.cards["alpha-board"][0]["idList"] = "list-hechas"
    assert asyncio.run(run_trello_sync(db_session, trello, user_id="one")).tasks_completed == 0
    db_session.refresh(local)
    assert local.status == "deleted"
    assert db_session.get(AgentTask, local.id).execution_state == "cancelled"
    restore_task(db_session, local)
    restored = client.get(f"{API}/{local.id}", headers=headers()).json()
    assert restored["execution_state"] == "ready"
    assert restored["task"]["status"] == "active"


def test_transfer_preserves_card_lease_threads_and_history(agent_setup, db_session, monkeypatch):
    client = agent_setup
    configure_trello(monkeypatch)
    trello = FakeTrelloClient()
    assert asyncio.run(run_trello_sync(db_session, trello, user_id="one")).status == "ok"
    card_id = db_session.scalar(select(Task.id).where(Task.source_id == "assigned-pending"))
    source = {"project_key": "project-alpha", "work_key": "feature"}
    destination = {"source_project_key": "project-alpha", "project_key": "project-beta"}
    created = upsert(client, task_id=card_id, **source).json()
    linked = upsert(client, thread_id="chat-b", request_id="link-transfer", **source).json()
    claimed = mutate(client, linked, "claim").json()
    reported = mutate(
        client, claimed, "report", state="in_progress", summary="Verified", next_step="Review",
        evidence=["Build passed"],
    ).json()

    response = mutate(client, reported, "transfer", **destination)
    assert response.status_code == 200
    moved = response.json()
    assert moved["revision"] == reported["revision"] + 1
    assert moved["project_key"] == "project-beta"
    assert moved["work_key"] == "feature"
    for field in (
        "task", "threads", "acceptance_criteria", "execution_state", "next_step", "claim_client_id",
        "claim_thread_id", "lease_expires_at", "last_progress_at",
    ):
        assert moved[field] == reported[field]
    event = moved["events"][0]
    assert event["event_type"] == "transferred"
    assert event["client_id"] == "alpha"
    assert event["thread_id"] == "chat-a"
    assert event["summary"] == "project-alpha/feature → project-beta/feature"
    assert moved["events"][1:] == reported["events"]
    assert client.get(API, headers=headers(), params={"project_key": "project-alpha"}).json()["tasks"] == []
    assert client.get(API, headers=headers(), params={"project_key": "project-beta"}).json()["tasks"] == [moved]
    assert client.get(f"{API}/{card_id}", headers=headers()).json() == moved
    assert mutate(client, reported, "transfer", **destination).json() == moved
    assert mutate(client, reported, "transfer", work_key="different", **destination).status_code == 409
    assert upsert(client, task_id=card_id, **source).json() == created

    db_session.get(AgentClient, "alpha").project_allowlist = ["project-alpha"]
    db_session.commit()
    assert upsert(client, task_id=card_id, **source).status_code == 403
    assert mutate(client, reported, "transfer", **destination).status_code == 403
    db_session.get(AgentClient, "alpha").project_allowlist = ["project-beta"]
    db_session.commit()
    assert mutate(client, reported, "transfer", **destination).status_code == 403
    assert client.get(f"{API}/{card_id}", headers=headers()).json() == moved


def test_transfer_rejects_conflicts_without_changing_either_task(agent_setup, db_session, monkeypatch):
    client = agent_setup
    source = upsert(client, project_key="project-alpha", scope="Work").json()
    existing = upsert(client, project_key="project-beta", request_id="new-destination", scope="Home").json()
    destination = {"source_project_key": "project-alpha", "project_key": "project-beta"}
    assert mutate(client, source, "transfer", **destination).status_code == 409
    claimed = mutate(client, source, "claim").json()
    assert mutate(client, source, "transfer", **destination).status_code == 409
    assert mutate(client, claimed, "transfer", token="beta", **destination).status_code == 409
    assert mutate(client, claimed, "transfer", thread_id="chat-b", **destination).status_code == 409
    assert mutate(client, claimed, "transfer", token="other", **destination).status_code == 404
    assert mutate(client, claimed, "transfer", **(destination | {"source_project_key": "wrong"})).status_code == 409
    assert mutate(client, claimed, "transfer", **(destination | {"project_key": "project-alpha"})).status_code == 409
    assert mutate(client, claimed, "transfer", **destination).status_code == 409

    for allowlist in (["project-alpha"], ["project-beta"]):
        db_session.get(AgentClient, "alpha").project_allowlist = allowlist
        db_session.commit()
        assert mutate(client, claimed, "transfer", work_key="different", **destination).status_code == 403
    db_session.get(AgentClient, "alpha").project_allowlist = ["project-alpha", "project-beta"]
    db_session.commit()

    with monkeypatch.context() as clock:
        clock.setattr(agent_work, "utc_now", lambda: claimed["lease_expires_at"])
        assert mutate(client, claimed, "transfer", work_key="different", **destination).status_code == 409
    assert client.get(f"{API}/{claimed['task']['id']}", headers=headers()).json() == claimed
    assert client.get(f"{API}/{existing['task']['id']}", headers=headers()).json() == existing

    moved = mutate(client, claimed, "transfer", work_key="different", **destination).json()
    assert moved["task"] == claimed["task"]
    assert moved["project_key"] == "project-beta"
    assert moved["work_key"] == "different"
    assert db_session.scalar(select(func.count(Task.id))) == 2
