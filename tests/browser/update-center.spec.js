// @ts-check
const { test, expect } = require("@playwright/test");

test.beforeEach(async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("#composer-input")).toBeVisible();
});

test("Update Center shows bundled versions and a manual check", async ({ page }) => {
  await page.click("#open-user-settings");
  await page.click('.settings-nav-item[data-pane="updates"]');
  await expect(page.locator("#uc-version")).toContainText(/v\d/);
  await expect(page.locator("#uc-resources .settings-row").first()).toContainText("discord.py");
  await expect(page.locator("#uc-check")).toBeVisible();
  await page.screenshot({ path: ".test-artifacts/update-center.png" });
});

test("Check for Updates reports a result without installing anything", async ({ page }) => {
  await page.click("#open-user-settings");
  await page.click('.settings-nav-item[data-pane="updates"]');
  await page.click("#uc-check");
  await expect(page.locator("#uc-result")).toContainText(
    /up to date|Update available|No published release|failed/, { timeout: 15_000 });
  await page.screenshot({ path: ".test-artifacts/update-center-checked.png" });
});
