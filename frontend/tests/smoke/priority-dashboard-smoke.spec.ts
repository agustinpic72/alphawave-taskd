import { expect, test } from "@playwright/test";
import type { NowPlan, PlanItem, Task, TodayPlan } from "../../src/api";
import { assertNoHorizontalOverflow, installBrowserGuards } from "./helpers";

const date = "2026-10-15T08:30:00Z";

function task(id: string, title: string, boardId: string | null = null): Task {
  return {
    id, title, status: "active", task_kind: "normal", scope: "Personal",
    source_type: boardId ? "trello" : "local", source_id: boardId ? `card-${id}` : null,
    source_url: null, origin_label: null, manual_order: 0,
    trello_board_name: null, trello_list_name: null, trello_board_id: boardId, trello_list_id: null,
    trello_state: null, checklist_done: null, checklist_total: null, priority_label: null,
    impact_score: null, urgency_score: null, blocking_score: null, effort_bucket: null,
    estimated_minutes: null, context_bucket: null, due_at: null, snoozed_until: null,
    last_trello_activity_at: null, next_checkin_at: null, metadata_json: null,
    created_at: date, updated_at: date, completed_at: null, deleted_at: null,
  };
}

test("shows the focus in TODO and keeps delegated and waiting tasks read-only in the plans", async ({ page }, testInfo) => {
  const assertNoBrowserErrors = installBrowserGuards(page);
  const primary: PlanItem = {
    task: task("review", "Revisar el borrador"),
    execution_state: "needs_review",
    activity_state: "idle",
    reason: "Revisión pendiente: Compará el borrador con los requisitos.",
    next_step: "Compará el borrador con los requisitos.",
  };
  const afterwards: PlanItem[] = [
    { task: task("notes", "Ordenar notas"), reason: "Prepará el temario." },
    { task: task("schedule", "Preparar calendario"), reason: "Revisá los plazos." },
  ];
  const delegated: PlanItem = {
    task: task("collect", "Recopilar referencias"),
    execution_state: "in_progress",
    activity_state: "running",
    reason: "Un agente tiene esta tarea en curso.",
    next_step: "Preparar el listado de referencias.",
  };
  const waiting: PlanItem = {
    task: task("estimate", "Solicitar presupuesto", "demo-board"),
    execution_state: "blocked",
    activity_state: "idle",
    reason: "Falta una confirmación.",
    next_step: "Consultar cuando llegue la confirmación.",
  };
  const deferred = task("archive", "Organizar archivo histórico");
  const tasks = [primary.task, ...afterwards.map((item) => item.task), delegated.task, waiting.task, deferred];
  const nowPlan: NowPlan = {
    recommended: [primary], afterwards, avoid: [], delegated: [delegated], waiting: [waiting], deferred_count: 1,
  };
  const todayPlan: TodayPlan = {
    groups: [
      { key: "review", title: "En revisión / seguimiento", items: [primary] },
      { key: "agent_work", title: "En curso por agentes", items: [delegated] },
      { key: "waiting", title: "En espera", items: [waiting] },
    ],
    deferred_count: 1,
  };
  const bootstrap: Record<string, unknown> = {
    "/api/auth/session": { auth_enabled: false, authenticated: false, owner_exists: false, user: null, csrf_token: null },
    "/api/settings": { settings: { trello: { boards: { Proyecto: { alias: "Proyecto", name: "Proyecto", board_id: "demo-board", enabled: true } } } } },
    "/api/reminders": { reminders: [] },
    "/api/confirmations": { confirmations: [] },
    "/api/briefing/status": { today_sent: false },
    "/api/briefing/runs": { runs: [] },
    "/api/planning/today": todayPlan,
    "/api/planning/now": nowPlan,
    "/api/agent-work": { tasks: [] },
  };
  await page.route("**/api/**", async (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    expect(route.request().method(), pathname).toBe("GET");
    if (pathname === "/api/tasks") {
      const query = searchParams.get("q")?.toLowerCase() ?? "";
      const active = searchParams.get("status") === "active";
      await route.fulfill({ json: { tasks: active ? tasks.filter((item) => item.title.toLowerCase().includes(query)) : [] } });
      return;
    }
    expect(bootstrap[pathname], pathname).toBeDefined();
    await route.fulfill({ json: bootstrap[pathname] });
  });

  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/");
  const focus = page.getByRole("region", { name: "Siguiente acción recomendada" });
  const taskCards = page.getByTestId("task-card");
  await expect(focus).toContainText(primary.task.title);
  await expect(focus).toContainText(primary.next_step!);
  await expect(taskCards).toHaveCount(tasks.length);
  await page.screenshot({ path: testInfo.outputPath("priority-todo-desktop.png") });

  const search = page.getByRole("textbox", { name: "Buscar tareas" });
  await search.fill("archivo histórico");
  await expect(focus).toHaveCount(0);
  await expect(taskCards).toHaveCount(1);
  await expect(taskCards.first()).toContainText(deferred.title);
  await search.clear();

  const boardFilter = page.getByRole("group", { name: "Filtrar por tablero de Trello" });
  await boardFilter.getByRole("button", { name: "Proyecto" }).click();
  await expect(focus).toHaveCount(0);
  await expect(taskCards).toHaveCount(1);
  await expect(taskCards.first()).toContainText(waiting.task.title);
  await boardFilter.getByRole("button", { name: "Todos" }).click();
  await expect(taskCards).toHaveCount(tasks.length);

  await page.setViewportSize({ width: 320, height: 720 });
  await assertNoHorizontalOverflow(page, "TODO focus");
  await page.screenshot({ path: testInfo.outputPath("priority-todo-mobile.png"), fullPage: true });
  const openNow = focus.getByRole("button", { name: "Ver Ahora" });
  await openNow.focus();
  await expect(openNow).toBeFocused();
  await openNow.press("Enter");
  const nowView = page.getByTestId("now-plan-view");
  const next = nowView.getByTestId("now-next-action");
  await expect(next.getByText(primary.next_step!, { exact: false })).toHaveCount(1);
  await expect(next).toContainText(primary.task.title);
  await expect(nowView.getByRole("heading", { name: "Después" })).toBeVisible();
  for (const item of afterwards) await expect(nowView).toContainText(item.task.title);
  await expect(nowView.getByTestId("now-delegated")).toContainText(delegated.task.title);
  await expect(nowView.getByTestId("now-delegated")).toContainText(`Próximo paso del agente · ${delegated.next_step}`);
  await expect(nowView.getByTestId("now-waiting")).toContainText(waiting.task.title);
  await expect(nowView.getByTestId("now-waiting")).toContainText(`Seguimiento previsto · ${waiting.next_step}`);
  await expect(nowView.getByTestId("now-delegated").getByRole("button")).toHaveCount(0);
  await expect(nowView.getByTestId("now-waiting").getByRole("button")).toHaveCount(0);
  await expect(nowView).toContainText("1 tarea pospuesta sigue en TODO.");
  await assertNoHorizontalOverflow(page, "Ahora");
  await page.screenshot({ path: testInfo.outputPath("priority-now-mobile.png"), fullPage: true });

  await page.setViewportSize({ width: 1440, height: 900 });
  await page.getByRole("button", { name: "Hoy 1", exact: true }).click();
  const todayView = page.getByTestId("today-plan-view");
  await expect(todayView.getByTestId("today-plan-group-review").getByText(primary.next_step!, { exact: false })).toHaveCount(1);
  for (const [key, item] of [["agent_work", delegated], ["waiting", waiting]] as const) {
    const group = todayView.getByTestId(`today-plan-group-${key}`);
    await expect(group).toContainText(item.next_step!);
    await expect(group.getByRole("button")).toHaveCount(0);
  }
  await expect(todayView).toContainText("1 tarea pospuesta sigue en TODO.");

  nowPlan.recommended = [];
  nowPlan.afterwards = [];
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.getByRole("navigation", { name: "Modos de trabajo" }).getByRole("button", { name: /^Ahora/ }).click();
  await expect(next).toContainText("No hay una próxima acción clara.");
  await expect(nowView.getByTestId("now-waiting")).toContainText(waiting.task.title);
  await page.getByRole("navigation", { name: "Modos de trabajo" }).getByRole("button", { name: /^TODO/ }).click();
  await expect(focus).toHaveCount(0);
  await expect(taskCards).toHaveCount(tasks.length);
  await assertNoBrowserErrors();
});
