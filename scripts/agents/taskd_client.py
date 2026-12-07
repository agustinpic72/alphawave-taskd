"""Client and durable retry queue for the TaskD agent API."""

import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import stat
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4


class TaskDError(Exception):
    code = "taskd_error"
    status = None
    request_id = None

    def as_dict(self):
        return {
            key: value
            for key, value in {
                "code": self.code,
                "message": str(self),
                "status": self.status,
                "request_id": self.request_id,
                "outcome": getattr(self, "outcome", None),
            }.items()
            if value is not None
        }


class ConfigurationError(TaskDError):
    code = "configuration"


class NetworkAccessError(TaskDError):
    code = "network_access_denied"
    outcome = "failed"


class NetworkError(TaskDError):
    code = "network"


class ProtocolError(TaskDError):
    code = "invalid_response"


class OutboxError(TaskDError):
    code = "outbox"


class UnqueuedMutationError(OutboxError):
    outcome = "unconfirmed"

    def __init__(self, request_id, failure):
        self.request_id = request_id
        super().__init__(
            "TaskD did not confirm the change, and the original request was not safely queued. "
            f"{failure} Reconcile the task before retrying with the same request ID and payload."
        )


class QueuedError(TaskDError):
    code = "queued"
    outcome = "queued"

    def __init__(self, request_id):
        self.request_id = request_id
        super().__init__("TaskD did not confirm the change. The original request is queued for explicit replay.")


class APIError(TaskDError):
    def __init__(self, status):
        self.status = status
        self.outcome = "unconfirmed" if status >= 500 else "failed"
        self.code, message = {
            401: ("unauthorized", "TaskD rejected the agent token."),
            403: ("forbidden", "The agent token cannot access this operation."),
            404: ("not_found", "TaskD could not find the requested task or agent API route."),
            409: ("conflict", "TaskD rejected the revision, claim, or request ID. Read the current task before deciding what to do."),
            422: ("validation", "TaskD rejected the request fields. Check the operation arguments."),
        }.get(status, (None, None))
        if self.code is None:
            if 300 <= status < 400:
                self.code, message = "redirect", "TaskD redirected the request. Configure the final API origin."
            else:
                self.code, message = "http_error", f"TaskD returned HTTP {status}."
        super().__init__(message)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def load_token():
    token = os.environ.get("ALPHAWAVE_AGENT_TOKEN")
    if token is None:
        token_path = Path(os.environ.get(
            "ALPHAWAVE_AGENT_TOKEN_FILE", "~/.config/alphawave-taskd/agent-token"
        )).expanduser()
        try:
            fd = os.open(token_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, encoding="utf-8") as file:
                info = os.fstat(file.fileno())
                if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                        or info.st_uid != os.getuid()):
                    raise ConfigurationError("The TaskD token file must be a regular file owned by you with mode 0600.")
                token = file.read(4097).strip()
        except (OSError, UnicodeError) as exc:
            raise ConfigurationError("Cannot read the TaskD token file. Check ALPHAWAVE_AGENT_TOKEN_FILE.") from exc
    if not token or len(token) > 4096 or not all(33 <= ord(char) <= 126 for char in token):
        raise ConfigurationError("The TaskD agent token is empty or invalid.")
    return token


