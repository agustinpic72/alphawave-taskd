import { expect, test, type Page } from "@playwright/test";
import type { Task } from "../../src/api";
import { assertNoHorizontalOverflow, installBrowserGuards } from "./helpers";

type Board = { alias: string; name: string; board_id: string; enabled: boolean };
const fewBoards: Board[] = [
  { alias: "Product", name: "Product Planning", board_id: "demo-product", enabled: true },
  { alias: "Docs", name: "Team Documentation", board_id: "demo-docs", enabled: true },
  { alias: "Platform", name: "Platform Engineering", board_id: "demo-platform", enabled: true },
];

function task(id: string, title: string, boardId: string | null, scope: string): Task {
  return {
    id, title, scope, status: "active", task_kind: "normal",
    source_type: boardId ? "trello" : "local", source_id: boardId ? `card-${id}` : null,
    source_url: null, origin_label: null, trello_board_id: boardId, trello_board_name: scope,
    trello_list_name: boardId ? "TAREAS" : null, trello_list_id: null, trello_state: boardId ? "pending" : null,
    checklist_done: null, checklist_total: null, priority_label: "medium", impact_score: 3, urgency_score: 2,
    blocking_score: 0, effort_bucket: "quick", estimated_minutes: 20, context_bucket: "quick_task",
    due_at: null, snoozed_until: null, last_trello_activity_at: null, next_checkin_at: null,
    metadata_json: null, created_at: "2026-10-15T08:00:00+00:00", updated_at: "2026-10-15T08:00:00+00:00",
    completed_at: null, deleted_at: null,
  };
}

async function fixture(page: Page, initialBoards = fewBoards) {
  let boards = initialBoards;
  const tasks = [
    task("product", "Revisar métricas de producto", "demo-product", "Product"),
    task("docs", "Revisar documentación del equipo", "demo-docs", "Docs"),
    task("platform", "Revisar API de voz", "demo-platform", "Platform"),
    task("local", "Revisar notas locales", null, "Platform"),
    task("inbox", "Idea para el fin de semana", null, "Inbox"),
    // A stale scope must not override the real board association.
    task("moved-scope", "Plan de integración", "demo-platform", "Personal"),
    { ...task("no-link", "Sin vínculo real", null, "Platform"), trello_board_id: "demo-platform" },
  ];
  await page.route("**/api/settings", async (route) => {
    const response = await route.fetch();
    const payload = await response.json();
    payload.settings.trello.boards = Object.fromEntries(boards.map((board) => [board.alias, board]));
    await route.fulfill({ json: payload });
  });
  await page.route(/\/api\/tasks(?:\?|$)/, async (route) => {
    const url = new URL(route.request().url());
    const q = (url.searchParams.get("q") ?? "").toLowerCase();
    await route.fulfill({ json: { tasks: url.searchParams.get("status") === "active" ? tasks.filter((item) => item.title.toLowerCase().includes(q)) : [] } });
  });
  await page.goto("/");
  await expect(page.getByTestId("task-card")).toHaveCount(7);
  return { setBoards: (next: Board[]) => { boards = next; } };
}

const filter = (page: Page) => page.getByRole("group", { name: "Filtrar por tablero de Trello" });

