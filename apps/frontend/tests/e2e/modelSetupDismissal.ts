import type { Page } from "@playwright/test";

// Fresh accounts may see the guide during unrelated navigation journeys.
export async function dismissModelSetup(page: Page) {
  await page.addLocatorHandler(page.locator(".setup-frame").getByRole("button", { name: "稍后配置", exact: true }),
    async button => { await button.click(); });
}