class Outbox:
    """Atomic FIFO writes protected against concurrent CLI and MCP processes."""

    def __init__(self, root, scope):
        self.root = root
        self.path = root / f"{scope}.json"
        self.lock_path = root / f"{scope}.lock"

    def update(self, action):
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = self.root.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise OutboxError("The outbox directory must be owned by you and writable only by you.")
            fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "r+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    queue_fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(queue_fd, encoding="utf-8") as file:
                        info = os.fstat(file.fileno())
                        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                                or info.st_uid != os.getuid()):
                            raise OutboxError("The outbox queue must be a regular file owned by you with mode 0600.")
                        pending = json.load(file)
                except FileNotFoundError:
                    pending = []
                if not isinstance(pending, list):
                    raise ValueError("invalid queue")
                return action(pending)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise OutboxError("Cannot read or write the TaskD outbox. Check its local path and contents.") from exc

    def save(self, pending):
        fd, temp_path = tempfile.mkstemp(dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(pending, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, self.path)
            dir_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            Path(temp_path).unlink(missing_ok=True)

    def append(self, path, body):
        entry = {"path": path, "body": body}

        def append_pending(pending):
            for queued in pending:
                if queued["body"]["request_id"] == body["request_id"]:
                    if queued != entry:
                        raise OutboxError("This request ID already identifies a different queued mutation.")
                    return
            pending.append(entry)
            self.save(pending)

        self.update(append_pending)

    def discard(self, request_id):
        def discard_pending(pending):
            replacement = [entry for entry in pending if entry["body"]["request_id"] != request_id]
            if len(replacement) == len(pending):
                raise OutboxError("No matching request in the TaskD outbox.")
            self.save(replacement)
            return {"discarded": request_id}

        return self.update(discard_pending)

    def flush(self, send):
        def flush_pending(pending):
            sent = []
            while pending:
                entry = pending[0]
                request_id = entry["body"]["request_id"]
                try:
                    item = send(entry["path"], entry["body"])
                except TaskDError as exc:
                    exc.request_id = request_id
                    return {
                        "flushed": sent,
                        "remaining": len(pending),
                        "stopped": exc.as_dict(),
                    }
                self.save(pending[1:])
                pending.pop(0)
                sent.append({"request_id": request_id, "item": item})
            return {"flushed": sent, "remaining": 0}

        return self.update(flush_pending)


def task_path(task_id):
    if not task_id or task_id in {".", ".."}:
        raise ConfigurationError("A valid TaskD task ID is required.")
    return f"/tasks/{quote(task_id, safe='')}"


def verify_item(item, task_id=None):
    task = item.get("task")
    if (
        not isinstance(task, dict)
        or not isinstance(task.get("id"), str)
        or not task["id"]
        or (task_id is not None and task["id"] != task_id)
        or type(item.get("revision")) is not int
        or item["revision"] < 1
        or not isinstance(item.get("execution_state"), str)
    ):
        raise ProtocolError("TaskD did not return a valid result for the requested task.")


def checkpoint_value(value):
    """Match the server's normalization of validated checkpoint strings."""
    if isinstance(value, list):
        return [entry.strip() for entry in value]
    return value.strip() if isinstance(value, str) else value


def verify_update(item, body):
    continuity = {key: checkpoint_value(value) for key, value in body["continuity"].items()}
    if (
        item["revision"] != body["expected_revision"] + 1
        or item.get("continuity") != continuity
        or item.get("continuity_revision") != item["revision"]
        or item.get("continuity_thread_id") != body["thread_id"].strip()
        or item.get("next_action_owner") != body["next_action_owner"]
        or item.get("waiting_for") != checkpoint_value(body.get("waiting_for"))
        or item.get("blocker") != checkpoint_value(body.get("blocker"))
    ):
        raise ProtocolError("TaskD did not confirm the requested continuity checkpoint.")

    task = item["task"]
    changes = body.get("changes") or {}
    for key, value in changes.items():
        if key == "notes":
            try:
                metadata = json.loads(task.get("metadata_json") or "{}")
            except (TypeError, ValueError):
                metadata = None
            if not isinstance(metadata, dict) or metadata.get("notes") != (value or ""):
                raise ProtocolError("TaskD did not confirm the requested card notes.")
            continue
        fields = item if key in {"next_step", "acceptance_criteria"} else task
        if key not in fields or fields[key] != checkpoint_value(value):
            raise ProtocolError("TaskD did not confirm the requested card changes.")


class TaskDClient:
    def __init__(self):
        raw_url = os.environ.get("ALPHAWAVE_AGENT_BASE_URL", "http://127.0.0.1:8711")
        try:
            origin = urlsplit(raw_url)
            valid_port = origin.port is None or origin.port > 0
        except ValueError as exc:
            raise ConfigurationError("ALPHAWAVE_AGENT_BASE_URL must be an HTTP(S) origin.") from exc
        if (
            not origin.hostname or not valid_port or origin.username is not None
            or origin.path not in ("", "/") or origin.query or origin.fragment
            or (
                origin.scheme != "https"
                and not (origin.scheme == "http" and origin.hostname in {"localhost", "127.0.0.1", "::1"})
            )
        ):
            raise ConfigurationError("ALPHAWAVE_AGENT_BASE_URL must be a loopback HTTP or HTTPS origin.")
        self.origin = f"{origin.scheme}://{origin.netloc}"
        self.token = load_token()
        state = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser()
        outbox_path = Path(os.environ.get(
            "ALPHAWAVE_AGENT_OUTBOX_DIR", str(state / "alphawave-taskd" / "outbox")
        )).expanduser()
        scope = hashlib.sha256(f"{self.origin}\0{self.token}".encode()).hexdigest()
        self.outbox = Outbox(outbox_path, scope)
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.token}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.origin + "/api/agent/v1" + path, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=5) as response:
                raw = response.read()
        except HTTPError as exc:
            exc.close()
            raise APIError(exc.code) from None
        except (URLError, OSError, http.client.HTTPException) as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(reason, PermissionError):
                raise NetworkAccessError("Local permissions denied access to the TaskD API.") from None
            raise NetworkError("Cannot reach TaskD or read the complete response. Check whether its API is available.") from exc
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise ProtocolError("TaskD returned an unreadable JSON response.") from exc
        if not isinstance(result, dict):
            raise ProtocolError("TaskD returned an unexpected response.")
        return result

    def list_tasks(self, project_key=None, thread_id=None, state=None):
        filters = {"project_key": project_key, "thread_id": thread_id, "state": state}
        query = urlencode({key: value for key, value in filters.items() if value is not None})
        result = self.request("/tasks" + ("?" + query if query else ""))
        if not isinstance(result.get("tasks"), list):
            raise ProtocolError("TaskD did not return a list of tasks.")
        for item in result["tasks"]:
            if not isinstance(item, dict):
                raise ProtocolError("TaskD returned an invalid task in the list.")
            verify_item(item)
        return result

    def search_existing_tasks(self, status="active", q=None, scope=None, limit=100, offset=0):
        filters = {"status": status, "q": q, "scope": scope, "limit": limit, "offset": offset}
        query = urlencode({key: value for key, value in filters.items() if value is not None})
        result = self.request("/catalog?" + query)
        tasks = result.get("tasks")
        next_offset = result.get("next_offset")
        if (
            not isinstance(tasks, list)
            or any(not isinstance(task, dict) or not isinstance(task.get("id"), str) for task in tasks)
            or "next_offset" not in result
            or (next_offset is not None and (type(next_offset) is not int or next_offset <= offset))
        ):
            raise ProtocolError("TaskD did not return a valid task catalog page.")
        return result

    def get_task(self, task_id):
        result = self.request(task_path(task_id))
        verify_item(result, task_id)
        return result

    def get_task_history(self, task_id, before_revision=None, limit=50):
        filters = {"before_revision": before_revision, "limit": limit}
        query = urlencode({key: value for key, value in filters.items() if value is not None})
        result = self.request(f"{task_path(task_id)}/history?{query}")
        events = result.get("events")
        cursor = result.get("next_before_revision")
        if (
            not isinstance(events, list)
            or any(
                not isinstance(event, dict)
                or type(event.get("revision")) is not int
                or event["revision"] < 1
                for event in events
            )
            or "next_before_revision" not in result
            or (cursor is not None and (type(cursor) is not int or cursor < 1))
        ):
            raise ProtocolError("TaskD did not return a valid task history page.")
        revisions = [event["revision"] for event in events]
        if (
            len(revisions) > limit
            or (revisions and before_revision is not None and revisions[0] >= before_revision)
            or any(newer <= older for newer, older in zip(revisions, revisions[1:]))
            or (cursor is not None and (not revisions or cursor != revisions[-1]))
        ):
            raise ProtocolError("TaskD returned out-of-order task history or an invalid cursor.")
        return result

    def send_mutation(self, path, body):
        operation = path.rsplit("/", 1)[-1]
        if not path.startswith("/tasks/") or operation not in {
            "upsert", "claim", "report", "complete", "edit", "transfer", "discard", "update",
        }:
            raise OutboxError("Invalid TaskD mutation in the outbox.")
        result = self.request(path, body)
        verify_item(result)
        if path == "/tasks/upsert":
            if body.get("task_id") is not None:
                verify_item(result, body["task_id"].strip())
            if any(result.get(key) != body[key].strip() for key in ("project_key", "work_key")):
                raise ProtocolError("TaskD returned a result for a different canonical task.")
            threads = result.get("threads")
            if not isinstance(threads, list) or not any(
                isinstance(ref, dict) and ref.get("thread_id") == body["thread_id"].strip()
                for ref in threads
            ):
                raise ProtocolError("TaskD did not confirm the linked thread.")
        else:
            if task_path(result["task"]["id"]) != path.rsplit("/", 1)[0]:
                raise ProtocolError("TaskD returned a result for a different task.")
            if result["revision"] <= body["expected_revision"]:
                raise ProtocolError("TaskD returned a revision that does not confirm the change.")
            expected_state = {
                "claim": "in_progress", "report": body.get("state"), "complete": "done",
                "edit": body.get("execution_state", "in_progress"), "transfer": "in_progress",
                "discard": "cancelled", "update": body.get("state"),
            }[operation]
            if result["execution_state"] != expected_state:
                raise ProtocolError("TaskD returned a state that does not confirm the change.")
            if expected_state == "in_progress" and operation in {"claim", "edit", "transfer", "update"}:
                if result.get("claim_thread_id") != body["thread_id"].strip():
                    raise ProtocolError("TaskD returned a claim for a different thread.")
            if operation in {"edit", "discard", "update"} and expected_state != "in_progress":
                if any(result.get(key) is not None for key in ("claim_client_id", "claim_thread_id", "lease_expires_at")):
                    raise ProtocolError("TaskD did not confirm that the claim was released.")
            if operation == "transfer" and any(
                result.get(key) != body[key].strip()
                for key in ("project_key", "work_key") if key in body
            ):
                raise ProtocolError("TaskD returned a result for a different destination.")
            if operation == "update":
                verify_update(result, body)
            if operation == "discard" and result["task"].get("status") != "deleted":
                raise ProtocolError("TaskD did not confirm that the card was moved to trash.")
        return result

    def mutate(self, operation, *, task_id=None, request_id=None, **fields):
        request_id = request_id if request_id is not None else str(uuid4())
        body = fields if operation == "edit" else {key: value for key, value in fields.items() if value is not None}
        if operation == "update":
            body["waiting_for"] = fields.get("waiting_for")
            body.setdefault("evidence", [])
        body["request_id"] = request_id
        if operation == "upsert" and task_id is not None:
            body["task_id"] = task_id
        try:
            path = "/tasks/upsert" if operation == "upsert" else f"{task_path(task_id)}/{operation}"
            return self.send_mutation(path, body)
        except (NetworkError, ProtocolError):
            try:
                self.outbox.append(path, body)
            except OutboxError as exc:
                raise UnqueuedMutationError(request_id, exc) from None
            raise QueuedError(request_id) from None
        except TaskDError as exc:
            exc.request_id = request_id
            raise

    def flush(self):
        return self.outbox.flush(self.send_mutation)

    def discard(self, request_id):
        return self.outbox.discard(request_id)