test("few boards combine with text and filter by actual link, not scope", async ({ page }, testInfo) => {
  const errors = installBrowserGuards(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await fixture(page);
  await filter(page).getByRole("button", { name: "Platform", exact: true }).click();
  await expect(page.getByTestId("task-card")).toHaveCount(2);
  await expect(page.getByTestId("task-card").filter({ hasText: "Plan de integración" })).toBeVisible();
  await page.getByRole("textbox", { name: "Buscar tareas" }).fill("Revisar");
  await expect(page.getByTestId("task-card")).toHaveCount(1);
  await expect(page.getByTestId("task-card")).toContainText("Revisar API de voz");
  await page.screenshot({ path: testInfo.outputPath("desktop.png"), fullPage: true });
  await filter(page).getByRole("button", { name: "Todos", exact: true }).click();
  await expect(page.getByTestId("task-card")).toHaveCount(4);
  await expect(page.getByTestId("task-card").filter({ hasText: "notas locales" })).toBeVisible();
  await page.getByRole("textbox", { name: "Buscar tareas" }).fill("ninguna coincidencia");
  await expect(page.getByRole("status").filter({ hasText: "No hay tareas" })).toBeVisible();
  await page.getByRole("button", { name: "Limpiar filtros" }).click();
  await expect(page.getByTestId("task-card")).toHaveCount(7);
  await assertNoHorizontalOverflow(page);
  await errors();
});

test("selection survives responsive changes; searchable mobile dropdown supports keyboard", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await fixture(page);
  await filter(page).getByRole("button", { name: "Product", exact: true }).click();
  await page.setViewportSize({ width: 390, height: 844 });
  const trigger = filter(page).getByRole("button", { name: "Tablero: Product", exact: true });
  await expect(trigger).toBeVisible();
  await expect(page.getByTestId("task-card")).toHaveCount(1);
  await trigger.focus();
  await trigger.press("ArrowDown");
  const search = page.getByRole("combobox", { name: "Buscar tablero" });
  await expect(search).toBeFocused();
  await search.fill("engineering");
  await expect(page.getByRole("option")).toHaveCount(1);
  await page.screenshot({ path: testInfo.outputPath("mobile-dropdown.png"), fullPage: true });
  await search.press("Enter");
  await expect(filter(page).getByRole("button", { name: "Tablero: Platform" })).toBeFocused();
  await expect(page.getByTestId("task-card")).toHaveCount(2);
  await assertNoHorizontalOverflow(page, "mobile filter");
  await page.screenshot({ path: testInfo.outputPath("mobile.png"), fullPage: true });
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(filter(page).getByRole("button", { name: "Platform", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByTestId("task-card")).toHaveCount(2);
});

test("many boards, long names, empty search and keyboard escape do not overflow", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const boards = [...fewBoards, ...Array.from({ length: 25 }, (_, i) => ({ alias: `Proyecto-${i}-con-un-nombre-muy-largo`, name: `Proyecto adicional ${i} con una descripción extensa`, board_id: `extra-${i}`, enabled: true }))];
  await fixture(page, boards);
  const trigger = filter(page).getByRole("button", { name: "Elegir tablero" });
  await trigger.click();
  const search = page.getByRole("combobox", { name: "Buscar tablero" });
  await search.fill("no existe");
  await expect(page.getByText("No hay tableros que coincidan.")).toBeVisible();
  await search.press("Escape");
  await expect(trigger).toBeFocused();
  await trigger.press("Enter");
  await search.fill("adicional 24");
  await search.press("Enter");
  await expect(page.getByTestId("task-card")).toHaveCount(0);
  await expect(filter(page).getByRole("button", { name: /Tablero: Proyecto-24/ })).toContainText("Proyecto-24");
  await assertNoHorizontalOverflow(page, "many desktop");
  await page.setViewportSize({ width: 320, height: 720 });
  await assertNoHorizontalOverflow(page, "many narrow mobile");
  await filter(page).getByRole("button", { name: /Tablero: Proyecto-24/ }).click();
  await assertNoHorizontalOverflow(page, "many dropdown open");
  await page.screenshot({ path: testInfo.outputPath("many-boards-mobile.png"), fullPage: true });
  await search.press("Escape");
  await filter(page).getByRole("button", { name: "Todos", exact: true }).click();
  await expect(page.getByTestId("task-card")).toHaveCount(7);
});

test("zero boards leaves local tasks and text search available", async ({ page }) => {
  await fixture(page, []);
  await expect(filter(page)).toHaveCount(0);
  await page.getByRole("textbox", { name: "Buscar tareas" }).fill("notas locales");
  await expect(page.getByTestId("task-card")).toHaveCount(1);
});

test("removing selected board resets to Todos and does not resurrect selection", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const config = await fixture(page);
  await filter(page).getByRole("button", { name: "Platform", exact: true }).click();
  config.setBoards(fewBoards.filter((board) => board.alias !== "Platform"));
  await page.getByTestId("settings-button").click();
  await expect(page.getByTestId("settings-section-status")).toBeVisible();
  await page.getByRole("button", { name: "Ir a TODO", exact: true }).click();
  await expect(filter(page).getByRole("button", { name: "Todos", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByTestId("task-card")).toHaveCount(7);
});

test("four boards fit as compact buttons on desktop and collapse with less space", async ({ page }) => {
  const boards = [...fewBoards, { alias: "Investigación con nombre largo", name: "Investigación", board_id: "fourth", enabled: true }];
  await page.setViewportSize({ width: 1440, height: 900 });
  await fixture(page, boards);
  await expect(filter(page).getByRole("button", { name: boards[3].alias, exact: true })).toBeVisible();
  await assertNoHorizontalOverflow(page);
  await page.setViewportSize({ width: 1024, height: 768 });
  await expect(filter(page).getByRole("button", { name: "Elegir tablero" })).toBeVisible();
  await assertNoHorizontalOverflow(page);
});
