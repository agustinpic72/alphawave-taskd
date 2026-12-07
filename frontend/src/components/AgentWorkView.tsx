import { RefreshCw, Search } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { fetchAgentWork, type AgentExecutionState, type AgentNextActionOwner, type AgentWorkEvent, type AgentWorkItem } from "../api";

const refreshInterval = 30_000;

const groups = [
  { id: "running", label: "Trabajando ahora" },
  { id: "attention", label: "Necesita atención" },
  { id: "next", label: "Siguiente" },
  { id: "done", label: "Terminado recientemente" },
] as const;

type GroupId = (typeof groups)[number]["id"];

const stateLabels: Record<AgentExecutionState, string> = {
  backlog: "Pendiente",
  ready: "Lista para empezar",
  in_progress: "En curso",
  blocked: "Bloqueada",
  needs_review: "Requiere revisión",
  done: "Terminada",
  cancelled: "Cancelada",
};

const ownerLabels: Record<AgentNextActionOwner, string> = {
  user: "Usuario",
  agent: "Agente",
  external: "Tercero",
  none: "Sin responsable",
};

const coherenceWarningLabels = new Map([
  ["missing_acceptance_criteria", "Faltan criterios de aceptación."],
  ["missing_next_step", "Falta el próximo paso."],
]);

const eventLabels: Record<string, string> = {
  adopted: "Tarea vinculada",
  claimed: "Reserva iniciada",
  completed: "Terminada",
  discarded: "Descartada",
  edited: "Tarea editada",
  created: "Tarea creada",
  criteria_added: "Criterios agregados",
  thread_linked: "Hilo vinculado",
  transferred: "Proyecto cambiado",
  updated: "Continuidad actualizada",
};

const dateFormat = new Intl.DateTimeFormat("es", {
  day: "numeric",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
});

function leaseDeadline(item: AgentWorkItem) {
  return item.lease_expires_at ? Date.parse(item.lease_expires_at) : NaN;
}

function isStale(item: AgentWorkItem, now: number) {
  return item.activity_state === "stale" || leaseDeadline(item) <= now;
}

function groupFor(item: AgentWorkItem, now: number): GroupId {
  if (item.execution_state === "done") return "done";
  if (item.execution_state === "blocked" || item.execution_state === "needs_review" || isStale(item, now)) return "attention";
  if (item.activity_state === "running" && leaseDeadline(item) > now) return "running";
  if (item.next_action_owner === "external" || item.execution_state === "in_progress") return "attention";
  return "next";
}

function threadLabel(item: AgentWorkItem, threadId: string) {
  const title = item.threads.find((thread) => thread.thread_id === threadId)?.title;
  return title || (threadId.length > 12 ? threadId.slice(0, 12) + "…" : threadId);
}

function WorkTime({ value }: { value: string }) {
  const timestamp = Date.parse(value);
  return Number.isFinite(timestamp) ? <time dateTime={value}>{dateFormat.format(timestamp)}</time> : null;
}

function eventLabel(event: AgentWorkEvent) {
  return eventLabels[event.event_type] ?? stateLabels[event.state];
}

function ContinuityDetail({ item }: { item: AgentWorkItem }) {
  const { continuity, continuity_updated_at, next_action_owner, waiting_for, coherence_warnings } = item;
  const needsReview = item.continuity_stale || coherence_warnings?.includes("continuity_needs_review");
  const warnings = coherence_warnings?.filter((warning) =>
    warning !== "missing_continuity" && warning !== "continuity_needs_review");
  const lists = [
    { label: "Decisiones", entries: continuity?.decisions },
    { label: "Referencias", entries: continuity?.references },
    { label: "Preguntas abiertas", entries: continuity?.open_questions },
  ];
  return (
    <div className="agent-work-continuity">
      <h5>Contexto de continuidad</h5>
      {continuity_updated_at ? <p className="agent-work-meta">Actualizado <WorkTime value={continuity_updated_at} /></p> : null}
      {needsReview ? (
        <p className="agent-work-note agent-work-continuity-warning">El contexto necesita revisión tras cambios posteriores.</p>
      ) : null}
      {continuity
        ? <p className="agent-work-note">{continuity.summary}</p>
        : <p className="agent-work-meta">Sin contexto de continuidad registrado</p>}
      {next_action_owner ? (
        <p className="agent-work-note"><strong>Responsable del próximo paso</strong> {ownerLabels[next_action_owner]}</p>
      ) : null}
      {waiting_for ? <p className="agent-work-note"><strong>Motivo de espera</strong> {waiting_for}</p> : null}
      {lists.map(({ label, entries }) => entries?.length ? (
        <div key={label}>
          <h6>{label}</h6>
          <ul>{entries.map((entry, index) => <li key={index}>{entry}</li>)}</ul>
        </div>
      ) : null)}
      {warnings?.length ? (
        <div>
          <h6>Advertencias de coherencia</h6>
          <ul>{warnings.map((warning, index) => <li key={index}>{coherenceWarningLabels.get(warning) ?? warning}</li>)}</ul>
        </div>
      ) : null}
    </div>
  );
}

