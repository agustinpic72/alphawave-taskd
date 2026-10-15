import asyncio
import json

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.core.db import get_db
from app.main import app
from app.models.confirmations import PendingConfirmation
from app.models.tasks import Task
from app.services import auth, integrations, telegram_processor, trello_actions, trello_sync
from app.services.telegram_parser import parse_command
from test_trello_confirmation_boundary_m20g import _configure, _local_task, _set_board


class AssignedCardClient:
    def __init__(self):
        self.cards = []
        self.creations = []
        self.fail_reads = False

    async def get_lists(self, board_id):
        return [{"id": "list-pending", "name": "TAREAS"}]

    async def create_card(self, list_id, title, description=None, due_at=None, *, member_id):
        self.creations.append(member_id)
        card = {
            "id": f"created-{len(self.creations)}", "name": title, "idList": list_id,
            "idMembers": [member_id], "shortUrl": "https://trello.test/c/created",
            "desc": description or "", "due": due_at, "labels": [], "closed": False,
        }
        self.cards.append(card)
        return card

    async def get_cards(self, board_id):
        if self.fail_reads:
            raise RuntimeError("sync temporarily unavailable")
        return self.cards

    async def get_checklists(self, card_id):
        return []

    async def get_comment_actions(self, card_id):
        return []


@pytest.mark.parametrize("entry", ["propose", "create-now", "local-task"])
def test_api_creations_assign_link_immediately_and_survive_repeated_sync(db_session, monkeypatch, entry):
    user_id = _configure(db_session, monkeypatch, write_enabled=True)
    remote = AssignedCardClient()
    remote.fail_reads = True  # Creation must be visible even if a full sync is unavailable.
    monkeypatch.setattr(trello_actions, "TrelloApiClient", lambda *args: remote)
    task = _local_task(db_session, user_id=user_id) if entry == "local-task" else None
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        client = TestClient(app)
        path = f"/api/tasks/{task.id}/create-trello-card" if task else f"/api/trello/cards/{entry}"
        proposal = client.post(path, json={"target_state": "pending"} if task else {"board_alias": "ALPHA", "title": "New card"})
        assert proposal.status_code == 200, proposal.text
        pending = proposal.json()
        assert "Asignada a tu miembro de Trello (member)" in pending["summary"]
        assert json.loads(pending["payload_json"])["member_id"] == "member"
        assert remote.creations == []
        result = client.post(f"/api/confirmations/{pending['id']}/confirm")
        assert result.status_code == 200, result.text
        visible = client.get("/api/tasks").json()["tasks"]
        assert len(visible) == 1
        linked = visible[0]
        assert linked["source_type"] == "trello"
        assert linked["source_id"] == "created-1"
        assert linked["trello_board_id"] == "alpha-board"
        if task:
            assert linked["id"] == task.id
        # Replaying the confirmation must not create a second remote card.
        assert client.post(f"/api/confirmations/{pending['id']}/confirm").status_code == 404
    finally:
        app.dependency_overrides.clear()
    assert remote.creations == ["member"]
    remote.fail_reads = False
    # A historical unassigned card must remain excluded and untouched.
    remote.cards.append({**remote.cards[0], "id": "historical-unassigned", "idMembers": []})
    for _ in range(2):
        result = asyncio.run(trello_sync.run_trello_sync(db_session, remote, user_id=user_id))
        assert result.status == "ok"
    tasks = db_session.scalars(select(Task)).all()
    assert len(tasks) == 1
    assert tasks[0].id == linked["id"]
    assert remote.cards[-1]["idMembers"] == []


@pytest.mark.parametrize("entry", ["propose", "create-now", "local-task"])
def test_missing_member_rejects_proposal_before_any_creation(db_session, monkeypatch, entry):
    user_id = _configure(db_session, monkeypatch, write_enabled=True)
    task = _local_task(db_session, user_id=user_id)
    monkeypatch.setattr(settings, "trello_member_id", "  ")
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        client = TestClient(app)
        path = f"/api/tasks/{task.id}/create-trello-card" if entry == "local-task" else f"/api/trello/cards/{entry}"
        response = client.post(path, json={"target_state": "pending"} if entry == "local-task" else {"board_alias": "ALPHA", "title": "No create"})
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 400
    assert "miembro de Trello" in response.json()["detail"]
    assert db_session.scalars(select(PendingConfirmation)).all() == []
    assert task.source_type == "local"


