import asyncio
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from urllib.error import URLError
from unittest.mock import patch
from uuid import UUID


AGENT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT_DIR))

from taskd_client import (
    APIError, ConfigurationError, NetworkAccessError, ProtocolError,
    QueuedError, TaskDClient, UnqueuedMutationError,
)


PREFIX = "/api/agent/v1"
TOKEN = "fixture-agent-token"
CHECKPOINT = {
    "summary": "Signed off on the implementation",
    "decisions": ["Use the existing agent claim"],
    "references": ["Fixture review"],
    "open_questions": [],
}
UPDATE = {
    "task_id": "task-1", "expected_revision": 2, "thread_id": "thread-1",
    "request_id": "continuity-request", "state": "needs_review",
    "summary": "Submitted work for review",
    "coherence_note": "The user owns review and has the fixture results.",
    "continuity": CHECKPOINT, "next_action_owner": "user", "waiting_for": None,
    "changes": {"notes": None, "next_step": " Review fixture results ", "title": " Updated work ",
                "acceptance_criteria": [" Review passes "]},
    "evidence": ["Fixture passed"],
}


def item(revision=1, state="ready", **fields):
    return {
        "task": {"id": "task-1", "title": "Work", "status": "active"},
        "revision": revision,
        "execution_state": state,
        "project_key": "project a",
        "work_key": "feature",
        "threads": [{"thread_id": "thread-1", "title": None}],
        **fields,
    }


def updated_item(revision=3):
    return item(
        revision, "needs_review", continuity=CHECKPOINT, continuity_revision=revision,
        continuity_thread_id="thread-1", next_action_owner="user", waiting_for=None,
        next_step="Review fixture results", acceptance_criteria=["Review passes"],
        task={"id": "task-1", "title": "Updated work", "status": "active", "metadata_json": '{"notes":""}'},
    )


