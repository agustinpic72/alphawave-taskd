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
| `get` | `get_task` | Read a card, its claim, continuity, provenance, and coherence warnings |
| `history` | `get_task_history` | Read events by revision with cursor pagination |
| `upsert` | `upsert_task` | Create or attach a thread under a stable project and work key |
| `claim` | `claim_task` | Acquire a lease using the current revision |
| `update` | `update_task` | Save card edits, execution state, and a continuity checkpoint together |
| `report` | `report_task` | Write progress, a blocker, or a handoff |
| `complete` | `complete_task` | Record completion against the acceptance criteria with evidence |
| `edit` | `edit_task` | Edit a claimed card; omitted fields stay unchanged |
| `transfer` | `transfer_task` | Move claimed work to another project, preserving the card and lease |
| `discard-task` | `discard_task` | Move a claimed card to local trash with an audit reason |
| `flush` | `flush_outbox` | Replay queued requests in arrival order |
| `discard` | `discard_outbox_request` | Drop a reviewed local entry using its request ID |

Use `catalog --q` to look for existing cards before creating work. Use the returned `next_offset` to page through results. Project-scoped credentials see managed work in their allowed projects. Adoption of an unmanaged card requires a credential with access across the owner's TaskD projects.

Use the canonical `project_key` from repository instructions, an existing linked TaskD record, or explicit user context. The `scope` field labels the card in the TaskD UI. Use a short category such as Work, Home, Personal, or Inbox and put work details in acceptance criteria or task notes.

TaskD assigns a revision to the record. Use the current revision and the claiming thread ID to report or complete. A subsequent chat can link to the same canonical task and may take over only when the API permits a new claim.

Use `update_task` to record a milestone, handoff, or completion with the current revision and claim. It saves any card changes, the execution state, the next action owner, and a complete continuity snapshot in one revision. Include `summary`, `decisions`, `references`, and `open_questions` in the snapshot. Use empty arrays for sections with nothing to carry forward. The separate `summary` describes this event. Use `coherence_note` to explain why the state, next action, owner, and evidence fit together.

Choose `user`, `agent`, `external`, or `none` for `next_action_owner`. Supply `waiting_for` for an external owner. An external wait releases the claim, so use a state other than `in_progress`. Supply a blocker only for blocked work, where it is required. Ready, in-progress, review, and done work require acceptance criteria. Ready, in-progress, and review work also require a next step. For completion, set the owner to `none`, include evidence, and clear the next step with `"next_step": null` if one is set. An `in_progress` update extends the claim. Other update states release it.

Existing `report_task`, `complete_task`, and `edit_task` remain available for intentional compatibility with older connectors or servers. If only the MCP tool is missing, check whether the installed CLI has `update`. Use a legacy mutation only when the server lacks the update route and the intended change can be recorded through that legacy operation. A rejected or unconfirmed update does not trigger a fallback.

```bash
python3 scripts/agents/taskd_cli.py update TASK_ID --expected-revision 7 --thread-id THREAD_ID \
  --request-id REQUEST_ID --state needs_review --next-action-owner user \
  --summary 'Submitted work for review' \
  --coherence-note 'The checks passed and the user owns acceptance review.' \
  --changes-json '{"next_step":"Review the results"}' \
  --continuity-json '{"summary":"Checks passed","decisions":[],"references":[],"open_questions":[]}' \
  --evidence 'Fixture run passed'
python3 scripts/agents/taskd_cli.py history TASK_ID --limit 20
```

The current checkpoint includes the revision, time, and thread that recorded it. Coherence warnings flag mismatches in current work, such as a missing next step, acceptance criteria, or continuity. A checkpoint's provenance shows when it was saved, even if later edits advanced the task's current revision. When a later change makes the checkpoint stale, review those intervening events before using it as a handoff. History is newest first. Pass the returned `next_before_revision` to `--before-revision` or `before_revision` to retrieve older events. A null cursor means the page is final.

`edit_task` accepts a `changes` object containing title, scope, priority_label, notes, next_step, acceptance_criteria, or execution_state (`ready`/`backlog`). Explicit null clears notes, next_step, or priority; `[]` clears criteria. Setting execution_state releases the claim. Local title, scope and priority edits survive Trello synchronization while preserving the original card/board IDs. Use backlog for deferred work; a stored idea does not authorize execution.