function AgentWorkRow({ item, group, now }: { item: AgentWorkItem; group: GroupId; now: number }) {
  const events = item.events;
  const threadId = item.claim_thread_id
    ?? events.find((event) => event.summary || event.evidence.length)?.thread_id
    ?? (item.threads.length === 1 ? item.threads[0].thread_id : undefined);
  const hasDetail = item.continuity || item.next_action_owner || item.waiting_for ||
    item.coherence_warnings?.length || item.acceptance_criteria.length || events.length;
  const stale = group === "attention" && isStale(item, now);
  const waiting = group === "attention" && item.next_action_owner === "external" &&
    item.execution_state !== "blocked" && item.execution_state !== "needs_review";

  return (
    <li className="agent-work-row">
      <div className="agent-work-row-heading">
        <h4>{item.task.title}</h4>
        <span className={`agent-work-state agent-work-state--${group}`}>
          {stale ? "Reserva vencida" : waiting ? "En espera de un tercero" : group === "attention" && item.execution_state === "in_progress"
            ? "Actividad sin confirmar" : stateLabels[item.execution_state]}
        </span>
      </div>
      <p className="agent-work-meta">Proyecto <strong>{item.project_key}</strong></p>
      {threadId ? <p className="agent-work-meta">Hilo <span title={threadId}>{threadLabel(item, threadId)}</span></p> : null}
      {item.blocker ? <p className="agent-work-note"><strong>Bloqueo</strong> {item.blocker}</p> : null}
      {item.next_step ? <p className="agent-work-note"><strong>Próximo paso</strong> {item.next_step}</p> : null}
      <p className="agent-work-meta">
        {item.last_progress_at ? <>Último avance <WorkTime value={item.last_progress_at} /></> : "Sin avances registrados"}
      </p>
      {group === "done" && item.remote_status === "pending" ? (
        <p className="agent-work-remote">Trello pendiente</p>
      ) : null}
      {hasDetail ? (
        <details className="agent-work-details">
          <summary>Contexto, actividad y evidencias</summary>
          <ContinuityDetail item={item} />
          {item.acceptance_criteria.length ? (
            <div>
              <h5>Criterios de aceptación</h5>
              <ul>{item.acceptance_criteria.map((criterion, index) => <li key={index}>{criterion}</li>)}</ul>
            </div>
          ) : null}
          {events.length ? (
            <div>
              <h5>Actividad reciente</h5>
              <ol className="agent-work-event-list">
                {events.map((event) => (
                  <li key={event.id}>
                    <p className="agent-work-meta">
                      <WorkTime value={event.created_at} /> · {eventLabel(event)} · <span title={event.thread_id}>{threadLabel(item, event.thread_id)}</span>
                    </p>
                    {event.summary ? <p>{event.summary}</p> : null}
                    {event.coherence_note ? <p className="agent-work-note">{event.coherence_note}</p> : null}
                    {event.evidence.length ? <ul>{event.evidence.map((entry, index) => <li key={index}>{entry}</li>)}</ul> : null}
                  </li>
                ))}
              </ol>
            </div>
          ) : null}
        </details>
      ) : null}
    </li>
  );
}

