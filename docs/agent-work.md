# Codex and AlphaWave TaskD

The TaskD agent API runs on the existing service at `http://127.0.0.1:8711/api/agent/v1`. The connector starts as a stdio subprocess of Codex and uses the same API as the CLI.

## Setup

Provision an agent credential with access to the intended projects. In the deployed backend environment, run `python -m app.agent_admin --help` for the owner-scoped credential commands. The `issue` command writes the token to the specified new file and prints only the agent client ID. Save its bearer token in a regular file owned by the operator at `~/.config/alphawave-taskd/agent-token` with mode `0600`. Set `ALPHAWAVE_AGENT_TOKEN_FILE` for a different file or inject `ALPHAWAVE_AGENT_TOKEN` through the process environment. The environment value takes precedence. Keep the token out of command arguments, configuration checked into the repository, and chat messages.

Run these commands from a stable checkout so Codex can launch the server when working elsewhere.

```bash
agent_runtime="$HOME/.local/share/alphawave-taskd/venv"
python3 -m venv "$agent_runtime"
"$agent_runtime/bin/python" -m pip install -r scripts/agents/requirements-mcp.txt
codex mcp add alphawave_taskd -- \
  "$agent_runtime/bin/python" "$PWD/scripts/agents/taskd_mcp.py"
```

Install the repository's `skills/alphawave-taskd` under `$CODEX_HOME/skills` or `~/.codex/skills`. The connector uses the [official Python MCP SDK](https://github.com/modelcontextprotocol/python-sdk/releases/tag/v2.3.0). The CLI only needs Python 3 and its standard library.

Set `ALPHAWAVE_AGENT_BASE_URL` in the connector or CLI environment when TaskD runs at a different origin. Include the scheme and port as needed. Plain HTTP is supported on loopback. HTTPS is supported at other trusted origins. Redirects return an error so the bearer token stays with the configured origin.

## CLI and tools

Run `python3 scripts/agents/taskd_cli.py <command> --help` for each command's arguments. For example, list the project's cards.

```bash
python3 scripts/agents/taskd_cli.py list --project-key alphawave-taskd
```

| CLI command | MCP tool | Purpose |
| --- | --- | --- |
| `list` | `list_tasks` | Filter by project, thread, or execution state |
| `catalog` | `search_existing_tasks` | Search existing cards before creating or adopting work |
| `get` | `get_task` | Read a card by its actual TaskD ID |
| `upsert` | `upsert_task` | Create or attach a thread under a stable project and work key |
| `claim` | `claim_task` | Acquire a lease using the current revision |
| `report` | `report_task` | Write progress, a blocker, or a handoff |
| `complete` | `complete_task` | Record completion against the acceptance criteria with evidence |
| `flush` | `flush_outbox` | Replay queued requests in arrival order |
| `discard` | `discard_outbox_request` | Drop a reviewed local entry using its request ID |

Use `catalog --q` to look for existing cards before creating work. Use the returned `next_offset` to page through results. Project-scoped credentials see managed work in their allowed projects. Adoption of an unmanaged card requires a credential with access across the owner's TaskD projects.

TaskD assigns a revision to the record. Use the current revision and the claiming thread ID to report or complete. A subsequent chat can link to the same canonical task and may take over only when the API permits a new claim.

## Recover interrupted tracking

Mutations receive a UUID when the caller omits `request_id`. If a transport failure prevents confirmation, the connector returns a `queued` error with the request ID. The CLI uses exit status 2 in this case. Each queued payload is stored with its original ID, revision, thread, and evidence in a mode-0600 file under `$XDG_STATE_HOME/alphawave-taskd/outbox` or `~/.local/state/alphawave-taskd/outbox`. Set `ALPHAWAVE_AGENT_OUTBOX_DIR` to override the directory. Queues are scoped to the origin and token, so use the same credential and origin for replay.

Run `flush` explicitly when connectivity returns. It removes each request after a verified response. It returns prior confirmations plus the first error if stopped, and keeps that entry and everything after it. HTTP errors, including 409, never add new entries. If replay stops on a conflict, read the task and compare its current revision, claim, and state. When an entry is obsolete, discard it by request ID after review. Submit any newly authorized mutation with fresh state and a new request ID. An idempotent replay confirms the original operation and may return an earlier revision, so reread before any further mutation.

## Repository opt-in

Add the following to the repository's `AGENTS.md` where project tracking is wanted. Replace the sample key with the repository's stable key.

> For substantial implementation, multi-step investigation, and work that needs a handoff, use the `alphawave-taskd` skill and project key `alphawave-taskd` when a current thread ID is available. Link to the existing canonical work when possible, claim before starting tracked work, and report meaningful milestones and evidence. Continue authorized work during a tracker outage and disclose any unconfirmed TaskD updates.

Run the connector tests with `python3 -m unittest discover -s scripts/agents/tests`. Running the same command with the SDK environment's Python also exercises MCP over stdio.
