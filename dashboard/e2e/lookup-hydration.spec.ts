import { expect, test } from "@playwright/test"

import { LOOKUP_STORAGE_KEY } from "../src/features/lookup/config"

test("hydrates the canonical Lookup URL without an attribute mismatch", async ({
  page,
}) => {
  const hydrationErrors: string[] = []
  page.on("console", message => {
    if (
      message.type() === "error" &&
      (message.text().includes("hydrated but some attributes") ||
        message.text().includes("Hydration failed"))
    ) {
      hydrationErrors.push(message.text())
    }
  })

  await page.goto("/dashboard/lookup")
  // Lookup persists preferences from a post-hydration effect.
  await page.waitForFunction(
    key => window.localStorage.getItem(key) !== null,
    LOOKUP_STORAGE_KEY
  )

  const headerHref = await page
    .getByRole("link", { name: "Instrument Lookup" })
    .getAttribute("href")
  const footerHref = await page
    .getByRole("navigation", { name: "頁尾導覽" })
    .getByRole("link", { name: "Lookup" })
    .getAttribute("href")

  expect(headerHref).toBe(footerHref)
  expect(headerHref).toContain("st=active")
  expect(hydrationErrors).toEqual([])
})

test("passes a direct numeric bookmark to the instruments query", async ({
  page,
}) => {
  const queries: (string | null)[] = []
  await page.route("**/api/v1/serve/instruments?**", async route => {
    queries.push(new URL(route.request().url()).searchParams.get("q"))
    await route.fulfill({
      json: {
        success: true,
        data: [],
        pagination: {
          page: 1,
          page_size: 50,
          total_records: 0,
          total_pages: 0,
        },
        facets: { markets: [], asset_classes: [], statuses: [] },
      },
    })
  })
  await page.goto("/dashboard/lookup?ds=instruments&q=2330")
  await expect(page.getByLabel("搜尋", { exact: true })).toHaveValue("2330")
  await expect.poll(() => queries).toEqual(["2330"])
})
