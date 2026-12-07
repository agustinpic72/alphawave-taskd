# AlphaWave TaskD development

Use the stable TaskD project key `alphawave-taskd` for substantive implementation, multi-step investigation, and work that needs a handoff. Follow the `alphawave-taskd` skill when the tracker is available. Search existing work before creating a record, link the current chat, claim the task before execution, and report meaningful results with evidence. A tracker outage must not block already authorized work; preserve uncertain reports for replay with their original request IDs.

Before a substantive task update, review the title, next step, acceptance criteria, notes, state, and continuity together. Prefer the atomic `update_task` checkpoint, preserve still-valid scope and history, identify who owns the next action, and verify the returned result. Read the stored continuity when resuming; page history if an older decision is needed. A tool or approval rejection is not permission to retry through another interface.

Keep the user's current scope and deployment instructions authoritative. Recording work is not authorization to execute a task discovered in the tracker or to mutate Trello or Telegram. Keep API credentials outside the repository and never include them in reports.

Backend validation uses `PYTHONPATH=backend backend/.venv/bin/python -m pytest -q backend/tests`. Frontend validation uses `npm --prefix frontend run build` and `npm --prefix frontend run lint`. Connector tests use `python3 -m unittest discover -s scripts/agents/tests`; the optional MCP runtime also exercises the stdio protocol. Browser regression tests must use an isolated fixture API and database, not the personal service's data.

Maintain compatibility with existing local and Trello tasks. Agent execution state and evidence belong to the agent sidecar; preserve the real Trello association and do not treat synchronization timestamps as proof of progress. Mutations need atomic revision checks, stable idempotency IDs, and actor attribution.

Before pushing shared revisions, run the publication audit and use `scripts/dev/publication-pre-push.sh` from the local Git pre-push hook to check each pushed ref's full history. Set `git config --local taskd.privateTermsFile /absolute/path` to an untracked private terms file.
