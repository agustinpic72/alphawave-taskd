"""Manage agent credentials for an explicitly selected user."""

import argparse
import os
import secrets
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.db import SessionLocal, init_db
from app.models.agent import AgentClient, AgentTask
from app.models.auth import User
from app.services.agent_work import eligible_agent_user, hash_token, lock_writes, utc_now


def resolve_owner(db: Session, identifier: str) -> User:
    candidates = select(User).where(eligible_agent_user()).execution_options(populate_existing=True)
    owner = db.scalar(candidates.where(User.id == identifier))
    if owner is None:
        owner = db.scalar(candidates.where(User.email == identifier.strip().lower()))
    if owner is None:
        raise ValueError("An eligible user ID or email is required.")
    return owner


def issue(db: Session, owner: User, args: argparse.Namespace) -> str:
    lock_writes(db, owner.id)
    owner = resolve_owner(db, owner.id)
    token = f"taskd_agent_{secrets.token_urlsafe(32)}"
    client_id = str(uuid4())
    db.add(
        AgentClient(
            id=client_id,
            user_id=owner.id,
            name=args.name,
            token_hash=hash_token(token),
            can_read=args.access in ("read", "read-write"),
            can_write=args.access in ("write", "read-write"),
            project_allowlist=sorted(set(args.project)) if args.project else None,
            created_at=utc_now(),
        )
    )
    db.flush()

    token_file = args.token_file
    file_descriptor = os.open(token_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(token + "\n")
        db.commit()
    except BaseException:
        token_file.unlink(missing_ok=True)
        raise
    return client_id


def revoke(db: Session, owner: User, client_id: str) -> None:
    lock_writes(db, owner.id)
    client = db.get(AgentClient, client_id)
    if client is None or client.user_id != owner.id:
        raise ValueError("Agent client was not found for this user.")
    if client.revoked_at is None:
        now = utc_now()
        client.revoked_at = now
        db.execute(
            update(AgentTask)
            .where(AgentTask.claim_client_id == client_id, AgentTask.lease_expires_at > now)
            .values(lease_expires_at=now)
        )
    db.commit()


def cli_label(value: str) -> str:
    value = value.strip()
    if not value or len(value) > 200 or not value.isprintable():
        raise argparse.ArgumentTypeError("Provide 1 to 200 printable characters.")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True, help="User ID or email.")
    commands = parser.add_subparsers(dest="command", required=True)
    issue_parser = commands.add_parser("issue")
    issue_parser.add_argument("--name", required=True, type=cli_label)
    issue_parser.add_argument("--token-file", required=True, type=Path, help="New file for the bearer secret.")
    issue_parser.add_argument("--access", choices=("read", "write", "read-write"), default="read-write")
    issue_parser.add_argument("--project", action="append", type=cli_label, help="Allowed project key. Repeat to add more.")
    revoke_parser = commands.add_parser("revoke")
    revoke_parser.add_argument("client_id")
    commands.add_parser("list")
    args = parser.parse_args()

    try:
        init_db()
        with SessionLocal() as db:
            owner = resolve_owner(db, args.owner)
            if args.command == "issue":
                print(issue(db, owner, args))
            elif args.command == "revoke":
                revoke(db, owner, args.client_id)
            else:
                clients = db.scalars(
                    select(AgentClient).where(AgentClient.user_id == owner.id).order_by(AgentClient.created_at)
                )
                for client in clients:
                    status = "revoked" if client.revoked_at else "active"
                    access = "/".join(verb for verb, allowed in (("read", client.can_read), ("write", client.can_write)) if allowed)
                    projects = ", ".join(client.project_allowlist) if client.project_allowlist is not None else "all projects"
                    print(f"{client.id}\t{client.name}\t{status}\t{access}\t{projects}")
    except (ValueError, OSError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
