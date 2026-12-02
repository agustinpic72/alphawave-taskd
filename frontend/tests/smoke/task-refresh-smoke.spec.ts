import { expect, test, type Page, type Route } from "@playwright/test";
import type { Task } from "../../src/api";
import { taskCard } from "./helpers";

const now = "2026-10-15T08:30:00Z";
const originalTask: Task = {
  id: "original", title: "Tarea existente", status: "active", task_kind: "normal",
  source_type: "local", source_id: null, source_url: null, scope: "Personal", origin_label: null,
  manual_order: 0, trello_board_name: null, trello_list_name: null, trello_board_id: null,
  trello_list_id: null, trello_state: null, checklist_done: null, checklist_total: null,
  priority_label: null, impact_score: null, urgency_score: null, blocking_score: null,
  effort_bucket: null, estimated_minutes: null, context_bucket: null, due_at: null,
  snoozed_until: null, last_trello_activity_at: null, next_checkin_at: null, metadata_json: null,
  created_at: now, updated_at: now, completed_at: null, deleted_at: null,
};

const bootstrap: Record<string, unknown> = {
  "/api/auth/session": { auth_enabled: false, authenticated: false, owner_exists: false, user: null, csrf_token: null },
  "/api/settings": { settings: {} },
  "/api/reminders": { reminders: [] },
  "/api/confirmations": { confirmations: [] },
  "/api/briefing/status": { today_sent: false },
  "/api/briefing/runs": { runs: [] },
  "/api/planning/today": { groups: [] },
  "/api/planning/now": { recommended: [], afterwards: [], avoid: [] },
  "/api/agent-work": { tasks: [] },
};

async function openTodo(
  page: Page,
  listTasks: (route: Route, status: string | null) => Promise<void>,
  saveTask?: (route: Route) => Promise<void>,
) {
  await page.route("**/api/**", async (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    const method = route.request().method();
    if (pathname === "/api/tasks" && method === "GET") {
      await listTasks(route, searchParams.get("status"));
    } else if (pathname === "/api/tasks/original" && method === "PATCH" && saveTask) {
      await saveTask(route);
    } else {
      expect(method, pathname).toBe("GET");
      expect(bootstrap[pathname], pathname).toBeDefined();
      await route.fulfill({ json: bootstrap[pathname] });
    }
  });
  await page.clock.install({ time: new Date(now) });
  await page.goto("/");
  await expect(taskCard(page, originalTask.title)).toBeVisible();
}

function focusWindow(page: Page) {
  return page.evaluate(() => window.dispatchEvent(new Event("focus")));
}

function setHidden(page: Page, hidden: boolean) {
  return page.evaluate((value) => {
    Object.defineProperty(document, "hidden", { configurable: true, value });
    document.dispatchEvent(new Event("visibilitychange"));
  }, hidden);
}

test("refreshes tasks and shared counts after external changes, including after a hidden tab or a failed request", async ({ page }) => {
  let activeTasks = [originalTask];
  let completedTasks: Task[] = [];
  let activeRequests = 0;
  let unavailable = false;
  await openTodo(page, async (route, status) => {
    if (status === "active") {
      activeRequests += 1;
      if (unavailable) {
        await route.fulfill({ status: 503, json: { detail: "Fixture unavailable" } });
        return;
      }
    }
    await route.fulfill({ json: { tasks: status === "active" ? activeTasks : status === "completed" ? completedTasks : [] } });
  });

  activeTasks = [...activeTasks, { ...originalTask, id: "external", title: "Creada por otro agente" }];
  await page.clock.fastForward(30_001);
  await expect(taskCard(page, "Creada por otro agente")).toBeVisible();

  await setHidden(page, true);
  const requestsBeforeHide = activeRequests;
  completedTasks = [{ ...activeTasks[1], status: "completed", completed_at: now }];
  activeTasks = [originalTask];
  await page.clock.fastForward(30_001);
  expect(activeRequests).toBe(requestsBeforeHide);
  await setHidden(page, false);
  await expect(taskCard(page, "Creada por otro agente")).toHaveCount(0);
  await expect(page.getByRole("button", { name: /Completadas.*1/ })).toBeVisible();

  unavailable = true;
  const failedResponse = page.waitForResponse((response) =>
    response.url().includes("/api/tasks?status=active") && response.status() === 503,
  );
  await focusWindow(page);
  await failedResponse;
  await expect(taskCard(page, originalTask.title)).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);

  unavailable = false;
  await page.getByRole("button", { name: "Agentes", exact: true }).click();
  activeTasks = [{ ...originalTask, title: "Editada en Agentes" }];
  await page.getByRole("button", { name: /^TODO/ }).click();
  await expect(taskCard(page, "Editada en Agentes")).toBeVisible();
});

test("discards a refresh racing with an edit and resumes after the draft is saved", async ({ page }) => {
  let activeTasks = [originalTask];
  let holdNextRefresh = false;
  let heldRefresh: Route | undefined;
  let savedTitle = "";
  await openTodo(
    page,
    async (route, status) => {
      if (status === "active" && holdNextRefresh) {
        holdNextRefresh = false;
        heldRefresh = route;
        return;
      }
      await route.fulfill({ json: { tasks: status === "active" ? activeTasks : [] } });
    },
    async (route) => {
      savedTitle = route.request().postDataJSON().title;
      const updatedTask = { ...originalTask, title: savedTitle };
      activeTasks = [...activeTasks, updatedTask];
      await route.fulfill({ json: updatedTask });
    },
  );

  await taskCard(page, originalTask.title).click();
  const titleField = page.getByTestId("task-title-input");
  await expect(titleField).toHaveValue(originalTask.title);
  holdNextRefresh = true;
  await focusWindow(page);
  await expect.poll(() => !!heldRefresh).toBe(true);
  await titleField.fill("Borrador local");
  await heldRefresh!.fulfill({ json: { tasks: [] } });
  await expect(titleField).toBeFocused();
  await expect(titleField).toHaveValue("Borrador local");

  activeTasks = [{ ...originalTask, id: "external", title: "Tarea externa nueva" }];
  await titleField.press("Enter");
  await expect(taskCard(page, "Tarea externa nueva")).toBeVisible();
  await expect(taskCard(page, "Borrador local")).toBeVisible();
  await expect(titleField).toHaveValue("Borrador local");
  expect(savedTitle).toBe("Borrador local");

  activeTasks = [...activeTasks, { ...originalTask, id: "after-save", title: "Creada después de guardar" }];
  await page.clock.fastForward(30_001);
  await expect(taskCard(page, "Creada después de guardar")).toBeVisible();
  await expect(titleField).toHaveValue("Borrador local");
});
