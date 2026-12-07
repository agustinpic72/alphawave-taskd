import { expect, test, type Page, type Route } from "@playwright/test";
import type { AgentWorkItem } from "../../src/api";
import { assertNoHorizontalOverflow, installBrowserGuards } from "./helpers";

const now = new Date("2026-10-15T08:30:00Z");
const lastProgress = "2026-10-15T08:15:00Z";
const lastSeen = "2026-10-15T08:29:00Z";

function agentItem(
  title: string,
  state: AgentWorkItem["execution_state"],
  fields: Partial<Omit<AgentWorkItem, "task" | "execution_state">> = {},
): AgentWorkItem {
  return {
    task: {
      id: title, title, status: state === "done" ? "completed" : "active", task_kind: "normal",
      source_type: "local", source_id: null, source_url: null, scope: "Inbox", origin_label: null,
      manual_order: 0, trello_board_name: null, trello_list_name: null, trello_board_id: null,
      trello_list_id: null, trello_state: null, checklist_done: null, checklist_total: null,
      priority_label: null, impact_score: null, urgency_score: null, blocking_score: null,
      effort_bucket: null, estimated_minutes: null, context_bucket: null, due_at: null,
      snoozed_until: null, last_trello_activity_at: null, next_checkin_at: null, metadata_json: null,
      created_at: lastProgress, updated_at: lastSeen, completed_at: null, deleted_at: null,
    },
    project_key: "Taller",
    work_key: title,
    execution_state: state,
    next_step: null,
    acceptance_criteria: [],
    blocker: null,
    revision: 1,
    last_progress_at: lastProgress,
    last_seen_at: lastSeen,
    claim_client_id: null,
    claim_thread_id: null,
    lease_expires_at: null,
    activity_state: "idle",
    remote_status: null,
    threads: [],
    events: [],
    ...fields,
  };
}

const longTitle = "Integración".repeat(36);
const fixtureTasks = [
  agentItem("Auditar el calendario", "in_progress", {
    activity_state: "running",
    claim_client_id: "fixture-client",
    claim_thread_id: "fixture-thread-1",
    lease_expires_at: "2026-10-15T08:30:10Z",
    next_step: "Comparar los eventos pendientes",
    acceptance_criteria: ["Calendario sin duplicados"],
    threads: [{ thread_id: "fixture-thread-1", title: "Calendario de octubre" }],
    events: [{
      id: "event-1", client_id: "fixture-client", thread_id: "fixture-thread-1", event_type: "progress",
      summary: "Comparé los eventos de octubre", evidence: ["reports/calendario.csv"], state: "in_progress",
      created_at: lastProgress,
    }],
  }),
  agentItem("Reindexar archivos", "in_progress", {
    activity_state: "running",
    lease_expires_at: "2026-10-15T08:29:30Z",
  }),
  agentItem("Verificar catálogo", "in_progress", {
    activity_state: "stale",
    lease_expires_at: "2026-10-15T08:45:00Z",
  }),
  agentItem("Preparar publicación", "blocked", { blocker: "Falta acceso de lectura" }),
  agentItem("Revisar el glosario", "needs_review"),
  agentItem("Preparar borrador", "ready", { project_key: "Documentación" }),
  agentItem(longTitle, "backlog", { project_key: "Proyecto".repeat(20), last_progress_at: null }),
  agentItem("Cerrar inventario", "done", { remote_status: "pending" }),
];

const bootstrap: Record<string, unknown> = {
  "/api/auth/session": { auth_enabled: false, authenticated: false, owner_exists: false, user: null, csrf_token: null },
  "/api/tasks": { tasks: [] },
  "/api/settings": { settings: {} },
  "/api/reminders": { reminders: [] },
  "/api/confirmations": { confirmations: [] },
  "/api/briefing/status": { today_sent: false },
  "/api/briefing/runs": { runs: [] },
  "/api/planning/today": { groups: [] },
  "/api/planning/now": { recommended: [], afterwards: [], avoid: [] },
};

async function openTodo(page: Page, respond: (route: Route) => Promise<void>) {
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/agent-work") {
      expect(route.request().method()).toBe("GET");
      await respond(route);
    } else {
      expect(route.request().method()).toBe("GET");
      expect(bootstrap[path], `Missing smoke fixture for ${path}`).toBeDefined();
      await route.fulfill({ json: bootstrap[path] });
    }
  });
  await page.clock.install({ time: now });
  await page.goto("/");
  await expect(page.getByRole("navigation", { name: "Modos de trabajo" })).toBeVisible();
}

function agentsButton(page: Page) {
  return page.getByRole("button", { name: "Agentes", exact: true });
}