export function AgentWorkView() {
  const [tasks, setTasks] = useState<AgentWorkItem[] | null>(null);
  const [error, setError] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [query, setQuery] = useState("");
  const [now, setNow] = useState(Date.now);
  const pendingRequest = useRef<AbortController | null>(null);

  const refresh = useCallback(async () => {
    if (document.hidden || pendingRequest.current) return;
    const controller = new AbortController();
    pendingRequest.current = controller;
    setNow(Date.now());
    setRefreshing(true);
    try {
      const response = await fetchAgentWork(controller.signal);
      if (controller.signal.aborted) return;
      setTasks(response.tasks);
      setError(false);
      setNow(Date.now());
    } catch {
      if (!controller.signal.aborted) setError(true);
    } finally {
      if (pendingRequest.current === controller) {
        pendingRequest.current = null;
        setRefreshing(false);
      }
    }
  }, []);

  useEffect(() => {
    const cancelRequest = () => {
      pendingRequest.current?.abort();
      pendingRequest.current = null;
    };
    const refreshVisible = () => { void refresh(); };
    const handleVisibility = () => {
      if (document.hidden) {
        cancelRequest();
        setRefreshing(false);
      } else {
        refreshVisible();
      }
    };
    refreshVisible();
    const interval = window.setInterval(refreshVisible, refreshInterval);
    document.addEventListener("visibilitychange", handleVisibility);
    window.addEventListener("focus", refreshVisible);
    return () => {
      cancelRequest();
      window.clearInterval(interval);
      window.removeEventListener("focus", refreshVisible);
      document.removeEventListener("visibilitychange", handleVisibility);
    };
  }, [refresh]);

  useEffect(() => {
    const nextExpiry = tasks?.reduce((soonest, item) => {
      const expiresAt = leaseDeadline(item);
      return expiresAt > now ? Math.min(soonest, expiresAt) : soonest;
    }, Infinity);
    if (nextExpiry === undefined || !Number.isFinite(nextExpiry)) return;
    const timeout = window.setTimeout(() => setNow(Date.now()), Math.max(0, nextExpiry - Date.now()));
    return () => window.clearTimeout(timeout);
  }, [tasks, now]);

  const needle = query.trim().toLocaleLowerCase();
  const groupedTasks: Record<GroupId, AgentWorkItem[]> = { running: [], attention: [], next: [], done: [] };
  let matchCount = 0;
  for (const item of tasks ?? []) {
    if (needle && !item.task.title.toLocaleLowerCase().includes(needle) && !item.project_key.toLocaleLowerCase().includes(needle)) continue;
    groupedTasks[groupFor(item, now)].push(item);
    matchCount += 1;
  }

  return (
    <section className="agent-work" aria-labelledby="agent-work-heading">
      <div className="agent-work-toolbar">
        <h2 id="agent-work-heading">Trabajo de agentes</h2>
        <div className="agent-work-controls">
          <div className="searchbox">
            <Search size={17} aria-hidden="true" />
            <input
              type="search"
              aria-label="Buscar por tarea o proyecto"
              placeholder="Buscar por tarea o proyecto"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
          </div>
          <button type="button" className="secondary-action" onClick={() => void refresh()} disabled={refreshing}>
            <RefreshCw size={16} aria-hidden="true" />
            {error ? "Reintentar" : "Actualizar"}
          </button>
        </div>
      </div>
      {error ? (
        <p className="notice" role="alert">
          {tasks ? "No se pudo actualizar el trabajo de agentes. Se muestran los últimos datos disponibles." : "No se pudo cargar el trabajo de agentes."}
        </p>
      ) : null}
      {!tasks && !error ? <p className="agent-work-message" role="status">Cargando trabajo de agentes…</p> : null}
      {tasks && !tasks.length ? <p className="agent-work-message" role="status">Aún no hay tareas de agentes.</p> : null}
      {tasks && tasks.length > 0 && !matchCount ? <p className="agent-work-message" role="status">No hay tareas de agentes que coincidan con la búsqueda.</p> : null}
      {groups.map(({ id, label }) => (
        groupedTasks[id].length ? (
          <section className="agent-work-group" key={id} aria-labelledby={`agent-group-${id}`}>
            <h3 id={`agent-group-${id}`}>{label}</h3>
            <ul className="agent-work-list">
              {groupedTasks[id].map((item) => <AgentWorkRow key={item.task.id} item={item} group={id} now={now} />)}
            </ul>
          </section>
        ) : null
      ))}
    </section>
  );
}