@pytest.mark.parametrize("changed_member", ["", "another-member"])
@pytest.mark.parametrize("local_task", [False, True])
def test_identity_is_revalidated_before_confirming(db_session, monkeypatch, changed_member, local_task):
    user_id = _configure(db_session, monkeypatch, write_enabled=True)
    proposal = trello_actions.propose_create_card_for_task(db_session, _local_task(db_session, user_id=user_id)) if local_task else trello_actions.propose_create_card(db_session, board_alias="ALPHA", title="New", user_id=user_id)
    monkeypatch.setattr(settings, "trello_member_id", changed_member)
    remote = AssignedCardClient()
    with pytest.raises(ValueError, match="miembro"):
        asyncio.run(trello_actions.execute_confirmation(db_session, proposal, remote))
    assert remote.creations == []


def test_telegram_creation_uses_linked_users_identity_not_instance_owner(db_session, monkeypatch):
    owner_id = _configure(db_session, monkeypatch, write_enabled=True)
    auth.create_owner(db_session, email="owner@example.test", password="Test-only-password123!", allow_existing=True)
    monkeypatch.setattr(settings, "alphawave_secret_encryption_key", Fernet.generate_key().decode())
    other = auth.create_owner(db_session, email="other@example.test", password="Test-only-password123!", allow_existing=True)
    integrations.store_trello_credentials(db_session, user_id=other.id, api_key="fake-key", token="fake-token", member_id="other-member")
    _set_board(db_session, other.id)
    integrations.link_telegram_chat(db_session, user_id=other.id, chat_id="test-chat")

    class Messenger:
        messages = []
        async def send_message(self, chat_id, text):
            self.messages.append(text)
            return {"message_id": 1}

    messenger = Messenger()
    asyncio.run(telegram_processor._execute_command(db_session, "test-chat", parse_command("crear card en ALPHA: Desde Telegram"), messenger))
    proposal = db_session.scalar(select(PendingConfirmation))
    assert proposal.user_id == other.id != owner_id
    assert json.loads(proposal.payload_json)["member_id"] == "other-member"
    assert any("other-member" in message for message in messenger.messages)
    remote = AssignedCardClient()
    asyncio.run(trello_actions.execute_confirmation(db_session, proposal, remote))
    assert remote.creations == ["other-member"]
    assert db_session.scalar(select(Task)).user_id == other.id
    for _ in range(2):
        assert asyncio.run(trello_sync.run_trello_sync(db_session, remote, user_id=other.id)).status == "ok"
    assert len(db_session.scalars(select(Task)).all()) == 1


def test_non_owner_cannot_inherit_instance_member_id(db_session, monkeypatch):
    _configure(db_session, monkeypatch, write_enabled=True)
    auth.create_owner(db_session, email="owner@example.test", password="Test-only-password123!", allow_existing=True)
    monkeypatch.setattr(settings, "alphawave_secret_encryption_key", Fernet.generate_key().decode())
    other = auth.create_owner(db_session, email="unconfigured@example.test", password="Test-only-password123!", allow_existing=True)
    integrations.store_trello_credentials(db_session, user_id=other.id, api_key="fake", token="fake")
    credentials = integrations.get_trello_credentials_for_user(db_session, other.id)
    assert credentials.member_id == ""
    assert credentials.ready is False
    with pytest.raises(ValueError, match="miembro de Trello"):
        trello_actions.propose_create_card(db_session, board_alias="ALPHA", title="No create", user_id=other.id)


def test_old_confirmation_without_assignment_requires_new_proposal(db_session, monkeypatch):
    user_id = _configure(db_session, monkeypatch, write_enabled=True)
    proposal = trello_actions.propose_create_card(db_session, board_alias="ALPHA", title="Old proposal", user_id=user_id)
    payload = json.loads(proposal.payload_json)
    del payload["member_id"]
    proposal.payload_json = json.dumps(payload)
    db_session.commit()
    remote = AssignedCardClient()
    with pytest.raises(ValueError, match="nueva confirmación"):
        asyncio.run(trello_actions.execute_confirmation(db_session, proposal, remote))
    assert remote.creations == []


def test_per_user_member_override_works_with_instance_credentials(db_session, monkeypatch):
    user_id = _configure(db_session, monkeypatch, write_enabled=True)
    row = integrations.get_user_integration(db_session, user_id, integrations.PROVIDER_TRELLO)
    config = json.loads(row.config_json)
    config["member_id"] = "  configured-member  "
    integrations.set_trello_config_for_user(db_session, user_id, config)
    monkeypatch.setattr(settings, "trello_member_id", "")
    credentials = integrations.get_trello_credentials_for_user(db_session, user_id)
    assert credentials.ready
    assert credentials.member_id == "configured-member"
    proposal = trello_actions.propose_create_card(db_session, board_alias="ALPHA", title="Assigned", user_id=user_id)
    assert json.loads(proposal.payload_json)["member_id"] == "configured-member"