test("groups tasks, shows meaningful progress and expires leases without waiting for a refresh", async ({ page }, testInfo) => {
  const assertNoBrowserErrors = installBrowserGuards(page);
  let requests = 0;
  await openTodo(page, async (route) => {
    requests += 1;
    await route.fulfill({ json: { tasks: fixtureTasks } });
  });

  expect(requests).toBe(0);
  await agentsButton(page).click();
  await expect(agentsButton(page)).toHaveAttribute("aria-current", "page");
  const running = page.getByRole("region", { name: "Trabajando ahora" });
  const attention = page.getByRole("region", { name: "Necesita atención" });
  await expect(running.getByRole("heading", { name: "Auditar el calendario" })).toBeVisible();
  await expect(running.getByRole("listitem")).toHaveCount(1);
  await expect(running.getByRole("paragraph").filter({ hasText: "Hilo Calendario de octubre" })).toBeVisible();
  await expect(running.getByText("Comparar los eventos pendientes")).toBeVisible();
  await expect(running.locator("time:visible")).toHaveAttribute("datetime", lastProgress);
  await expect(attention.getByText("Reserva vencida")).toHaveCount(2);
  await expect(attention.getByText("Falta acceso de lectura")).toBeVisible();
  await expect(attention.getByText("Requiere revisión")).toBeVisible();
  await expect(page.getByRole("region", { name: "Siguiente" }).getByRole("listitem")).toHaveCount(2);
  await expect(page.getByRole("region", { name: "Terminado recientemente" }).getByText("Trello pendiente")).toBeVisible();
  const details = running.locator("summary");
  await details.focus();
  await details.press("Enter");
  await expect(running.getByText("Calendario sin duplicados")).toBeVisible();
  await expect(running.getByText("reports/calendario.csv")).toBeVisible();
  await expect(running.getByText("Comparé los eventos de octubre")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("agents-desktop.png"), fullPage: true });

  await page.clock.fastForward(10_001);
  await expect(running).toHaveCount(0);
  await expect(attention.getByRole("heading", { name: "Auditar el calendario" })).toBeVisible();
  expect(requests).toBe(1);

  await page.getByRole("button", { name: "Actualizar" }).click();
  await expect.poll(() => requests).toBe(2);
  await page.getByRole("button", { name: /^TODO/ }).click();
  await page.clock.fastForward(30_000);
  expect(requests).toBe(2);
  await assertNoBrowserErrors();
});

test("supports project and title searches and keeps navigation and long text usable on mobile", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openTodo(page, (route) => route.fulfill({ json: { tasks: fixtureTasks } }));
  await agentsButton(page).click();
  await expect(page.getByRole("heading", { name: longTitle })).toBeVisible();
  await assertNoHorizontalOverflow(page, "agent work at 390px");
  await page.setViewportSize({ width: 320, height: 720 });
  expect(await page.getByRole("navigation", { name: "Modos de trabajo" }).evaluate((nav) => nav.scrollWidth <= nav.clientWidth)).toBe(true);
  await assertNoHorizontalOverflow(page, "agent work at 320px");
  await page.screenshot({ path: testInfo.outputPath("agents-mobile.png"), fullPage: true });

  const search = page.getByRole("searchbox", { name: "Buscar por tarea o proyecto" });
  await search.fill("documentación");
  await expect(page.getByRole("heading", { name: "Preparar borrador" })).toBeVisible();
  await expect(page.getByRole("heading", { name: longTitle })).toHaveCount(0);
  await search.fill("borrador");
  await expect(page.getByRole("heading", { name: "Preparar borrador" })).toBeVisible();
  await search.fill("sin coincidencias");
  await expect(page.getByRole("status")).toHaveText("No hay tareas de agentes que coincidan con la búsqueda.");
});

test("offers a retry after an error and explains an empty response", async ({ page }) => {
  let requests = 0;
  await openTodo(page, async (route) => {
    requests += 1;
    if (requests === 1) {
      await route.fulfill({ status: 503, json: { detail: "Fixture unavailable" } });
    } else {
      await route.fulfill({ json: { tasks: [] } });
    }
  });
  await agentsButton(page).click();
  await expect(page.getByRole("alert")).toHaveText("No se pudo cargar el trabajo de agentes.");
  await page.getByRole("button", { name: "Reintentar" }).click();
  await expect(page.getByRole("status")).toHaveText("Aún no hay tareas de agentes.");
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Actualizar" })).toBeEnabled();
});

test("polls only when visible and refreshes on visibility or focus changes", async ({ page }) => {
  let requests = 0;
  await openTodo(page, async (route) => {
    requests += 1;
    await route.fulfill({ json: { tasks: [] } });
  });
  await agentsButton(page).click();
  await expect(page.getByRole("status")).toHaveText("Aún no hay tareas de agentes.");
  expect(requests).toBe(1);
  await page.clock.fastForward(30_001);
  await expect.poll(() => requests).toBe(2);
  await expect(page.getByRole("button", { name: "Actualizar" })).toBeEnabled();

  const setHidden = (hidden: boolean) => page.evaluate((value) => {
    Object.defineProperty(document, "hidden", { configurable: true, value });
    document.dispatchEvent(new Event("visibilitychange"));
  }, hidden);
  await setHidden(true);
  await page.clock.fastForward(30_000);
  expect(requests).toBe(2);
  await setHidden(false);
  await expect.poll(() => requests).toBe(3);
  await expect(page.getByRole("button", { name: "Actualizar" })).toBeEnabled();
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect.poll(() => requests).toBe(4);
});