class AgentFixture(BaseHTTPRequestHandler):
    def handle_request(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append((self.command, self.path, self.headers.get("Authorization"), raw))
        if not self.server.responses:
            self.send_error(500)
            return
        response = self.server.responses.popleft()
        if response is None:
            self.close_connection = True
            return
        status, payload, *headers = response
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if headers:
            for key, value in headers[0].items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    do_GET = handle_request
    do_POST = handle_request

    def log_message(self, fmt, *args):
        pass


class ConnectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), AgentFixture)
        self.server.calls = []
        self.server.responses = deque()
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.env = {
            "ALPHAWAVE_AGENT_BASE_URL": f"http://127.0.0.1:{self.server.server_port}",
            "ALPHAWAVE_AGENT_TOKEN": TOKEN,
            "ALPHAWAVE_AGENT_OUTBOX_DIR": str(Path(self.temp) / "outbox"),
        }
        self.enterContext(patch.dict(os.environ, self.env))
        self.client = TaskDClient()

    def queue_report(self, summary="tested"):
        self.server.responses.append(None)
        with self.assertRaises(QueuedError) as attempt:
            self.client.mutate(
                "report", task_id="task-1", expected_revision=2, thread_id="thread-1",
                state="in_progress", summary=summary, next_step="review", evidence=["verified result"],
            )
        return attempt.exception.request_id

    def test_list_query_and_bearer_only(self):
        self.server.responses.append((200, {"tasks": [item()]}))
        result = self.client.list_tasks(project_key="project a", thread_id="thread/1", state="ready")
        self.assertEqual(result["tasks"][0]["task"]["id"], "task-1")
        self.assertEqual(self.server.calls, [
            ("GET", PREFIX + "/tasks?project_key=project+a&thread_id=thread%2F1&state=ready",
             "Bearer " + TOKEN, b""),
        ])

    def test_catalog_looks_up_existing_card_with_paging(self):
        card = {"id": "legacy-card", "title": "Previously imported work"}
        self.server.responses.append((200, {"tasks": [card], "next_offset": 21}))
        result = self.client.search_existing_tasks(
            status="completed", q="imported work", scope="Inbox", limit=1, offset=20,
        )
        self.assertEqual(result, {"tasks": [card], "next_offset": 21})
        self.assertEqual(self.server.calls[0][1], (
            PREFIX + "/catalog?status=completed&q=imported+work&scope=Inbox&limit=1&offset=20"
        ))

    def test_token_file_owner_mode_is_required(self):
        token_path = Path(self.temp) / "token"
        token_path.write_text("file-token\n", encoding="utf-8")
        with patch.dict(os.environ, {"ALPHAWAVE_AGENT_TOKEN_FILE": str(token_path)}):
            del os.environ["ALPHAWAVE_AGENT_TOKEN"]
            token_path.chmod(0o644)
            with self.assertRaises(ConfigurationError):
                TaskDClient()
            token_path.chmod(0o600)
            self.server.responses.append((200, item()))
            TaskDClient().get_task("task-1")
            self.assertEqual(self.server.calls[-1][2], "Bearer file-token")

    def test_cli_upsert_claim_and_complete_use_returned_task_and_revision(self):
        self.server.responses.extend([
            (200, item()),
            (200, item(2, "in_progress", claim_thread_id="thread-1")),
            (200, item(3, "done")),
        ])

        def run(*args):
            process = subprocess.run(
                [sys.executable, str(AGENT_DIR / "taskd_cli.py"), *args],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            return json.loads(process.stdout)

        upserted = run(
            "upsert", "--project-key", "project a", "--work-key", "feature",
            "--title", "Work", "--thread-id", "thread-1", "--task-id", "task-1",
            "--acceptance-criterion", "Review passes", "--next-step", "Implement",
        )
        task_id = upserted["task"]["id"]
        claim = run(
            "claim", task_id, "--expected-revision", str(upserted["revision"]),
            "--thread-id", "thread-1",
        )
        complete = run(
            "complete", task_id, "--expected-revision", str(claim["revision"]),
            "--thread-id", "thread-1", "--summary", "Implemented",
            "--evidence", "tests: passed", "--evidence", "review: approved",
        )
        self.assertEqual(complete["execution_state"], "done")
        upsert_path, claim_path, complete_path = [call[1] for call in self.server.calls]
        self.assertEqual(upsert_path, PREFIX + "/tasks/upsert")
        self.assertEqual(claim_path, PREFIX + "/tasks/task-1/claim")
        self.assertEqual(complete_path, PREFIX + "/tasks/task-1/complete")
        payloads = [json.loads(call[3]) for call in self.server.calls]
        self.assertEqual(payloads[0]["task_id"], "task-1")
        self.assertEqual(payloads[0]["acceptance_criteria"], ["Review passes"])
        self.assertEqual(payloads[2]["expected_revision"], 2)
        self.assertEqual(payloads[2]["evidence"], ["tests: passed", "review: approved"])
        self.assertEqual(len({payload["request_id"] for payload in payloads}), 3)

    def test_cli_upsert_validates_scope_before_contacting_the_api(self):
        command = [
            sys.executable, str(AGENT_DIR / "taskd_cli.py"),
            "upsert", "--project-key", "project a", "--work-key", "feature",
            "--title", "Work", "--thread-id", "thread-1", "--scope",
        ]
        for scope in (" " * 3, "a" * 201):
            with self.subTest(scope=scope):
                rejected = subprocess.run(
                    [*command, scope], capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(rejected.returncode, 2)
                self.assertIn("Short TaskD UI category", rejected.stderr)
                self.assertEqual(self.server.calls, [])

        self.server.responses.append((200, item()))
        accepted = subprocess.run(
            [*command, " Work "], capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(json.loads(self.server.calls[0][3])["scope"], "Work")

    def test_cli_edit_distinguishes_omission_from_null_and_discards_task(self):
        self.server.responses.extend([
            (200, item(3, "backlog")),
            (200, item(5, "cancelled", task={"id": "task-1", "status": "deleted"})),
        ])
        for args in (
            (
                "edit", "task-1", "--expected-revision", "2", "--thread-id", "thread-1",
                "--title", "Curated", "--clear-notes", "--clear-priority-label",
                "--clear-acceptance-criteria", "--execution-state", "backlog",
            ),
            (
                "discard-task", "task-1", "--expected-revision", "4", "--thread-id", "thread-1",
                "--reason", "Duplicate",
            ),
        ):
            process = subprocess.run(
                [sys.executable, str(AGENT_DIR / "taskd_cli.py"), *args],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(process.returncode, 0, process.stderr)

        edit, discard = self.server.calls
        self.assertEqual(edit[1], PREFIX + "/tasks/task-1/edit")
        changes = json.loads(edit[3])
        self.assertEqual(changes["title"], "Curated")
        self.assertIsNone(changes["notes"])
        self.assertIsNone(changes["priority_label"])
        self.assertNotIn("next_step", changes)
        self.assertEqual(changes["acceptance_criteria"], [])
        self.assertEqual(discard[1], PREFIX + "/tasks/task-1/discard")
        self.assertEqual(json.loads(discard[3])["reason"], "Duplicate")

    def test_cli_transfer_replays_original_request_and_verifies_destination(self):
        command = [
            sys.executable, str(AGENT_DIR / "taskd_cli.py"),
            "transfer", "task-1", "--expected-revision", "2", "--thread-id", "thread-1",
            "--request-id", "move-request", "--source-project-key", "project-alpha",
            "--project-key", "project-beta", "--work-key", "new-feature",
        ]
        self.server.responses.append(None)
        uncertain = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(uncertain.returncode, 2, uncertain.stderr)
        self.assertEqual(json.loads(uncertain.stderr)["error"]["request_id"], "move-request")
        original = self.server.calls[-1]
        self.assertEqual(original[1], PREFIX + "/tasks/task-1/transfer")
        self.assertEqual(json.loads(original[3]), {
            "expected_revision": 2, "thread_id": "thread-1", "request_id": "move-request",
            "source_project_key": "project-alpha", "project_key": "project-beta", "work_key": "new-feature",
        })

        confirmed = item(3, "in_progress", claim_thread_id="thread-1", project_key="project-beta", work_key="new-feature")
        self.server.responses.extend([(200, {**confirmed, "work_key": "wrong"}), (200, confirmed)])
        stopped = self.client.flush()
        self.assertEqual(stopped["remaining"], 1)
        self.assertEqual(stopped["stopped"]["code"], ProtocolError.code)
        replay = self.client.flush()
        self.assertEqual(replay["remaining"], 0)
        self.assertEqual(replay["flushed"][0]["request_id"], "move-request")
        self.assertEqual(self.server.calls[-2:], [original, original])

    def test_queue_replays_discard_and_requires_deleted_result(self):
        self.server.responses.append(None)
        with self.assertRaises(QueuedError):
            self.client.mutate(
                "discard", task_id="task-1", expected_revision=2, thread_id="thread-1",
                reason="Obsolete", request_id="discard-request",
            )
        self.server.responses.append((200, item(3, "cancelled")))
        unconfirmed = self.client.flush()
        self.assertEqual(unconfirmed["remaining"], 1)
        self.assertEqual(unconfirmed["stopped"]["code"], "invalid_response")
        self.server.responses.append((200, item(3, "cancelled", task={"id": "task-1", "status": "deleted"})))
        self.assertEqual(self.client.flush()["remaining"], 0)
        self.assertEqual(self.server.calls[0], self.server.calls[1])
        self.assertEqual(self.server.calls[0], self.server.calls[2])

    def test_cli_update_replays_original_json_and_reads_history(self):
        command = [
            sys.executable, str(AGENT_DIR / "taskd_cli.py"), "update", "task-1",
            "--expected-revision", "2", "--thread-id", "thread-1", "--request-id", UPDATE["request_id"],
            "--state", UPDATE["state"], "--summary", UPDATE["summary"],
            "--coherence-note", UPDATE["coherence_note"], "--next-action-owner", UPDATE["next_action_owner"],
            "--continuity-json", json.dumps(CHECKPOINT), "--changes-json", json.dumps(UPDATE["changes"]),
            "--evidence", UPDATE["evidence"][0],
        ]
        self.server.responses.extend([None, (200, updated_item())])
        queued = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(queued.returncode, 2, queued.stderr)
        error = json.loads(queued.stderr)["error"]
        self.assertEqual((error["code"], error["request_id"]), ("queued", UPDATE["request_id"]))
        original = self.server.calls[-1]
        self.assertEqual(original[1], PREFIX + "/tasks/task-1/update")
        self.assertEqual(json.loads(original[3]), {key: value for key, value in UPDATE.items() if key != "task_id"})
        self.assertEqual(self.client.flush()["flushed"][0]["item"], updated_item())
        self.assertEqual(self.server.calls[-1], original)

        history = {"events": [{"revision": 3, "coherence_note": UPDATE["coherence_note"]}],
                   "next_before_revision": 3}
        self.server.responses.append((200, history))
        read = subprocess.run(
            [sys.executable, str(AGENT_DIR / "taskd_cli.py"), "history", "task-1",
             "--before-revision", "4", "--limit", "1"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertEqual(json.loads(read.stdout), history)
        self.assertEqual(self.server.calls[-1][1], PREFIX + "/tasks/task-1/history?before_revision=4&limit=1")

    def test_mutation_with_unverified_success_is_queued_until_confirmed(self):
        missing_changes = {**updated_item(), "next_step": "The previous next step"}
        stale_continuity = {**updated_item(), "continuity": {**CHECKPOINT, "summary": "Old summary"}}
        self.server.responses.extend([(200, missing_changes), (200, stale_continuity), (200, updated_item())])
        with self.assertRaises(QueuedError) as attempt:
            self.client.mutate("update", **UPDATE)
        self.assertEqual(attempt.exception.request_id, UPDATE["request_id"])
        self.assertEqual(self.client.flush()["remaining"], 1)
        self.assertEqual(self.client.flush()["remaining"], 0)
        self.assertEqual(self.server.calls, [self.server.calls[0]] * 3)

    def test_transport_failure_with_unwriteable_queue_preserves_original_id(self):
        self.client.outbox.root.write_text("This path is a file, not a directory.", encoding="utf-8")
        self.server.responses.append(None)
        with self.assertRaises(UnqueuedMutationError) as attempt:
            self.client.mutate("update", **UPDATE)
        self.assertEqual(attempt.exception.request_id, UPDATE["request_id"])
        self.assertEqual(attempt.exception.as_dict()["outcome"], "unconfirmed")
        self.assertIn("was not safely queued", str(attempt.exception))
        self.assertNotIn(TOKEN, str(attempt.exception))
        self.assertEqual(len(self.server.calls), 1)

    def test_local_network_permission_denial_does_not_queue(self):
        with patch.object(self.client.opener, "open", side_effect=URLError(PermissionError("denied"))) as send:
            with self.assertRaises(NetworkAccessError) as attempt:
                self.client.mutate("update", **UPDATE)
        self.assertEqual(attempt.exception.request_id, UPDATE["request_id"])
        self.assertEqual(attempt.exception.as_dict()["outcome"], "failed")
        send.assert_called_once()
        self.assertFalse(self.client.outbox.root.exists())

    def test_update_denials_are_never_queued(self):
        for status in (401, 403, 409, 422):
            self.server.responses.append((status, {"detail": TOKEN}))
            with self.assertRaises(APIError) as attempt:
                self.client.mutate("update", **UPDATE)
            self.assertEqual(attempt.exception.request_id, UPDATE["request_id"])
            self.assertEqual(attempt.exception.status, status)
            self.assertEqual(attempt.exception.as_dict()["outcome"], "failed")
            self.assertNotIn(TOKEN, str(attempt.exception))
            self.assertFalse(self.client.outbox.root.exists())
        self.assertEqual(len(self.server.calls), 4)

    def test_history_rejects_nonadvancing_cursor(self):
        self.server.responses.append((200, {"events": [{"revision": 4}], "next_before_revision": 4}))
        with self.assertRaises(ProtocolError):
            self.client.get_task_history("task-1", before_revision=4)
        self.assertFalse(self.client.outbox.root.exists())

    def test_direct_conflict_has_type_and_never_queues_or_retries(self):
        self.server.responses.append((409, {"detail": "fixture secret " + TOKEN}))
        with self.assertRaises(APIError) as attempt:
            self.client.mutate(
                "claim", task_id="task-1", expected_revision=1,
                thread_id="thread-1", request_id="confirmed-conflict",
            )
        self.assertEqual(attempt.exception.code, "conflict")
        self.assertEqual(attempt.exception.status, 409)
        self.assertEqual(attempt.exception.request_id, "confirmed-conflict")
        self.assertNotIn(TOKEN, str(attempt.exception))
        self.assertEqual(self.client.flush(), {"flushed": [], "remaining": 0})
        self.assertEqual(len(self.server.calls), 1)

    def test_never_follows_redirects_or_forwards_credentials(self):
        for status in (302, 307, 308):
            with self.subTest(status=status):
                self.server.responses.append(
                    (status, {}, {"Location": self.env["ALPHAWAVE_AGENT_BASE_URL"] + "/do-not-request"})
                )
                with self.assertRaises(APIError) as attempt:
                    self.client.get_task("task-1")
                self.assertEqual(attempt.exception.code, "redirect")
        self.assertEqual([call[1] for call in self.server.calls], [PREFIX + "/tasks/task-1"] * 3)

    def test_queue_replays_identical_body_from_new_process(self):
        request_id = self.queue_report()
        self.assertEqual(str(UUID(request_id)), request_id)
        path, data = self.server.calls[-1][1], self.server.calls[-1][3]
        self.assertEqual(json.loads(data)["request_id"], request_id)
        self.assertEqual(self.client.outbox.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(TOKEN, self.client.outbox.path.read_text())
        self.server.responses.append((200, item(3, "in_progress")))
        completed = subprocess.run(
            [sys.executable, str(AGENT_DIR / "taskd_cli.py"), "flush"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["flushed"][0]["request_id"], request_id)
        self.assertEqual(self.server.calls[-1][1], path)
        self.assertEqual(self.server.calls[-1][3], data)
        self.assertEqual(self.client.flush()["remaining"], 0)

    def test_replay_preserves_conflict_and_later_entries_in_fifo(self):
        first_id = self.queue_report("first")
        second_id = self.queue_report("second")
        self.server.responses.extend([(409, {}), (200, item(3, "in_progress"))])
        result = self.client.flush()
        self.assertEqual(result["flushed"], [])
        self.assertEqual(result["stopped"]["request_id"], first_id)
        self.assertEqual(result["stopped"]["code"], "conflict")
        self.assertEqual(result["remaining"], 2)
        self.assertEqual(len(self.server.calls), 3)
        self.assertEqual(self.client.discard(first_id), {"discarded": first_id})
        result = self.client.flush()
        self.assertEqual(result["flushed"][0]["request_id"], second_id)
        self.assertEqual(result["remaining"], 0)

    def test_replay_does_not_remove_unverified_success(self):
        request_id = self.queue_report()
        self.server.responses.append((200, item(3, "done")))
        result = self.client.flush()
        self.assertEqual(result["remaining"], 1)
        self.assertEqual(result["stopped"]["request_id"], request_id)
        self.assertEqual(result["stopped"]["code"], ProtocolError.code)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK not installed")
    def test_stdio_protocol_lists_tools_and_preserves_structured_results(self):
        from mcp import Client, StdioServerParameters

        self.server.responses.extend([
            (200, item()),
            (200, {"tasks": [item()]}),
            (200, item(2, "in_progress", claim_thread_id="thread-1")),
            (409, {}),
            None,
            (200, item(3, "ready")),
            (200, item(4, "in_progress", claim_thread_id="thread-1", project_key="project-beta")),
            (200, item(5, "cancelled", task={"id": "task-1", "status": "deleted"})),
            (200, updated_item(3)),
            (200, {"events": [{"revision": 3, "coherence_note": UPDATE["coherence_note"]}],
                   "next_before_revision": None}),
        ])

        async def interact():
            parameters = StdioServerParameters(
                command=sys.executable, args=[str(AGENT_DIR / "taskd_mcp.py")], env=self.env,
            )
            async with Client(parameters, read_timeout_seconds=8, mode="legacy") as client:
                tools = await client.list_tools()
                available = {tool.name for tool in tools.tools}
                self.assertEqual(available, {
                    "list_tasks", "search_existing_tasks", "get_task", "upsert_task", "claim_task", "report_task",
                    "complete_task", "edit_task", "transfer_task", "discard_task", "flush_outbox",
                    "discard_outbox_request", "update_task", "get_task_history",
                })
                upsert_tool = next(tool for tool in tools.tools if tool.name == "upsert_task")
                scope_field = upsert_tool.input_schema["properties"]["scope"]
                self.assertEqual(scope_field["minLength"], 1)
                self.assertEqual(scope_field["maxLength"], 200)
                self.assertIn("Short TaskD UI category", scope_field["description"])
                upsert_args = {
                    "project_key": "project a", "work_key": "feature",
                    "title": "Work", "thread_id": "thread-1",
                }
                for scope in (" " * 3, "a" * 201):
                    rejected = await client.call_tool("upsert_task", {**upsert_args, "scope": scope})
                    self.assertTrue(rejected.is_error)
                    self.assertEqual(self.server.calls, [])

                upserted = await client.call_tool("upsert_task", {**upsert_args, "scope": " Work "})
                self.assertFalse(upserted.is_error)
                self.assertEqual(upserted.structured_content["task"]["id"], "task-1")
                self.assertEqual(json.loads(self.server.calls[-1][3])["scope"], "Work")

                edit_tool = next(tool for tool in tools.tools if tool.name == "edit_task")
                self.assertIn("changes", edit_tool.input_schema["required"])
                edit_fields = edit_tool.input_schema["$defs"]["TaskEdits"]["properties"]
                self.assertIn({"type": "null"}, edit_fields["notes"]["anyOf"])
                listed = await client.call_tool("list_tasks", {"project_key": "project a"})
                self.assertFalse(listed.is_error)
                self.assertEqual(listed.structured_content["tasks"][0]["revision"], 1)
                args = {"task_id": "task-1", "expected_revision": 1, "thread_id": "thread-1"}
                claimed = await client.call_tool("claim_task", args)
                self.assertFalse(claimed.is_error)
                self.assertEqual(claimed.structured_content["claim_thread_id"], "thread-1")
                claimed = await client.call_tool("claim_task", args)
                self.assertTrue(claimed.is_error)
                self.assertEqual(claimed.structured_content["error"]["code"], "conflict")
                uncertain = await client.call_tool("claim_task", args)
                self.assertTrue(uncertain.is_error)
                error = uncertain.structured_content["error"]
                self.assertEqual(error["code"], "queued")
                self.assertEqual(json.loads(self.server.calls[-1][3])["request_id"], error["request_id"])

                edited = await client.call_tool("edit_task", {
                    **args, "expected_revision": 2, "request_id": "edit-mcp",
                    "changes": {"notes": None, "execution_state": "ready"},
                })
                self.assertFalse(edited.is_error)
                self.assertEqual(edited.structured_content["execution_state"], "ready")
                body = json.loads(self.server.calls[-1][3])
                self.assertIn("notes", body)
                self.assertIsNone(body["notes"])
                self.assertNotIn("next_step", body)

                moved = await client.call_tool("transfer_task", {
                    **args, "expected_revision": 3, "request_id": "transfer-mcp",
                    "source_project_key": "project-alpha", "project_key": "project-beta",
                })
                self.assertFalse(moved.is_error)
                self.assertEqual(moved.structured_content["project_key"], "project-beta")
                body = json.loads(self.server.calls[-1][3])
                self.assertEqual(body["source_project_key"], "project-alpha")
                self.assertNotIn("work_key", body)

                discarded = await client.call_tool("discard_task", {
                    **args, "expected_revision": 4, "request_id": "discard-mcp", "reason": "Obsolete",
                })
                self.assertFalse(discarded.is_error)
                self.assertEqual(discarded.structured_content["execution_state"], "cancelled")
                self.assertEqual(json.loads(self.server.calls[-1][3])["reason"], "Obsolete")

                update_tool = next(tool for tool in tools.tools if tool.name == "update_task")
                schema = update_tool.input_schema
                self.assertIn("coherence_note", schema["required"])
                self.assertEqual(set(schema["$defs"]["Continuity"]["required"]), set(CHECKPOINT))
                self.assertNotIn("execution_state", schema["$defs"]["CardChanges"]["properties"])
                rejected = await client.call_tool(
                    "update_task", {**UPDATE, "continuity": {"summary": "No arrays"}},
                )
                self.assertTrue(rejected.is_error)
                self.assertEqual(self.server.calls[-1][1], PREFIX + "/tasks/task-1/discard")
                updated = await client.call_tool("update_task", UPDATE)
                self.assertFalse(updated.is_error)
                self.assertEqual(updated.structured_content, updated_item())
                body = json.loads(self.server.calls[-1][3])
                self.assertNotIn("task_id", body)
                self.assertEqual(body["changes"], UPDATE["changes"])

                history = await client.call_tool("get_task_history", {"task_id": "task-1"})
                self.assertFalse(history.is_error)
                self.assertEqual(history.structured_content["events"][0]["revision"], 3)

        asyncio.run(interact())
