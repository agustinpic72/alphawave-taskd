#!/usr/bin/env python3
"""Command-line access to the TaskD agent API."""

import argparse
import json
import sys

from taskd_client import TaskDClient, TaskDError


STATES = ("backlog", "ready", "in_progress", "blocked", "needs_review", "done", "cancelled")
REPORT_STATES = ("in_progress", "blocked", "needs_review", "ready")
UPDATE_STATES = ("backlog", "ready", "in_progress", "blocked", "needs_review", "done")
NEXT_ACTION_OWNERS = ("user", "agent", "external", "none")
SCOPE_HELP = (
    "Short TaskD UI category such as Work, Home, or Inbox (1–200 characters). "
    "Put work details in acceptance criteria or task notes."
)


def scope_category(value):
    category = value.strip()
    if not 1 <= len(category) <= 200:
        raise argparse.ArgumentTypeError(SCOPE_HELP)
    return category


def json_object(value):
    try:
        result = json.loads(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Expected a valid JSON object.") from None
    if not isinstance(result, dict):
        raise argparse.ArgumentTypeError("Expected a JSON object.")
    return result


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="operation", required=True)

    listing = commands.add_parser("list", help="List canonical agent tasks")
    listing.add_argument("--project-key")
    listing.add_argument("--thread-id")
    listing.add_argument("--state", choices=STATES)

    catalog = commands.add_parser("catalog", help="Find existing TaskD cards before adopting or creating work")
    catalog.add_argument("--status", choices=("active", "completed"), default="active")
    catalog.add_argument("--q")
    catalog.add_argument("--scope")
    catalog.add_argument("--limit", type=int, default=100)
    catalog.add_argument("--offset", type=int, default=0)

    get = commands.add_parser("get", help="Read a task by its TaskD ID")
    get.add_argument("task_id")

    history = commands.add_parser("history", help="Read task events by revision")
    history.add_argument("task_id")
    history.add_argument("--before-revision", type=int)
    history.add_argument("--limit", type=int, default=50)

    update = commands.add_parser("update", help="Atomically update a claimed task and save its continuity")
    update.add_argument("--state", choices=UPDATE_STATES, required=True)
    update.add_argument("--coherence-note", required=True, help="Why the state, next action, owner, and evidence fit")
    update.add_argument("--continuity-json", dest="continuity", type=json_object, required=True,
                        help="JSON object with summary, decisions, references, and open_questions")
    update.add_argument("--next-action-owner", choices=NEXT_ACTION_OWNERS, required=True)
    update.add_argument("--changes-json", dest="changes", type=json_object, help="JSON object of card edits")
    update.add_argument("--waiting-for")
    update.add_argument("--blocker")

    upsert = commands.add_parser("upsert", help="Create or attach a thread to canonical work")
    upsert.add_argument("--project-key", required=True)
    upsert.add_argument("--work-key", required=True)
    upsert.add_argument("--title", required=True)
    upsert.add_argument("--scope", type=scope_category, default="Inbox", help=SCOPE_HELP)
    upsert.add_argument("--task-id")
    upsert.add_argument("--acceptance-criterion", action="append", dest="acceptance_criteria", default=[])
    upsert.add_argument("--next-step")
    upsert.add_argument("--thread-title")

    claim = commands.add_parser("claim", help="Claim a task lease")
    claim.add_argument("--lease-seconds", type=int, default=900)

    report = commands.add_parser("report", help="Record a meaningful milestone or handoff")
    report.add_argument("--state", choices=REPORT_STATES, required=True)
    report.add_argument("--next-step", required=True)
    report.add_argument("--blocker")

    complete = commands.add_parser("complete", help="Complete a task with evidence")

    edit = commands.add_parser("edit", help="Edit a claimed card using its current revision")
    edit.add_argument("--title", default=argparse.SUPPRESS)
    edit.add_argument("--scope", type=scope_category, default=argparse.SUPPRESS, help=SCOPE_HELP)
    edit.add_argument("--execution-state", choices=("ready", "backlog"), default=argparse.SUPPRESS)
    for field in ("notes", "next-step", "priority-label"):
        value = edit.add_mutually_exclusive_group()
        options = {"choices": ("high", "medium_high", "medium", "low")} if field == "priority-label" else {}
        value.add_argument(f"--{field}", default=argparse.SUPPRESS, **options)
        value.add_argument(
            f"--clear-{field}", dest=field.replace("-", "_"), action="store_const",
            const=None, default=argparse.SUPPRESS,
        )
    criteria = edit.add_mutually_exclusive_group()
    criteria.add_argument(
        "--acceptance-criterion", action="append", dest="acceptance_criteria", default=argparse.SUPPRESS,
    )
    criteria.add_argument(
        "--clear-acceptance-criteria", dest="acceptance_criteria", action="store_const",
        const=[], default=argparse.SUPPRESS,
    )

    transfer = commands.add_parser("transfer", help="Move claimed work to a different project")
    transfer.add_argument("--source-project-key", required=True)
    transfer.add_argument("--project-key", required=True, help="Destination project key")
    transfer.add_argument("--work-key", help="Destination work key (defaults to the current work key)")

    discard_task = commands.add_parser("discard-task", help="Move a claimed card to TaskD trash")
    discard_task.add_argument("--reason", required=True)

    for command in (upsert, claim, report, complete, edit, transfer, discard_task, update):
        command.add_argument("--thread-id", required=True)
        command.add_argument("--request-id")

    for command in (claim, report, complete, edit, transfer, discard_task, update):
        command.add_argument("task_id")
        command.add_argument("--expected-revision", type=int, required=True)

    for command in (report, complete, update):
        command.add_argument("--summary", required=True)
        command.add_argument("--evidence", action="append", default=[], required=command is complete)

    commands.add_parser("flush", help="Replay queued requests in order")
    discard = commands.add_parser("discard", help="Remove a reviewed request from the local queue")
    discard.add_argument("request_id")
    return cli


def main():
    args = vars(parser().parse_args())
    operation = args.pop("operation")
    try:
        client = TaskDClient()
        if operation in {"claim", "complete", "report", "upsert", "edit", "transfer", "update"}:
            result = client.mutate(operation, **args)
        elif operation == "discard-task":
            result = client.mutate("discard", **args)
        elif operation == "list":
            result = client.list_tasks(**args)
        elif operation == "catalog":
            result = client.search_existing_tasks(**args)
        elif operation == "get":
            result = client.get_task(**args)
        elif operation == "history":
            result = client.get_task_history(**args)
        elif operation == "discard":
            result = client.discard(**args)
        else:
            result = client.flush()
    except TaskDError as exc:
        print(json.dumps({"error": exc.as_dict()}, ensure_ascii=False), file=sys.stderr)
        return 2 if exc.code == "queued" else 1

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1 if operation == "flush" and "stopped" in result else 0


if __name__ == "__main__":
    sys.exit(main())
