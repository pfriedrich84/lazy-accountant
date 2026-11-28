import { expect, test, type Page } from "@playwright/test";

async function openTokenSettings(page: Page, admin: boolean) {
  const company = { id: 1, name: "Testfirma", recipients: [] };
  const writes: Array<{ company_ids: number[]; scopes: string[] }> = [];
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    let data: unknown = [];
    if (pathname === "/api/auth/session/") data = { username: "Test" };
    if (pathname === "/api/auth/csrf/") data = { csrfToken: "synthetic" };
    if (pathname === "/api/companies/") data = [company];
    if (pathname === "/api/companies/1/") {
      data = { company, permissions: { admin }, accounts: [], categories: [] };
    }
    if (pathname === "/api/tokens/" && request.method() === "POST") {
      writes.push(request.postDataJSON());
      data = { token: "synthetic-token" };
    }
    await route.fulfill({ json: data });
  });
  await page.goto("/settings");
  await page.getByRole("tab", { name: "Agent / MCP" }).click();
  return writes;
}

test("company admin can explicitly add admin scope to a new token", async ({
  page,
}) => {
  const writes = await openTokenSettings(page, true);
  const admin = page.getByRole("checkbox", { name: "Firma verwalten" });
  await expect(admin).toBeEnabled({ timeout: 5_000 });
  await expect(admin).not.toBeChecked();
  const create = page.getByRole("button", {
    name: "Token für gewählte Firma erzeugen",
  });
  await create.click();
  await expect
    .poll(() => writes[0]?.scopes)
    .toEqual(["read", "process", "inbox"]);
  await admin.check();
  await expect(page.getByText(/nur für administrative Aufgaben/)).toBeVisible();
  await create.click();
  await expect
    .poll(() => writes[1])
    .toMatchObject({
      company_ids: [1],
      scopes: ["read", "process", "inbox", "admin"],
    });
});

test("token creation is not offered without company admin rights", async ({
  page,
}) => {
  await openTokenSettings(page, false);
  await expect(page.getByText(/nur Firmenadmins Tokens erzeugen/)).toBeVisible({
    timeout: 5_000,
  });
  await expect(
    page.getByRole("checkbox", { name: "Firma verwalten" }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "Token für gewählte Firma erzeugen" }),
  ).toBeDisabled();
});