`transfer_task` moves an existing managed card from `source_project_key` to the destination `project_key`. It requires the current revision, an active claim held by the calling credential and thread, and write access to both projects. Omit `work_key` to keep the current key. An occupied destination pair causes a conflict. The transfer records an event and keeps the card ID, scope, source, history, linked threads, and active lease. The HTTP operation is `POST /api/agent/v1/tasks/{task_id}/transfer` with these fields plus `expected_revision`, `thread_id`, and `request_id`. On replay, the credential still needs access to both projects and the card's current project.

`discard_task` requires a reason, records `cancelled`, and retains the card in local trash. It does not archive or delete anything in Trello. The retained per-user row prevents synchronization from recreating it; restoring it through TaskD returns it to ready. Do not confuse this operation with discarding an outbox request.

## Recover interrupted tracking

Mutations receive a UUID when the caller omits `request_id`. A verified response confirms the change. When a transport failure or an unverifiable success response leaves the outcome uncertain, the connector attempts to save the mutation for replay. A `queued` error with the request ID and `outcome: queued` confirms a safe local save and uses CLI exit status 2. If the save fails, an `outbox` error returns the original request ID and `outcome: unconfirmed` with CLI exit status 1. In that case, keep the original payload, check the current task, and use the same request ID and payload if you retry. Each queued payload is stored with its original ID, revision, thread, and evidence in a mode-0600 file under `$XDG_STATE_HOME/alphawave-taskd/outbox` or `~/.local/state/alphawave-taskd/outbox`. Set `ALPHAWAVE_AGENT_OUTBOX_DIR` to override the directory. Queues are scoped to the origin and token, so use the same credential and origin for replay.

Run `flush` explicitly when connectivity returns. It removes each request after a verified response. It returns prior confirmations plus the first error if stopped, and keeps that entry and everything after it. HTTP errors and local permission denials do not add new entries. Permission denials, validation errors, and conflicts report `outcome: failed`. HTTP 5xx responses report `outcome: unconfirmed`. If replay stops on a conflict, read the task and compare its current revision, claim, and state. When an entry is obsolete, discard it by request ID after review. Submit any newly authorized mutation with fresh state and a new request ID. An idempotent replay confirms the original operation and may return an earlier revision, so reread before any further mutation.

## Global evaluation and project identity

On installations opting into global tracking, add this requirement to `$CODEX_HOME/AGENTS.md` (or `~/.codex/AGENTS.md`) while preserving unrelated instructions:

> Read the alphawave-taskd skill at the start of every chat. For each new user request, evaluate whether to link existing work, create meaningful work, continue the current task, or create no record. Track substantive implementation, investigation, actionable planning and handoffs. Casual questions normally require no record or API call. Search before creating, preserve stable project identity, and respect claims and authorization.

This is agent guidance, not a server-enforced proof that every response consulted TaskD. Some existing chats may have a different MCP tool inventory. If the TaskD tools are absent, use the CLI to continue with the same tasks, claims, revisions, and queued requests. No extra inference call or database record is needed for an ordinary no-tracking decision.

Repository `AGENTS.md` files should additionally supply a stable project key. For example:

> For substantial implementation, multi-step investigation, and work that needs a handoff, use the `alphawave-taskd` skill and project key `alphawave-taskd` when a current thread ID is available. Link to the existing canonical work when possible, claim before starting tracked work, and report meaningful milestones and evidence. Continue authorized work during a tracker outage and disclose any unconfirmed TaskD updates.

For bounded mechanical triage, copy `scripts/agents/codex/taskd-triage.toml` to `~/.codex/agents/taskd-triage.toml`. This custom agent selects Sol with low reasoning without changing the primary chat. Prefer Luna only when the active runtime actually supports it. A model in a local cache is not proof of account access: the local CLI account rejected both Luna and Sol on 2026-12-02, while this desktop session successfully executed Sol subagents. Do not retry rejected CLI models on every update. MCP and the Python CLI perform tracking operations without an LLM.

Run the connector tests with `python3 -m unittest discover -s scripts/agents/tests`. Running the same command with the SDK environment's Python also exercises MCP over stdio.

## Planning with agent work

Today and Now use agent execution state as well as task priority. Ready work and pending reviews can be suggested to the user; review cards show the recorded next step. Work with an active claim is shown separately as delegated work. Blocked work and expired in-progress claims appear in the waiting section, where stale work needs a status check before being resumed. Backlog tasks remain available in TODO and do not become immediate recommendations because of an old due date.

The same eligibility policy applies to alternatives and priority-order proposals. Reordering preserves excluded tasks at the end and keeps their relative order. Existing tasks without agent tracking retain their planning behavior. These planning reads do not change claims, execution states, or external integrations.