test("shows continuity and external waiting in the task detail", async ({ page }, testInfo) => {
  const assertNoBrowserErrors = installBrowserGuards(page);
  const updatedAt = "2026-10-15T08:18:00Z";
  const reference = "https://example.test/fixture/" + "report-".repeat(18);
  const plainText = '<img src="fixture.png">';
  const tasks = [
    agentItem("Publicar el informe", "ready", {
      next_action_owner: "external",
      waiting_for: "Confirmación del equipo editorial",
      continuity: {
        summary: "El borrador está listo para revisión editorial.",
        decisions: ["Mantener el formato del último informe"],
        references: [reference, plainText],
        open_questions: ["¿Qué fecha de publicación confirma el equipo?"],
      },
      continuity_updated_at: updatedAt,
      coherence_warnings: ["continuity_needs_review", "missing_next_step"],
      events: [{
        id: "event-continuity", client_id: "fixture-client", thread_id: "fixture-thread-2",
        event_type: "updated", summary: null, evidence: [], state: "ready", created_at: updatedAt,
        revision: 3, coherence_note: "El equipo editorial tiene el borrador.",
      }],
    }),
    agentItem("Validar la entrega", "in_progress", {
      activity_state: "running",
      lease_expires_at: "2026-10-15T08:45:00Z",
      next_action_owner: "external",
      waiting_for: "Revisión de la contraparte",
    }),
    agentItem("Preparar borrador", "ready", {
      acceptance_criteria: ["Borrador disponible"],
      coherence_warnings: ["missing_continuity"],
    }),
  ];
  await openTodo(page, (route) => route.fulfill({ json: { tasks } }));
  await agentsButton(page).click();

  const running = page.getByRole("region", { name: "Trabajando ahora" });
  await expect(running.getByRole("heading", { name: "Validar la entrega" })).toBeVisible();
  await expect(running.getByText("En curso", { exact: true })).toBeVisible();
  const waiting = page.getByRole("region", { name: "Necesita atención" });
  await expect(waiting.getByRole("heading", { name: "Publicar el informe" })).toBeVisible();
  await expect(waiting.getByText("En espera de un tercero")).toBeVisible();
  await expect(waiting.getByText("Confirmación del equipo editorial")).toBeHidden();

  const disclosure = waiting.locator("summary");
  await disclosure.focus();
  await disclosure.press("Enter");
  await expect(disclosure).toBeFocused();
  await expect(waiting.getByRole("heading", { name: "Contexto de continuidad" })).toBeVisible();
  await expect(waiting.locator(".agent-work-continuity time")).toHaveAttribute("datetime", updatedAt);
  await expect(waiting.getByText("El borrador está listo para revisión editorial.")).toBeVisible();
  await expect(waiting.getByText("Mantener el formato del último informe")).toBeVisible();
  await expect(waiting.getByText("Confirmación del equipo editorial")).toBeVisible();
  await expect(waiting.getByText("Responsable del próximo paso Tercero")).toBeVisible();
  await expect(waiting.getByText("¿Qué fecha de publicación confirma el equipo?")).toBeVisible();
  await expect(waiting.getByText("El contexto necesita revisión tras cambios posteriores.")).toBeVisible();
  await expect(waiting.getByText("Falta el próximo paso.")).toBeVisible();
  await expect(waiting.getByText(/Continuidad actualizada/)).toBeVisible();
  await expect(waiting.getByText("El equipo editorial tiene el borrador.")).toBeVisible();
  await expect(waiting.getByText(reference, { exact: true })).toBeVisible();
  await expect(waiting.getByText(plainText, { exact: true })).toBeVisible();
  await expect(waiting.getByRole("link")).toHaveCount(0);
  await expect(waiting.locator("img")).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("continuity-desktop.png"), fullPage: true });

  await page.setViewportSize({ width: 320, height: 720 });
  await assertNoHorizontalOverflow(page, "continuity detail at 320px");
  await page.screenshot({ path: testInfo.outputPath("continuity-mobile.png"), fullPage: true });
  await disclosure.press("Space");
  await expect(waiting.getByText("Confirmación del equipo editorial")).toBeHidden();

  const legacy = page.getByRole("region", { name: "Siguiente" });
  await expect(legacy.getByText("Lista para empezar")).toBeVisible();
  await legacy.locator("summary").click();
  await expect(legacy.getByText("Sin contexto de continuidad registrado")).toBeVisible();
  await expect(legacy.getByText("Borrador disponible")).toBeVisible();
  await expect(legacy.getByText("Advertencias de coherencia")).toHaveCount(0);
  await assertNoBrowserErrors();
});
